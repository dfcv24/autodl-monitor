import pytest
from httpx import AsyncClient, ASGITransport
from proxy.config import HealthCheckConfig
from proxy.models import BackendNode
from proxy.pool import BackendPool
from proxy.server import create_app


@pytest.mark.asyncio
async def test_backend_pool_round_robin():
    health_cfg = HealthCheckConfig(interval_seconds=10.0)
    pool = BackendPool(
        raw_backends=["http://127.0.0.1:9001", "http://127.0.0.1:9002"],
        health_config=health_cfg
    )

    node1 = await pool.get_next_node()
    node2 = await pool.get_next_node()
    node3 = await pool.get_next_node()

    assert node1.url == "http://127.0.0.1:9001"
    assert node2.url == "http://127.0.0.1:9002"
    assert node3.url == "http://127.0.0.1:9001"


@pytest.mark.asyncio
async def test_backend_pool_failure_and_recovery():
    health_cfg = HealthCheckConfig(interval_seconds=10.0)
    pool = BackendPool(
        raw_backends=["http://127.0.0.1:9001", "http://127.0.0.1:9002"],
        health_config=health_cfg
    )

    # 模拟 9001 挂掉
    pool.mark_node_failure("http://127.0.0.1:9001", "Connection refused")
    available = pool.get_available_nodes()
    assert len(available) == 1
    assert available[0].url == "http://127.0.0.1:9002"

    # 此时轮询只会拿到 9002
    node = await pool.get_next_node()
    assert node.url == "http://127.0.0.1:9002"

    # 模拟 9001 恢复 (mark_success)
    pool.mark_node_success("http://127.0.0.1:9001")
    assert len(pool.get_available_nodes()) == 2


@pytest.mark.asyncio
async def test_proxy_admin_api(tmp_path):
    config_file = tmp_path / "test_config.yaml"
    config_file.write_text("""
server:
  host: "127.0.0.1"
  port: 8000
proxy:
  backends:
    - "http://127.0.0.1:9001"
  health_check:
    interval_seconds: 10
""")

    app = create_app(str(config_file))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 查看状态
        res = await client.get("/_proxy/status")
        assert res.status_code == 200
        data = res.json()
        assert data["total_backends"] == 1
        assert data["backends"][0]["url"] == "http://127.0.0.1:9001"

        # 动态添加后端
        res_add = await client.post("/_proxy/backends", json={"url": "http://127.0.0.1:9002"})
        assert res_add.status_code == 200

        # 再次获取
        res_list = await client.get("/_proxy/backends")
        assert res_list.status_code == 200
        assert "http://127.0.0.1:9002" in res_list.json()

        # 动态删除后端
        res_del = await client.request("DELETE", "/_proxy/backends", json={"url": "http://127.0.0.1:9001"})
        assert res_del.status_code == 200

        res_final = await client.get("/_proxy/backends")
        assert res_final.json() == ["http://127.0.0.1:9002"]

        # 测试 Web Dashboard 页面路由
        res_dash = await client.get("/dashboard")
        assert res_dash.status_code == 200
        assert "AutoDL" in res_dash.text

        # 测试切换启用状态
        res_toggle = await client.post("/_proxy/backends/toggle", json={"url": "http://127.0.0.1:9002", "enabled": False})
        assert res_toggle.status_code == 200
        assert res_toggle.json()["backend"]["enabled"] is False

        # 测试未配置/无可用后端时 HTML 响应
        res_no_backend = await client.get("/", headers={"accept": "text/html"})
        assert res_no_backend.status_code == 503
        assert "AutoDL" in res_no_backend.text
        assert "dashboard" in res_no_backend.text

        # 测试 AutoDL SSH 节点添加
        res_ssh = await client.post("/_proxy/backends", json={
            "url": "ssh -p 17952 root@connect.westc.seetacloud.com",
            "name": "AutoDL-RTX4090",
            "check_type": "ssh"
        })
        assert res_ssh.status_code == 200
        ssh_node = res_ssh.json()["backend"]
        assert ssh_node["ssh_host"] == "connect.westc.seetacloud.com"
        assert ssh_node["ssh_port"] == 17952
        assert ssh_node["ssh_user"] == "root"
        assert ssh_node["check_type"] == "ssh"

        # 测试三联管理服务状态与路由
        res_svc = await client.get("/_proxy/services")
        assert res_svc.status_code == 200
        services_data = res_svc.json()
        assert len(services_data) == 4
        # 验证初始状态所有端口均在不可用列表
        assert services_data[0]["name"] == "svc1"
        assert services_data[0]["total_count"] == 3
        assert services_data[1]["name"] == "svc2"
        assert services_data[1]["total_count"] == 3
        assert services_data[2]["name"] == "svc3"
        assert services_data[2]["total_count"] == 4
        assert services_data[3]["name"] == "svc4"
        assert services_data[3]["total_count"] == 0

        # svc4 路由已注册（无端口时返回 503 而非落入全量转发）
        res_svc4 = await client.get("/svc4/api")
        assert res_svc4.status_code == 503
        assert "svc4" in res_svc4.text


