# Contributing to autodl-monitor

感谢你有兴趣为 `autodl-monitor` 贡献代码、文档或反馈问题！

## 开发环境准备

本项目使用 Python 3.10+ 和 [uv](https://docs.astral.sh/uv/) 进行依赖管理：

```bash
# 1. Fork 并克隆仓库
git clone https://github.com/dfcv24/autodl-monitor.git
cd autodl-monitor

# 2. 同步依赖（含开发与测试依赖）
uv sync --all-groups

# 3. 运行自动化测试
uv run pytest -v

# 4. 代码检查与格式化
uv run ruff check .
```

## 提交规范

1. 从 `main` 分支拉出特性或修复分支（例如 `feat/custom-service-ui` 或 `fix/tunnel-reconnect`）。
2. 为新增功能或修复的 Bug 补充对应的单元测试（位于 `tests/`）。
3. 确保本地 `uv run pytest` 与 `uv run ruff check .` 全部通过。
4. **切勿提交**个人配置文件（如 `servers.json`、`config.yaml`、`*.bak`、`.env` 或任何真实 SSH 凭据/主机信息）。
5. 提交 Pull Request 时，请简要说明改动背景、实现方式与验证结果。

## 报告问题

如果你发现了 Bug 或有新功能建议，欢迎在 GitHub Issues 中选择对应模板提交反馈，并尽可能附带复现步骤、操作系统版本、Python 版本及脱敏后的日志。
