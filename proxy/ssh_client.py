import asyncio
import re
from typing import Optional, Tuple, List, Dict, Any
import asyncssh
from proxy.models import GpuMetrics, GpuDevice


def parse_autodl_ssh(raw_input: str) -> Dict[str, Any]:
    """
    智能解析 AutoDL SSH 复制字符串或各种格式，例如:
    - ssh -p 17952 root@connect.westc.seetacloud.com
    - ssh -p17952 root@connect.westc.seetacloud.com
    - ssh://root@connect.westc.seetacloud.com:17952
    - ssh://connect.westc.seetacloud.com:17952
    - root@connect.westc.seetacloud.com:17952
    - connect.westc.seetacloud.com:17952
    - "ssh -p 17952 root@connect.westc.seetacloud.com"
    """
    text = str(raw_input).strip().strip('"\'`')

    # 1. 如果带有 ssh:// 或 http:// 前缀，先去除协议头
    if text.startswith("ssh://"):
        text = text[6:]
    elif text.startswith("http://"):
        text = text[7:]
    elif text.startswith("https://"):
        text = text[8:]

    port = 22
    user = "root"
    host = text

    # 2. 尝试正则提取 -p 或 -P 端口 (例如 -p 17952 或 -p17952)
    p_match = re.search(r'-[pP]\s*(\d+)', text)
    if p_match:
        port = int(p_match.group(1))
        # 移除 -p 参数部分
        text = re.sub(r'-[pP]\s*\d+', '', text).strip()

    # 3. 移除 ssh 前缀和可能的额外参数 (如 -o xxx)
    text = re.sub(r'^ssh\s+', '', text, flags=re.IGNORECASE).strip()
    text = re.sub(r'-o\s+[^\s]+', '', text).strip()

    # 4. 提取 user@host 或 user@host:port
    user_match = re.search(r'^(?:([^@\s:]+)@)?([a-zA-Z0-9.\-_]+)(?::(\d+))?', text)
    if user_match:
        if user_match.group(1):
            user = user_match.group(1)
        if user_match.group(2):
            host = user_match.group(2)
        if user_match.group(3):
            port = int(user_match.group(3))

    # 去除 host 中可能残留的非法字符
    host = host.strip('/:@ \t\n\r"\'`')

    return {"host": host, "port": port, "user": user}


def parse_nvidia_smi_output(stdout: str) -> Optional[GpuMetrics]:
    """解析 nvidia-smi csv 格式的 GPU 输出"""
    lines = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
    if not lines:
        return None

    devices: List[GpuDevice] = []
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 6:
            try:
                idx = int(parts[0])
                name = parts[1]
                util_val = float(parts[2]) if parts[2] != "[N/A]" else 0.0
                mem_used = float(parts[3]) if parts[3] != "[N/A]" else 0.0
                mem_total = float(parts[4]) if parts[4] != "[N/A]" else 0.0
                temp = float(parts[5]) if parts[5] != "[N/A]" else None
                power = float(parts[6]) if len(parts) > 6 and parts[6] != "[N/A]" else None

                mem_percent = 0.0
                if mem_total > 0:
                    mem_percent = round((mem_used / mem_total) * 100, 1)

                devices.append(
                    GpuDevice(
                        index=idx,
                        name=name,
                        utilization_gpu_percent=util_val,
                        memory_used_mb=round(mem_used, 1),
                        memory_total_mb=round(mem_total, 1),
                        memory_utilization_percent=mem_percent,
                        temperature_c=temp,
                        power_draw_w=power,
                    )
                )
            except Exception:
                continue

    if devices:
        return GpuMetrics(
            has_gpu=True,
            devices=devices,
        )
    return None


async def probe_ssh_server(
    host: str,
    port: int,
    user: str = "root",
    password: Optional[str] = None,
    timeout: float = 3.0,
) -> Tuple[bool, str, Optional[GpuMetrics]]:
    """
    探测 AutoDL SSH 服务器是否开机，并直接利用本地 SSH Key 免密登录采集 GPU 状态:
    1. 首先测试 SSH 端口连通性判断是否开机 (超时 5s，AutoDL 网关偶发响应慢)
    2. 连通后，直接通过本地 SSH Key 自动鉴权登录执行 nvidia-smi 提取核心/显存/温度等指标
    """
    # 步骤 1: 检查 SSH 端口 TCP 连通性 (开机状态判断)
    tcp_timeout = min(timeout, 5.0)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=tcp_timeout
        )
        writer.close()
        await writer.wait_closed()
    except asyncio.TimeoutError:
        return False, f"SSH 连接超时 ({host}:{port} 超过 {tcp_timeout:g}s 无响应，网络/网关抖动或实例已关机)", None
    except ConnectionRefusedError:
        return False, f"SSH 连接被拒绝 ({host}:{port} 端口未监听，实例可能已关机)", None
    except Exception as e:
        return False, f"SSH 连接失败 ({host}:{port} {type(e).__name__}: {e})", None

    # 步骤 2: 端口已通，尝试通过 SSH Key 登录并执行 nvidia-smi 采集 GPU 数据
    try:
        connect_kwargs = {
            "host": host,
            "port": port,
            "username": user,
            "known_hosts": None,   # 忽略 AutoDL 动态实例的主机指纹校验
            "login_timeout": min(timeout, 5.0),
        }
        if password:
            connect_kwargs["password"] = password

        conn = await asyncio.wait_for(
            asyncssh.connect(**connect_kwargs),
            timeout=min(timeout, 6.0)
        )

        async with conn:
            # 获取 GPU 详细指标
            cmd_gpu = (
                "nvidia-smi "
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw "
                "--format=csv,noheader,nounits"
            )
            result = await asyncio.wait_for(conn.run(cmd_gpu), timeout=3.0)

            if result.exit_status == 0 and result.stdout:
                gpu_metrics = parse_nvidia_smi_output(result.stdout)
                # 尝试获取 driver 版本
                if gpu_metrics is not None:
                    try:
                        driver_res = await asyncio.wait_for(
                            conn.run("nvidia-smi --query-gpu=driver_version --format=csv,noheader"),
                            timeout=1.5
                        )
                        if driver_res.exit_status == 0 and driver_res.stdout:
                            gpu_metrics.driver_version = driver_res.stdout.strip().splitlines()[0]
                    except Exception:
                        pass

                return True, "已开机且 GPU 状态采集正常", gpu_metrics
            else:
                return True, "已开机运行 (未检测到 GPU 或无需显卡)", None

    except asyncssh.PermissionDenied:
        # 隧道依赖 Key 登录，鉴权失败时视为不可用，避免隧道反复重启
        return False, f"SSH 鉴权被拒绝 ({host}:{port} 端口可达但 sshd 拒绝了公钥，其他实例正常时多为实例刚启动/正在关机、sshd 未就绪)", None
    except asyncio.TimeoutError:
        return True, "已开机运行 (SSH 登录命令执行超时)", None
    except Exception as e:
        # 握手被重置等情况下隧道同样无法建立，不能视为可用
        return False, f"SSH 握手失败 ({host}:{port} {type(e).__name__}: {e})", None
