import re
import time
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlparse
from pydantic import BaseModel, Field, field_validator

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_:]*$")
_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._\-]*$")


def validate_safe_host(value: str, field_name: str = "host") -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_HOST_RE.match(cleaned):
        raise ValueError(f"Invalid {field_name}: {value!r}")
    return cleaned


def validate_safe_user(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_USER_RE.match(cleaned):
        raise ValueError(f"Invalid SSH user: {value!r}")
    return cleaned


class TunnelConfig(BaseModel):
    service: Optional[str] = None                                # 归属管理服务，如 "svc1", "svc2"
    local_port: int = Field(..., ge=1, le=65535)                 # 本地映射监听端口，如 8511
    remote_port: int = Field(..., ge=1, le=65535)                # 远端服务器目标端口，如 8501
    remote_host: str = "127.0.0.1"                               # 远端目标地址，默认 127.0.0.1
    bind_all: bool = False                                       # 是否允许外部主机连接本地端口 (ssh -g)
    enabled: bool = True                                         # 是否启用该隧道

    @field_validator("remote_host")
    @classmethod
    def _validate_remote_host(cls, v: str) -> str:
        return validate_safe_host(v, "remote_host")


class GpuDevice(BaseModel):
    index: int = 0
    name: str = "GPU"
    utilization_gpu_percent: Optional[float] = None              # GPU 核心利用率 (0-100)
    memory_used_mb: Optional[float] = None                       # 已用显存 (MB)
    memory_total_mb: Optional[float] = None                      # 总显存 (MB)
    memory_utilization_percent: Optional[float] = None           # 显存使用率 (0-100)
    temperature_c: Optional[float] = None                        # 温度 (°C)
    power_draw_w: Optional[float] = None                         # 功耗 (W)


class GpuMetrics(BaseModel):
    has_gpu: bool = False
    driver_version: Optional[str] = None
    cuda_version: Optional[str] = None
    devices: List[GpuDevice] = Field(default_factory=list)
    updated_at: Optional[float] = None


class BackendNode(BaseModel):
    url: str  # 基础标识或 HTTP URL，如 http://127.0.0.1:8001 或 ssh://connect.westc.seetacloud.com:17952
    name: Optional[str] = None  # 可选的备注名称，如 "AutoDL-RTX4090-01"
    check_type: Optional[str] = None  # "ssh" | "http" | "tcp"
    enabled: bool = True  # 是否启用流量转发
    host: str = ""
    port: int = 80
    is_healthy: bool = True
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    last_checked_at: Optional[float] = None
    last_error: Optional[str] = None
    total_requests: int = 0
    failed_requests: int = 0
    gpu: Optional[GpuMetrics] = None
    tunnels: List[TunnelConfig] = Field(default_factory=list)  # autossh / SSH 端口映射隧道列表

    # SSH / AutoDL 专用字段
    ssh_host: Optional[str] = None
    ssh_port: Optional[int] = None
    ssh_user: Optional[str] = "root"
    ssh_password: Optional[str] = None

    def to_public_dict(self) -> Dict[str, Any]:
        """返回面向 API/前端的脱敏字典，不暴露明文 ssh_password"""
        data = self.model_dump(exclude={"ssh_password"})
        data["has_ssh_password"] = bool(self.ssh_password)
        return data

    @classmethod
    def from_raw(
        cls,
        raw_target: str,
        name: Optional[str] = None,
        check_type: Optional[str] = None,
        enabled: bool = True,
        ssh_password: Optional[str] = None,
        ssh_user: Optional[str] = "root",
        tunnels: Optional[List[Union[TunnelConfig, Dict[str, Any]]]] = None,
    ) -> "BackendNode":
        target = str(raw_target).strip()

        # 解析隧道列表
        parsed_tunnels: List[TunnelConfig] = []
        if tunnels:
            for t in tunnels:
                if isinstance(t, TunnelConfig):
                    parsed_tunnels.append(t)
                elif isinstance(t, dict):
                    parsed_tunnels.append(TunnelConfig(**t))
                elif hasattr(t, "model_dump"):
                    parsed_tunnels.append(TunnelConfig(**t.model_dump()))

        # 智能识别是否为 AutoDL SSH 指令格式
        is_ssh = False
        if check_type == "ssh" or target.startswith("ssh ") or "connect." in target or target.startswith("ssh://"):
            is_ssh = True

        if is_ssh:
            from proxy.ssh_client import parse_autodl_ssh
            ssh_info = parse_autodl_ssh(target)
            host = validate_safe_host(ssh_info["host"], "ssh_host")
            port = int(ssh_info["port"])
            if not (1 <= port <= 65535):
                raise ValueError(f"Invalid SSH port: {port}")
            user = validate_safe_user(ssh_user or ssh_info.get("user", "root"))
            base_url = f"ssh://{host}:{port}"
            return cls(
                url=base_url,
                host=host,
                port=port,
                name=name or f"AutoDL-{host.split('.')[0]}:{port}",
                check_type="ssh",
                enabled=enabled,
                ssh_host=host,
                ssh_port=port,
                ssh_user=user,
                ssh_password=ssh_password,
                tunnels=parsed_tunnels,
            )

        if not target.startswith("http://") and not target.startswith("https://"):
            target = f"http://{target}"
        parsed = urlparse(target)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        base_url = f"{parsed.scheme}://{host}:{port}"
        return cls(
            url=base_url,
            host=host,
            port=port,
            name=name,
            check_type=check_type or "http",
            enabled=enabled,
            tunnels=parsed_tunnels,
        )

    def mark_success(self, gpu_metrics: Optional[GpuMetrics] = None):
        self.is_healthy = True
        self.consecutive_failures = 0
        self.consecutive_successes += 1
        self.last_checked_at = time.time()
        self.last_error = None
        if gpu_metrics is not None:
            self.gpu = gpu_metrics

    def mark_failure(self, error_msg: str, threshold: int = 1):
        self.consecutive_failures += 1
        self.consecutive_successes = 0
        self.last_checked_at = time.time()
        self.last_error = error_msg
        if self.consecutive_failures >= threshold:
            self.is_healthy = False
            self.gpu = None
