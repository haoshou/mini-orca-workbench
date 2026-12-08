# Mini-Orca Workbench

A zero-dependency, local-only agent workbench: ACP conversations, multiple shell sessions, and grouped Homelab shortcuts. Python uses only the standard library (Python 3.9+); the UI is one self-contained HTML/CSS/JavaScript page.

## Files

- `server.py` — loopback-only HTTP server, REST API, and SSE event stream.
- `acp_client.py` — thread-safe ACP process/session manager.
- `check_acp.py` — standalone ACP handshake and prompt diagnostic CLI.
- `mock_acp_agent.py` — offline ACP agent for a safe end-to-end demo.
- `terminal_manager.py` — independent terminals and output buffers.
- `shortcuts.json` — editable grouped shortcut cards.
- `web/index.html` — complete browser UI; no external assets.
- `tests/test_workbench.py` — standard-library unittest coverage.

## One-minute ACP check

Run this from the project directory with an ACP-compatible agent available:

```sh
python3 check_acp.py --cmd "your-agent acp" --cwd . --prompt "Reply with ACP_OK" --timeout 20
```

Windows Command Prompt or PowerShell:

```powershell
python check_acp.py --cmd "your-agent acp" --cwd . --prompt "Reply with ACP_OK" --timeout 20
```

The checker prints the initialize fields, session ID, streamed message chunks, final stop reason, and a diagnostic category on failure. To try the offline mock:

```sh
python3 check_acp.py --cmd "python3 mock_acp_agent.py"
```

```powershell
python check_acp.py --cmd "python mock_acp_agent.py"
```

The mock requests a permission decision. The standalone checker defaults to allow-once; choose `--permission-choice reject` to test rejection.

## Start the workbench

macOS / Linux:

```sh
python3 server.py
```

Windows:

```powershell
python server.py
```

The server binds exclusively to `127.0.0.1`, chooses port `18765` by default, generates a fresh access token, and prints the complete one-time URL. Open that URL in a browser. Use `python3 server.py --port 0` (or `python server.py --port 0`) to request an available ephemeral port. Press Ctrl+C to stop the server and its child processes.

## Customize shortcuts

Edit `shortcuts.json` and use the “Reload” button. Each entry has `id`, `group`, `title`, `desc`, `command`, optional `windows_command`, `target` (`new_terminal` or `active_terminal`), and `danger`. Commands marked dangerous always display a confirmation dialog. The included examples are read-only or dry-run demonstrations; review any command you add before using it.

## Security boundary

This is a local development tool, not an internet-facing service. The server refuses non-loopback binds, checks the Host and same-origin policy, and requires the startup token on the UI and all API routes. Keep the tokenized URL private. ACP agents and terminals run as local child processes with the permissions of the current user; approving an agent request can authorize that agent's requested operation. Do not expose the port through a proxy or tunnel.

---

# 中文说明

Mini-Orca Workbench 是一个零第三方依赖的本地工作台：支持 ACP 对话、多个独立终端与分组快捷卡片。Python 仅使用标准库（Python 3.9+），前端是自包含单页 HTML/CSS/JavaScript。

## 目录说明

核心文件包括 `server.py`（本机 HTTP/SSE 服务）、`acp_client.py`（ACP 子进程与会话）、`check_acp.py`（独立握手校验）、`mock_acp_agent.py`（离线模拟 Agent）、`terminal_manager.py`（终端会话）、`shortcuts.json`（快捷卡片配置）、`web/index.html`（完整界面）和 `tests/test_workbench.py`（标准库测试）。

## 一分钟校验 ACP

在项目目录运行 `python3 check_acp.py --cmd "your-agent acp" --cwd . --prompt "Reply with ACP_OK" --timeout 20`。Windows 可运行 `python check_acp.py --cmd "your-agent acp" --cwd . --prompt "Reply with ACP_OK" --timeout 20`。将 `your-agent acp` 替换为本机 ACP Agent 命令。使用 `python3 check_acp.py --cmd "python3 mock_acp_agent.py"` 可在不联网的情况下试跑完整握手和权限审批。

## macOS 与 Windows 启动

macOS/Linux：`python3 server.py`。Windows PowerShell 或 cmd：`python server.py`。启动时会打印带随机访问 Token 的本机地址；在浏览器打开它即可。按 Ctrl+C 会关闭服务并清理子进程。使用 `--port 0` 可由系统分配空闲端口。

## 自定义快捷卡片

直接编辑 `shortcuts.json`，再点击“重载”。卡片支持分组、命令、可选 Windows 命令、目标终端以及 `danger` 标记。高危卡片会在执行前显示命令并要求二次确认；内置示例为只读检查或不会产生破坏的 dry-run。

## 安全边界

服务只绑定 `127.0.0.1`，校验 Host、同源 Origin 和随机 Token。不要分享带 Token 的访问链接，不要通过反向代理或隧道暴露服务。ACP Agent 与终端子进程继承当前用户权限；批准 Agent 权限请求前请核对操作内容。
