import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Dict, List, Optional, Union
import yaml
from pydantic import BaseModel, Field

logger = logging.getLogger("autodl_monitor.config")
DEFAULT_DATA_FILE = "servers.json"
_CONFIG_WRITE_LOCK = threading.Lock()


class TunnelItemConfig(BaseModel):
    service: Optional[str] = None                                # 归属管理服务，如 "svc1", "svc2"
    local_port: int = Field(..., ge=1, le=65535)                 # 本地映射端口
    remote_port: int = Field(..., ge=1, le=65535)                # 远端实例端口
    remote_host: str = "127.0.0.1"
    bind_all: bool = False
    enabled: bool = True


class BackendItemConfig(BaseModel):
    url: str
    name: Optional[str] = None
    check_type: Optional[str] = None
    enabled: bool = True
    ssh_password: Optional[str] = None
    ssh_user: Optional[str] = "root"
    total_requests: int = 0
    failed_requests: int = 0
    tunnels: List[TunnelItemConfig] = Field(default_factory=list)


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    admin_token: Optional[str] = None


class HealthCheckConfig(BaseModel):
    interval_seconds: float = 10.0
    timeout_seconds: float = 2.0
    # 连续失败达到该次数才判定离线并拆除隧道，吸收单次网络抖动
    failure_threshold: int = Field(default=3, ge=1)
    check_type: str = "http"  # "http" or "tcp"
    path: str = "/health"
    expected_status: List[int] = Field(default_factory=lambda: [200, 204, 301, 302, 404])


class ForwardConfig(BaseModel):
    timeout_seconds: float = 120.0
    retry_on_failure: bool = True
    max_retries: int = 2
    verify_ssl: bool = True