def test_parse_autodl_ssh():
    from proxy.ssh_client import parse_autodl_ssh, parse_nvidia_smi_output

    info1 = parse_autodl_ssh("ssh -p 17952 root@connect.westc.seetacloud.com")
    assert info1["host"] == "connect.westc.seetacloud.com"
    assert info1["port"] == 17952
    assert info1["user"] == "root"

    info2 = parse_autodl_ssh("ssh root@connect.westc.seetacloud.com -p 12345")
    assert info2["host"] == "connect.westc.seetacloud.com"
    assert info2["port"] == 12345

    # 测试 nvidia-smi csv 解析
    sample_smi = "0, NVIDIA GeForce RTX 4090, 35, 8192, 24576, 52, 180.5"
    gpu = parse_nvidia_smi_output(sample_smi)
    assert gpu.has_gpu is True
    assert len(gpu.devices) == 1
    assert gpu.devices[0].name == "NVIDIA GeForce RTX 4090"
    assert gpu.devices[0].utilization_gpu_percent == 35.0
    assert gpu.devices[0].memory_used_mb == 8192.0
    assert gpu.devices[0].memory_total_mb == 24576.0
    assert gpu.devices[0].temperature_c == 52.0
    assert gpu.devices[0].power_draw_w == 180.5
    assert gpu.devices[0].memory_utilization_percent == 33.3


def test_atomic_persistence_and_disaster_recovery(tmp_path):
    from proxy.config import AppConfig
    import threading

    cfg_file = tmp_path / "servers_test.json"

    # 1. 保存第一批后端数据
    AppConfig.save_backends(str(cfg_file), [
        {"url": "http://127.0.0.1:8001", "name": "Node-1"},
        {"url": "http://127.0.0.1:8002", "name": "Node-2"}
    ])
    assert cfg_file.exists()

    # 2. 再次保存，验证 .bak 备份文件生成
    AppConfig.save_backends(str(cfg_file), [
        {"url": "http://127.0.0.1:8001", "name": "Node-1"},
        {"url": "http://127.0.0.1:8002", "name": "Node-2"},
        {"url": "http://127.0.0.1:8003", "name": "Node-3"}
    ])
    bak_file = tmp_path / "servers_test.json.bak"
    assert bak_file.exists()

    # 3. 模拟主配置文件意外损坏（写入破损残缺的非法 JSON）
    cfg_file.write_text("{\"backends\": [{\"url\": \"broken json...", encoding="utf-8")

    # 4. 验证从 .bak 备份自动容灾恢复
    recovered_config = AppConfig.load(str(cfg_file))
    assert len(recovered_config.proxy.backends) >= 2

    # 5. 测试多线程并发写入安全性
    def worker(idx):
        AppConfig.save_backends(str(cfg_file), [
            {"url": f"http://127.0.0.1:900{idx}", "name": f"Worker-{idx}"}
        ])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 验证并发写入后文件格式完好可解析
    final_cfg = AppConfig.load(str(cfg_file))
    assert len(final_cfg.proxy.backends) == 1


