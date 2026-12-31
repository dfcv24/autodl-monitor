# autodl-monitor

[![CI](https://github.com/dfcv24/autodl-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/dfcv24/autodl-monitor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

轻量级、高可用、自动健康探测与自愈的 **AutoDL 动态负载均衡网关、AutoSSH 隧道守护与 GPU 监控系统**，专为多节点租用实例、动态端口与频繁开关机场景设计。

---

## 控制台预览

![autodl-monitor 控制台总览](docs/assets/dashboard-overview.png)

<details>
<summary>查看更多：多卡 GPU 实时监控与转发日志视图</summary>

![autodl-monitor GPU 监控与运行日志](docs/assets/dashboard-gpu-logs.png)

</details>

---

## 核心特性

- **平权轮询负载均衡 (Round-Robin)**：多节点流式代理转发，原生支持 SSE 流式输出、大文件传输与故障自动跳过重试。
- **开机感知与自动自愈**：支持 HTTP、TCP、SSH 探测与连续失败防抖（默认阈值 3 次），自动识别多节点同时抖动，实例恢复后自动纳管。
- **内置 AutoSSH 隧道守护 (Supervisor)**：根据实例开关机状态自动拉起/释放 SSH 端口映射隧道，异常退出自动重启，免去手写 `autossh` 脚本。
- **动态服务分组转发**：支持通过配置自定义任意服务路由前缀（如 `/svc1`、`/vllm`），自动聚合静态端口与活跃隧道端口。
- **免密 GPU 监控与闲时发现**：直接粘贴 AutoDL SSH 命令即可采集多卡利用率、显存、温度与功耗，提供 `/_proxy/gpu/idle` 接口供任务调度器发现空闲节点。
- **内置 Web 控制台 & 原子持久化**：无需重启即可动态管理节点与隧道，配置采用写锁 + 临时文件 `fsync` + `os.replace` 原子落盘并自动维护 `.bak` 容灾备份。

---

## 前置条件

- **操作系统**：Linux 或 macOS（Windows 暂未针对 SSH 子进程组信号与 `autossh` 做完整适配）
- **Python**：`>= 3.10`
- **SSH 客户端**：系统需具备 `ssh`，推荐安装 `autossh` 以获得更稳健的隧道保活：
  ```bash
  # macOS
  brew install autossh

  # Ubuntu / Debian
  sudo apt-get update && sudo apt-get install -y openssh-client autossh
  ```
- **AutoDL 免密登录（强烈推荐）**：
  1. 在本机生成密钥（如已有 `~/.ssh/id_rsa.pub` 或 `~/.ssh/id_ed25519.pub` 可跳过）：
     ```bash
     ssh-keygen -t ed25519 -C "autodl-monitor"
     ```
  2. 将公钥内容添加到 AutoDL 控制台的 **「设置 → SSH 公钥」** 中。
  3. 确认本机无需输入密码即可执行 `ssh -p <端口> root@<AutoDL域名> nvidia-smi`。

---

## 快速启动

### 方式一：使用 uv（推荐）

```bash
git clone https://github.com/dfcv24/autodl-monitor.git
cd autodl-monitor

# 同步依赖
uv sync

# 启动服务（默认仅监听 127.0.0.1:8000）
uv run autodl-monitor
# 或兼容方式：uv run python main.py
```

### 方式二：安装为 CLI 工具

```bash
pip install .
autodl-monitor --help
```

### 方式三：使用 Docker Compose

```bash
cp config.example.yaml config.yaml
# 按需修改 docker-compose.yml 中的 AUTODL_MONITOR_TOKEN 和 ~/.ssh 挂载
docker compose up -d
```

启动后打开浏览器访问 **http://127.0.0.1:8000/dashboard**：
1. 直接粘贴 AutoDL SSH 命令（如 `ssh -p 12345 root@connect.westc.seetacloud.com`）添加实例；
2. 点击卡片上的 **「+ 隧道」** 配置本地端口、远端端口与所属服务分组；
3. 实时查看开机状态、GPU 指标、服务端口池与运行日志。

---

## 命令行参数与配置

```bash
autodl-monitor [OPTIONS]

选项:
  -c, --config PATH        配置文件路径（支持 JSON / YAML，默认当前目录 servers.json）
  --host HOST              监听地址（默认 127.0.0.1；对外开放请同时配置 --admin-token）
  -p, --port PORT          监听端口（默认 8000）
  --admin-token TOKEN      管理接口与控制台访问 Token（或设置环境变量 AUTODL_MONITOR_TOKEN）
  --log-dir DIR            日志目录（默认 ./logs，或设置环境变量 AUTODL_MONITOR_LOG_DIR）
```

项目提供了两份脱敏示例配置，可按需复制使用：
- [servers.example.json](servers.example.json)（运行时自动读写格式）
- [config.example.yaml](config.example.yaml)（含完整 `server` / `health_check` / `forward` / `services` / `backends` 配置项）

---

## 常用管理与监控 API

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` | `/dashboard` | Web 监控与运维控制台 |
| `GET` | `/_proxy/health` | 网关自身存活探针（即使开启鉴权也保持可探活） |
| `GET` | `/_proxy/status` | 获取全量节点状态、服务分组、隧道与 GPU 指标（自动脱敏密码） |
| `GET` | `/_proxy/backends` | 列出所有已注册后端 URL |
| `POST` | `/_proxy/backends` | 动态新增或更新服务器节点 |
| `DELETE` | `/_proxy/backends` | 移除服务器节点并释放对应隧道 |
| `POST` | `/_proxy/backends/toggle` | 暂停或恢复指定节点的转发与隧道 |
| `POST` | `/_proxy/backends/test` | 即时探测指定节点连通性与 GPU 指标 |
| `GET` | `/_proxy/tunnels` | 查看所有受管 SSH/AutoSSH 隧道状态与 PID |
| `POST` | `/_proxy/tunnels` | 为节点添加端口映射隧道（`local_port`, `remote_port`, `service`） |
| `DELETE` | `/_proxy/tunnels` | 移除指定端口隧道并停止进程 |
| `POST` | `/_proxy/tunnels/reload` | 手动热重载所有隧道进程 |
| `POST` | `/_proxy/check_now` | 立即触发全量健康探测 |
| `GET` | `/_proxy/gpu` | 获取各实例 GPU 指标与闲时判定（支持 `max_util`、`max_mem_percent`） |
| `GET` | `/_proxy/gpu/idle` | 仅返回当前处于闲时的实例及其可用端口隧道 |
| `GET` | `/_proxy/logs` | 查询最近日志，支持 `lines`、`level`、`keyword` 过滤 |
| `GET` | `/_proxy/failures` | 最近转发失败按类别/端口/路由聚合统计及异常隧道 |

> 日志默认写入 `./logs/proxy.log`（全部）与 `./logs/proxy_error.log`（WARNING 及以上）。每个转发响应都会附带 `X-Proxy-Request-Id` 响应头，便于快速在日志中定位单次请求。

---

## 可选：独立端侧 GPU 探针

如果某些机器不便通过 SSH 采集 GPU 指标，可以将根目录下的单文件脚本 [autodl_gpu_agent.py](autodl_gpu_agent.py) 复制到远端 GPU 服务器运行（支持 `pynvml` 和 `nvidia-smi` 双重降级）：

```bash
python3 autodl_gpu_agent.py 9000
```

随后在 `autodl-monitor` 中以 HTTP 模式添加 `http://<host>:9000`，网关会自动从 `/health` 或 `/gpu` 采集 GPU 指标。

---

## 安全说明

- **默认仅本地监听**：默认绑定 `127.0.0.1:8000`，SSH 隧道默认仅绑定 `127.0.0.1`（不加 `-g`）。
- **开启管理鉴权**：如需局域网或公网访问（`--host 0.0.0.0`），请务必设置 `AUTODL_MONITOR_TOKEN`（或 `--admin-token`），并建议配合 Nginx / Caddy 等反向代理启用 HTTPS。
  - API 调用方式：`Authorization: Bearer <token>` 或请求头 `X-Admin-Token: <token>`。
  - 浏览器访问 `/dashboard` 时会弹出 Token 验证表单（验证后通过 `HttpOnly` Cookie 保持会话）。
- 更多安全规范与漏洞上报方式请参阅 [SECURITY.md](SECURITY.md)。

---

## 开发与测试

```bash
# 安装包含开发依赖的环境
uv sync --all-groups

# 运行自动化测试
uv run pytest -v

# 代码静态检查
uv run ruff check .
```

- 架构与设计详情：[docs/architecture.md](docs/architecture.md)
- 变更记录：[CHANGELOG.md](CHANGELOG.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)

## License

本项目基于 [MIT License](LICENSE) 开源。
