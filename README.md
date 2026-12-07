# ghosthand-mcp

轻量级、基于 `stdio` 传输的 **AsyncSSH MCP Server**，供 AI Agent 开发与运维远端 Linux 主机。

- **远端零 Agent 安装**：通过标准 `sshd` 的 `exec` 通道和 SFTP 子系统访问 Linux 主机。
- **单连接多路复用**：本地仅建立一条加密长连接并维护常驻 SFTP 通道，所有命令通过独立非交互 `exec` 通道并发执行。
- **并发与断线恢复**：使用 `asyncio.Semaphore`（默认 4）限制并发 `exec` 通道数，使用 `asyncio.Lock` 保护建连与断线关闭，默认开启 30 秒 SSH keepalive；只读工具在传输断线时自动重连一次。
- **安全基线**：严格主机公钥校验（`SSH_KNOWN_HOSTS`，默认 `~/.ssh/known_hosts`）、显式禁用 `agent_forwarding` 与 `x11_forwarding`、对工具的路径参数执行服务端 `realpath` 校验，写入时使用 `lstat` 拒绝覆盖符号链接。

---

## 架构概览

```text
Local AI Client (Codex / Claude / Cursor / Antigravity)
   │  stdio (JSON-RPC)
   ▼
server.py → ghosthand.mcp_server (FastMCP) → ghosthand.project (SSHProject)
   │  Single AsyncSSH Encrypted Connection (keepalive=30s)
   ├──► Persistent SFTP Channel  ──► ssh_ls / ssh_read_file / ssh_write_file / ssh_patch_file
   └──► Semaphore(4) Exec Pool   ──► ssh_exec / ssh_search (rg -> git grep)
   ▼
Remote Linux sshd (exec as SSH_USER)
```

---

## 安装与环境准备

远端非交互 SSH 环境需要支持 POSIX shell 命令和 util-linux 的 `setsid --wait`。超时清理使用 `ps -eo pgid=,stat=`、`awk` 和支持小数秒的 `sleep`。搜索需要 `rg` 或 Git，其中 `rg` 搜索子路径还需支持 NUL 分隔符的 `awk` 和 `xargs -0 -r`。

运行 MCP 服务的环境需要 Python 3.10+。以下是在项目根目录安装的 Windows PowerShell 示例。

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
| `SSH_PASSWORD` | 否 | - | 仅用于 SSH 登录认证，不会传给远端 sudo |
| `SSH_KEEPALIVE_INTERVAL` | 否 | `30` | SSH keepalive 心跳间隔（秒） |
| `SSH_MAX_CONCURRENT_EXEC` | 否 | `4` | 最大并发 `exec` 通道数 |
| `SSH_MAX_OUTPUT_CHARS` | 否 | `20000` | `ssh_exec` 各输出流预览和 `ssh_read_file` 正文的字符数上限。`ssh_output` 每页还受 8,000 字符限制 |
| `SSH_TARGET_NAME` | 否 | `user@host:port` | 回显在响应与错误详情中的目标别名 |
| `SSH_MCP_COMPAT_FULL_CONTENT` | 否 | `false` | 设为 `true`/`1` 时在 `content` 文本中也保留完整 JSON（默认 `content` 仅给简短摘要，`structuredContent` 保留完整结果） |
| `SSH_MCP_LOG_LEVEL` | 否 | `INFO` | 服务日志写入 `stderr`。默认隐藏 AsyncSSH 命令详情。启用 `DEBUG` 会记录完整命令及搜索词 |
| `SSH_MCP_ENABLE_SUDO` | 否 | 关闭 | 在可信 MCP 客户端的服务进程环境设为 `1` 并重启，才会注册 `ssh_sudo_exec`。项目 dotenv 无法启用它 |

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

推荐在目标项目根目录创建 `.ghosthand.env`（避免与项目自身的 `.env` 冲突），也可直接复用 `.env`。下例中的 `SSH_KNOWN_HOSTS` 使用 Windows 路径，请按 MCP 服务进程的运行环境填写。

