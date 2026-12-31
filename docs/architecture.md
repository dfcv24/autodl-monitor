# autodl-monitor 系统架构与部署指南

本文档介绍 `autodl-monitor` 的整体架构设计、核心模块职责、数据持久化机制及生产部署方式。

---

## 1. 系统架构

`autodl-monitor` 面向多节点 GPU 云实例（如 AutoDL）动态端口、实例频繁开关机与网络抖动场景，将 **HTTP 反向代理、AutoSSH 隧道守护、健康自愈引擎与 GPU 监控** 集成在一个轻量级服务中。

```mermaid
flowchart TD
    Client["客户端 / API Client"] -->|HTTP / SSE| Server["FastAPI 入口网关 (proxy/server.py)"]

    subgraph Gateway ["网关核心层"]
        Server -->|Web UI| Dashboard["控制台页面 (proxy/static/index.html)"]
        Server -->|/_proxy/*| AdminAPI["管理与监控 API (可选 Token 鉴权)"]
        Server -->|"/<service>/*"| SvcForward["动态服务分组转发 (ServiceManager)"]
        Server -->|/*| Forwarder["通用流式转发器 (HttpForwarder)"]
    end

    subgraph TunnelCore ["内置隧道守护层"]
        TunnelManager["AutoSSH 隧道管理器 (proxy/tunnel.py)"] -->|按需启停 & 异常拉起| ManagedTunnels["受管 autossh / ssh 子进程"]
        TunnelManager -->|同步活跃端口| SvcForward
    end

    subgraph State ["状态与原子持久化"]
        Forwarder --> BackendPool["后端节点池 (BackendPool)"]
        BackendPool --> Persistence["原子配置持久化 (servers.json / config.yaml + .bak)"]
        SvcForward --> Persistence
    end

    subgraph Health ["主动探测与自愈引擎"]
        HealthLoop["周期探测任务 (默认 10s)"] -->|HTTP Probe| HTTPHealth["HTTP 存活 & GPU JSON 解析"]
        HealthLoop -->|TCP Ping| TCPHealth["TCP 端口连通探测"]
        HealthLoop -->|AsyncSSH| SSHHealth["SSH 开机嗅探 & nvidia-smi 采集"]
    end

    BackendPool -.-> HealthLoop
    SvcForward -.-> HealthLoop
    BackendPool -.-> TunnelManager
```

---

## 2. 核心模块职责

| 模块 | 职责说明 |
| :--- | :--- |
| `proxy/cli.py` | 命令行入口，负责参数解析、日志滚动配置与 Uvicorn 启动 |
| `proxy/server.py` | FastAPI 应用工厂，提供可选 Token 鉴权中间件、管理 API、动态服务路由与 Catch-All 转发 |
| `proxy/forwarder.py` | 异步流式 HTTP 转发器，处理 Hop-by-hop 标头过滤、去重重试、5xx 上游错误采样与 `X-Proxy-Request-Id` 注入 |
| `proxy/pool.py` | 后端节点池，负责 Round-Robin 调度、连续失败防抖、多节点关联抖动诊断与异步落盘 |
| `proxy/services.py` | 自定义服务分组的多端口轮询池与并发 TCP 嗅探 |
| `proxy/tunnel.py` | AutoSSH / SSH 子进程守护器（Supervisor），与实例开关机状态联动按需启停隧道 |
| `proxy/health.py` | 统一健康探测分发器，支持 HTTP、TCP、SSH 协议探测与多格式 GPU 指标解析 |
| `proxy/ssh_client.py` | AutoDL SSH 连接串智能解析、端口嗅探与基于 AsyncSSH 的 `nvidia-smi` 指标采集 |
| `proxy/gpu_idle.py` | GPU 闲时评估器（区分 `idle` / `busy` / `unknown` / `offline` / `disabled`） |
| `proxy/diagnostics.py` | 异常分类器与内存滑动窗口失败统计（供 `/_proxy/failures` 聚合查询） |
| `proxy/config.py` | Pydantic 配置模型，支持 JSON/YAML 加载、写锁、`mkstemp + fsync + os.replace` 原子写入、`0600` 权限与 `.bak` 容灾恢复 |
| `proxy/models.py` | 领域模型、输入安全校验（端口范围、主机名/用户名校验）与 API 脱敏序列化 |
| `proxy/static/index.html` | 单文件 Web 监控与运维大盘 |
| `autodl_gpu_agent.py` | 可独立复制到远端 GPU 主机运行的轻量级 HTTP GPU 探针 |

---

## 3. 关键设计机制

### 3.1 防抖探测与关联故障诊断
- 对已经探测过的在线节点，默认需要连续失败 `failure_threshold`（默认 3）次才会标记离线并拆除隧道，吸收单次网络闪断。
- 若同一探测周期内有 2 个及以上原本在线的节点同时失败，系统会输出 `[网络诊断]` 警告，提示更可能是本机网络或网关抖动而非实例关机。

### 3.2 开机关机与隧道按需联动
- **上线 (`is_healthy == True`)**：自动拉起该节点已启用的 `autossh` 隧道，并将绑定服务分组的本地端口纳管至对应 `ServiceManager` 轮询池。
- **离线 (`is_healthy == False`) 或暂停 (`enabled == False`)**：优雅停止对应隧道进程并移出路由池，避免无效重连空转。

### 3.3 原子持久化与自动容灾
- 每次写盘均在线程锁保护下完成：先备份旧文件至 `.bak`，再写入同目录临时文件执行 `flush + os.fsync`，设置权限 `0600`，最后通过 `os.replace` 原子替换目标文件。
- 启动加载时如遇主配置文件损坏，会自动降级从 `.bak` 恢复。

---

## 4. 生产部署参考

### 单进程 Uvicorn（推荐）
> 由于后端节点池、隧道子进程与服务端口状态保存在进程内存中，**务必保持 `--workers 1`**。

```bash
AUTODL_MONITOR_TOKEN="your-strong-secret-token" \
  autodl-monitor --host 0.0.0.0 --port 8000 -c /etc/autodl-monitor/servers.json --log-dir /var/log/autodl-monitor
```

### 构建 Wheel 分发

```bash
uv build
```

生成的 wheel 位于 `dist/`，可直接安装到任意 Python 3.10+ 环境中并通过 `autodl-monitor` 命令启动。
