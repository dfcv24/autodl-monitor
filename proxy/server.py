import asyncio
from contextlib import asynccontextmanager
import hmac
import logging
import os
from pathlib import Path
from typing import List, Optional, Set
from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from proxy.config import AppConfig
from proxy.forwarder import HttpForwarder
from proxy.gpu_idle import build_gpu_report, build_idle_report
from proxy.health import probe_node
from proxy.models import BackendNode
from proxy.pool import BackendPool
from proxy.services import ServiceManager
from proxy.tunnel import TunnelManager

logger = logging.getLogger("autodl_monitor")
STATIC_DIR = Path(__file__).parent / "static"
ADMIN_COOKIE_NAME = "autodl_monitor_token"


class BackendActionRequest(BaseModel):
    url: str
    name: Optional[str] = None
    check_type: Optional[str] = None
    enabled: bool = True
    ssh_password: Optional[str] = None
    ssh_user: Optional[str] = "root"
    tunnels: Optional[List[dict]] = None


class AddTunnelRequest(BaseModel):
    node_url: str
    local_port: int = Field(..., ge=1, le=65535)
    remote_port: int = Field(..., ge=1, le=65535)
    service: Optional[str] = None
    remote_host: str = "127.0.0.1"
    bind_all: bool = False
    enabled: bool = True


class RemoveTunnelRequest(BaseModel):
    node_url: str
    local_port: int = Field(..., ge=1, le=65535)


class ToggleBackendRequest(BaseModel):
    url: str
    enabled: Optional[bool] = None


class TestBackendRequest(BaseModel):
    url: str
    check_type: Optional[str] = None
    ssh_password: Optional[str] = None
    ssh_user: Optional[str] = "root"


def _extract_request_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_token = request.headers.get("x-admin-token")
    if header_token:
        return header_token.strip()
    query_token = request.query_params.get("token")
    if query_token:
        return query_token.strip()
    cookie_token = request.cookies.get(ADMIN_COOKIE_NAME)
    if cookie_token:
        return cookie_token.strip()
    return None


