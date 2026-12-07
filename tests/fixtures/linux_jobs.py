"""Exercise the standalone job protocol in a private Linux home, across fresh shell or OpenSSH sessions."""

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4


def exercise(home: Path, source: str) -> None:
    project = home / "workspace with spaces"
    project.mkdir()
    job_id = uuid4().hex
    helper = "python3 -I -c " + shlex.quote(source)

    launcher = ["/bin/sh", "-c"]
    if sshd := shutil.which("sshd"):
        for key in ("client", "host"):
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / key)],
                check=True,
            )
        config = home / "sshd_config"
        config.write_text(
            f"HostKey {home}/host\nAuthorizedKeysFile {home}/client.pub\nPasswordAuthentication no\nStrictModes no\nSetEnv HOME={home}\n"
        )
        hosts = home / "known_hosts"
        hosts.write_text("localhost " + (home / "host.pub").read_text())
        # inetd mode connects only to the client pipes, without a listening port.
        launcher = [
            "ssh",
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={hosts}",
            "-i",
            str(home / "client"),
            "-o",
            "ProxyCommand=" + shlex.join([sshd, "-i", "-f", str(config)]),
            "localhost",
        ]
        helper = 'test "$HOME" = ' + shlex.quote(str(home)) + " && " + helper

    def call(action: str, **fields):
        request = {
            "action": action,
            "job_id": job_id,
            "root": str(project),
            "cwd": str(project),
        }
        request.update(fields)
        process = subprocess.run(
            [*launcher, helper],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            env={**os.environ, "HOME": str(home)},
            timeout=7,
            check=False,
        )
        assert process.returncode == 0, process.stderr
        return json.loads(process.stdout)

    def wait_for(state: str):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            result = call("status")
            if result["state"] == state:
                return result
            time.sleep(0.05)
        raise AssertionError(f"Job did not reach {state}")

    assert call("status") == {"error": "JOB_NOT_FOUND"}
    first = call(
        "start",
        command="cat; pwd; echo started; for i in $(seq 120); do [ -f done ] && break; sleep .05; done; exit 17",
    )
    assert first["state"] == "running"
    log = Path(call("status")["log_path"])
    assert log.read_text() == f"{project}\nstarted\n"
    for item in [
        log,
        log.parent / "state",
        log.parent,
        log.parent.parent,
        log.parent.parent.parent,
    ]:
        assert stat.S_IMODE(item.stat().st_mode) == (0o700 if item.is_dir() else 0o600)
    assert call("status", root=str(home)) == {"error": "JOB_NOT_FOUND"}
    (project / "done").touch()
    result = wait_for("exited")
    assert result["exit_code"] == 17 and result["duration_ms"] >= 0
    assert call("kill")["state"] == "exited"

    job_id = uuid4().hex
    call("start", command="trap '' TERM; echo ready; exec sleep 20")
    directory = Path(call("status")["log_path"]).parent
    state = directory / "state"
    original = state.read_text()
    wrong = json.loads(original)
    wrong["leader"][0] = os.getpid()
    state.write_text(json.dumps(wrong))
    assert call("kill")["state"] == "lost" and not (directory / "stop").exists()
    state.write_text(original)
    result = call("kill")
    assert result["state"] == "killed" and result["exit_code"] == -9
    assert result["duration_ms"] >= 1000
    assert call("status")["state"] == "killed"

    # Change the identity only after witnessing TERM. Escalation must refuse KILL.
    job_id = uuid4().hex
    call(
        "start",
        command="trap 'touch term' TERM; for i in $(seq 80); do [ -f finish ] && break; sleep .1; done; touch survived",
    )
    state = Path(call("status")["log_path"]).parent / "state"
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopping = pool.submit(call, "kill")
        until = time.monotonic() + 2
        while not (project / "term").exists():
            assert time.monotonic() < until
            time.sleep(0.02)
        wrong = json.loads(state.read_text())
        wrong["leader"][-1] += 1
        temporary = state.with_suffix(".test")
        temporary.write_text(json.dumps(wrong))
        temporary.replace(state)
        assert stopping.result()["state"] == "lost"
        time.sleep(1.1)
        (project / "finish").touch()
        until = time.monotonic() + 2
        while not (project / "survived").exists():
            assert time.monotonic() < until
            time.sleep(0.02)

    job_id = uuid4().hex
    call("start", command="(trap '' TERM; sleep 20) & exit 3")
    assert call("status")["state"] == "running"
    result = call("kill")
    assert result["state"] == "killed" and result["exit_code"] == 3

    job_id = uuid4().hex
    call("start", command="head -c 500000 /dev/zero")
    result = wait_for("exited")
    assert (
        result["log_size"] == Path(result["log_path"]).stat().st_size == 256 * 1024 + 1
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        exercise(Path(directory), sys.stdin.read())