class ProxyConfig(BaseModel):
    backends: List[Union[str, BackendItemConfig, Dict[str, Any]]] = Field(default_factory=list)
    services: List[Dict[str, Any]] = Field(default_factory=list)
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)
    forward: ForwardConfig = Field(default_factory=ForwardConfig)
    global_total_requests: int = 0
    global_failed_requests: int = 0


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)

    @classmethod
    def _parse_content(cls, content: str, is_json: bool) -> "AppConfig":
        if is_json or content.startswith("{") or content.startswith("["):
            raw_data = json.loads(content)
            if isinstance(raw_data, list):
                # 允许直接存为 list of backends
                return cls(proxy=ProxyConfig(backends=raw_data))
            elif isinstance(raw_data, dict):
                if "proxy" in raw_data:
                    return cls(**raw_data)
                elif any(k in raw_data for k in ("backends", "services", "global_total_requests", "health_check", "forward")):
                    # save_state 对 JSON 文件将 proxy 字段平铺在顶层
                    proxy_keys = ("backends", "services", "health_check", "forward", "global_total_requests", "global_failed_requests")
                    proxy_kwargs = {k: raw_data[k] for k in proxy_keys if k in raw_data}
                    server_raw = raw_data.get("server")
                    return cls(
                        server=ServerConfig(**server_raw) if isinstance(server_raw, dict) else ServerConfig(),
                        proxy=ProxyConfig(**proxy_kwargs),
                    )
                return cls(**raw_data)
        else:
            raw_data = yaml.safe_load(content) or {}
            return cls(**raw_data)

    @classmethod
    def load(cls, file_path: Optional[str] = None) -> "AppConfig":
        target_path = Path(file_path) if file_path else Path(DEFAULT_DATA_FILE)

        # 兼容: 如果没有指定且 DEFAULT_DATA_FILE 不存在，但存在 config.yaml 则尝试读取 config.yaml
        if not file_path and not target_path.exists() and Path("config.yaml").exists():
            target_path = Path("config.yaml")

        if not target_path.exists():
            return cls()

        try:
            content = target_path.read_text(encoding="utf-8").strip()
            if not content:
                return cls()
            return cls._parse_content(content, target_path.suffix == ".json")
        except Exception as e:
            logger.warning(f"[Config] 主配置文件 {target_path} 读取或解析失败: {e}，尝试从备份文件恢复...")
            # 容灾机制：尝试从 .bak 备份恢复
            bak_path = target_path.with_name(f"{target_path.name}.bak")
            if bak_path.exists():
                try:
                    bak_content = bak_path.read_text(encoding="utf-8").strip()
                    if bak_content:
                        recovered = cls._parse_content(bak_content, target_path.suffix == ".json")
                        logger.info(f"[Config] 成功从备份文件 {bak_path} 恢复配置！")
                        return recovered
                except Exception as bak_err:
                    logger.error(f"[Config] 备份文件 {bak_path} 恢复失败: {bak_err}")
            return cls()

    @classmethod
    def save_state(
        cls,
        file_path: str,
        backends_data: Optional[List[Dict[str, Any]]] = None,
        services_data: Optional[List[Dict[str, Any]]] = None,
        health_check_data: Optional[Dict[str, Any]] = None,
        forward_data: Optional[Dict[str, Any]] = None,
        global_total_requests: Optional[int] = None,
        global_failed_requests: Optional[int] = None,
    ):
        """
        线程安全、原子写入 (Atomic Write) 并自动备份的持久化方法。
        写入流程:
        1. 加写锁防止并发竞争
        2. 读取现有数据合并
        3. 写至临时文件并执行 fsync 强刷盘
        4. 现存文件备份至 .bak
        5. 原子重命名 (os.replace) 覆盖，杜绝断电/强杀导致文件损坏置空
        """
        path = Path(file_path or DEFAULT_DATA_FILE)

        with _CONFIG_WRITE_LOCK:
            # 读取现有数据以合并
            existing_data = {}
            if path.exists():
                try:
                    content = path.read_text(encoding="utf-8").strip()
                    if content:
                        existing_data = json.loads(content) if path.suffix == ".json" else yaml.safe_load(content) or {}
                except Exception:
                    existing_data = {}

            if not isinstance(existing_data, dict):
                existing_data = {}

            # 序列化清洗 backends
            if backends_data is not None:
                serialized_backends = []
                for item in backends_data:
                    url = item.get("url", "")
                    name = item.get("name")
                    check_type = item.get("check_type")
                    enabled = item.get("enabled", True)
                    ssh_user = item.get("ssh_user", "root")
                    ssh_password = item.get("ssh_password")
                    tunnels = item.get("tunnels", [])
                    tot_req = item.get("total_requests", 0)
                    fail_req = item.get("failed_requests", 0)

                    entry: Dict[str, Any] = {"url": url}
                    if name:
                        entry["name"] = name
                    if check_type:
                        entry["check_type"] = check_type
                    if enabled is False:
                        entry["enabled"] = False
                    if ssh_user and ssh_user != "root":
                        entry["ssh_user"] = ssh_user
                    if ssh_password:
                        entry["ssh_password"] = ssh_password
                    if tot_req > 0:
                        entry["total_requests"] = tot_req
                    if fail_req > 0:
                        entry["failed_requests"] = fail_req
                    if tunnels:
                        clean_tunnels = []
                        for t in tunnels:
                            if isinstance(t, dict):
                                clean_t: Dict[str, Any] = {
                                    "local_port": int(t["local_port"]),
                                    "remote_port": int(t["remote_port"]),
                                }
                                if t.get("service"):
                                    clean_t["service"] = t["service"]
                                if t.get("remote_host") and t.get("remote_host") != "127.0.0.1":
                                    clean_t["remote_host"] = t["remote_host"]
                                if t.get("bind_all") is True:
                                    clean_t["bind_all"] = True
                                if t.get("enabled") is False:
                                    clean_t["enabled"] = False
                                clean_tunnels.append(clean_t)
                            elif hasattr(t, "model_dump"):
                                clean_tunnels.append(t.model_dump(exclude_none=True))
                        if clean_tunnels:
                            entry["tunnels"] = clean_tunnels

                    serialized_backends.append(entry)

                if path.suffix == ".json":
                    existing_data["backends"] = serialized_backends
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["backends"] = serialized_backends

            # 序列化清洗 services
            if services_data is not None:
                if path.suffix == ".json":
                    existing_data["services"] = services_data
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["services"] = services_data

            # 序列化清洗 health_check
            if health_check_data is not None:
                if path.suffix == ".json":
                    existing_data["health_check"] = health_check_data
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["health_check"] = health_check_data

            # 序列化清洗 forward
            if forward_data is not None:
                if path.suffix == ".json":
                    existing_data["forward"] = forward_data
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["forward"] = forward_data

            # 序列化清洗全局请求计数
            if global_total_requests is not None:
                if path.suffix == ".json":
                    existing_data["global_total_requests"] = global_total_requests
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["global_total_requests"] = global_total_requests

            if global_failed_requests is not None:
                if path.suffix == ".json":
                    existing_data["global_failed_requests"] = global_failed_requests
                else:
                    if "proxy" not in existing_data or not isinstance(existing_data["proxy"], dict):
                        existing_data["proxy"] = {}
                    existing_data["proxy"]["global_failed_requests"] = global_failed_requests

            # 确保父目录存在
            path.parent.mkdir(parents=True, exist_ok=True)

            # 1. 自动备份现存有效文件为 .bak
            bak_path = path.with_name(f"{path.name}.bak")
            if path.exists() and path.stat().st_size > 0:
                try:
                    shutil.copy2(path, bak_path)
                except Exception as e:
                    logger.debug(f"[Config] 创建配置备份失败 (非致命): {e}")

            # 2. 格式化数据
            if path.suffix == ".json":
                dumped_str = json.dumps(existing_data, ensure_ascii=False, indent=2)
            else:
                dumped_str = yaml.safe_dump(existing_data, allow_unicode=True, sort_keys=False)

            # 3. 原子写入: 写入同目录临时文件 -> fsync 刷盘 -> os.replace 原子覆盖
            tmp_fd, tmp_path_str = tempfile.mkstemp(
                dir=str(path.parent),
                prefix=f".{path.stem}_",
                suffix=f"{path.suffix}.tmp",
            )
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                    f.write(dumped_str)
                    f.flush()
                    os.fsync(f.fileno())

                # 保护文件权限（包含密码等信息时限制为仅所有者读写）
                try:
                    os.chmod(tmp_path_str, 0o600)
                except Exception:
                    pass

                # 原子替换目标文件
                os.replace(tmp_path_str, path)
            except Exception as e:
                # 异常清理临时文件
                if os.path.exists(tmp_path_str):
                    try:
                        os.remove(tmp_path_str)
                    except Exception:
                        pass
                logger.error(f"[Config] 持久化写入失败: {e}", exc_info=True)
                raise e

    @classmethod
    def save_backends(
        cls,
        file_path: str,
        backends_data: List[Dict[str, Any]],
        global_total_requests: Optional[int] = None,
        global_failed_requests: Optional[int] = None,
    ):
        cls.save_state(
            file_path=file_path,
            backends_data=backends_data,
            global_total_requests=global_total_requests,
            global_failed_requests=global_failed_requests,
        )