@pytest.mark.asyncio
async def test_tunnel_manager_and_manual_tunnel_operations(tmp_path):

    # 测试通过 API 独立添加服务器（不绑定隧道）
    config_file = tmp_path / "test_tunnel_config.json"
    app = create_app(str(config_file))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post("/_proxy/backends", json={
            "url": "ssh -p 17669 root@connect.westc.seetacloud.com",
            "name": "AutoDL-New",
            "check_type": "ssh"
        })
        assert res.status_code == 200
        backend_data = res.json()["backend"]
        assert len(backend_data["tunnels"]) == 0

        # 手动自由添加隧道 (本地 8531 -> 远程 8501, 归属 svc1)
        res_add_t = await client.post("/_proxy/tunnels", json={
            "node_url": "ssh -p 17669 root@connect.westc.seetacloud.com",
            "local_port": 8531,
            "remote_port": 8501,
            "service": "svc1",
            "enabled": True
        })
        assert res_add_t.status_code == 200
        assert res_add_t.json()["tunnel"]["local_port"] == 8531
        assert res_add_t.json()["tunnel"]["remote_port"] == 8501

        # 测试 /_proxy/tunnels 接口
        res_tunnels = await client.get("/_proxy/tunnels")
        assert res_tunnels.status_code == 200
        tunnels_list = res_tunnels.json()
        assert len(tunnels_list) == 1
        assert tunnels_list[0]["local_port"] == 8531

        # 测试删除隧道
        res_del_t = await client.request("DELETE", "/_proxy/tunnels", json={
            "node_url": "ssh -p 17669 root@connect.westc.seetacloud.com",
            "local_port": 8531
        })
        assert res_del_t.status_code == 200

        # 再次获取
        res_tunnels_after = await client.get("/_proxy/tunnels")
        assert res_tunnels_after.json() == []

        # 测试重载隧道
        res_reload = await client.post("/_proxy/tunnels/reload")
        assert res_reload.status_code == 200
        assert res_reload.json()["message"] == "Tunnels reloaded successfully"


@pytest.mark.asyncio
async def test_request_metrics_tracking(tmp_path):
    config_file = tmp_path / "test_metrics_config.json"
    app = create_app(str(config_file))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 新增一个 HTTP 后端
        await client.post("/_proxy/backends", json={
            "url": "http://127.0.0.1:9876",
            "name": "Test-Http-Backend",
            "check_type": "http"
        })

        # 初始状态
        status_res = await client.get("/_proxy/status")
        assert status_res.status_code == 200
        assert status_res.json()["global_total_requests"] == 0

        # 发起转发请求（会因上游无服务返回 502/504 并记录失败次数）
        proxy_res = await client.get("/test/path")
        assert proxy_res.status_code in [502, 503, 504]

        # 再次查看状态，验证 global_failed_requests 计数已增加
        status_after = await client.get("/_proxy/status")
        assert status_after.status_code == 200
        data = status_after.json()
        assert data["global_failed_requests"] >= 1


@pytest.mark.asyncio
async def test_metrics_persistence_across_restarts(tmp_path):
    from proxy.config import AppConfig

    cfg_file = tmp_path / "servers_metrics_test.json"

    # 1. 模拟第一次启动，保存并累计请求量
    app1 = create_app(str(cfg_file))
    transport1 = ASGITransport(app=app1)
    async with AsyncClient(transport=transport1, base_url="http://test") as client1:
        await client1.post("/_proxy/backends", json={"url": "http://127.0.0.1:9899", "name": "Node-Metrics"})
        # 产生请求
        await client1.get("/some/route")

    # 验证数据已存入 cfg_file
    cfg_on_disk = AppConfig.load(str(cfg_file))
    assert cfg_on_disk.proxy.global_failed_requests >= 1

    # 2. 模拟重启服务 (加载同一个持久化文件)
    app2 = create_app(str(cfg_file))
    transport2 = ASGITransport(app=app2)
    async with AsyncClient(transport=transport2, base_url="http://test") as client2:
        status_res = await client2.get("/_proxy/status")
        assert status_res.status_code == 200
        data = status_res.json()
        # 重启后累计计数未清空，成功恢复
        assert data["global_failed_requests"] >= 1


