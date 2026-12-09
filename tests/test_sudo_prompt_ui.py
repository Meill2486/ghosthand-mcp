import json
import shlex

import pytest

from ghosthand.sudo_prompt import (
    PALETTES,
    format_command,
    parse_payload,
    resolve_theme,
    valid_password,
    visible_line,
)


def test_parse_payload_preserves_review_context_and_raw_json():
    payload = {
        "host": "2001:db8::1",
        "port": 2222,
        "user": "deploy",
        "run_as": "root",
        "cwd": "/srv/发布",
        "argv": ["/usr/bin/printf", "a b", ""],
        "timeout_seconds": 45,
        "extra": True,
    }

    review = parse_payload(json.dumps(payload, ensure_ascii=True).encode("ascii"))

    assert (review.target, review.run_as, review.cwd, review.timeout) == (
        "deploy@[2001:db8::1]:2222",
        "root",
        "/srv/发布",
        "45s",
    )
    assert review.argv == ("/usr/bin/printf", "a b", "")
    assert review.raw == json.dumps(payload, ensure_ascii=True, indent=2)


@pytest.mark.parametrize(
    "payload", [b"", b"legacy review\n/bin/true", b'["/bin/true"]']
)
def test_parse_payload_without_json_object(payload: bytes):
    review = parse_payload(payload)

    assert (review.target, review.run_as, review.cwd, review.timeout, review.argv) == (
        "—",
        "—",
        "—",
        "—",
        (),
    )
    assert review.raw == payload.decode("ascii")


def test_parse_payload_defaults_missing_or_malformed_fields():
    review = parse_payload(
        b'{"host":"build.example.net","port":false,"argv":["/bin/true",null],"timeout_seconds":-1}'
    )

    assert (review.target, review.run_as, review.cwd, review.timeout, review.argv) == (
        "build.example.net",
        "—",
        "—",
        "—",
        (),
    )
    assert json.loads(review.raw)["argv"] == ["/bin/true", None]


def test_format_command_quotes_executable_and_arguments():
    argv = (
        "/opt/my tools/printf",
        "",
        "two words",
        "it's here",
        "$HOME",
        "hello\nworld",
    )

    head, args = format_command(argv)

    assert shlex.split(head) == [argv[0]]
    assert shlex.split(head + args) == list(argv)
    assert format_command(()) == ("", "")
    assert visible_line("hello\nworld\u202e") == r"hello\nworld\u202e"


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (b"a", True),
        ("密".encode() * 42 + b"x", True),
        ("密".encode() * 43, False),
        (b"", False),
        (b"a\0b", False),
        (b"a\nb", False),
        (b"a\rb", False),
        (b"\xff", False),
        (b"\xed\xa0\x80", False),
    ],
)
def test_valid_password_uses_utf8_byte_limit(value: bytes, valid: bool):
    assert valid_password(value) is valid


@pytest.mark.parametrize(
    ("override", "registry", "expected"),
    [
        ("dark", 1, "dark"),
        ("light", 0, "light"),
        (None, 1, "light"),
        (None, 0, "dark"),
        (None, None, "dark"),
        ("auto", 1, "light"),
        (None, "1", "dark"),
    ],
)
def test_resolve_theme(override: str | None, registry: object, expected: str):
    assert resolve_theme(override, registry) == expected


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_button_palette_colors_are_distinct_and_readable(theme: str):
    def luminance(color: str) -> float:
        red, green, blue = (
            int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)
        )
        return sum(
            weight
            * (value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4)
            for value, weight in ((red, 0.2126), (green, 0.7152), (blue, 0.0722))
        )

    colors = PALETTES[theme]
    assert {colors["hover"], colors["pressed"]}.isdisjoint(
        {colors["surface"], colors["input"]}
    )
    for foreground, backgrounds in (
        ("primary_text", ("accent", "primary_hover", "primary_pressed")),
        ("text", ("hover", "pressed")),
    ):
        assert len({colors[background] for background in backgrounds}) == len(
            backgrounds
        )
        for background in backgrounds:
            low, high = sorted(
                (luminance(colors[foreground]), luminance(colors[background]))
            )
            assert (high + 0.05) / (low + 0.05) >= 4.5
