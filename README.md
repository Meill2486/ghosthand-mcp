# ghosthand-mcp

轻量级、基于 `stdio` 传输的 **AsyncSSH MCP Server**，专为 **Windows 本地 AI Agent 开发与运维 Linux 远端主机**设计。

- **远端零 Agent 安装**：无需在远端安装 Codex、VS Code Server 或任何重型 Agent，仅依赖标准 `sshd`（`exec` 通道 + `SFTP` 子系统）。
- **单连接多路复用**：本地仅建立一条加密长连接并维护常驻 SFTP 通道，所有命令通过独立非交互 `exec` 通道并发执行，绕过 Windows `Win32-OpenSSH` 不支持 `ControlMaster` 的痛点。
- **并发与断线恢复**：使用 `asyncio.Semaphore`（默认 4）限制并发 `exec` 通道数，使用 `asyncio.Lock` 保护建连与断线关闭，默认开启 30 秒 SSH keepalive；只读工具在传输断线时自动重连一次。
- **安全基线**：严格主机公钥校验（`SSH_KNOWN_HOSTS`，默认 `~/.ssh/known_hosts`）、显式禁用 `agent_forwarding` 与 `x11_forwarding`、服务端 `realpath` 校验防止路径与符号链接越界，写入时使用 `lstat` 拒绝覆盖符号链接。

---

## 架构概览

```text
Windows Local AI Client (Codex / Claude / Cursor / Antigravity)
   │  stdio (JSON-RPC)
   ▼
server.py (FastMCP + SSHProject)
   │  Single AsyncSSH Encrypted Connection (keepalive=30s)
   ├──► Persistent SFTP Channel  ──► ssh_read_file / ssh_write_file (SHA-256 + atomic rename)
   └──► Semaphore(4) Exec Pool   ──► ssh_exec / ssh_search (rg -> git grep -> grep)
   ▼
Remote Linux sshd (scoped to REMOTE_PROJECT_ROOT)
```

---

## 安装与环境准备

前置要求：Windows 本地 Python 3.10+。在项目根目录用 PowerShell 执行：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
# 如需运行本地测试，改用：
# .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

---

## 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SSH_HOST` | 是 | - | 远端 Linux 主机名或 IP |
| `SSH_USER` | 是 | - | 远端 SSH 登录用户名 |
| `REMOTE_PROJECT_ROOT` | 是 | - | 远端项目根目录（必须为 POSIX 绝对路径，如 `/srv/project`） |
| `SSH_PORT` | 否 | `22` | SSH 端口（1-65535） |
| `SSH_KNOWN_HOSTS` | 否 | `~/.ssh/known_hosts` | OpenSSH 格式已知主机公钥文件（严格校验，自定义端口使用 `[host]:port`） |
| `SSH_KEY_PATH` | 否 | - | 本机私钥路径；省略时使用 AsyncSSH 默认密钥发现与本机 SSH agent |
| `SSH_KEY_PASSPHRASE` | 否 | - | 私钥口令 |
| `SSH_PASSWORD` | 否 | - | 密码认证（仅在不方便使用私钥时使用） |
| `SSH_KEEPALIVE_INTERVAL` | 否 | `30` | SSH keepalive 心跳间隔（秒） |
| `SSH_MAX_CONCURRENT_EXEC` | 否 | `4` | 最大并发 `exec` 通道数 |
| `SSH_MAX_OUTPUT_CHARS` | 否 | `20000` | `ssh_exec` 单流（stdout / stderr）最大输出字符数 |
| `SSH_MCP_LOG_LEVEL` | 否 | `INFO` | 服务启动时从进程环境读取的日志级别（输出至 `stderr`，不污染 `stdio`） |

> 提示：首次连接前，请先确认远端主机公钥已写入 `known_hosts`（例如 `ssh-keyscan -H <host> >> ~/.ssh/known_hosts`）。

### 按项目动态配置（`.ghosthand.env` / `.env`）

在 Orca、Codex 等支持以当前项目目录作为工作目录（`cwd`）拉起 MCP 服务的客户端中，只需全局配置一次 `ghosthand-mcp`，即可按不同本地项目目录动态读取配置：