def _render_auth_required_html() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>访问验证 - autodl-monitor</title>
  <style>
    body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
           background:#020617; color:#f1f5f9; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; padding:16px; }
    .card { max-width:400px; width:100%; background:#0f172a; border:1px solid #1e293b; border-radius:20px; padding:28px; }
    h1 { margin:0 0 8px; font-size:20px; }
    p { margin:0 0 18px; font-size:13px; color:#94a3b8; line-height:1.5; }
    input { width:100%; box-sizing:border-box; padding:10px 12px; border-radius:10px; border:1px solid #334155;
            background:#020617; color:#fff; font-size:13px; margin-bottom:12px; }
    button { width:100%; padding:10px; border:none; border-radius:10px; background:#059669; color:#fff;
             font-size:13px; font-weight:600; cursor:pointer; }
    button:hover { background:#10b981; }
  </style>
</head>
<body>
  <div class="card">
    <h1>autodl-monitor 管理认证</h1>
    <p>当前实例已启用管理 Token 保护，请输入 Token 后进入控制台。</p>
    <form method="get" action="/dashboard">
      <input type="password" name="token" placeholder="输入管理 Token" required autofocus />
      <button type="submit">验证并进入控制台</button>
    </form>
  </div>
</body>
</html>"""


def create_app(
    config_path: Optional[str] = None,
    admin_token: Optional[str] = None,
    log_dir: Optional[str] = None,
) -> FastAPI:
    storage_file = config_path or "servers.json"
    config = AppConfig.load(storage_file)

    effective_token = (
        admin_token
        or os.environ.get("AUTODL_MONITOR_TOKEN")
        or config.server.admin_token
    )
    resolved_log_dir = Path(
        log_dir or os.environ.get("AUTODL_MONITOR_LOG_DIR") or (Path.cwd() / "logs")
    )

    service_manager = ServiceManager(config_path=storage_file)
    tunnel_manager = TunnelManager()

    pool = BackendPool(
        raw_backends=config.proxy.backends,
        health_config=config.proxy.health_check,
        config_path=storage_file,
        global_total_requests=config.proxy.global_total_requests,
        global_failed_requests=config.proxy.global_failed_requests,
        tunnel_manager=tunnel_manager,
        service_manager=service_manager,
    )
    forwarder = HttpForwarder(
        pool=pool,
        forward_config=config.proxy.forward,
        service_manager=service_manager,
    )
    background_tasks: Set[asyncio.Task] = set()

    def _spawn_task(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return task

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("[App] 正在启动 autodl-monitor 动态负载均衡与隧道转发服务...")
        # 1. 启动健康探测后台任务（每10s探测开机与关机状态）
        pool.start_health_check()
        service_manager.start()

        # 2. 启动隧道管理器（仅对已开机在线的实例拉起隧道）
        tunnel_manager.start()

        # 节点 is_healthy 默认为 True，首轮探测不会触发状态翻转，需在探测后显式同步隧道
        async def initial_probe():
            await pool.check_all_nodes(forwarder.client)
            tunnel_manager.sync_tunnels(pool.get_all_nodes())
            service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())

        app.state.initial_probe_task = _spawn_task(initial_probe())

        yield
        logger.info("[App] 正在停止转发服务并持久化最终状态...")
        for task in list(background_tasks):
            task.cancel()
        if background_tasks:
            await asyncio.gather(*list(background_tasks), return_exceptions=True)
        pool.persist_state()
        await pool.stop_health_check()
        await service_manager.stop()
        await tunnel_manager.stop()
        await forwarder.close()

    app = FastAPI(
        title="autodl-monitor",
        description="AutoDL 动态端口负载均衡、服务分组转发与自愈监控网关",
        lifespan=lifespan,
    )

    if effective_token:
        @app.middleware("http")
        async def admin_auth_middleware(request: Request, call_next):
            path = request.url.path
            is_protected = (
                path in ("/dashboard", "/_proxy/dashboard", "/_proxy/ui")
                or (path.startswith("/_proxy/") and path != "/_proxy/health")
            )
            if not is_protected:
                return await call_next(request)

            supplied = _extract_request_token(request)
            if not supplied or not hmac.compare_digest(supplied, effective_token):
                if path in ("/dashboard", "/_proxy/dashboard", "/_proxy/ui") and "text/html" in request.headers.get("accept", ""):
                    return HTMLResponse(_render_auth_required_html(), status_code=401)
                return JSONResponse(
                    status_code=401,
                    content={"error": "Unauthorized", "message": "Valid admin token required"},
                    headers={"WWW-Authenticate": "Bearer"},
                )

            response = await call_next(request)
            # 通过 query token 登录控制台后，写入 HttpOnly Cookie 供后续页面轮询使用
            if request.query_params.get("token") and path in ("/dashboard", "/_proxy/dashboard", "/_proxy/ui"):
                response.set_cookie(
                    key=ADMIN_COOKIE_NAME,
                    value=effective_token,
                    httponly=True,
                    samesite="lax",
                )
            return response

    # ------------------ Web 监控与控制台页面 ------------------

    @app.get("/_proxy/dashboard", response_class=HTMLResponse)
    @app.get("/_proxy/ui", response_class=HTMLResponse)
    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard():
        """返回服务器增删与 GPU 实时监控的大盘页面"""
        index_file = STATIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return HTMLResponse("<h1>Dashboard HTML not found</h1>", status_code=404)

    # ------------------ 管理与监控 API (统一带 /_proxy 前缀) ------------------

    @app.get("/_proxy/health")
    async def proxy_self_health():
        """转发服务自身的存活探针"""
        available = len(pool.get_available_nodes())
        total = len(pool.get_all_nodes())
        return {
            "status": "ok",
            "available_backends": available,
            "total_backends": total,
        }

    @app.get("/_proxy/services")
    async def get_services():
        """获取所有服务分组的可用端口与不可用端口状态"""
        return service_manager.get_overview()

    @app.get("/_proxy/status")
    async def get_status():
        """查看所有后端节点、健康状态、请求计数及错误日志"""
        all_nodes = pool.get_all_nodes()
        available_nodes = pool.get_available_nodes()
        return {
            "total_backends": len(all_nodes),
            "available_count": len(available_nodes),
            "global_total_requests": pool.global_total_requests,
            "global_failed_requests": pool.global_failed_requests,
            "check_interval_seconds": pool.health_config.interval_seconds,
            "default_check_type": pool.health_config.check_type,
            "config_path": pool.config_path,
            "backends": [node.to_public_dict() for node in all_nodes],
            "services": service_manager.get_overview(),
            "tunnels": tunnel_manager.get_overview(),
        }

    @app.get("/_proxy/gpu")
    async def get_gpu_report(
        max_util: float = Query(10.0, ge=0, le=100),
        max_mem_percent: float = Query(30.0, ge=0, le=100),
    ):
        """各实例 GPU 运行情况与闲时判定 (idle / busy / unknown / offline / disabled)"""
        return build_gpu_report(pool.get_all_nodes(), max_util, max_mem_percent)

    @app.get("/_proxy/gpu/idle")
    async def get_idle_gpus(
        max_util: float = Query(10.0, ge=0, le=100),
        max_mem_percent: float = Query(30.0, ge=0, le=100),
    ):
        """仅返回当前处于闲时的实例及其可用端口隧道"""
        return build_idle_report(pool.get_all_nodes(), max_util, max_mem_percent)

    @app.get("/_proxy/tunnels")
    async def list_tunnels():
        """获取当前系统受管的 autossh 端口隧道状态"""
        return tunnel_manager.get_overview()

    @app.post("/_proxy/tunnels/reload")
    async def reload_tunnels():
        """重载并同步所有端口隧道进程"""
        tunnel_manager.sync_tunnels(pool.get_all_nodes())
        service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())
        return {
            "message": "Tunnels reloaded successfully",
            "tunnels": tunnel_manager.get_overview(),
        }

    @app.get("/_proxy/backends")
    async def list_backends():
        """列出当前所有后端端口"""
        return [node.url for node in pool.get_all_nodes()]

    @app.post("/_proxy/backends")
    async def add_backend(payload: BackendActionRequest):
        """动态新增或更新后端服务器（仅添加服务器并探测，不绑定隧道）"""
        try:
            node = pool.add_backend(
                raw_target=payload.url,
                name=payload.name,
                check_type=payload.check_type,
                enabled=payload.enabled,
                ssh_password=payload.ssh_password,
                ssh_user=payload.ssh_user or "root",
                tunnels=payload.tunnels,
                persist=True,
            )
        except ValueError as e:
            return JSONResponse(status_code=422, content={"error": str(e)})

        # 同步更新现有隧道
        tunnel_manager.sync_tunnels(pool.get_all_nodes())
        service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())

        # 后台异步立即探测一次，不阻塞当前 HTTP 请求响应
        _spawn_task(pool.probe_single_node(node, forwarder.client))
        return {
            "message": f"Backend {node.url} configured successfully",
            "backend": node.to_public_dict(),
        }

    @app.post("/_proxy/tunnels")
    async def add_tunnel(payload: AddTunnelRequest):
        """为指定服务器自由配置并添加本地与远程端口映射隧道"""
        try:
            tunnel = pool.add_tunnel_to_node(
                node_url=payload.node_url,
                local_port=payload.local_port,
                remote_port=payload.remote_port,
                service=payload.service,
                remote_host=payload.remote_host,
                bind_all=payload.bind_all,
                enabled=payload.enabled,
                persist=True,
            )
        except ValueError as e:
            status = 409 if "占用" in str(e) else 422
            return JSONResponse(status_code=status, content={"error": str(e)})
        if not tunnel:
            return JSONResponse(status_code=404, content={"error": f"Backend {payload.node_url} not found"})

        # 实时热重载隧道进程与服务映射
        tunnel_manager.sync_tunnels(pool.get_all_nodes())
        service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())
        return {
            "message": f"Tunnel :{payload.local_port} -> :{payload.remote_port} added successfully",
            "tunnel": tunnel.model_dump(),
        }

    @app.delete("/_proxy/tunnels")
    async def remove_tunnel(payload: RemoveTunnelRequest):
        """移除指定服务器上的端口映射隧道并停止 autossh 进程"""
        success = pool.remove_tunnel_from_node(
            node_url=payload.node_url,
            local_port=payload.local_port,
            persist=True,
        )
        if not success:
            return JSONResponse(
                status_code=404,
                content={"error": f"Tunnel on local port {payload.local_port} not found for {payload.node_url}"},
            )

        # 同步销毁隧道进程与服务映射
        tunnel_manager.sync_tunnels(pool.get_all_nodes())
        service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())
        return {"message": f"Tunnel on local port {payload.local_port} removed successfully"}

    @app.delete("/_proxy/backends")
    async def remove_backend(payload: BackendActionRequest):
        """动态删除后端服务端口并持久化，同时释放对应的 autossh 隧道"""
        success = pool.remove_backend(payload.url, persist=True)
        if success:
            tunnel_manager.sync_tunnels(pool.get_all_nodes())
            service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())
            return {"message": f"Backend {payload.url} removed successfully"}
        return JSONResponse(status_code=404, content={"error": f"Backend {payload.url} not found"})

    @app.post("/_proxy/backends/toggle")
    async def toggle_backend(payload: ToggleBackendRequest):
        """启用或暂停指定后端服务器的流量转发及端口隧道"""
        node = pool.toggle_backend(payload.url, enabled=payload.enabled, persist=True)
        if node:
            tunnel_manager.sync_tunnels(pool.get_all_nodes())
            service_manager.sync_service_ports(tunnel_manager.get_service_ports_map())
            return {
                "message": f"Backend {node.url} enabled={node.enabled}",
                "backend": node.to_public_dict(),
            }
        return JSONResponse(status_code=404, content={"error": f"Backend {payload.url} not found"})

    @app.post("/_proxy/backends/test")
    async def test_backend(payload: TestBackendRequest):
        """测试指定后端连接性（不修改已有状态）"""
        try:
            parsed = BackendNode.from_raw(payload.url)
        except ValueError as e:
            return JSONResponse(status_code=422, content={"error": str(e)})
        existing = pool.nodes.get(parsed.url)
        if existing:
            target_node = existing.model_copy(deep=True)
            target_node.enabled = True
        else:
            try:
                target_node = BackendNode.from_raw(
                    raw_target=payload.url,
                    check_type=payload.check_type,
                    ssh_password=payload.ssh_password,
                    ssh_user=payload.ssh_user or "root",
                )
            except ValueError as e:
                return JSONResponse(status_code=422, content={"error": str(e)})
        is_healthy, msg, gpu_data = await probe_node(forwarder.client, target_node, pool.health_config)
        return {
            "url": target_node.url,
            "is_healthy": is_healthy,
            "message": msg,
            "gpu": gpu_data.model_dump() if gpu_data else None,
        }

    @app.post("/_proxy/check_now")
    async def trigger_check_now():
        """手动立即触发一次全量后端与管理服务的健康检查与自愈恢复"""
        await asyncio.gather(
            pool.check_all_nodes(forwarder.client),
            service_manager.check_all_services(),
            return_exceptions=True,
        )
        return {
            "message": "Health check completed",
            "available_count": len(pool.get_available_nodes()),
            "services": service_manager.get_overview(),
        }

    @app.get("/_proxy/logs")
    async def get_recent_logs(
        lines: int = Query(100, ge=1, le=5000),
        level: Optional[str] = Query(None, description="最低级别: INFO / WARNING / ERROR"),
        keyword: Optional[str] = Query(None, description="关键字过滤，如端口号、请求 ID、路径"),
    ):
        """获取最近的转发与运行日志，支持按级别与关键字过滤"""
        log_file = resolved_log_dir / "proxy.log"
        if not log_file.exists():
            return {"lines": [], "message": "Log file not created yet"}
        levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        allowed = None
        if level and level.upper() in levels:
            allowed = {f"[{lv}]" for lv in levels[levels.index(level.upper()):]}
        try:
            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                all_lines = f.readlines()
            matched = [
                line.rstrip("\r\n") for line in all_lines
                if (allowed is None or any(tag in line for tag in allowed))
                and (not keyword or keyword in line)
            ]
            return {
                "total_lines": len(all_lines),
                "matched_lines": len(matched),
                "lines": matched[-lines:],
            }
        except Exception as e:
            return {"error": f"Failed to read log file: {str(e)}", "lines": []}

    @app.get("/_proxy/failures")
    async def get_failures(
        minutes: float = Query(60, gt=0, le=24 * 60),
        limit: int = Query(50, ge=1, le=1000),
    ):
        """最近转发失败的聚合统计（按失败类别/端口/路由）与明细，重启后清空"""
        result = forwarder.failures.summary(minutes=minutes, limit=limit)
        result["tunnels_with_errors"] = [
            t for t in tunnel_manager.get_overview() if t["last_error"] or not t["is_running"]
        ]
        return result

    # ------------------ 动态服务分组路由 + 全量请求转发 ------------------

    proxy_methods = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]

    @app.api_route("/{path:path}", methods=proxy_methods)
    async def proxy_catch_all(request: Request, path: str):
        # 避免与管理路径冲突
        if path == "_proxy" or path.startswith("_proxy/") or path == "dashboard":
            return Response(status_code=404, content=b'{"error": "Not Found"}', media_type="application/json")

        # 动态匹配已配置的服务分组前缀（如 /svc1, /svc1/v1/chat, /vllm/generate）
        # 仅当首段路径完全匹配服务名时命中，避免 /svc10 误匹配 /svc1
        first_seg, sep, rest = path.partition("/")
        if first_seg and service_manager.has_service(first_seg):
            subpath = f"/{rest}" if sep else "/"
            return await forwarder.forward_service(request, first_seg, subpath=subpath)

        return await forwarder.forward(request, subpath=f"/{path}")

    return app
