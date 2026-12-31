import asyncio
from collections import Counter
import logging
from typing import Any, Dict, List, Optional, Set, Union
import httpx

from proxy.config import AppConfig, HealthCheckConfig
from proxy.health import probe_node
from proxy.models import BackendNode, TunnelConfig

logger = logging.getLogger("autodl_monitor.pool")


class BackendPool:
    def __init__(
        self,
        raw_backends: List[Any],
        health_config: HealthCheckConfig,
        config_path: Optional[str] = None,
        global_total_requests: int = 0,
        global_failed_requests: int = 0,
        tunnel_manager: Any = None,
        service_manager: Any = None,
    ):
        self.health_config = health_config
        self.config_path = config_path
        self.tunnel_manager = tunnel_manager
        self.service_manager = service_manager
        self.nodes: Dict[str, BackendNode] = {}
        self._current_index = 0
        self._lock = asyncio.Lock()
        self._background_task: Optional[asyncio.Task] = None
        self._persist_task: Optional[asyncio.Task] = None
        self._is_running = False
        self.global_total_requests: int = global_total_requests
        self.global_failed_requests: int = global_failed_requests
        self._requests_since_last_persist = 0

        for item in raw_backends:
            if isinstance(item, dict):
                self.add_backend(
                    raw_target=item.get("url", ""),
                    name=item.get("name"),
                    check_type=item.get("check_type"),
                    enabled=item.get("enabled", True),
                    ssh_password=item.get("ssh_password"),
                    ssh_user=item.get("ssh_user", "root"),
                    tunnels=item.get("tunnels", []),
                    total_requests=item.get("total_requests", 0),
                    failed_requests=item.get("failed_requests", 0),
                    persist=False,
                )
            elif hasattr(item, "url"):
                self.add_backend(
                    raw_target=item.url,
                    name=getattr(item, "name", None),
                    check_type=getattr(item, "check_type", None),
                    enabled=getattr(item, "enabled", True),
                    ssh_password=getattr(item, "ssh_password", None),
                    ssh_user=getattr(item, "ssh_user", "root"),
                    tunnels=getattr(item, "tunnels", []),
                    total_requests=getattr(item, "total_requests", 0),
                    failed_requests=getattr(item, "failed_requests", 0),
                    persist=False,
                )
            elif isinstance(item, str) and item.strip():
                self.add_backend(raw_target=item, persist=False)

    def _build_backends_snapshot(self) -> List[Dict[str, Any]]:
        return [
            {
                "url": node.url,
                "name": node.name,
                "check_type": node.check_type,
                "enabled": node.enabled,
                "ssh_password": node.ssh_password,
                "ssh_user": node.ssh_user,
                "total_requests": node.total_requests,
                "failed_requests": node.failed_requests,
                "tunnels": [t.model_dump() for t in node.tunnels] if node.tunnels else [],
            }
            for node in self.nodes.values()
        ]

    def persist_state(self):
        """将当前节点池的配置及统计计数持久化到配置文件"""
        if not self.config_path:
            return
        try:
            backends_data = self._build_backends_snapshot()
            AppConfig.save_backends(
                file_path=self.config_path,
                backends_data=backends_data,
                global_total_requests=self.global_total_requests,
                global_failed_requests=self.global_failed_requests,
            )
            logger.info(f"[Pool] 已将 {len(backends_data)} 个后端节点及请求统计持久化保存至 {self.config_path}")
        except Exception as e:
            logger.error(f"[Pool] 持久化配置失败: {e}")

    def _schedule_persist_state(self):
        """尽量在后台线程异步落盘，避免阻塞 asyncio 主事件循环"""
        if not self.config_path:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.persist_state()
            return

        if self._persist_task and not self._persist_task.done():
            return

        snapshot = self._build_backends_snapshot()
        total_req = self.global_total_requests
        fail_req = self.global_failed_requests
        config_path = self.config_path

        async def _run():
            try:
                await asyncio.to_thread(
                    AppConfig.save_backends,
                    config_path,
                    snapshot,
                    total_req,
                    fail_req,
                )
            except Exception as e:
                logger.error(f"[Pool] 后台持久化配置失败: {e}")

        self._persist_task = loop.create_task(_run())

    def add_backend(
        self,
        raw_target: str,
        name: Optional[str] = None,
        check_type: Optional[str] = None,
        enabled: bool = True,
        ssh_password: Optional[str] = None,
        ssh_user: Optional[str] = "root",
        tunnels: Optional[List[Union[TunnelConfig, Dict[str, Any]]]] = None,
        total_requests: int = 0,
        failed_requests: int = 0,
        persist: bool = True,
    ) -> BackendNode:
        node = BackendNode.from_raw(
            raw_target=raw_target,
            name=name,
            check_type=check_type,
            enabled=enabled,
            ssh_password=ssh_password,
            ssh_user=ssh_user,
            tunnels=tunnels,
        )
        if total_requests > 0:
            node.total_requests = total_requests
        if failed_requests > 0:
            node.failed_requests = failed_requests
        if node.url in self.nodes:
            # 更新已有节点属性
            existing = self.nodes[node.url]
            if name is not None:
                existing.name = name
            if check_type is not None:
                existing.check_type = check_type
            if ssh_password is not None:
                existing.ssh_password = ssh_password
            if ssh_user is not None:
                existing.ssh_user = ssh_user
            if tunnels is not None:
                existing.tunnels = node.tunnels
            existing.enabled = enabled
            target_node = existing
            logger.info(f"[Pool] 更新已有后端节点: {node.url}")
        else:
            self.nodes[node.url] = node
            target_node = node
            logger.info(f"[Pool] 成功添加后端节点: {node.url} (名称: {name or '未设置'}, 包含 {len(node.tunnels)} 个端口隧道)")

        if persist:
            self.persist_state()
        return target_node

    def add_tunnel_to_node(
        self,
        node_url: str,
        local_port: int,
        remote_port: int,
        service: Optional[str] = None,
        remote_host: str = "127.0.0.1",
        bind_all: bool = False,
        enabled: bool = True,
        persist: bool = True,
    ) -> Optional[TunnelConfig]:
        """为指定节点添加或更新一个端口转发隧道配置"""
        parsed_url = BackendNode.from_raw(node_url).url
        if parsed_url not in self.nodes:
            return None
        node = self.nodes[parsed_url]
        for other in self.nodes.values():
            if other is not node and any(t.local_port == local_port for t in other.tunnels):
                raise ValueError(f"本地端口 {local_port} 已被节点 {other.name or other.url} 的隧道占用")

        validated = TunnelConfig(
            local_port=local_port,
            remote_port=remote_port,
            service=service,
            remote_host=remote_host,
            bind_all=bind_all,
            enabled=enabled,
        )

        # 检查是否已存在相同 local_port 的隧道
        for idx, t in enumerate(node.tunnels):
            if t.local_port == local_port:
                node.tunnels[idx] = validated
                if persist:
                    self.persist_state()
                return validated

        node.tunnels.append(validated)
        if persist:
            self.persist_state()
        return validated

    def remove_tunnel_from_node(
        self,
        node_url: str,
        local_port: int,
        persist: bool = True,
    ) -> bool:
        """从指定节点中移除指定 local_port 的隧道配置"""
        parsed_url = BackendNode.from_raw(node_url).url
        if parsed_url not in self.nodes:
            return False
        node = self.nodes[parsed_url]
        original_len = len(node.tunnels)
        node.tunnels = [t for t in node.tunnels if t.local_port != local_port]
        if len(node.tunnels) < original_len:
            if persist:
                self.persist_state()
            return True
        return False

    def remove_backend(self, raw_target: str, persist: bool = True) -> bool:
        node = BackendNode.from_raw(raw_target)
        if node.url in self.nodes:
            del self.nodes[node.url]
            logger.info(f"[Pool] 移除后端节点: {node.url}")
            if persist:
                self.persist_state()
            return True
        return False

    def toggle_backend(self, raw_target: str, enabled: Optional[bool] = None, persist: bool = True) -> Optional[BackendNode]:
        node = BackendNode.from_raw(raw_target)
        if node.url in self.nodes:
            target = self.nodes[node.url]
            if enabled is None:
                target.enabled = not target.enabled
            else:
                target.enabled = enabled
            logger.info(f"[Pool] 切换节点状态 {target.url} -> enabled={target.enabled}")
            if persist:
                self.persist_state()
            return target
        return None

    def get_available_nodes(self) -> List[BackendNode]:
        """获取当前既健康且被启用的可用节点（全量）"""
        return [node for node in self.nodes.values() if node.is_healthy and node.enabled]

    def get_available_http_nodes(self) -> List[BackendNode]:
        """获取支持通用 HTTP 代理转发的可用节点（过滤掉纯 SSH 机器节点）"""
        return [
            node for node in self.nodes.values()
            if node.is_healthy and node.enabled and not node.url.startswith("ssh://") and node.check_type != "ssh"
        ]

    def get_all_nodes(self) -> List[BackendNode]:
        return list(self.nodes.values())

    def get_all_http_nodes(self) -> List[BackendNode]:
        """获取所有 HTTP 类型的后端节点"""
        return [
            node for node in self.nodes.values()
            if not node.url.startswith("ssh://") and node.check_type != "ssh"
        ]

    async def get_next_node(self, exclude_urls: Optional[Set[str]] = None) -> Optional[BackendNode]:
        """按平等的 Round-Robin (轮询) 算法从可用 HTTP 节点中选出一个用于通用代理转发"""
        async with self._lock:
            healthy_nodes = self.get_available_http_nodes()
            if exclude_urls:
                healthy_nodes = [n for n in healthy_nodes if n.url not in exclude_urls]
            if not healthy_nodes:
                return None
            self._current_index = self._current_index % len(healthy_nodes)
            selected = healthy_nodes[self._current_index]
            self._current_index = (self._current_index + 1) % len(healthy_nodes)
            return selected

    def find_node_by_port(self, port: int) -> Optional[BackendNode]:
        """根据本地端口查找对应的后端节点（支持直连端口及隧道端口映射）"""
        for node in self.nodes.values():
            if node.port == port:
                return node
            for t in node.tunnels:
                if t.local_port == port:
                    return node
        return None

    def _maybe_persist_counts(self):
        """每处理若干次请求自动持久化一次请求计数（首次立即落盘，后续每 10 次异步落盘）"""
        self._requests_since_last_persist += 1
        if self._requests_since_last_persist == 1:
            self.persist_state()
        elif self._requests_since_last_persist >= 10:
            self._requests_since_last_persist = 0
            self._schedule_persist_state()

    def mark_port_success(self, port: int):
        """记录通过本地端口转发的成功请求"""
        self.global_total_requests += 1
        node = self.find_node_by_port(port)
        if node:
            node.total_requests += 1
        self._maybe_persist_counts()

    def mark_port_failure(self, port: int, error_msg: str):
        """记录通过本地端口转发的失败请求"""
        self.global_failed_requests += 1
        node = self.find_node_by_port(port)
        if node:
            node.failed_requests += 1
        self._maybe_persist_counts()

    def mark_node_failure(self, url: str, error_msg: str):
        """被动错误反馈：请求失败时标记节点不可用"""
        self.global_failed_requests += 1
        if url in self.nodes:
            node = self.nodes[url]
            was_healthy = node.is_healthy
            node.failed_requests += 1
            node.mark_failure(error_msg)
            if was_healthy:
                logger.warning(
                    f"[节点异常] 节点请求失败移出可用池: {node.name or node.url}，原因: {error_msg}"
                )
        self._maybe_persist_counts()

    def mark_node_success(self, url: str):
        """被动请求成功反馈"""
        self.global_total_requests += 1
        if url in self.nodes:
            node = self.nodes[url]
            node.total_requests += 1
            node.mark_success()
        self._maybe_persist_counts()

    async def probe_single_node(self, node: BackendNode, client: httpx.AsyncClient):
        """对单个节点执行健康探测并更新状态，在开机关机状态翻转时自动拉起或释放对应端口隧道"""
        was_healthy = node.is_healthy
        try:
            is_healthy, msg, gpu_data = await probe_node(client, node, self.health_config)
        except Exception as e:
            is_healthy, msg, gpu_data = False, str(e), None

        if is_healthy:
            node.mark_success(gpu_metrics=gpu_data)
            if not was_healthy:
                logger.info(f"[节点状态] 实例已上线: {node.name or node.url} ({msg})，已加入可用池")
                # 开机上线：自动拉起该节点的端口隧道并更新管理服务映射
                if self.tunnel_manager:
                    self.tunnel_manager.sync_tunnels(self.get_all_nodes())
                    if self.service_manager:
                        self.service_manager.sync_service_ports(self.tunnel_manager.get_service_ports_map())
        else:
            # 首次探测或手动暂停的节点不做防抖，避免启动时对已关机实例拉起隧道
            debounce = node.enabled and node.last_checked_at is not None
            threshold = max(1, self.health_config.failure_threshold) if debounce else 1
            node.mark_failure(msg, threshold=threshold)
            label = node.name or node.url
            if node.is_healthy:
                logger.warning(
                    f"[节点探测] {label} 第 {node.consecutive_failures}/{threshold} 次探测失败，暂不下线、保留隧道: {msg}"
                )
            elif was_healthy:
                logger.warning(
                    f"[节点状态] 实例已离线: {label} (连续 {node.consecutive_failures} 次探测失败: {msg})，已移出可用池"
                )
                # 离线：自动优雅释放该节点的端口隧道，避免空转重试
                if self.tunnel_manager:
                    self.tunnel_manager.sync_tunnels(self.get_all_nodes())
                    if self.service_manager:
                        self.service_manager.sync_service_ports(self.tunnel_manager.get_service_ports_map())

        return is_healthy, msg, gpu_data

    @staticmethod
    def _failure_kind(msg: str) -> str:
        for key, kind in (
            ("超时", "连接超时"),
            ("拒绝", "连接被拒绝"),
            ("鉴权", "鉴权失败"),
            ("握手", "握手失败"),
        ):
            if key in msg:
                return kind
        return "其他"

    def _report_correlated_failures(self, nodes: List[BackendNode], was_healthy: Dict[str, bool], results: list):
        """同一轮多个原本在线的节点一起失败，更可能是本机网络或网关抖动，而非实例关机"""
        failed = []
        for node, res in zip(nodes, results):
            if not was_healthy.get(node.url) or not node.enabled:
                continue
            if isinstance(res, BaseException):
                failed.append((node, str(res) or type(res).__name__))
            elif not res[0]:
                failed.append((node, res[1]))
        if len(failed) < 2:
            return
        online_before = sum(1 for n in nodes if was_healthy.get(n.url) and n.enabled)
        hosts = Counter((n.ssh_host or n.host) for n, _ in failed)
        kinds = Counter(self._failure_kind(m) for _, m in failed)
        names = ", ".join(n.name or n.url for n, _ in failed)
        logger.warning(
            f"[网络诊断] 本轮 {len(failed)}/{online_before} 个原本在线的节点同时探测失败 ({names}) | "
            f"网关: {', '.join(f'{h}x{c}' for h, c in hosts.most_common())} | "
            f"原因: {', '.join(f'{k}x{c}' for k, c in kinds.most_common())} | "
            f"多节点同时失败更可能是本机网络或 AutoDL 网关抖动，而非实例关机"
        )

    async def check_all_nodes(self, client: httpx.AsyncClient):
        """对所有节点进行周期性健康探测"""
        if not self.nodes:
            return

        nodes = list(self.nodes.values())
        was_healthy = {n.url: n.is_healthy for n in nodes}
        results = await asyncio.gather(
            *[self.probe_single_node(node, client) for node in nodes],
            return_exceptions=True,
        )
        self._report_correlated_failures(nodes, was_healthy, results)
        return results

    async def _health_check_loop(self):
        """后台定时轮询任务：每隔 interval_seconds 检查并恢复可用端口"""
        async with httpx.AsyncClient(verify=False, trust_env=False) as client:
            while self._is_running:
                try:
                    await self.check_all_nodes(client)
                except Exception as e:
                    logger.error(f"[Pool] 健康检查周期异常: {e}", exc_info=True)
                await asyncio.sleep(self.health_config.interval_seconds)

    def start_health_check(self):
        if not self._is_running:
            self._is_running = True
            self._background_task = asyncio.create_task(self._health_check_loop())
            logger.info(
                f"[Pool] 健康检查后台任务已启动 (间隔: {self.health_config.interval_seconds}s, 类型: {self.health_config.check_type})"
            )

    async def stop_health_check(self):
        self._is_running = False
        if self._background_task:
            self._background_task.cancel()
            try:
                await self._background_task
            except asyncio.CancelledError:
                pass
            self._background_task = None
            logger.info("[Pool] 健康检查后台任务已停止")
        if self._persist_task and not self._persist_task.done():
            try:
                await self._persist_task
            except Exception:
                pass
            self._persist_task = None
