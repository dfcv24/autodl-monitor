import asyncio
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
from proxy.models import BackendNode, TunnelConfig, validate_safe_host, validate_safe_user

logger = logging.getLogger("autodl_monitor.tunnel")


class ManagedTunnel:
    def __init__(
        self,
        node_url: str,
        node_name: Optional[str],
        ssh_host: str,
        ssh_port: int,
        ssh_user: str,
        tunnel: TunnelConfig,
    ):
        self.node_url = node_url
        self.node_name = node_name
        self.ssh_host = validate_safe_host(ssh_host, "ssh_host")
        self.ssh_port = int(ssh_port)
        self.ssh_user = validate_safe_user(ssh_user)
        self.tunnel = tunnel
        self.process: Optional[subprocess.Popen] = None
        self._stderr_file = None
        self.pid: Optional[int] = None
        self.last_started_at: Optional[float] = None
        self.restart_count: int = 0
        self.last_error: Optional[str] = None

    @property
    def key(self) -> Tuple[str, int, int]:
        """(ssh_host, ssh_port, local_port) 唯一定位一个端口转发通道"""
        return (self.ssh_host, self.ssh_port, self.tunnel.local_port)

    @property
    def is_running(self) -> bool:
        if self.process is None:
            return False
        return self.process.poll() is None

    def _close_stderr_file(self):
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None

    def collect_exit_error(self) -> Optional[str]:
        """进程已退出时，读取 stderr 末行作为 last_error 并返回"""
        if self.process is None or self.process.poll() is None:
            return None
        msg = ""
        if self._stderr_file is not None:
            try:
                self._stderr_file.seek(0)
                lines = [line.strip() for line in self._stderr_file.read().decode("utf-8", "replace").splitlines() if line.strip()]
                msg = lines[-1] if lines else ""
            except Exception:
                pass
        rc = self.process.returncode
        self.last_error = f"exit {rc}: {msg}" if msg else f"exit {rc}"
        return self.last_error

    def build_command(self, autossh_bin: Optional[str] = None) -> List[str]:
        """构造安全的 autossh / ssh 隧道命令"""
        local_p = self.tunnel.local_port
        remote_p = self.tunnel.remote_port
        remote_h = validate_safe_host(self.tunnel.remote_host or "127.0.0.1", "remote_host")

        bind_addr = "0.0.0.0" if self.tunnel.bind_all else "127.0.0.1"
        bin_path = autossh_bin or shutil.which("ssh") or "ssh"
        cmd = [bin_path]
        if autossh_bin:
            cmd.extend(["-M", "0"])
        cmd.append("-N")
        if self.tunnel.bind_all:
            cmd.append("-g")
        cmd.extend([
            "-L", f"{bind_addr}:{local_p}:{remote_h}:{remote_p}",
            "-p", str(self.ssh_port),
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "BatchMode=yes",
            "-o", "LogLevel=ERROR",
            "--",
            f"{self.ssh_user}@{self.ssh_host}",
        ])
        return cmd

    def start(self, autossh_bin: Optional[str] = None) -> bool:
        """启动后台 autossh / ssh 隧道子进程"""
        if self.is_running:
            return True
        self.collect_exit_error()
        self._close_stderr_file()

        local_p = self.tunnel.local_port
        remote_p = self.tunnel.remote_port
        cmd = self.build_command(autossh_bin)

        try:
            # stderr 写入临时文件而非 PIPE，避免未读取时缓冲区写满阻塞子进程
            self._stderr_file = tempfile.TemporaryFile()
            self.process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._stderr_file,
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
            self.pid = self.process.pid
            self.last_started_at = time.time()
            logger.info(
                f"[隧道] 启动端口映射 (PID {self.pid}): 本地 :{local_p} -> 远端 {self.ssh_host}:{remote_p} (所属服务: {self.tunnel.service or '通用'})"
            )
            return True
        except Exception as e:
            self._close_stderr_file()
            self.last_error = str(e)
            logger.error(f"[隧道] 启动失败 ({self.key}): {e}")
            return False

    def stop(self):
        """优雅终止并清理子进程"""
        if self.process is None:
            self._close_stderr_file()
        if self.process is not None:
            try:
                if self.process.poll() is None:
                    # 终止整个进程组
                    if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                        try:
                            os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                        except Exception:
                            self.process.terminate()
                    else:
                        self.process.terminate()

                    try:
                        self.process.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                            try:
                                os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                            except Exception:
                                self.process.kill()
                        else:
                            self.process.kill()
            except Exception as e:
                logger.debug(f"[隧道] 停止进程 (PID {self.pid}) 异常: {e}")
            finally:
                self.process = None
                self.pid = None
                self._close_stderr_file()
                logger.info(f"[隧道] 已释放本地端口映射 :{self.tunnel.local_port}")


