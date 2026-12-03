# ghosthand-mcp

轻量级、基于 `stdio` 传输的 **AsyncSSH MCP Server**，专为 **Windows 本地 AI Agent 开发与运维 Linux 远端主机**设计。

- **远端零 Agent 安装**：通过标准 `sshd` 的 `exec` 通道和 SFTP 子系统访问 Linux 主机。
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
   └──► Semaphore(4) Exec Pool   ──► ssh_exec / ssh_search (rg -> git grep)
   ▼
Remote Linux sshd (scoped to REMOTE_PROJECT_ROOT)
```

---

## 安装与环境准备

远端非交互 SSH 环境需要支持 POSIX shell 命令和 util-linux 的 `setsid --wait`。超时清理使用 `ps -eo pgid=,stat=`、`awk` 和支持小数秒的 `sleep`。搜索需要 `rg` 或 Git，其中 `rg` 搜索子路径还需支持 NUL 分隔符的 `awk` 和 `xargs -0 -r`。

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
| `SSH_MAX_OUTPUT_CHARS` | 否 | `20000` | `ssh_exec` 每个输出流（stdout / stderr）与 `ssh_read_file` 返回正文各自的字符数上限 |
| `SSH_TARGET_NAME` | 否 | `user@host:port` | 回显在响应与错误详情中的目标别名 |
| `SSH_MCP_COMPAT_FULL_CONTENT` | 否 | `false` | 设为 `true`/`1` 时在 `content` 文本中也保留完整 JSON（默认 `content` 仅给简短摘要，`structuredContent` 保留完整结果） |
| `SSH_MCP_LOG_LEVEL` | 否 | `INFO` | 服务日志写入 `stderr`。默认隐藏 AsyncSSH 命令详情。启用 `DEBUG` 会记录完整命令及搜索词 |

首次连接时，可在 Windows PowerShell 5.1 中扫描主机公钥并查看指纹（主机和端口请按实际配置替换）：

```powershell
$hostKey = ssh-keyscan -H -p 22 -t ed25519 dev.example.com
$hostKey | ssh-keygen -lf -
```

通过可信渠道与管理员核对指纹。一致后，在同一个 PowerShell 会话中追加刚核验的公钥。已有的 `known_hosts` 应为 ASCII 或无 BOM 的 UTF-8 文件。

```powershell
New-Item -ItemType Directory -Force "$HOME/.ssh" | Out-Null
$hostKey | Out-File -FilePath "$HOME/.ssh/known_hosts" -Append -Encoding ascii
```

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
   - 在 `REMOTE_PROJECT_ROOT` 下的相对路径 `cwd` 中以独立进程组（`setsid`）执行非交互命令。超时后经同一 SSH 长连接向整组发送 `TERM`，必要时发送 `KILL`，并检查组内是否仍有活动进程。
   - MCP 客户端取消调用时，服务通过同一 SSH 连接尝试终止已启动的进程组。连接中断或终止通道不可用时，远端进程可能继续运行。
   - 返回 `exit_code`、`stdout`、`stderr`、`stdout_truncated`、`stderr_truncated`、`duration_ms`、`timed_out` 和 `process_state`（`exited` / `terminated` / `still_running` / `unknown`）。超时响应附带 `error_code: "TIMEOUT"` 及已捕获的 `stdout`/`stderr`。
   - `stdout` 和 `stderr` 分别限制字符数（默认每流 20,000），超长时保留开头约 40% 与结尾约 60%，中间提示省略字符数。
2. **`ssh_search(pattern, sub_path=".", max_results=50, include_hidden=False)`**
   - 按字面量搜索。优先使用 `rg`，缺少时使用 `git grep`。默认跳过隐藏文件和目录，并遵循 `.gitignore` 规则；`include_hidden=True` 允许搜索隐藏文件与目录（仍遵循忽略规则）。无匹配时返回 `exit_code=1` 和空的 `matches`。
   - `matches` 为结构化对象列表 `[{"path", "line", "text"}]`，其中 `path` 为相对于 `REMOTE_PROJECT_ROOT` 的 POSIX 路径（文件名含冒号也能准确解析），可直接传给 `ssh_read_file`。
3. **`ssh_read_file(rel_path, start_line=1, end_line=200)`**
   - 校验路径后，通过 SFTP 分块扫描全文件，返回原始字节的 `sha256`、全文件行数 `total_lines` 和从 1 开始的闭区间内的正文 `content`。保留 LF、CRLF、CR，非法 UTF-8 以替换字符显示。
   - 正文超过 `SSH_MAX_OUTPUT_CHARS` 时仅返回解码后的前缀，并设 `content_truncated=true`。换行符计入上限，因此正文可能在行中或 CRLF 之间结束。恰好达到上限或所选范围为空时，该字段为 `false`。
4. **`ssh_write_file(rel_path, content, expected_sha256=None, create_only=False)`**
   - 写入前可选比对 `expected_sha256` 防止并发覆盖（服务内串行化写入校验）。
   - `create_only=True` 仅在目标不存在时创建（与 `expected_sha256` 互斥），优先通过 SFTP 硬链接原子发布（不支持时回退 `rename`），并发创建同一路径仅一个请求成功。
   - 自动按需创建项目内缺失的父目录，先写入同目录 `0o600` 临时文件并尽量保留原文件权限，再原子替换目标文件。

四个工具均回显 `request_id`、`target` 以及解析后的 `cwd` / `path`；默认在 `structuredContent` 返回完整结构化结果、在 `content` 返回简短摘要（设 `SSH_MCP_COMPAT_FULL_CONTENT=1` 可在 `content` 保留完整 JSON）。

错误返回结构化字段 `error_code`、`message` 和 `details`：

| 错误码 | 含义 |
| --- | --- |
| `INVALID_ARGUMENT` | 参数格式、取值或组合无效 |
| `PATH_OUTSIDE_ROOT` | 路径超出项目根目录 |
| `PATH_NOT_FOUND` | 所需文件或目录不存在 |
| `CONFIG_MISSING` / `CONFIG_INVALID` | SSH 配置缺失或无效 |
| `CONNECTION_FAILED` / `AUTH_FAILED` / `HOST_KEY_FAILED` | SSH 连接、认证或主机密钥校验失败 |
| `SHA256_CONFLICT` | 文件已变化或不存在，`details.current_sha256` 为当前哈希（不存在时为 `null`） |
| `TARGET_EXISTS` | `create_only=True` 时目标已存在 |
| `TIMEOUT` | SSH 操作超时 |
| `ATOMIC_UNSUPPORTED` | 服务端不支持所需的原子写入操作 |
| `EXEC_START_FAILED` | 无法启动隔离的远端进程组 |
| `SEARCH_BACKEND_MISSING` | 远端找不到 `rg` 和 Git，请安装其中之一并确保非交互 SSH 会话能从 `PATH` 找到它 |
| `PERMISSION_DENIED` / `IO_ERROR` | 远端文件访问被拒绝或发生 I/O 错误 |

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

## 许可证

[MIT License](LICENSE)
