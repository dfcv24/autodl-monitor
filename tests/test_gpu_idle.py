import pytest
from httpx import AsyncClient, ASGITransport
from proxy.gpu_idle import build_gpu_report, build_idle_report
from proxy.models import BackendNode, GpuDevice, GpuMetrics, TunnelConfig
from proxy.server import create_app


def _node(url, healthy=True, enabled=True, util=0.0, mem_used=0.0, has_gpu=True):
    node = BackendNode.from_raw(
        url,
        name=url,
        enabled=enabled,
        tunnels=[TunnelConfig(local_port=8531, remote_port=8501, service="svc1")],
    )
    node.is_healthy = healthy
    if has_gpu:
        node.gpu = GpuMetrics(
            has_gpu=True,
            devices=[GpuDevice(
                index=0,
                name="RTX 4090",
                utilization_gpu_percent=util,
                memory_used_mb=mem_used,
                memory_total_mb=24576.0,
            )],
        )
    return node


def test_idle_node_is_reported_with_ports():
    nodes = [_node("http://127.0.0.1:9001", util=0.0, mem_used=100.0)]
    report = build_idle_report(nodes, max_util=10, max_mem_percent=30)
    assert report["idle_count"] == 1
    assert report["nodes"][0]["status"] == "idle"
    assert report["nodes"][0]["ports"][0]["local_port"] == 8531
    assert report["nodes"][0]["ports"][0]["service"] == "svc1"


def test_busy_by_utilization_or_memory():
    busy_util = _node("http://127.0.0.1:9001", util=80.0, mem_used=100.0)
    busy_mem = _node("http://127.0.0.1:9002", util=0.0, mem_used=20000.0)
    report = build_gpu_report([busy_util, busy_mem], max_util=10, max_mem_percent=30)
    assert [n["status"] for n in report["nodes"]] == ["busy", "busy"]
    assert report["summary"] == {"busy": 2}


def test_offline_disabled_and_unknown_states():
    offline = _node("http://127.0.0.1:9001", healthy=False, has_gpu=False)
    disabled = _node("http://127.0.0.1:9002", enabled=False, has_gpu=False)
    unknown = _node("http://127.0.0.1:9003", has_gpu=False)
    report = build_gpu_report([offline, disabled, unknown], max_util=10, max_mem_percent=30)
    assert [n["status"] for n in report["nodes"]] == ["offline", "disabled", "unknown"]
    assert build_idle_report([offline, disabled, unknown], 10, 30)["idle_count"] == 0


def test_parse_gpu_data_keeps_zero_values():
    from proxy.health import parse_gpu_data
    gpu = parse_gpu_data({"gpu": {"devices": [
        {"utilization": 0, "memory_used_mb": 0, "memory_total_mb": 24576, "temperature": 30}
    ]}})
    dev = gpu.devices[0]
    assert dev.utilization_gpu_percent == 0.0
    assert dev.memory_used_mb == 0.0
    assert dev.memory_utilization_percent == 0.0


@pytest.mark.asyncio
async def test_gpu_endpoints(tmp_path):
    app = create_app(str(tmp_path / "gpu_test.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/_proxy/gpu", params={"max_util": 5})
        assert res.status_code == 200
        assert res.json()["thresholds"]["max_util_percent"] == 5

        res_idle = await client.get("/_proxy/gpu/idle")
        assert res_idle.status_code == 200
        assert res_idle.json()["idle_count"] == 0
        assert res_idle.json()["nodes"] == []