class TunnelManager:
    """
    AutoSSH / SSH 端口转发隧道集中管理器：
    1. 根据后端节点配置自动拉起与管理 autossh 隧道
    2. 后台守护进程持续监控，异常断开自动重启 (Supervisor)
    3. 支持动态增删节点时的实时热重载 (Hot-Reload)
    """

    def __init__(self):
        self.autossh_bin = shutil.which("autossh")
        self.tunnels: Dict[Tuple[str, int, int], ManagedTunnel] = {}
        self._is_running = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

        if self.autossh_bin:
            logger.info(f"[隧道管理器] 使用 autossh 路径: {self.autossh_bin}")
        else:
            logger.info("[隧道管理器] 未找到 autossh，将使用原生 ssh 守护")

    def sync_tunnels(self, nodes: List[BackendNode]):
        """
        根据当前节点列表及每个节点的 tunnels 配置，按需同步增删隧道进程：
        1. 仅对【已启用 enabled=True 且 已开机在线 is_healthy=True】的 SSH 节点建立并维持隧道
        2. 离线/关机节点自动释放并停止对应 autossh 进程，不空转重试
        3. 节点开机后自动拉起恢复隧道
        """
        desired_keys = set()
        claimed_ports: Dict[int, Tuple[str, int, int]] = {}

        for node in nodes:
            # 仅对已启用且当前已开机在线 (is_healthy) 的 SSH 节点建立隧道
            if not node.enabled or not node.is_healthy:
                continue
            ssh_host = node.ssh_host or node.host
            ssh_port = node.ssh_port or node.port
            ssh_user = node.ssh_user or "root"
            if not ssh_host or node.check_type != "ssh":
                continue

            for t in node.tunnels:
                if not t.enabled or not t.local_port or not t.remote_port:
                    continue
                key = (ssh_host, ssh_port, t.local_port)
                owner = claimed_ports.get(t.local_port)
                if owner is not None and owner != key:
                    logger.warning(
                        f"[隧道] 本地端口 :{t.local_port} 已被 {owner[0]}:{owner[1]} 占用，跳过 {node.name or node.url} 的同端口隧道"
                    )
                    continue
                claimed_ports[t.local_port] = key
                desired_keys.add(key)

                if key not in self.tunnels:
                    managed = ManagedTunnel(
                        node_url=node.url,
                        node_name=node.name,
                        ssh_host=ssh_host,
                        ssh_port=ssh_port,
                        ssh_user=ssh_user,
                        tunnel=t,
                    )
                    self.tunnels[key] = managed
                    if self._is_running:
                        managed.start(self.autossh_bin)
                else:
                    # 如果已存在但未运行，且管理器在运行中，则拉起
                    managed = self.tunnels[key]
                    managed.tunnel = t
                    managed.node_name = node.name
                    if self._is_running and not managed.is_running:
                        managed.start(self.autossh_bin)

        # 清理不再需要（已删除或已关机离线）的隧道进程
        for key in list(self.tunnels.keys()):
            if key not in desired_keys:
                managed = self.tunnels.pop(key)
                managed.stop()

    def get_service_ports_map(self) -> Dict[str, List[int]]:
        """提取按服务名称分类的本地端口列表映射，例如 {'svc1': [8501, 8511, 8521], 'svc2': [8502, ...]}"""
        svc_map: Dict[str, List[int]] = {}
        for managed in self.tunnels.values():
            if managed.tunnel.enabled and managed.tunnel.service:
                svc = managed.tunnel.service
                if svc not in svc_map:
                    svc_map[svc] = []
                if managed.tunnel.local_port not in svc_map[svc]:
                    svc_map[svc].append(managed.tunnel.local_port)
        # 端口升序排序
        for svc in svc_map:
            svc_map[svc].sort()
        return svc_map

    async def _monitor_loop(self):
        """后台守护轮询：每隔 5 秒检查隧道进程存活并自动拉起（带告警节流）"""
        while self._is_running:
            try:
                for managed in list(self.tunnels.values()):
                    if managed.tunnel.enabled and not managed.is_running:
                        managed.restart_count += 1
                        exit_error = managed.collect_exit_error()
                        uptime = f"{time.time() - managed.last_started_at:.0f}s" if managed.last_started_at else "未知"
                        # 连续重启超过 3 次时进行节流，仅在关键周期打印 warning，避免刷屏
                        if managed.restart_count <= 3 or managed.restart_count % 12 == 0:
                            logger.warning(
                                f"[隧道监控] 端口映射已退出 ({exit_error or '未知原因'})，正在自动重启 (第 {managed.restart_count} 次): "
                                f"本地 :{managed.tunnel.local_port} -> {managed.node_name or managed.ssh_host}:{managed.tunnel.remote_port} | 上次存活: {uptime}"
                            )
                        managed.start(self.autossh_bin)
            except Exception as e:
                logger.error(f"[隧道监控] 守护异常: {e}")
            await asyncio.sleep(5.0)

    def start(self, nodes: Optional[List[BackendNode]] = None):
        if not self._is_running:
            self._is_running = True
            if nodes:
                self.sync_tunnels(nodes)
            # 启动所有现有隧道
            for managed in self.tunnels.values():
                if managed.tunnel.enabled and not managed.is_running:
                    managed.start(self.autossh_bin)
            self._monitor_task = asyncio.create_task(self._monitor_loop())
            logger.info(f"[隧道管理器] 守护服务已启动 (当前管理 {len(self.tunnels)} 个端口映射)")

    async def stop(self):
        self._is_running = False
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None

        for managed in self.tunnels.values():
            managed.stop()
        logger.info("[隧道管理器] 所有端口映射与守护任务已停止")

    def get_overview(self) -> List[Dict[str, Any]]:
        """返回所有受管隧道的实时状态大盘信息"""
        res = []
        for managed in self.tunnels.values():
            res.append({
                "service": managed.tunnel.service,
                "local_port": managed.tunnel.local_port,
                "remote_port": managed.tunnel.remote_port,
                "remote_host": managed.tunnel.remote_host,
                "bind_all": managed.tunnel.bind_all,
                "ssh_host": managed.ssh_host,
                "ssh_port": managed.ssh_port,
                "node_name": managed.node_name,
                "node_url": managed.node_url,
                "enabled": managed.tunnel.enabled,
                "is_running": managed.is_running,
                "pid": managed.pid,
                "restart_count": managed.restart_count,
                "last_started_at": managed.last_started_at,
                "last_error": managed.last_error,
            })
        return res
