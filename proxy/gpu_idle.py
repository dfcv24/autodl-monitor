from typing import Any, Dict, List, Optional

from proxy.models import BackendNode, GpuDevice


def _mem_percent(dev: GpuDevice) -> Optional[float]:
    if dev.memory_utilization_percent is not None:
        return dev.memory_utilization_percent
    if dev.memory_used_mb is not None and dev.memory_total_mb:
        return round(dev.memory_used_mb / dev.memory_total_mb * 100, 1)
    return None


def _device_is_idle(dev: GpuDevice, max_util: float, max_mem_percent: float) -> bool:
    util = dev.utilization_gpu_percent
    mem = _mem_percent(dev)
    # 指标缺失时保守判定为非闲时
    if util is None or mem is None:
        return False
    return util <= max_util and mem <= max_mem_percent


def evaluate_node(node: BackendNode, max_util: float, max_mem_percent: float) -> Dict[str, Any]:
    """判定单个实例的 GPU 状态: idle / busy / unknown / offline / disabled"""
    result: Dict[str, Any] = {
        "url": node.url,
        "name": node.name,
        "is_healthy": node.is_healthy,
        "enabled": node.enabled,
        "last_checked_at": node.last_checked_at,
        "ports": [t.model_dump() for t in node.tunnels if t.enabled],
        "devices": [],
    }

    if not node.enabled:
        status = "disabled"
    elif not node.is_healthy:
        status = "offline"
    elif node.gpu is None or not node.gpu.has_gpu or not node.gpu.devices:
        status = "unknown"
    else:
        result["devices"] = [d.model_dump() for d in node.gpu.devices]
        all_idle = all(_device_is_idle(d, max_util, max_mem_percent) for d in node.gpu.devices)
        status = "idle" if all_idle else "busy"

    result["status"] = status
    return result


def build_gpu_report(nodes: List[BackendNode], max_util: float, max_mem_percent: float) -> Dict[str, Any]:
    items = [evaluate_node(n, max_util, max_mem_percent) for n in nodes]
    summary: Dict[str, int] = {}
    for item in items:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    return {
        "thresholds": {"max_util_percent": max_util, "max_mem_percent": max_mem_percent},
        "summary": summary,
        "nodes": items,
    }


def build_idle_report(nodes: List[BackendNode], max_util: float, max_mem_percent: float) -> Dict[str, Any]:
    report = build_gpu_report(nodes, max_util, max_mem_percent)
    idle_nodes = [item for item in report["nodes"] if item["status"] == "idle"]
    return {
        "thresholds": report["thresholds"],
        "idle_count": len(idle_nodes),
        "nodes": idle_nodes,
    }
