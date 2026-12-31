# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Optional admin authentication for `/_proxy/*` and `/dashboard` via `AUTODL_MONITOR_TOKEN` / `--admin-token` / `server.admin_token`.
- Dynamic service group routing based on configured services (no longer hard-coded to `svc1`–`svc4`).
- Configurable `forward.verify_ssl` and `tunnel.bind_all` options, plus `--log-dir` CLI option.
- Toggle (enable/pause) action button directly on server cards in the Web Dashboard.
- Open-source project scaffolding: MIT `LICENSE`, `CONTRIBUTING.md`, `SECURITY.md`, example configs, Dockerfile, docker-compose, and GitHub Actions CI.

### Changed
- Unified package and CLI naming to `autodl-monitor` (`proxy.cli:main`).
- Default bind host changed from `0.0.0.0` to `127.0.0.1` for safer out-of-the-box local usage.
- SSH tunnels bind to `127.0.0.1` by default instead of `-g` (all interfaces).
- Periodic request metric persistence offloaded off the asyncio event loop.

### Fixed
- Excluded `ssh_password` from public API responses (`/_proxy/status`, `/_proxy/backends`, etc.).
- Escaped dynamic strings in 503 HTML fallback and hardened inline event handlers in Web Dashboard against XSS.
- Validated port ranges (`1–65535`) and SSH host/user/remote_host inputs to prevent SSH argument injection.
- Fixed wheel packaging so `autodl-monitor` entry point works cleanly after installation.
- Avoided retrying the same failed node during root HTTP forwarder retries and added `X-Proxy-Request-Id` header.

## [0.1.0] - 2026-12-31

### Added
- Initial release with Round-Robin HTTP load balancing, 10s health probing & auto-recovery, AutoSSH tunnel supervisor, SSH-based AutoDL GPU monitoring & idle detection, and Web Dashboard.
