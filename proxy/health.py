import asyncio
import time
from typing import Tuple, Optional
import httpx
from proxy.config import HealthCheckConfig
from proxy.models import BackendNode, GpuMetrics, GpuDevice


def _first(d: dict, *keys):
    """返回第一个非 None 的字段值（不能用 or，否则 0 会被当作缺失）"""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def parse_gpu_data(data: dict) -> Optional[GpuMetrics]:
    """尝试从多种常见的响应格式中解析 GPU 监控信息"""
    if not isinstance(data, dict):
        return None

    # 支持 {"gpu": {...}} 或直接是 {...}
    gpu_raw = data.get("gpu", data)
    if not isinstance(gpu_raw, dict):
        return None

    devices = []
    # 场景1: 包含 devices 列表
    raw_devices = gpu_raw.get("devices") or gpu_raw.get("gpus")
    if isinstance(raw_devices, list):
        for idx, item in enumerate(raw_devices):
            if isinstance(item, dict):
                mem_used = _first(item, "memory_used_mb", "used_memory_mb", "memory_used")
                mem_total = _first(item, "memory_total_mb", "total_memory_mb", "memory_total")
                util = _first(item, "utilization_gpu_percent", "utilization", "gpu_utilization")
                temp = _first(item, "temperature_c", "temperature", "temp")
                power = _first(item, "power_draw_w", "power")

                mem_percent = None
                if mem_used is not None and mem_total is not None and mem_total > 0:
                    mem_percent = round((float(mem_used) / float(mem_total)) * 100, 1)

                devices.append(
                    GpuDevice(
                        index=item.get("index", idx),
                        name=item.get("name") or item.get("gpu_name") or f"GPU {idx}",
                        utilization_gpu_percent=float(util) if util is not None else None,
                        memory_used_mb=float(mem_used) if mem_used is not None else None,
                        memory_total_mb=float(mem_total) if mem_total is not None else None,
                        memory_utilization_percent=mem_percent,
                        temperature_c=float(temp) if temp is not None else None,
                        power_draw_w=float(power) if power is not None else None,
                    )
                )
    # 场景2: 单卡扁平数据
    elif "utilization" in gpu_raw or "memory_used" in gpu_raw or "memory_used_mb" in gpu_raw:
        mem_used = _first(gpu_raw, "memory_used_mb", "memory_used")
        mem_total = _first(gpu_raw, "memory_total_mb", "memory_total")
        util = _first(gpu_raw, "utilization_gpu_percent", "utilization")
        temp = _first(gpu_raw, "temperature_c", "temperature")
        power = _first(gpu_raw, "power_draw_w", "power")

        mem_percent = None
        if mem_used is not None and mem_total is not None and mem_total > 0:
            mem_percent = round((float(mem_used) / float(mem_total)) * 100, 1)

        devices.append(
            GpuDevice(
                index=0,
                name=gpu_raw.get("name") or gpu_raw.get("gpu_name") or "NVIDIA GPU",
                utilization_gpu_percent=float(util) if util is not None else None,
                memory_used_mb=float(mem_used) if mem_used is not None else None,
                memory_total_mb=float(mem_total) if mem_total is not None else None,
                memory_utilization_percent=mem_percent,
                temperature_c=float(temp) if temp is not None else None,
                power_draw_w=float(power) if power is not None else None,
            )
        )

    if devices:
        return GpuMetrics(
            has_gpu=True,
            driver_version=str(gpu_raw.get("driver_version")) if gpu_raw.get("driver_version") else None,
            cuda_version=str(gpu_raw.get("cuda_version")) if gpu_raw.get("cuda_version") else None,
            devices=devices,
            updated_at=time.time(),
        )
    return None


async def check_tcp_health(host: str, port: int, timeout: float) -> Tuple[bool, str, Optional[GpuMetrics]]:
    """通过建立 TCP 握手检测后端端口可用性"""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout
        )
        writer.close()
        await writer.wait_closed()
        return True, "TCP connect succeeded", None
    except asyncio.TimeoutError:
        return False, f"TCP connect timed out after {timeout}s", None
    except Exception as e:
        return False, f"TCP connect failed: {str(e)}", None


async def check_http_health(
    client: httpx.AsyncClient,
    node: BackendNode,
    config: HealthCheckConfig
) -> Tuple[bool, str, Optional[GpuMetrics]]:
    """通过发送 HTTP 请求探测节点可用性，并尝试提取 GPU 指标"""
    check_url = f"{node.url}{config.path}"
    gpu_metrics = None
    try:
        response = await client.get(
            check_url,
            timeout=config.timeout_seconds,
            follow_redirects=True
        )

        # 尝试从 health 响应中解析 json
        try:
            gpu_metrics = parse_gpu_data(response.json())
        except Exception:
            gpu_metrics = None

        # 如果主 health 请求没有附带 GPU 信息，且请求成功，尝试额外探查 /_gpu 或 /gpu 接口
        if not gpu_metrics and response.status_code < 400:
            for extra_path in ["/_gpu", "/gpu", "/system/gpu"]:
                try:
                    gpu_res = await client.get(
                        f"{node.url}{extra_path}",
                        timeout=min(config.timeout_seconds, 1.5)
                    )
                    if gpu_res.status_code == 200:
                        parsed = parse_gpu_data(gpu_res.json())
                        if parsed:
                            gpu_metrics = parsed
                            break
                except Exception:
                    pass

        if response.status_code in config.expected_status:
            return True, f"HTTP status {response.status_code}", gpu_metrics
        if response.status_code < 500:
            return True, f"HTTP status {response.status_code} (service reachable)", gpu_metrics
        return False, f"HTTP status {response.status_code}", None

    except httpx.ConnectError as e:
        return False, f"Connect error: {str(e)}", None
    except httpx.TimeoutException:
        return False, f"HTTP request timed out after {config.timeout_seconds}s", None
    except Exception as e:
        return False, f"HTTP error: {str(e)}", None


async def probe_node(
    client: httpx.AsyncClient,
    node: BackendNode,
    config: HealthCheckConfig
) -> Tuple[bool, str, Optional[GpuMetrics]]:
    """根据配置对单个节点执行健康检查"""
    if not node.enabled:
        return False, "节点已被用户手动暂停转发", node.gpu

    check_type = node.check_type or config.check_type
    if check_type == "ssh" or node.ssh_host or node.url.startswith("ssh://"):
        from proxy.ssh_client import probe_ssh_server
        host = node.ssh_host or node.host
        port = node.ssh_port or node.port
        return await probe_ssh_server(
            host=host,
            port=port,
            user=node.ssh_user or "root",
            password=node.ssh_password,
            timeout=max(config.timeout_seconds, 6.0),
        )
    elif check_type == "tcp":
        return await check_tcp_health(node.host, node.port, config.timeout_seconds)
    else:
        return await check_http_health(client, node, config)