@pytest.mark.asyncio
async def test_tunnel_lifecycle_with_server_power_states(tmp_path):
    """验证服务器开机与关机状态下，隧道进程的按需拉起与优雅停止"""
    from proxy.tunnel import TunnelManager
    from proxy.models import BackendNode, TunnelConfig

    tm = TunnelManager()
    tm.start()

    # 1. 创建一个包含隧道的节点，但初始状态为离线关机 (is_healthy=False)
    node = BackendNode.from_raw(
        raw_target="ssh -p 17952 root@connect.westc.seetacloud.com",
        name="AutoDL-Node",
        tunnels=[TunnelConfig(service="svc1", local_port=8535, remote_port=8501)]
    )
    node.is_healthy = False

    # 2. 同步状态：由于服务器离线关机，不应拉起隧道
    tm.sync_tunnels([node])
    assert len(tm.tunnels) == 0

    # 3. 模拟服务器开机（每10s探测到连通，is_healthy 变为 True）
    node.mark_success()
    tm.sync_tunnels([node])
    # 开机后自动拉起隧道
    assert len(tm.tunnels) == 1
    assert (node.ssh_host, node.ssh_port, 8535) in tm.tunnels

    # 4. 模拟服务器关机（探测超时，is_healthy 变为 False）
    node.mark_failure("SSH connection timed out")
    tm.sync_tunnels([node])
    # 关机后自动释放隧道，不再空转
    assert len(tm.tunnels) == 0

    await tm.stop()


