import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from typing import Optional
import uvicorn

from proxy.config import AppConfig
from proxy.server import create_app

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class QuietPollingAccessLogFilter(logging.Filter):
    """过滤控制台与文件日志中高频轮询接口 (如 /_proxy/status, /_proxy/health, /_proxy/logs) 的 Access Log"""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if any(
            api in msg
            for api in (
                '"GET /_proxy/status',
                '"GET /_proxy/health',
                '"GET /_proxy/tunnels',
                '"GET /_proxy/logs',
                '"GET /_proxy/services',
                '"GET /_proxy/failures',
            )
        ):
            return False
        return True


def configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "proxy.log"
    error_log_file = log_dir / "proxy_error.log"

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT)

    file_handler = RotatingFileHandler(
        filename=str(log_file),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    error_handler = RotatingFileHandler(
        filename=str(error_log_file),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    error_handler.setLevel(logging.WARNING)
    error_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        root_logger.addHandler(file_handler)
        root_logger.addHandler(console_handler)
        root_logger.addHandler(error_handler)

    # 压制第三方库的繁杂冗余日志，仅保留 WARNING 及以上关键错误
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)


def parse_args(argv: Optional[list] = None):
    parser = argparse.ArgumentParser(
        prog="autodl-monitor",
        description="AutoDL 动态端口负载均衡、AutoSSH 隧道守护与 GPU 监控网关",
    )
    parser.add_argument(
        "-c", "--config",
        default=None,
        help="配置文件路径 (JSON 或 YAML，默认自动读写当前目录 servers.json)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="监听地址 (默认: 127.0.0.1；如需局域网访问请显式指定 0.0.0.0 并配置 --admin-token)",
    )
    parser.add_argument(
        "-p", "--port",
        type=int,
        default=None,
        help="监听端口 (默认: 8000)",
    )
    parser.add_argument(
        "--admin-token",
        default=None,
        help="管理接口与控制台访问 Token (也可通过环境变量 AUTODL_MONITOR_TOKEN 设置)",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="日志输出目录 (默认: ./logs，也可通过环境变量 AUTODL_MONITOR_LOG_DIR 设置)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list] = None):
    args = parse_args(argv)
    log_dir = Path(args.log_dir or os.environ.get("AUTODL_MONITOR_LOG_DIR") or (Path.cwd() / "logs"))
    configure_logging(log_dir)

    config = AppConfig.load(args.config)
    host = args.host or config.server.host
    port = args.port or config.server.port
    admin_token = args.admin_token or os.environ.get("AUTODL_MONITOR_TOKEN") or config.server.admin_token

    print("=" * 60)
    print("🚀 autodl-monitor 动态负载均衡与 GPU 监控网关")
    print(f"👉 统一入口: http://{host}:{port}")
    print(f"🖥️  控制大盘: http://{host}:{port}/dashboard")
    print(f"📁 日志目录: {log_dir}")
    print(f"⏱️  健康检查与自愈间隔: 每隔 {config.proxy.health_check.interval_seconds} 秒")
    print(f"🔐 管理接口鉴权: {'已开启' if admin_token else '未开启 (仅建议本机访问)'}")
    if host not in ("127.0.0.1", "localhost", "::1") and not admin_token:
        print("⚠️  安全警告: 服务正在监听非本地地址且未设置管理 Token！建议配置 --admin-token 或 AUTODL_MONITOR_TOKEN。")
    print("=" * 60)

    logging.getLogger("uvicorn.access").addFilter(QuietPollingAccessLogFilter())

    app = create_app(
        config_path=args.config,
        admin_token=admin_token,
        log_dir=str(log_dir),
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
