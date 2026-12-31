import pytest
import httpx
from httpx import ASGITransport, AsyncClient

from proxy.config import ForwardConfig, HealthCheckConfig
from proxy.forwarder import HttpForwarder, REQUEST_ID_HEADER, render_no_backend_html
from proxy.models import BackendNode, TunnelConfig
from proxy.pool import BackendPool
from proxy.server import create_app
from proxy.tunnel import ManagedTunnel


@pytest.mark.asyncio
async def test_ssh_password_is_never_exposed_in_api(tmp_path):
    app = create_app(str(tmp_path / "secret_test.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post("/_proxy/backends", json={
            "url": "ssh -p 17952 root@connect.westc.seetacloud.com",
            "name": "Secret-Node",
            "check_type": "ssh",
            "ssh_password": "super-secret-password",
        })
        assert res.status_code == 200
        backend = res.json()["backend"]
        assert "ssh_password" not in backend
        assert backend["has_ssh_password"] is True

        status_res = await client.get("/_proxy/status")
        assert status_res.status_code == 200
        assert "super-secret-password" not in status_res.text
        assert "ssh_password" not in status_res.json()["backends"][0]

        toggle_res = await client.post("/_proxy/backends/toggle", json={
            "url": "ssh://connect.westc.seetacloud.com:17952",
            "enabled": False,
        })
        assert toggle_res.status_code == 200
        assert "ssh_password" not in toggle_res.json()["backend"]