@pytest.mark.asyncio
async def test_not_found_and_conflict_status_codes(tmp_path):
    app = create_app(str(tmp_path / "status_codes.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.request("DELETE", "/_proxy/backends", json={"url": "http://127.0.0.1:9555"})
        assert res.status_code == 404
        res = await client.post("/_proxy/backends/toggle", json={"url": "http://127.0.0.1:9555"})
        assert res.status_code == 404

        for port in (17001, 17002):
            await client.post("/_proxy/backends", json={"url": f"ssh -p {port} root@connect.westc.seetacloud.com"})
        ok = await client.post("/_proxy/tunnels", json={
            "node_url": "ssh -p 17001 root@connect.westc.seetacloud.com", "local_port": 8541, "remote_port": 8501,
        })
        assert ok.status_code == 200
        conflict = await client.post("/_proxy/tunnels", json={
            "node_url": "ssh -p 17002 root@connect.westc.seetacloud.com", "local_port": 8541, "remote_port": 8501,
        })
        assert conflict.status_code == 409


@pytest.mark.asyncio
async def test_svc_route_does_not_match_longer_prefix(tmp_path):
    app = create_app(str(tmp_path / "svc_routes.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert "No available ports for svc1" in (await client.get("/svc1")).text
        # /svc10 应落入根路径转发，而不是 svc1
        res = await client.get("/svc10/x")
        assert "No available ports for svc1" not in res.text
        assert "No HTTP backend configured" in res.text


def test_tunnel_manager_skips_duplicate_local_port():
    from proxy.tunnel import TunnelManager
    from proxy.models import TunnelConfig

    nodes = []
    for port in (17001, 17002):
        n = BackendNode.from_raw(
            f"ssh -p {port} root@connect.westc.seetacloud.com",
            tunnels=[TunnelConfig(local_port=8541, remote_port=8501, service="svc1")],
        )
        nodes.append(n)
    tm = TunnelManager()
    tm.sync_tunnels(nodes)
    assert len(tm.tunnels) == 1


def test_service_ports_sync_adds_and_removes_dynamic_ports():
    from proxy.services import ServiceManager

    sm = ServiceManager(services_def=[{"name": "svc1", "ports": [8501]}])
    sm.sync_service_ports({"svc1": [8511]})
    assert sm.routes["svc1"]["all_ports"] == [8501, 8511]
    sm.sync_service_ports({})
    assert sm.routes["svc1"]["all_ports"] == [8501]
    assert 8511 not in sm.routes["svc1"]["ports_state"]


def test_json_config_loads_top_level_health_and_forward(tmp_path):
    import json
    from proxy.config import AppConfig

    cfg = tmp_path / "servers.json"
    cfg.write_text(json.dumps({
        "backends": [],
        "health_check": {"interval_seconds": 3},
        "forward": {"max_retries": 5},
    }))
    loaded = AppConfig.load(str(cfg))
    assert loaded.proxy.health_check.interval_seconds == 3
    assert loaded.proxy.forward.max_retries == 5



def test_classify_exception_never_empty():
    import httpx
    from proxy.diagnostics import classify_exception

    category, detail = classify_exception(httpx.ReadTimeout(""), 120)
    assert "读取超时" in category and "120s" in category
    assert detail.startswith("ReadTimeout")
    category, _ = classify_exception(httpx.RemoteProtocolError("Server disconnected"))
    assert "提前断开" in category


@pytest.mark.asyncio
async def test_no_available_port_failure_is_recorded(tmp_path, caplog):
    import logging

    app = create_app(str(tmp_path / "fail.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        caplog.set_level(logging.WARNING)
        res = await client.get("/svc1/api/x")
        assert res.status_code == 503
        assert "无可用端口" in caplog.text

        summary = (await client.get("/_proxy/failures")).json()
        assert summary["total_failures"] >= 1
        assert "服务无可用端口" in summary["by_category"]


@pytest.mark.asyncio
async def test_service_port_probe_reports_reason():
    import socket
    from proxy.services import ServiceManager

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    sm = ServiceManager(services_def=[{"name": "svc1", "ports": [free_port]}])
    await sm.check_all_services()
    assert "拒绝" in sm.routes["svc1"]["ports_state"][free_port].last_error
    assert f":{free_port}" in sm.describe_ports("svc1")


@pytest.mark.asyncio
async def test_probe_failure_debounce_and_recovery(monkeypatch, caplog):
    import logging
    import proxy.pool as pool_mod

    pool = BackendPool(
        raw_backends=["http://127.0.0.1:9001", "http://127.0.0.1:9002"],
        health_config=HealthCheckConfig(failure_threshold=3),
    )
    n1, n2 = pool.get_all_nodes()
    outcome = {"ok": True}

    async def fake_probe(client, node, cfg):
        return (True, "ok", None) if outcome["ok"] else (False, "SSH 连接超时", None)

    monkeypatch.setattr(pool_mod, "probe_node", fake_probe)
    caplog.set_level(logging.WARNING)

    # 首次探测失败不做防抖，直接下线
    outcome["ok"] = False
    await pool.probe_single_node(n1, None)
    assert n1.is_healthy is False
    outcome["ok"] = True
    await pool.probe_single_node(n1, None)
    assert n1.is_healthy is True

    # 已有探测记录后，需连续 3 次失败才下线
    outcome["ok"] = False
    await pool.probe_single_node(n1, None)
    await pool.probe_single_node(n1, None)
    assert n1.is_healthy is True
    assert "暂不下线" in caplog.text
    await pool.probe_single_node(n1, None)
    assert n1.is_healthy is False
    assert "实例已离线" in caplog.text

    # 中途恢复会清零计数
    outcome["ok"] = True
    await pool.probe_single_node(n1, None)
    outcome["ok"] = False
    await pool.probe_single_node(n1, None)
    assert n1.is_healthy is True and n1.consecutive_failures == 1


@pytest.mark.asyncio
async def test_correlated_failures_are_reported(monkeypatch, caplog):
    import logging
    import proxy.pool as pool_mod

    pool = BackendPool(
        raw_backends=["http://127.0.0.1:9001", "http://127.0.0.1:9002", "http://127.0.0.1:9003"],
        health_config=HealthCheckConfig(failure_threshold=3),
    )
    state = {"ok": True}

    async def fake_probe(client, node, cfg):
        return (True, "ok", None) if state["ok"] else (False, "SSH 连接超时 (x)", None)

    monkeypatch.setattr(pool_mod, "probe_node", fake_probe)
    await pool.check_all_nodes(None)

    caplog.set_level(logging.WARNING)
    state["ok"] = False
    await pool.check_all_nodes(None)
    assert "[网络诊断] 本轮 3/3" in caplog.text
    assert "连接超时x3" in caplog.text
    assert all(n.is_healthy for n in pool.get_all_nodes())


@pytest.mark.asyncio
async def test_ssh_probe_refused_message_not_claiming_shutdown():
    import socket
    from proxy.ssh_client import probe_ssh_server

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    ok, msg, _ = await probe_ssh_server("127.0.0.1", free_port, timeout=3.0)
    assert ok is False
    assert "拒绝" in msg and "可能已关机" in msg
