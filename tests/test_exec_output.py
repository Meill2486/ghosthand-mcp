# pyright: standard
import pytest

from ghosthand.errors import GhosthandError
from ghosthand.exec_output import PagedOutputBuffer
from ghosthand.settings import OUTPUT_LIMIT


@pytest.mark.parametrize(
    "prefix",
    [
        "AWS_SECRET_ACCESS_KEY=",
        "OPENAI_API_KEY=",
        "ANTHROPIC_API_KEY=",
        ' "GITHUB_TOKEN":',
        "Authorization: Bearer ",
        "db_password" + " " * 180 + "=",
        "CLIENT_SECRET=",
        "app_secret_key:",
    ],
)
def test_credential_across_single_character_reads(prefix):
    stream = PagedOutputBuffer(1000)
    ordinary = "passwordless=yes mysecret=value BearerCount=2\r\n"
    for char in ordinary + prefix + '"synthetic value"\r\nnext':
        stream.append(char)
    stream.append("", final=True)
    assert (
        stream.display()
        == stream.capture.getvalue()
        == ordinary + prefix + "[REDACTED]\r\nnext"
    )


@pytest.mark.parametrize("width", [1, 7, 8192])
def test_empty_credential_prompts_and_late_value(width: int):
    spaces = " \t" * 90
    prompts = "fake Password:\r\nBearer " + spaces + "\n"
    raw = prompts + "SECRET=" + spaces + "value\nPassword:" + spaces
    expected = prompts + "SECRET=" + spaces + "[REDACTED]\nPassword:" + spaces
    stream = PagedOutputBuffer(2000)
    for start in range(0, len(raw), width):
        stream.append(raw[start : start + width])
    stream.append("", final=True)
    assert stream.display() == stream.capture.getvalue() == expected


@pytest.mark.parametrize("width", [1, 7, 8192])
def test_terminal_redraws_and_credentials(width: int):
    raw = (
        "历史\r\n进度 10%\r\x1b[2K进度 100%\r\n"
        "pass\x1b[31mwo\x1b(Brd=synthetic\x1b[0m\n"
        "Bea\x1b]8;;url\x1b\\rer token\n"
        "-----BEGIN OPEN\x1b[0mSSH PRIVATE KEY-----\rframe\nsecret\n"
        "-----END OPENSSH PRIVATE KEY-----\n旧\r完成\r"
    )
    expected = (
        "历史\r\n进度 100%\r\npassword=[REDACTED]\nBearer [REDACTED]\n"
        "[REDACTED PRIVATE KEY]\n完成"
    )
    stream = PagedOutputBuffer(1000)
    for start in range(0, len(raw), width):
        stream.append(raw[start : start + width])
    stream.append("", final=True)
    assert stream.display() == stream.capture.getvalue() == expected
    assert stream.total == len(expected)


def test_redraw_after_oversized_frame_keeps_streamed_text():
    stream = PagedOutputBuffer(1000)
    frame = "甲" * 65_537
    for start in range(0, len(frame), 8192):
        stream.append(frame[start : start + 8192])
    stream.append("\rold\r完成", final=True)
    assert stream.capture.getvalue() == frame + "\n完成"
    assert stream.display().endswith("甲\n完成")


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
        "old frame\r" + prefix + begin[:18],
        begin[18:] + "synthetic-secret",
        end[:10],
        end[10:] + " GITHUB_TOKEN=synthetic-token\n" + suffix,
        "",
    ]
    running.stderr.read.side_effect = [
        "diagnostic " + begin + "unterminated-secret",
        "",
    ]
    connection.create_process.side_effect = [running]

    result = await project.ssh_exec("show output")
    output_id = result["output_id"]
    visible = prefix + "[REDACTED PRIVATE KEY] GITHUB_TOKEN=[REDACTED]\n" + suffix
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
