#!/usr/bin/env python3
"""
AutoDL 端轻量级 GPU 监控探针 (可选)
如果您的后端服务没有直接返回 GPU 状态，可以在 AutoDL 机器上运行此脚本，
或者将 get_gpu_status() 函数挂载到您现有的 Web 服务 /health 或 /gpu 接口中。
"""

import json
import subprocess
import shutil
from http.server import HTTPServer, BaseHTTPRequestHandler
import sys


def get_gpu_status():
    """获取当前机器的 GPU 利用率、显存、温度等指标"""
    # 方式 1: 优先尝试 pynvml
    try:
        import pynvml
        pynvml.nvmlInit()
        device_count = pynvml.nvmlDeviceGetCount()
        driver_version = pynvml.nvmlSystemGetDriverVersion()
        cuda_version = pynvml.nvmlSystemGetCudaDriverVersion()
        cuda_str = f"{cuda_version // 1000}.{(cuda_version % 1000) // 10}"

        devices = []
        for i in range(device_count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8")
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            power = pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0  # mW to W

            devices.append({
                "index": i,
                "name": name,
                "utilization_gpu_percent": float(util.gpu),
                "memory_used_mb": round(mem.used / 1024 / 1024, 1),
                "memory_total_mb": round(mem.total / 1024 / 1024, 1),
                "temperature_c": float(temp),
                "power_draw_w": round(power, 1),
            })

        return {
            "has_gpu": True,
            "driver_version": driver_version,
            "cuda_version": cuda_str,
            "devices": devices,
        }
    except Exception:
        pass

    # 方式 2: fallback 通过 nvidia-smi 命令行解析
    if shutil.which("nvidia-smi"):
        try:
            cmd = [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ]
            out = subprocess.check_output(cmd, encoding="utf-8").strip()
            devices = []
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 6:
                    devices.append({
                        "index": int(parts[0]),
                        "name": parts[1],
                        "utilization_gpu_percent": float(parts[2]),
                        "memory_used_mb": float(parts[3]),
                        "memory_total_mb": float(parts[4]),
                        "temperature_c": float(parts[5]),
                        "power_draw_w": float(parts[6]) if len(parts) > 6 and parts[6] != "[N/A]" else None,
                    })
            if devices:
                return {"has_gpu": True, "devices": devices}
        except Exception:
            pass

    return {
        "has_gpu": False,
        "message": "No GPU detected or nvidia-smi not available",
        "devices": []
    }


class SimpleGpuHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        gpu_data = get_gpu_status()
        response_payload = {
            "status": "healthy",
            "gpu": gpu_data
        }
        body = json.dumps(response_payload, ensure_ascii=False, indent=2).encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # 避免刷屏静默日志
        pass


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9000
    server_address = ("0.0.0.0", port)
    httpd = HTTPServer(server_address, SimpleGpuHandler)
    print(f"AutoDL GPU 探针已在端口 {port} 启动, 接口: http://0.0.0.0:{port}/health 或 http://0.0.0.0:{port}/gpu")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n探针已关闭")


if __name__ == "__main__":
    main()
