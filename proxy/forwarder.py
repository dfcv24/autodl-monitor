import html
import logging
import time
import uuid
from typing import AsyncGenerator, Optional, Set
from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
import httpx

from proxy.config import ForwardConfig
from proxy.diagnostics import FailureRecorder, classify_exception
from proxy.pool import BackendPool

logger = logging.getLogger("autodl_monitor.forwarder")

REQUEST_ID_HEADER = "X-Proxy-Request-Id"
# 5xx 响应体截取长度，用于在日志中看到上游的报错内容
ERROR_BODY_SNIPPET = 500

# Hop-by-hop 标头列表，在代理转发中需要过滤或特殊处理
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}


def render_no_backend_html(all_nodes_count: int, all_nodes: list) -> str:
    """生成无可用后端时的友好引导 HTML 页面（纯内联样式，无外网 CDN 依赖，全量 XSS 转义）"""
    if all_nodes_count == 0:
        title = "AutoDL 负载网关已就绪"
        badge = "首次启动引导"
        badge_style = "background:rgba(16,185,129,.12);color:#34d399;border:1px solid rgba(16,185,129,.28);"
        desc = (
            "网关服务运行正常，但当前尚未配置任何后端服务器。<br>"
            "无需手动修改配置文件，请直接进入控制台一键添加您的 AutoDL 实例或本地服务端口。"
        )
        button_text = "进入控制台添加服务器 (/dashboard)"
        node_details = ""
    else:
        title = "后端服务器暂时无法连通"
        badge = "节点离线探测中"
        badge_style = "background:rgba(244,63,94,.12);color:#fb7185;border:1px solid rgba(244,63,94,.28);"
        desc = (
            "网关已配置后端服务器，但所有节点当前均未响应健康检查或已暂停转发。<br>"
            "系统将在后台每隔 10 秒自动探测并自愈恢复。"
        )
        button_text = "进入控制台查看节点状态与排查"
        node_items = []
        for n in all_nodes:
            status_txt = "已暂停" if not n.enabled else (n.last_error or "连接超时/拒绝")
            name_str = f" ({n.name})" if n.name else ""
            safe_target = html.escape(f"{n.url}{name_str}")
            safe_status = html.escape(str(status_txt))
            node_items.append(
                "<li>"
                f'<span class="node-url">{safe_target}</span>'
                f'<span class="node-err">{safe_status}</span>'
                "</li>"
            )
        node_details = (
            '<div class="node-box">'
            '<div class="node-title">已配置的后端列表:</div>'
            f'<ul class="node-list">{"".join(node_items)}</ul>'
            "</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{html.escape(title)} - AutoDL 动态负载网关 (autodl-monitor)</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
            padding: 16px; background: #020617; color: #f1f5f9;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }}
        .card {{
            max-width: 520px; width: 100%; background: #0f172a; border: 1px solid #1e293b;
            border-radius: 24px; padding: 32px; text-align: center;
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.5);
        }}
        .badge {{
            display: inline-block; padding: 4px 12px; border-radius: 9999px;
            font-size: 12px; font-weight: 600; margin-bottom: 16px; {badge_style}
        }}
        h1 {{ margin: 0 0 12px; font-size: 22px; color: #ffffff; }}
        p {{ margin: 0 0 24px; font-size: 14px; line-height: 1.6; color: #94a3b8; }}
        .node-box {{
            margin-top: 16px; text-align: left; background: rgba(2, 6, 23, 0.8);
            border: 1px solid #1e293b; border-radius: 12px; padding: 14px;
        }}
        .node-title {{ font-size: 12px; font-weight: 600; color: #94a3b8; margin-bottom: 8px; }}
        .node-list {{ list-style: none; margin: 0; padding: 0; }}
        .node-list li {{
            display: flex; justify-content: space-between; gap: 12px; padding: 8px 0;
            border-top: 1px solid #1e293b; font-size: 12px;
        }}
        .node-list li:first-child {{ border-top: none; }}
        .node-url {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #cbd5e1; word-break: break-all; }}
        .node-err {{ color: #fb7185; text-align: right; max-width: 55%; word-break: break-word; }}
        .actions {{ margin-top: 24px; }}
        .btn {{
            display: inline-block; background: #059669; color: #ffffff; text-decoration: none;
            font-size: 14px; font-weight: 600; padding: 12px 24px; border-radius: 12px;
        }}
        .btn:hover {{ background: #10b981; }}
    </style>
</head>
<body>
    <div class="card">
        <div class="badge">{html.escape(badge)}</div>
        <h1>{html.escape(title)}</h1>
        <p>{desc}</p>
        {node_details}
        <div class="actions">
            <a href="/dashboard" class="btn">{html.escape(button_text)}</a>
        </div>
    </div>
</body>
</html>"""


class HttpForwarder:
    def __init__(self, pool: BackendPool, forward_config: ForwardConfig, service_manager=None):
        self.pool = pool
        self.config = forward_config
        self.service_manager = service_manager
        self.failures = FailureRecorder()
        # 连接池与超时配置（禁用系统代理环境变量，避免 127.0.0.1 隧道流量被本机代理劫持）
        self.client = httpx.AsyncClient(
            verify=self.config.verify_ssl,
            trust_env=False,
            timeout=httpx.Timeout(self.config.timeout_seconds, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=200),
            follow_redirects=False,
        )

    async def close(self):
        await self.client.aclose()

    def _prepare_headers(self, request: Request) -> httpx.Headers:
        headers = dict(request.headers)
        # 移除 hop-by-hop headers
        for h in list(headers.keys()):
            if h.lower() in HOP_BY_HOP_HEADERS:
                del headers[h]

        # 添加标准代理转发头
        client_host = request.client.host if request.client else "127.0.0.1"
        existing_forwarded = headers.get("x-forwarded-for")
        if existing_forwarded:
            headers["x-forwarded-for"] = f"{existing_forwarded}, {client_host}"
        else:
            headers["x-forwarded-for"] = client_host

        headers["x-forwarded-proto"] = request.url.scheme
        return httpx.Headers(headers)

    def _port_label(self, port: int) -> str:
        node = self.pool.find_node_by_port(port)
        if not node:
            return f":{port}"
        return f":{port}({node.name or node.url})"

    def _build_streaming_response(self, upstream_response: httpx.Response, ctx: Optional[dict] = None) -> StreamingResponse:
        """清洗 Hop-by-hop 标头并包装上游流式响应"""
        res_headers = {
            k: v for k, v in upstream_response.headers.items()
            if k.lower() not in HOP_BY_HOP_HEADERS
        }
        if ctx:
            res_headers[REQUEST_ID_HEADER] = ctx["request_id"]

        async def stream_content() -> AsyncGenerator[bytes, None]:
            sent = 0
            try:
                async for chunk in upstream_response.aiter_raw():
                    sent += len(chunk)
                    yield chunk
            except Exception as e:
                if ctx:
                    category, detail = classify_exception(e, self.config.timeout_seconds)
                    cost_ms = (time.time() - ctx["start"]) * 1000
                    logger.error(
                        f"[流中断] [{ctx['request_id']}] [{ctx['client_ip']}] {ctx['method']} {ctx['route']} -> {ctx['target']} | "
                        f"类别: {category} | 详情: {detail} | 已传输: {sent}B | 总耗时: {cost_ms:.1f}ms"
                    )
                    self.failures.record(
                        request_id=ctx["request_id"], stage="stream", method=ctx["method"], route=ctx["route"],
                        port=ctx.get("port"), target=ctx["target"], category=category, detail=detail,
                        cost_ms=round(cost_ms, 1), bytes_sent=sent,
                    )
                raise
            finally:
                await upstream_response.aclose()

        return StreamingResponse(
            content=stream_content(),
            status_code=upstream_response.status_code,
            headers=res_headers,
            media_type=upstream_response.headers.get("content-type"),
        )

    async def forward_to_port(self, request: Request, target_port: int, subpath: str, route_prefix: str = "") -> Response:
        """针对指定本地端口执行流式请求转发"""
        start_time = time.time()
        body = await request.body()
        query_string = request.url.query
        headers = self._prepare_headers(request)
        method = request.method
        client_ip = request.client.host if request.client else "unknown"

        clean_subpath = subpath if subpath.startswith("/") else f"/{subpath}"
        req_path = f"{route_prefix}{clean_subpath}" if route_prefix else clean_subpath
        target_url = f"http://127.0.0.1:{target_port}{clean_subpath}"
        if query_string:
            target_url = f"{target_url}?{query_string}"

        request_id = uuid.uuid4().hex[:8]
        target_label = self._port_label(target_port)
        ctx = {
            "request_id": request_id, "client_ip": client_ip, "method": method, "route": req_path,
            "target": target_label, "port": target_port, "start": start_time,
        }
        prefix = f"[{request_id}] [{client_ip}] {method} {req_path} -> 本地端口 {target_label}"

        try:
            req = self.client.build_request(
                method=method,
                url=target_url,
                headers=headers,
                content=body,
            )
            upstream_response = await self.client.send(req, stream=True)
        except Exception as e:
            cost_ms = (time.time() - start_time) * 1000
            category, detail = classify_exception(e, self.config.timeout_seconds)
            self.pool.mark_port_failure(target_port, detail)
            logger.error(
                f"[转发失败] {prefix} | 类别: {category} | 详情: {detail} | "
                f"请求体: {len(body)}B | 耗时: {cost_ms:.1f}ms"
            )
            self.failures.record(
                request_id=request_id, stage="connect", method=method, route=req_path, port=target_port,
                target=target_label, category=category, detail=detail, cost_ms=round(cost_ms, 1),
            )
            return JSONResponse(
                status_code=502,
                content={
                    "error": f"Service port {target_port} unreachable",
                    "category": category,
                    "detail": detail,
                    "request_id": request_id,
                },
                headers={REQUEST_ID_HEADER: request_id},
            )

        cost_ms = (time.time() - start_time) * 1000
        status_code = upstream_response.status_code
        if status_code < 500:
            self.pool.mark_port_success(target_port)
            logger.info(f"[转发] {prefix} | 状态: {status_code} | 耗时: {cost_ms:.1f}ms")
            return self._build_streaming_response(upstream_response, ctx)

        self.pool.mark_port_failure(target_port, f"HTTP status {status_code}")
        snippet = ""
        content_type = upstream_response.headers.get("content-type", "")
        if "text/event-stream" not in content_type:
            # 5xx 响应体通常很小，读出来以便在日志中看到上游真实报错
            try:
                content = await upstream_response.aread()
            except Exception:
                content = None
            finally:
                await upstream_response.aclose()
            if content is not None:
                snippet = content[:ERROR_BODY_SNIPPET].decode("utf-8", "replace").replace("\n", " ")
                logger.warning(
                    f"[上游5xx] {prefix} | 状态: {status_code} | 耗时: {cost_ms:.1f}ms | 响应: {snippet}"
                )
                self.failures.record(
                    request_id=request_id, stage="upstream", method=method, route=req_path, port=target_port,
                    target=target_label, category=f"上游返回 HTTP {status_code}", detail=snippet,
                    cost_ms=round(cost_ms, 1),
                )
                res_headers = {
                    k: v for k, v in upstream_response.headers.items()
                    if k.lower() not in HOP_BY_HOP_HEADERS and k.lower() != "content-length"
                }
                res_headers[REQUEST_ID_HEADER] = request_id
                return Response(content=content, status_code=status_code, headers=res_headers)

        logger.warning(f"[上游5xx] {prefix} | 状态: {status_code} | 耗时: {cost_ms:.1f}ms")
        self.failures.record(
            request_id=request_id, stage="upstream", method=method, route=req_path, port=target_port,
            target=target_label, category=f"上游返回 HTTP {status_code}", detail=snippet,
            cost_ms=round(cost_ms, 1),
        )
        return self._build_streaming_response(upstream_response, ctx)

    async def forward_service(self, request: Request, service_name: str, subpath: str) -> Response:
        """处理自定义服务分组路由转发"""
        if not self.service_manager:
            return Response(
                content=b'{"error": "ServiceManager not initialized"}',
                status_code=500,
                media_type="application/json",
            )

        port = await self.service_manager.get_next_port(service_name)
        if not port:
            client_ip = request.client.host if request.client else "unknown"
            route = f"/{service_name}/{subpath.lstrip('/')}"
            port_states = self.service_manager.describe_ports(service_name)
            logger.error(
                f"[无可用端口] [{client_ip}] {request.method} {route} | 服务 {service_name} 所有端口不可用: {port_states or '未配置任何端口'}"
            )
            self.failures.record(
                stage="route", method=request.method, route=route, port=None, target=service_name,
                category="服务无可用端口", detail=port_states or "未配置任何端口",
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"No available ports for {service_name}",
                    "message": "All backend ports for this service are currently offline/unavailable in health probe",
                },
            )

        return await self.forward_to_port(request, target_port=port, subpath=subpath, route_prefix=f"/{service_name}")

    async def forward(self, request: Request, subpath: str) -> Response:
        start_time = time.time()
        body = await request.body()
        query_string = request.url.query
        headers = self._prepare_headers(request)
        method = request.method
        client_ip = request.client.host if request.client else "unknown"
        request_id = uuid.uuid4().hex[:8]

        retries = 0
        max_retries = self.config.max_retries if self.config.retry_on_failure else 0
        tried_urls: Set[str] = set()

        while retries <= max_retries:
            node = await self.pool.get_next_node(exclude_urls=tried_urls)
            if not node:
                if tried_urls:
                    break

                all_nodes = self.pool.get_all_nodes()
                http_nodes = self.pool.get_all_http_nodes()
                accept_header = request.headers.get("accept", "")
                is_html_req = "text/html" in accept_header

                if is_html_req and method == "GET":
                    html_content = render_no_backend_html(len(all_nodes), all_nodes)
                    return Response(
                        content=html_content,
                        status_code=503,
                        media_type="text/html; charset=utf-8",
                        headers={REQUEST_ID_HEADER: request_id},
                    )

                if len(all_nodes) == 0 or len(http_nodes) == 0:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "No HTTP backend configured for root proxy",
                            "message": (
                                "Root path (/*) is for direct HTTP backends. For AutoDL SSH instances, "
                                "please access via configured service routes (e.g. /svc1) or configure "
                                "direct HTTP backends via /dashboard"
                            ),
                            "status": 503,
                            "request_id": request_id,
                        },
                        headers={REQUEST_ID_HEADER: request_id},
                    )
                else:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "No healthy HTTP backend available",
                            "message": "All configured HTTP backends are currently unreachable or disabled",
                            "status": 503,
                            "request_id": request_id,
                        },
                        headers={REQUEST_ID_HEADER: request_id},
                    )

            tried_urls.add(node.url)

            # 拼接目标 URL
            clean_subpath = subpath if subpath.startswith("/") else f"/{subpath}"
            target_url = f"{node.url}{clean_subpath}"
            if query_string:
                target_url = f"{target_url}?{query_string}"

            ctx = {
                "request_id": request_id,
                "client_ip": client_ip,
                "method": method,
                "route": clean_subpath,
                "target": node.url,
                "port": None,
                "start": start_time,
            }

            try:
                # 构造并发送代理请求（支持流式响应与大文件）
                req = self.client.build_request(
                    method=method,
                    url=target_url,
                    headers=headers,
                    content=body,
                )
                upstream_response = await self.client.send(req, stream=True)
                cost_ms = (time.time() - start_time) * 1000

                self.pool.mark_node_success(node.url)
                logger.info(
                    f"[转发] [{request_id}] [{client_ip}] {method} {clean_subpath} -> {node.url} | "
                    f"状态: {upstream_response.status_code} | 耗时: {cost_ms:.1f}ms"
                )

                return self._build_streaming_response(upstream_response, ctx)

            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as e:
                category, detail = classify_exception(e, self.config.timeout_seconds)
                error_msg = f"{category}: {detail}"
                self.pool.mark_node_failure(node.url, error_msg)
                logger.warning(
                    f"[转发] [{request_id}] [{client_ip}] {method} {clean_subpath} -> {node.url} 失败: {error_msg}，重试其他节点..."
                )
                self.failures.record(
                    request_id=request_id, stage="connect", method=method, route=clean_subpath, port=None, target=node.url,
                    category=category, detail=detail, cost_ms=round((time.time() - start_time) * 1000, 1),
                )
                retries += 1
                if retries > max_retries:
                    break

            except Exception as e:
                cost_ms = (time.time() - start_time) * 1000
                category, detail = classify_exception(e, self.config.timeout_seconds)
                logger.error(
                    f"[转发异常] [{request_id}] [{client_ip}] {method} {clean_subpath} -> {node.url} | 类别: {category} | 详情: {detail} | 耗时: {cost_ms:.1f}ms",
                    exc_info=not isinstance(e, httpx.HTTPError),
                )
                self.failures.record(
                    request_id=request_id, stage="connect", method=method, route=clean_subpath, port=None, target=node.url,
                    category=category, detail=detail, cost_ms=round(cost_ms, 1),
                )
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": f"Proxy error: {detail}",
                        "category": category,
                        "status": 502,
                        "request_id": request_id,
                    },
                    headers={REQUEST_ID_HEADER: request_id},
                )

        return JSONResponse(
            status_code=504,
            content={"error": "All retry attempts failed", "status": 504, "request_id": request_id},
            headers={REQUEST_ID_HEADER: request_id},
        )