```dotenv
SSH_HOST=dev.example.com
SSH_USER=developer
REMOTE_PROJECT_ROOT=/srv/project
SSH_KNOWN_HOSTS=C:/Users/Developer/.ssh/known_hosts
```

> 安全提示：`.ghosthand.env` 与 `.env` 可能包含主机地址、用户名、私钥路径或口令等凭据，请务必将它们加入目标项目的 `.gitignore`（本仓库已忽略这两个文件名）。

---

## 默认暴露的 7 个 MCP 工具

1. **`ssh_exec(command, cwd=".", timeout=30)`**
   - `cwd` 必须解析到 `REMOTE_PROJECT_ROOT` 内，只决定 shell 的起始目录。命令能访问哪些路径由远端账号权限决定。命令通过独立进程组（`setsid`）非交互执行。超时后经同一 SSH 长连接向原进程组发送 `TERM`，必要时发送 `KILL`，并检查组内是否仍有活动进程。
   - MCP 客户端取消调用时，服务通过同一 SSH 连接尝试终止已启动的进程组。连接中断或终止通道不可用时，远端进程可能继续运行。
   - 返回 `exit_code`、`stdout`、`stderr`、`stdout_truncated`、`stderr_truncated`、`duration_ms`、`timed_out` 和 `process_state`（`exited` / `terminated` / `still_running` / `unknown`）。超时响应附带 `error_code: "TIMEOUT"` 及已捕获的 `stdout`/`stderr`。
   - `stdout` 和 `stderr` 分别限制字符数（默认每流 20,000），超长时保留开头约 40% 与结尾约 60%，中间提示省略字符数，并返回 `output_id`。预览与分页共用脱敏后的输出，识别带标准 `BEGIN … PRIVATE KEY` 或 `BEGIN PGP PRIVATE KEY BLOCK` 标记的私钥内容。
   - `ssh_exec` 与 `ssh_sudo_exec` 对两路输出使用相同规则，包括超时返回的部分输出。除私钥块外，识别 `AWS_SECRET_ACCESS_KEY`、`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GITHUB_TOKEN` 及以独立字段或下划线分段结尾的 `PASSWORD`、`SECRET`、`SECRET_KEY` 赋值。规则忽略大小写，保留字段名和 `=` 或 `:`，将该行余下内容替换为 `[REDACTED]`。`Bearer ` 后也按此方式遮盖。无标记的令牌和跨行凭据值不在这些单行规则的覆盖范围内。
2. **`ssh_output(output_id, stream="stdout", offset=0, length=8000)`**
   - 按输出流读取 `ssh_exec` 的缓存。`offset` 从 0 开始，单位为脱敏后的字符。每页返回 `content`、`next_offset`、`cached_chars` 和 `total_chars`。用 `next_offset` 继续取回，为 `null` 时表示缓存已读完。
   - 每个流缓存前 200,000 字符。`cached_chars` 小于 `total_chars` 时，超出部分不可分页取回，原命令预览仍保留尾部。服务进程内最多保留最近 8 次有截断的命令结果，重启后 ID 失效。
3. **`ssh_search(pattern, sub_path=".", max_results=50, include_hidden=False)`**
   - 按字面量搜索。优先使用 `rg`，缺少时使用 `git grep`。默认跳过隐藏文件和目录，并遵循 `.gitignore` 规则；`include_hidden=True` 允许搜索隐藏文件与目录（仍遵循忽略规则）。无匹配时返回 `exit_code=1` 和空的 `matches`。
   - `matches` 为结构化对象列表 `[{"path", "line", "text"}]`，其中 `path` 为相对于 `REMOTE_PROJECT_ROOT` 的 POSIX 路径（文件名含冒号也能准确解析），可直接传给 `ssh_read_file`。