1. **延迟校验**：MCP 服务启动时不立即校验 SSH 配置，普通本地项目目录下也能正常完成 `initialize` 与 `list_tools`；仅在首次实际调用任意 `ssh_*` 工具时才读取并校验配置，成功后缓存在当前服务进程中。
2. **配置优先级**：**非空进程环境变量 > `.ghosthand.env` > `.env`**（`.ghosthand.env` 中显式赋值为空的键会覆盖 `.env` 中的同名键；文件值按字面量读取，不做变量插值）。

推荐在目标项目根目录创建 `.ghosthand.env`（避免与项目自身的 `.env` 冲突），也可直接复用 `.env`：

```dotenv
SSH_HOST=dev.example.com
SSH_USER=developer
REMOTE_PROJECT_ROOT=/srv/project
SSH_KNOWN_HOSTS=C:/Users/Developer/.ssh/known_hosts
```

> 安全提示：`.ghosthand.env` 与 `.env` 可能包含主机地址、用户名、私钥路径或口令等凭据，请务必将它们加入目标项目的 `.gitignore`（本仓库已忽略这两个文件名）。

---

## 暴露的 4 个 MCP 工具

1. **`ssh_exec(command, cwd=".", timeout=30)`**
   - 在 `REMOTE_PROJECT_ROOT` 下的相对路径 `cwd` 中执行非交互命令。
   - 分别捕获 `stdout` / `stderr` 并流式限制最大字符数（默认 20,000），返回 `exit_code`、`stdout`、`stderr`、`stdout_truncated`、`stderr_truncated`、`duration_ms`、`timed_out`。
2. **`ssh_search(pattern, sub_path=".", max_results=50)`**
   - 本地使用 `shlex.quote` 严格转义字面量搜索词与路径。
   - 远端优先调用 `rg -n -H -F`，若无 `rg` 则自动回退到 `git grep --no-color -n -F`，再回退到 `grep -rnHIF`。
3. **`ssh_read_file(rel_path, start_line=1, end_line=200)`**
   - 校验路径不越界后，通过常驻 SFTP 通道读取 1-based 闭区间行范围，并返回完整文件原始字节的 `sha256` 与 `total_lines`。
4. **`ssh_write_file(rel_path, content, expected_sha256=None)`**
   - 写入前可选比对 `expected_sha256` 防止并发覆盖（服务内串行化写入校验）。
   - 自动按需创建项目内缺失的父目录，先写入同目录 `0o600` 临时文件并尽量保留原文件权限，再调用 `sftp.posix_rename()` 原子替换（服务端不支持 `posix-rename@openssh.com` 时通过临时备份安全回退）。

---

## 客户端即用配置

将示例中的项目路径、SSH 主机、用户和 `REMOTE_PROJECT_ROOT` 替换为实际值：

### 1. 标准 MCP 客户端（`mcpServers` JSON）

```json
{
  "mcpServers": {
    "ghosthand-mcp": {
      "command": "D:/ghosthand-mcp/.venv/Scripts/python.exe",
      "args": ["D:/ghosthand-mcp/server.py"],
      "env": {
        "SSH_HOST": "dev.example.com",
        "SSH_USER": "developer",
        "SSH_KNOWN_HOSTS": "C:/Users/Developer/.ssh/known_hosts",
        "REMOTE_PROJECT_ROOT": "/srv/project"
      }
    }
  }
}
```

### 2. Codex CLI（`~/.codex/config.toml`）

```toml
[mcp_servers.ghosthand_mcp]
command = "D:/ghosthand-mcp/.venv/Scripts/python.exe"
args = ["D:/ghosthand-mcp/server.py"]

[mcp_servers.ghosthand_mcp.env]
SSH_HOST = "dev.example.com"
SSH_USER = "developer"
SSH_KNOWN_HOSTS = "C:/Users/Developer/.ssh/known_hosts"
REMOTE_PROJECT_ROOT = "/srv/project"
```

---

## 本地校验与测试

```powershell
.\.venv\Scripts\python.exe -m compileall -q server.py tests
.\.venv\Scripts\python.exe -c "import asyncssh, server; from mcp.server.fastmcp import FastMCP"
.\.venv\Scripts\python.exe -m pytest -q
```
