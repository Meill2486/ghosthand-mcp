"""Standalone Linux helper invoked over SSH with a single JSON request on stdin."""

from __future__ import annotations

import hashlib
import json
import os
import select
import signal
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

LOG_LIMIT = 256 * 1024


def identity(pid: int, *, live: bool = False) -> list[int] | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if live and fields[0] == b"Z":
        return None
    return [pid, int(fields[2]), int(fields[3]), int(fields[19])]


def save(directory: Path, record: dict[str, Any]) -> None:
    tmp = directory / "state.tmp"
    tmp.write_text(json.dumps(record))
    tmp.replace(directory / "state")


def inspect(directory: Path) -> dict[str, Any]:
    record = json.loads((directory / "state").read_bytes())
    if record["state"] == "running" and (
        record["boot"] != Path("/proc/sys/kernel/random/boot_id").read_text()
        or identity(record["monitor"][0], live=True) != record["monitor"]
        or identity(record["leader"][0]) != record["leader"]
    ):
        latest = json.loads((directory / "state").read_bytes())
        if latest["state"] != "running":
            return latest
        record["state"] = "lost"
    return record


def supervise(directory: Path, command: str, ready: int, job_umask: int) -> None:
    os.setsid()
    with open(os.devnull, "r+b") as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    started = time.monotonic()
    with (directory / "log").open("xb", buffering=0) as log:
        child = subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            umask=job_umask,
        )
        assert child.stdout is not None
        pipe = child.stdout.fileno()
        os.set_blocking(pipe, False)
        leader = identity(child.pid)
        assert leader and leader[:3] == [child.pid] * 3
        record: dict[str, Any] = {
            "state": "running",
            "exit_code": None,
            "started": started,
            "duration_ms": None,
            "monitor": identity(os.getpid()),
            "leader": leader,
            "boot": Path("/proc/sys/kernel/random/boot_id").read_text(),
        }
        save(directory, record)
        with suppress(BrokenPipeError):
            os.write(ready, b"1")
        os.close(ready)
        deadline = None
        escalated = False
        eof = False
        while True:
            if not eof:
                data = None
                if select.select([pipe], [], [], 0.05)[0]:
                    data = os.read(pipe, 65536)
                if data:
                    # One extra byte records overflow while bounding the raw file.
                    log.write(data[: max(0, LOG_LIMIT + 1 - log.tell())])
                eof = data == b""
            else:
                time.sleep(0.05)
            # WNOWAIT pins the group leader's PID until the last group check and signal.
            if finished := os.waitid(
                os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
            ):
                listing = subprocess.run(
                    ["/bin/ps", "-s", str(child.pid), "-o", "pgid=,stat="],
                    check=False,
                    capture_output=True,
                )
                if listing.returncode:
                    record["state"] = "lost"
                    break
                if not any(
                    pgid == str(child.pid).encode() and not state.startswith(b"Z")
                    for pgid, state in (
                        row.split() for row in listing.stdout.splitlines()
                    )
                ):
                    # Drain queued output without waiting for descendants outside the group.
                    while select.select([pipe], [], [], 0)[0]:
                        chunk = os.read(pipe, 65536)
                        if not chunk:
                            break
                        log.write(chunk[: max(0, LOG_LIMIT + 1 - log.tell())])
                        if log.tell() > LOG_LIMIT:
                            break
                    record["exit_code"] = (
                        finished.si_status
                        if finished.si_code == os.CLD_EXITED
                        else -finished.si_status
                    )
                    record["state"] = "killed" if deadline is not None else "exited"
                    break
            now = time.monotonic()
            if (deadline is None and (directory / "stop").exists()) or (
                deadline is not None and now >= deadline and not escalated
            ):
                current = inspect(directory)
                if current["state"] != "running" or current["leader"] != leader:
                    record["state"] = "lost"
                    break
                try:
                    os.killpg(
                        child.pid,
                        signal.SIGTERM if deadline is None else signal.SIGKILL,
                    )
                except ProcessLookupError:
                    continue  # Observe the group's natural exit on the next pass.
                escalated = deadline is not None
                deadline = now + 1
            if escalated and deadline is not None and now >= deadline:
                record["state"] = "lost"
                break
        record["duration_ms"] = round((time.monotonic() - started) * 1000)
        save(directory, record)


def main() -> None:
    request = json.load(sys.stdin)
    job_umask = os.umask(0o077)
    base = Path.home() / ".ghosthand-jobs"
    project = base / hashlib.sha256(os.fsencode(request["root"])).hexdigest()
    for path in (base, project):
        if request["action"] == "start":
            path.mkdir(mode=0o700, exist_ok=True)
        elif not path.exists():
            print(json.dumps({"error": "JOB_NOT_FOUND"}))
            return
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("Job store must be private")
    directory = project / request["job_id"]
    action = request["action"]
    if action == "start":
        os.chdir(request["cwd"])
        if not Path.cwd().is_relative_to(request["root"]):
            raise ValueError("cwd moved outside project")
        directory.mkdir()
        reader, writer = os.pipe()
        if os.fork() == 0:
            os.close(reader)
            try:
                supervise(directory, request["command"], writer, job_umask)
            finally:
                os._exit(0)
        os.close(writer)
        if not os.read(reader, 1):
            raise RuntimeError("Job monitor did not initialize")
        os.close(reader)
    elif not (directory / "state").exists():
        print(json.dumps({"error": "JOB_NOT_FOUND"}))
        return
    record = inspect(directory)
    if action == "kill" and record["state"] == "running":
        (directory / "stop").touch()
        until = time.monotonic() + 3
        while record["state"] == "running" and time.monotonic() < until:
            time.sleep(0.05)
            record = inspect(directory)
    result = {key: record[key] for key in ("state", "exit_code", "duration_ms")}
    if result["state"] == "running":
        result["duration_ms"] = round((time.monotonic() - record["started"]) * 1000)
    if action == "status":
        log = directory / "log"
        result.update(log_path=str(log), log_size=log.stat().st_size)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