4. **`ssh_ls(rel_path=".", max_entries=100)`**
   - 通过 SFTP 列出目录的直接子项，包含隐藏项。每项包含项目相对 `path`、`type`（`file`、`directory`、`symlink` 或 `other`）和服务端提供的 `size`（字节数或 `null`）。符号链接条目按链接报告。
   - `max_entries` 允许 1–500，超过上限时返回 `truncated=true`。普通文件的 `path` 可传给 `ssh_read_file`。
   - `skipped_entries` 统计扫描过程中遇到的无法作为项目路径使用的条目，例如非 UTF-8 文件名或含反斜杠的文件名。该计数独立于 `truncated`。
5. **`ssh_read_file(rel_path, start_line=1, end_line=200)`**
   - 校验路径后，通过 SFTP 分块扫描全文件，返回原始字节的 `sha256`、全文件行数 `total_lines` 和从 1 开始的闭区间内的正文 `content`。保留 LF、CRLF、CR，非法 UTF-8 以替换字符显示。
   - 正文超过 `SSH_MAX_OUTPUT_CHARS` 时仅返回解码后的前缀，并设 `content_truncated=true`。换行符计入上限，因此正文可能在行中或 CRLF 之间结束。恰好达到上限或所选范围为空时，该字段为 `false`。
6. **`ssh_write_file(rel_path, content, expected_sha256=None, create_only=False)`**
   - 写入前可选比对 `expected_sha256` 防止并发覆盖（服务内串行化写入校验）。
   - `create_only=True` 仅在目标不存在时创建（与 `expected_sha256` 互斥），优先通过 SFTP 硬链接原子发布（不支持时回退 `rename`），并发创建同一路径仅一个请求成功。
   - 自动按需创建项目内缺失的父目录，先写入同目录 `0o600` 临时文件并尽量保留原文件权限，再原子替换目标文件。

7. **`ssh_patch_file(rel_path, edits, expected_sha256)`**
   - 仅编辑已有的普通 UTF-8 文件。传入读取时的原始字节哈希和非空数组，例如 `[{"old_text":"port=80","new_text":"port=443"}]`。每项仅含这两个字符串字段，非空的 `old_text` 必须在上一步结果中恰好匹配一次。任一步失败均不发布。
   - 精确匹配包含换行的文本，保留 BOM 和未编辑部分的原始换行。与整文件写入共用实例写锁、临时文件和原子替换。返回新 `sha256` 和零上下文 Unified Diff 预览 `diff`，超过 `SSH_MAX_OUTPUT_CHARS` 时截断并设 `diff_truncated=true`。

工具均回显 `request_id` 和 `target`，并按工具回显解析后的 `cwd`、`path` 或 `output_id`。默认在 `structuredContent` 返回完整结构化结果、在 `content` 返回简短摘要（设 `SSH_MCP_COMPAT_FULL_CONTENT=1` 可在 `content` 保留完整 JSON）。

错误返回结构化字段 `error_code`、`message` 和 `details`：

| 错误码 | 含义 |
| --- | --- |
| `INVALID_ARGUMENT` | 参数格式、取值或组合无效 |
| `PATH_OUTSIDE_ROOT` | 路径超出项目根目录 |
| `PATH_NOT_FOUND` | 所需文件或目录不存在 |
| `OUTPUT_NOT_FOUND` | 输出 ID 无效或缓存已淘汰 |
| `CONFIG_MISSING` / `CONFIG_INVALID` | SSH 配置缺失或无效 |
| `CONNECTION_FAILED` / `AUTH_FAILED` / `HOST_KEY_FAILED` | SSH 连接、认证或主机密钥校验失败 |
| `SHA256_CONFLICT` | 文件已变化或不存在，`details.current_sha256` 为当前哈希（不存在时为 `null`） |
| `TARGET_EXISTS` | `create_only=True` 时目标已存在 |
| `PATCH_MATCH_FAILED` | 某一项编辑匹配零次或多次，整批修改未写入 |
| `TIMEOUT` | SSH 操作超时 |
| `ATOMIC_UNSUPPORTED` | 服务端不支持所需的原子写入操作 |
| `EXEC_START_FAILED` | 无法启动隔离的远端进程组 |
| `SEARCH_BACKEND_MISSING` | 远端找不到 `rg` 和 Git，请安装其中之一并确保非交互 SSH 会话能从 `PATH` 找到它 |
| `PERMISSION_DENIED` / `IO_ERROR` | 远端文件访问被拒绝或发生 I/O 错误 |