@pytest.mark.asyncio
async def test_admin_token_authentication(tmp_path):
    token = "my-strong-test-token"
    app = create_app(str(tmp_path / "auth_test.json"), admin_token=token)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # /_proxy/health stays accessible for liveness probes
        health = await client.get("/_proxy/health")
        assert health.status_code == 200

        # Protected endpoints reject unauthenticated requests
        assert (await client.get("/_proxy/status")).status_code == 401
        assert (await client.get("/_proxy/backends")).status_code == 401
        dash_unauth = await client.get("/dashboard", headers={"accept": "text/html"})
        assert dash_unauth.status_code == 401
        assert "Token" in dash_unauth.text

        # Wrong token rejected
        wrong = await client.get("/_proxy/status", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401

        # Bearer token succeeds
        ok = await client.get("/_proxy/status", headers={"Authorization": f"Bearer {token}"})
        assert ok.status_code == 200

        # X-Admin-Token header succeeds
        ok_hdr = await client.get("/_proxy/backends", headers={"X-Admin-Token": token})
        assert ok_hdr.status_code == 200

        # Dashboard query token sets HttpOnly cookie for subsequent API calls
        dash_ok = await client.get(f"/dashboard?token={token}")
        assert dash_ok.status_code == 200
        assert "autodl_monitor_token" in dash_ok.cookies
        ok_cookie = await client.get("/_proxy/status")
        assert ok_cookie.status_code == 200


@pytest.mark.asyncio
async def test_input_validation_blocks_bad_ports_and_ssh_injection(tmp_path):
    app = create_app(str(tmp_path / "validation.json"))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Malicious SSH user starting with '-'
        bad_user = await client.post("/_proxy/backends", json={
            "url": "ssh://connect.westc.seetacloud.com:17952",
            "check_type": "ssh",
            "ssh_user": "-oProxyCommand=id",
        })
        assert bad_user.status_code == 422

        # Add valid node then test invalid tunnel port / remote_host
        ok = await client.post("/_proxy/backends", json={
            "url": "ssh -p 17952 root@connect.westc.seetacloud.com",
            "check_type": "ssh",
        })
        assert ok.status_code == 200

        bad_port = await client.post("/_proxy/tunnels", json={
            "node_url": "ssh://connect.westc.seetacloud.com:17952",
            "local_port": 70000,
            "remote_port": 8501,
        })
        assert bad_port.status_code == 422

        bad_host = await client.post("/_proxy/tunnels", json={
            "node_url": "ssh://connect.westc.seetacloud.com:17952",
            "local_port": 8531,
            "remote_port": 8501,
            "remote_host": "-evilhost",
        })
        assert bad_host.status_code == 422


def test_managed_tunnel_command_binds_localhost_by_default():
    t = TunnelConfig(local_port=8531, remote_port=8501, service="svc1")
    mt = ManagedTunnel(
        node_url="ssh://connect.westc.seetacloud.com:17952",
        node_name="node1",
        ssh_host="connect.westc.seetacloud.com",
        ssh_port=17952,
        ssh_user="root",
        tunnel=t,
    )
    cmd = mt.build_command(autossh_bin=None)
    assert "-g" not in cmd
    assert "127.0.0.1:8531:127.0.0.1:8501" in cmd
    assert "--" in cmd
    assert cmd[-1] == "root@connect.westc.seetacloud.com"

    t_all = TunnelConfig(local_port=8532, remote_port=8501, bind_all=True)
    mt_all = ManagedTunnel(
        node_url="ssh://connect.westc.seetacloud.com:17952",
        node_name="node1",
        ssh_host="connect.westc.seetacloud.com",
        ssh_port=17952,
        ssh_user="root",
        tunnel=t_all,
    )
    cmd_all = mt_all.build_command(autossh_bin=None)
    assert "-g" in cmd_all
    assert "0.0.0.0:8532:127.0.0.1:8501" in cmd_all


def test_no_backend_html_escapes_xss():
    node = BackendNode.from_raw("http://127.0.0.1:9001", name='<script>alert("xss")</script>')
    node.last_error = '<img src=x onerror=alert(1)>'
    rendered = render_no_backend_html(1, [node])
    assert "<script>alert" not in rendered
    assert "<img src=x" not in rendered
    assert "&lt;script&gt;" in rendered


@pytest.mark.asyncio
async def test_dynamic_custom_service_route(tmp_path):
    cfg = tmp_path / "custom_services.yaml"
    cfg.write_text("""
proxy:
  services:
    - name: "vllm"
      title: "vLLM Inference"
      ports: [18000]
""", encoding="utf-8")
    app = create_app(str(cfg))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        svc_res = await client.get("/_proxy/services")
        assert svc_res.status_code == 200
        assert [s["name"] for s in svc_res.json()] == ["vllm"]

        # Custom /vllm route hits ServiceManager (503 no available ports), not root catch-all
        res = await client.get("/vllm/v1/models")
        assert res.status_code == 503
        assert "No available ports for vllm" in res.text

        # Longer prefix /vllm2 falls through to root catch-all
        res2 = await client.get("/vllm2/v1/models")
        assert "No available ports for vllm" not in res2.text


@pytest.mark.asyncio
async def test_http_forwarder_retries_skip_failed_node_and_sets_request_id():
    pool = BackendPool(
        raw_backends=["http://127.0.0.1:9101", "http://127.0.0.1:9102"],
        health_config=HealthCheckConfig(),
    )
    forwarder = HttpForwarder(pool=pool, forward_config=ForwardConfig(max_retries=2))

    attempts = []

    import json

    class _JsonStream(httpx.AsyncByteStream):
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        async def __aiter__(self):
            yield self._data

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        if request.url.port == 9101:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_JsonStream({"ok": True, "port": request.url.port}),
        )

    await forwarder.close()
    forwarder.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    from fastapi import FastAPI, Request
    mini_app = FastAPI()

    @mini_app.api_route("/{path:path}", methods=["GET"])
    async def catch_all(request: Request, path: str):
        return await forwarder.forward(request, subpath=f"/{path}")

    async with AsyncClient(transport=ASGITransport(app=mini_app), base_url="http://test") as client:
        resp = await client.get("/hello?a=1")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "port": 9102}
        assert REQUEST_ID_HEADER in resp.headers
        assert len(attempts) == 2
        assert attempts[0].startswith("http://127.0.0.1:9101/hello?a=1")
        assert attempts[1].startswith("http://127.0.0.1:9102/hello?a=1")

    await forwarder.close()


def test_autodl_gpu_agent_fallback_nvidia_smi(monkeypatch):
    import autodl_gpu_agent

    # Force pynvml import failure and mock nvidia-smi output
    monkeypatch.setattr(autodl_gpu_agent.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(
        autodl_gpu_agent.subprocess,
        "check_output",
        lambda cmd, encoding="utf-8": "0, NVIDIA RTX 4090, 12, 1024, 24576, 45, 75.5\n",
    )
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pynvml":
            raise ImportError("no pynvml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    status = autodl_gpu_agent.get_gpu_status()
    assert status["has_gpu"] is True
    assert len(status["devices"]) == 1
    assert status["devices"][0]["name"] == "NVIDIA RTX 4090"
    assert status["devices"][0]["utilization_gpu_percent"] == 12.0
