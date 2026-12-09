"""Open the real sudo approval window with a sample command and no SSH connection."""

# Usage:
#   默认预览（跟随系统浅色/深色主题）:
#     .venv\Scripts\python.exe scripts\preview_sudo_prompt.py
#   预览深色 / 浅色主题与长命令滚动:
#     .venv\Scripts\python.exe scripts\preview_sudo_prompt.py --theme dark --long
#     .venv\Scripts\python.exe scripts\preview_sudo_prompt.py --theme light

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--long", action="store_true", help="show a long command")
    parser.add_argument(
        "--theme", choices=("dark", "light"), help="override the Windows app theme"
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=45,
        metavar="SECONDS",
        help="sample command execution timeout (default: 45)",
    )
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")

    argv = [
        "/usr/bin/journalctl",
        "--no-pager",
        "--lines=80",
        "--unit=ghosthand.service",
    ]
    if args.long:
        argv.extend(
            [
                "--since",
                "2026-12-09 09:00:00",
                "--until",
                "2026-12-09 18:00:00",
                "--output",
                "short-iso-precise",
                "--grep",
                r"job 'daily export'|worker [0-9]+",
            ]
        )
        argv.extend(
            f"_SYSTEMD_UNIT=ghosthand-worker@{index}.service" for index in range(1, 13)
        )
    payload = {
        "host": "build-02.example.net",
        "port": 2222,
        "user": "deploy",
        "run_as": "root",
        "cwd": "/srv/ghosthand/releases/current",
        "argv": argv,
        "timeout_seconds": args.timeout,
    }
    env = os.environ.copy()
    if args.theme:
        env["GHOSTHAND_PROMPT_THEME"] = args.theme
    script = Path(__file__).resolve().parents[1] / "ghosthand" / "sudo_prompt.py"
    result = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=script.parent,
        env=env,
        input=json.dumps(payload, ensure_ascii=True).encode("ascii"),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    if result.returncode == 0:
        print(f"Approved ({len(result.stdout)} password bytes).")
    elif result.returncode == 4:
        print("Cancelled.")
    elif result.returncode == 3:
        print("Timed out.")
    else:
        print(f"Prompt unavailable (exit {result.returncode}).")
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