---

## 普通 SSH 账号如何使用 sudo

- **固定的无人值守操作**由管理员在远端为实际 `SSH_USER` 精确配置 `NOPASSWD`，Agent 用 `ssh_exec` 调用 `sudo -n` 执行。
- **需要输入密码的临时操作**可启用下面的逐次确认工具。请勿把密码写进命令、聊天或项目配置。

### 在 Windows 桌面确认一次 root 命令

在 MCP 客户端启动服务的环境中加入 `SSH_MCP_ENABLE_SUDO=1` 并重启。启用此工具时，MCP 服务进程须运行在有交互桌面的 Windows 上，其 Python 环境须包含 tkinter。Agent 调用 `ssh_sudo_exec` 时提交完整参数数组，首项为绝对可执行路径。例如：

```json
{"argv":["/usr/bin/id","-u"],"cwd":".","timeout":30}
```

本机窗口显示 SSH 主机、端口、登录账号、目标身份、解析后的工作目录、逐项参数及执行超时。请逐项核对，尤其是脚本、可变文件和显式的 `/bin/bash -c` 内容。输入 sudo 密码并点击批准后，Agent 自动拿回 `stdout`、`stderr`、`exit_code` 和执行状态。密码仅在该次调用的进程内存和管道中处理，接受 1–127 个 UTF-8 字节，禁止 NUL 和换行。取消返回 `APPROVAL_CANCELLED`，等待超过 120 秒返回 `APPROVAL_TIMEOUT`，桌面或 tkinter 不可用返回 `APPROVAL_UNAVAILABLE`。每个服务进程同时只接受一项 sudo 请求，其他 sudo 请求返回 `SUDO_BUSY`。普通执行槽可继续工作。

远端使用同一次 `/usr/bin/sudo -k -S` 调用，忽略已有票据且不更新票据。客户端仅在固定 sudo 的首个提示完整匹配本次随机标记时发送一次密码。固定的 `/bin/dash` 入口到达后须另行收到本次放行标记，才会把标准输入接到 `/dev/null` 并执行已确认的 argv。NOPASSWD 路径直接放行，窗口中输入的密码不会发送。错误密码、重复或不同的认证提示均不重试。

**适用环境。** 已在 Ubuntu 22.04、sudo 1.9.9、普通 SSH 账号和单密码 `pam_unix` 配置下验证，测试配置为 !use_pty，并启用 sudo 输入输出审计。需要安静的非 PTY SSH 会话、固定的系统 sudo/dash、无首次宣讲，且 PAM 使用指定的 sudo 密码提示。需要 MFA、交互式终端、其他身份密码或不同提示的环境不在支持范围内。sudoers 实际授权和审计的入口是固定的 dash 命令，仅适用于原本有通用 root 管理权限的账号。限定命令的 sudoers 规则继续使用下方的精确授权示例；请勿为启用本功能而放宽规则。

**信任边界。** 窗口是 MCP stdio 以外的本机进程。请使用可信的客户端、代码安装目录、Windows 账号和桌面，以及经主机密钥校验的可信远端及其登录环境、sudo、PAM 和审计配置。同一 Windows 用户下可操纵桌面或检查进程的程序、远端管理员和受控系统组件都在信任边界内。审阅绑定的是 argv 和路径，执行期间的文件内容仍受远端权限控制。

放行前失败会标记 `process_state=not_started`。认证或协议失败返回 `SUDO_NOT_STARTED` 和可用的 sudo 诊断。放行后超时或断线会关闭通道，远端状态可能为 `unknown`。客户端取消时也会关闭通道，远端命令可能继续运行。请先核对远端状态再决定是否重新批准。

### 示例：允许 Agent 安装 ripgrep（Debian / Ubuntu）

