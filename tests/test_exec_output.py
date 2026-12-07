import pytest

from ghosthand.errors import GhosthandError
from ghosthand.settings import OUTPUT_LIMIT


async def test_exec_output_pages_redacted_streams_and_evicts_old_entries(
    remote, process
):
    project, connect, connection, _ = remote
    prefix = "甲" * 7_990
    begin = "-----BEGIN OPENSSH PRIVATE KEY-----"
    end = "-----END OPENSSH PRIVATE KEY-----"
    suffix = "乙" * 205_000 + ":tail"
    running = process()
    running.stdout.read.side_effect = [
        prefix + begin[:18],
        begin[18:] + "synthetic-secret",
        end[:10],
        end[10:] + suffix,
        "",
    ]
    running.stderr.read.side_effect = [
        "diagnostic " + begin + "unterminated-secret",
        "",
    ]
    connection.create_process.side_effect = [running]

    result = await project.ssh_exec("show output")
    output_id = result["output_id"]
    visible = prefix + "[REDACTED PRIVATE KEY]" + suffix
    assert "synthetic-secret" not in result["stdout"]
    assert result["stdout"].endswith(":tail")
    assert result["stderr"] == "diagnostic [REDACTED PRIVATE KEY]"

    first = await project.ssh_output(output_id, length=100_000)
    assert first["content"] == visible[:8_000]
    assert first["next_offset"] == 8_000
    second = await project.ssh_output(output_id, offset=first["next_offset"])
    assert second["content"] == visible[8_000:16_000]
    last = await project.ssh_output(output_id, offset=199_990)
    assert last["content"] == visible[199_990:200_000]
    assert last["next_offset"] is None
    assert last["cached_chars"] == 200_000
    assert last["total_chars"] == len(visible)
    assert (await project.ssh_output(output_id, "stderr"))["content"] == result[
        "stderr"
    ]
    assert (await project.ssh_output(output_id, offset=300_000))["content"] == ""
    connect.assert_awaited_once()
    connection.create_process.assert_awaited_once()

    connection.create_process.side_effect = lambda *_args, **_kwargs: process(
        "x" * (OUTPUT_LIMIT + 1)
    )
    for _ in range(8):
        await project.ssh_exec("show output")
    with pytest.raises(GhosthandError) as expired:
        await project.ssh_output(output_id)
    assert expired.value.error_code == "OUTPUT_NOT_FOUND"
