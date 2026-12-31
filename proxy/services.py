import asyncio
import logging
import time
from typing import Dict, List, Optional
from pydantic import BaseModel

logger = logging.getLogger("autodl_monitor.services")


class ServicePort(BaseModel):
    port: int
    is_healthy: bool = False
    last_error: Optional[str] = "尚未探测"
    last_checked_at: Optional[float] = None


# 默认服务分组配置（可通过 servers.json / config.yaml 自定义任意服务名与端口）
INITIAL_SERVICES = [
    {
        "name": "svc1",
        "title": "服务分组 1",
        "ports": [8501, 8511, 8521],
    },
    {
        "name": "svc2",
        "title": "服务分组 2",
        "ports": [8502, 8512, 8522],
    },
    {
        "name": "svc3",
        "title": "服务分组 3",
        "ports": [8090, 8091, 8092, 8093],
    },
    {
        "name": "svc4",
        "title": "服务分组 4",
        "ports": [],
    },
]


class ServiceManager:
    def __init__(self, services_def: Optional[List[dict]] = None, config_path: Optional[str] = None):
        from proxy.config import AppConfig
        self.config_path = config_path

        # 统一来源：如果未传入服务列表，优先从存储文件(servers.json / config.yaml)读取，若无则使用初始默认
        needs_persist = False
        if services_def is None and config_path:
            cfg = AppConfig.load(config_path)
            if cfg.proxy.services:
                services_def = cfg.proxy.services
            else:
                needs_persist = True

        if services_def is None:
            services_def = INITIAL_SERVICES
            needs_persist = True

        self.services_def = services_def
        # name -> { "title": str, "all_ports": [int], "ports_state": Dict[int, ServicePort] }
        self.routes: Dict[str, dict] = {}
        # 配置文件中声明的端口（会持久化）；隧道端口每次启动由 sync_service_ports 重新计算，不写盘
        self._static_ports: Dict[str, set] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._indexes: Dict[str, int] = {}
        self._is_running = False
        self._task: Optional[asyncio.Task] = None

        for item in services_def:
            name = item["name"]
            ports = item.get("ports") or item.get("all_ports", [])
            title = item.get("title", name)
            # 初始状态：全部放在不可用端口 (is_healthy=False)
            ports_state = {
                p: ServicePort(port=p, is_healthy=False, last_error="初始化未探测")
                for p in ports
            }
            self.routes[name] = {
                "name": name,
                "title": title,
                "all_ports": list(ports),
                "ports_state": ports_state,
            }
            self._static_ports[name] = set(ports)
            self._locks[name] = asyncio.Lock()
            self._indexes[name] = 0

        # 仅在需要写入初始默认配置时持久化到存储文件
        if self.config_path and needs_persist:
            self.persist_state()

    def has_service(self, service_name: str) -> bool:
        return service_name in self.routes

    def sync_service_ports(self, svc_ports_map: Dict[str, List[int]]):
        """按隧道端口映射重算各服务端口池：静态配置端口 ∪ 当前隧道端口"""
        for svc_name in svc_ports_map:
            if svc_name not in self.routes:
                self.routes[svc_name] = {
                    "name": svc_name,
                    "title": f"服务分组 ({svc_name})",
                    "all_ports": [],
                    "ports_state": {},
                }
                self._locks[svc_name] = asyncio.Lock()
                self._indexes[svc_name] = 0

        for svc_name, route in self.routes.items():
            desired = self._static_ports.get(svc_name, set()) | set(svc_ports_map.get(svc_name, []))
            for p in list(route["ports_state"].keys()):
                if p not in desired:
                    del route["ports_state"][p]
            for p in desired:
                if p not in route["ports_state"]:
                    route["ports_state"][p] = ServicePort(port=p, is_healthy=False, last_error="初始化未探测")
            route["all_ports"] = sorted(desired)

    def persist_state(self):
        """统一持久化写回存储文件（仅静态配置端口）"""
        if not self.config_path:
            return
        from proxy.config import AppConfig
        services_data = [
            {
                "name": self.routes[name]["name"],
                "title": self.routes[name]["title"],
                "ports": sorted(ports),
            }
            for name, ports in self._static_ports.items()
        ]
        AppConfig.save_state(self.config_path, services_data=services_data)

    async def get_next_port(self, service_name: str) -> Optional[int]:
        """为指定服务获取下一个可用端口 (Round-Robin 轮询)"""
        if service_name not in self.routes:
            return None

        route = self.routes[service_name]
        available_ports = [
            p for p, sp in route["ports_state"].items() if sp.is_healthy
        ]
        if not available_ports:
            return None

        async with self._locks[service_name]:
            idx = self._indexes[service_name] % len(available_ports)
            selected = available_ports[idx]
            self._indexes[service_name] = (idx + 1) % len(available_ports)
            return selected

    async def probe_port(self, port: int, timeout: float = 1.5) -> bool:
        """通过 TCP 握手嗅探本地端口是否连通"""
        return (await self._probe_port_reason(port, timeout)) is None

    async def _probe_port_reason(self, port: int, timeout: float = 1.5) -> Optional[str]:
        """返回 None 表示连通，否则返回失败原因"""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port),
                timeout=timeout
            )
            writer.close()
            await writer.wait_closed()
            return None
        except asyncio.TimeoutError:
            return f"TCP 握手超时 ({timeout}s)"
        except ConnectionRefusedError:
            return "连接被拒绝 (本地端口未监听，隧道未建立)"
        except Exception as e:
            return f"{type(e).__name__}: {e}"

    async def _check_single_service_port(self, service_name: str, port: int, sp: ServicePort):
        """探测单个服务端口并更新状态"""
        was_healthy = sp.is_healthy
        reason = await self._probe_port_reason(port)
        is_ok = reason is None
        sp.is_healthy = is_ok
        sp.last_checked_at = time.time()
        sp.last_error = reason

        if is_ok and not was_healthy:
            logger.info(f"[服务端口] {service_name} 端口 :{port} 嗅探成功，已加入可用池")
        elif not is_ok and was_healthy:
            logger.warning(f"[服务端口] {service_name} 端口 :{port} 嗅探断开，已移出可用池，原因: {reason}")

    def describe_ports(self, service_name: str) -> str:
        """各端口当前状态的单行摘要，用于无可用端口时的日志"""
        route = self.routes.get(service_name)
        if not route:
            return "服务不存在"
        return "; ".join(
            f":{p} {'可用' if sp.is_healthy else (sp.last_error or '不可用')}"
            for p, sp in sorted(route["ports_state"].items())
        )

    async def check_all_services(self):
        """对所有服务分组的端口执行并发周期性探测"""
        tasks = []
        for name, route in self.routes.items():
            for port, sp in route["ports_state"].items():
                tasks.append(self._check_single_service_port(name, port, sp))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _loop(self):
        """后台每隔 10 秒嗅探一次全部端口"""
        while self._is_running:
            try:
                await self.check_all_services()
            except Exception as e:
                logger.error(f"[服务端口] 嗅探异常: {e}")
            await asyncio.sleep(10.0)

    def start(self):
        if not self._is_running:
            self._is_running = True
            self._task = asyncio.create_task(self._loop())
            # 立即触发一次探测
            asyncio.create_task(self.check_all_services())

    async def stop(self):
        self._is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def get_overview(self) -> List[dict]:
        """获取用于前端服务分组看板展示的数据"""
        result = []
        for name, route in self.routes.items():
            available = []
            unavailable = []
            for p in route["all_ports"]:
                sp = route["ports_state"][p]
                item_dict = {
                    "port": p,
                    "target_url": f"http://127.0.0.1:{p}",
                    "is_healthy": sp.is_healthy,
                    "last_checked_at": sp.last_checked_at,
                    "last_error": sp.last_error,
                }
                if sp.is_healthy:
                    available.append(item_dict)
                else:
                    unavailable.append(item_dict)

            result.append({
                "name": name,
                "title": route["title"],
                "path_prefix": f"/{name}",
                "total_count": len(route["all_ports"]),
                "available_count": len(available),
                "unavailable_count": len(unavailable),
                "available_ports": available,
                "unavailable_ports": unavailable,
            })
        return result