**管理员一次性配置。** 在可信的 root 终端操作。先确认系统只使用管理员信任的签名包源，索引已更新，`apt-cache policy ripgrep` 的候选版本来自预期仓库。APT / dpkg 的配置、钩子、密钥和包缓存均须由管理员控制。

用 `namei -l /usr/local/sbin` 检查目录链，确认从 `/` 到 `sbin` 的每一级目录均由 root 所有，实际 SSH 账号对各级目录均无写权限（含 ACL）。确认以下新文件名尚未占用，再创建固定入口。脚本在 `/` 下用干净的环境调用系统包管理器，只接受无参数调用。

```sh
/usr/bin/install -o root -g root -m 0755 /dev/stdin /usr/local/sbin/ghosthand-install-ripgrep <<'SH'
#!/bin/sh
set -eu
[ "$#" -eq 0 ] || exit 2
cd /
umask 022
exec /usr/bin/env -i HOME=/root PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    DEBIAN_FRONTEND=noninteractive /usr/bin/apt-get -y --no-install-recommends --no-remove install ripgrep </dev/null
SH
```

用 `visudo -f /etc/sudoers.d/ghosthand-ripgrep` 加入下面一行。**先把测试账号占位名 `gh_demo` 替换为实际配置的普通 `SSH_USER`**。行末的 `""` 将授权限定为零个参数，省略它会放宽授权。[sudoers 参数匹配规则](https://manpages.debian.org/bookworm/sudo/sudoers.5.en.html#Exceptions_to_wildcard_rules)

```sudoers
gh_demo ALL=(root) NOPASSWD: NOSETENV: /usr/local/sbin/ghosthand-install-ripgrep ""
```

保存后运行 `visudo -c` 检查完整配置，再运行 `sudo -l -U gh_demo`（同样替换账号）核对包括组授权在内的生效规则。该账号应仅获准以上入口，不能获准直接运行包管理器、shell 或可写脚本。

**Agent 执行和读回。** 向现有 `ssh_exec` 传入以下参数。`sudo -n` 在需要密码时直接以非零状态退出。检查 `structuredContent` 中的 `timed_out`、`exit_code` 和 `stderr`。

```json
{"command":"/usr/bin/sudo -n -- /usr/local/sbin/ghosthand-install-ripgrep","timeout":300}
```

安装正常退出（`exit_code=0`）后，以普通账号再次调用 `ssh_exec`，确认输出包含 ripgrep 版本。

```json
{"command":"/usr/bin/rg --version"}
```

**超时、取消或断线后先核对状态。** 暂停重试。`process_state` 的清理结果只覆盖原进程组。返回 `terminated` 后，sudo 派生的组外进程仍可能运行，安装也可能已经部分或全部生效。恢复连接后，请管理员用 `lslocks` 检查 apt/dpkg 锁的实际持有者。待包管理操作结束，查询 `dpkg-query -W -f='${Status} ${Version}\n' ripgrep` 并读回 `/usr/bin/rg --version`，再决定是否需要处理或重试。

---

## 客户端即用配置

以下配置使用 Windows 路径示例。请按 MCP 服务进程的运行环境填写 `command`、`args` 和 `SSH_KNOWN_HOSTS`，并将 SSH 主机、用户和 `REMOTE_PROJECT_ROOT` 替换为实际值。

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
.\.venv\Scripts\python.exe -m compileall -q server.py ghosthand tests
.\.venv\Scripts\python.exe -c "import asyncssh, server; from mcp.server.fastmcp import FastMCP"
.\.venv\Scripts\python.exe -m pytest -q
```

要包含真实 sudo/PAM 与 SSH 的隔离测试，在有 `sudo`、`sshd`、`openssl`、`nc` 和 `unshare` 的本地 Ubuntu 22.04 WSL 发行版上，先设置 `$env:GHOSTHAND_SUDO_TEST_WSL='Ubuntu-22.04'`。测试在独立网络、挂载和 PID 命名空间中的临时 chroot 创建测试账号及密钥，仅绑定命名空间内的回环接口。

## 许可证

[MIT License](LICENSE)
