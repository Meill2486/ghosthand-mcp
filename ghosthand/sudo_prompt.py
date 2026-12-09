"""One Windows desktop approval. stdin and stdout are private child pipes."""

from __future__ import annotations

import ctypes
import json
import math
import os
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Literal

TIMEOUT_SECONDS = 120
# Python uses exit code 1 for uncaught exceptions.
CANCELLED_EXIT_CODE = 4
THEME_ENV = "GHOSTHAND_PROMPT_THEME"
PASSWORD_ERROR = "Enter 1–127 UTF-8 bytes without NUL or line breaks."

PALETTES = {
    "dark": {
        "background": "#202124",
        "surface": "#292b30",
        "input": "#191a1e",
        "border": "#52555e",
        "text": "#f4f5f7",
        "muted": "#b7bac5",
        "accent": "#8ec5ff",
        "accent_bg": "#233c56",
        "primary_text": "#101e2f",
        "primary_hover": "#afd6ff",
        "primary_pressed": "#65a7ed",
        "hover": "#39404b",
        "pressed": "#495468",
        "amber": "#ffd080",
        "red": "#ff9b9b",
    },
    "light": {
        "background": "#f3f5f8",
        "surface": "#ffffff",
        "input": "#ffffff",
        "border": "#a7afbd",
        "text": "#172030",
        "muted": "#4d586b",
        "accent": "#005fb8",
        "accent_bg": "#e3f0ff",
        "primary_text": "#ffffff",
        "primary_hover": "#07529e",
        "primary_pressed": "#003b78",
        "hover": "#dfe6ef",
        "pressed": "#c9d5e3",
        "amber": "#895200",
        "red": "#b42337",
    },
}


@dataclass(frozen=True)
class Review:
    target: str
    run_as: str
    cwd: str
    timeout: str
    argv: tuple[str, ...]
    raw: str


def parse_payload(payload: bytes) -> Review:
    raw = payload.decode("ascii", errors="backslashreplace")
    try:
        decoded: object = json.loads(raw)
    except json.JSONDecodeError:
        decoded = None
    data: dict[object, object] = decoded if isinstance(decoded, dict) else {}

    def field(key: str) -> str:
        value = data.get(key)
        return value if isinstance(value, str) and value else "—"

    host = field("host")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    user, port = data.get("user"), data.get("port")
    target = f"{user}@{host}" if isinstance(user, str) and user else host
    if type(port) is int and 1 <= port <= 65535:
        target = f"{target}:{port}"
    timeout = data.get("timeout_seconds")
    argv = data.get("argv")
    return Review(
        target=target,
        run_as=field("run_as"),
        cwd=field("cwd"),
        timeout=f"{timeout}s" if type(timeout) is int and timeout > 0 else "—",
        argv=tuple(argv)
        if isinstance(argv, list) and all(isinstance(arg, str) for arg in argv)
        else (),
        raw=json.dumps(decoded, ensure_ascii=True, indent=2)
        if isinstance(decoded, dict)
        else "\n".join(visible_line(line) for line in raw.split("\n")),
    )


def visible_line(value: str) -> str:
    # Show embedded control characters explicitly so they cannot change the layout.
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in value)


def format_command(argv: tuple[str, ...]) -> tuple[str, str]:
    if not argv:
        return "", ""
    head, *args = argv
    return shlex.quote(head), "".join(f" {shlex.quote(arg)}" for arg in args)


def valid_password(value: bytes) -> bool:
    if not 1 <= len(value) <= 127 or any(c in value for c in (0, 10, 13)):
        return False
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def resolve_theme(
    override: str | None, apps_use_light_theme: object = None
) -> Literal["light", "dark"]:
    if override == "light" or (override != "dark" and apps_use_light_theme == 1):
        return "light"
    return "dark"


def windows_theme() -> Literal["light", "dark"]:
    import winreg

    override = os.environ.get(THEME_ENV)
    if override in ("light", "dark"):
        return resolve_theme(override)
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        return resolve_theme(override)
    return resolve_theme(override, value if kind == winreg.REG_DWORD else None)


def show_prompt(review: Review, theme: Literal["light", "dark"]) -> int:
    import tkinter as tk
    from tkinter import font, ttk

    root = tk.Tk(useTk=False)
    root.loadtk()
    root.withdraw()
    root.title("Ghosthand — sudo approval")
    root.resizable(False, False)

    scale = root.winfo_fpixels("1i") / 96

    def px(value: int) -> int:
        return max(1, round(value * scale))

    colors = PALETTES[theme]
    background, surface = colors["background"], colors["surface"]
    text, muted, border, accent = (
        colors["text"],
        colors["muted"],
        colors["border"],
        colors["accent"],
    )
    mono = "Cascadia Code" if "Cascadia Code" in font.families(root) else "Consolas"
    body_font = ("Segoe UI", 10)
    small_font = ("Segoe UI", 9)
    label_font = ("Segoe UI", 9, "bold")
    root.configure(bg=background)

    def label(
        parent: tk.Misc,
        value: str,
        bg: str,
        fg: str = text,
        face: tuple[str, int] | tuple[str, int, str] = body_font,
        wrap: int = 0,
    ) -> tk.Label:
        return tk.Label(
            parent,
            text=value,
            bg=bg,
            fg=fg,
            font=face,
            justify="left",
            anchor="w",
            padx=0,
            pady=0,
            wraplength=wrap,
        )

    def button(
        parent: tk.Misc,
        value: str,
        action: Callable[[], object],
        bg: str = surface,
        fg: str = text,
        outline: str = border,
        *,
        hover_outline: str | None = None,
    ) -> tk.Button:
        primary = bg == accent
        hover_bg = colors["primary_hover"] if primary else colors["hover"]
        pressed_bg = colors["primary_pressed"] if primary else colors["pressed"]
        control = tk.Button(
            parent,
            text=value,
            command=action,
            bg=bg,
            fg=fg,
            font=label_font,
            activebackground=pressed_bg,
            activeforeground=fg if primary else text,
            cursor="hand2",
            relief="flat",
            borderwidth=0,
            padx=px(11),
            pady=px(4),
            takefocus=True,
            highlightthickness=px(1),
            highlightbackground=outline,
            highlightcolor=fg if primary else accent,
        )
        pressed = False

        def update_pointer(
            event: Literal["enter", "leave", "press", "release"],
        ) -> None:
            nonlocal pressed
            if event in ("press", "release"):
                pressed = event == "press"
            # Leave the selected segment's resting colors under render_command's control.
            active = event in ("enter", "press") and (
                pressed or control.cget("background") != colors["accent_bg"]
            )
            _ = control.configure(
                state="active" if active else "normal",
                activebackground=hover_bg if active and not pressed else pressed_bg,
                highlightbackground=(hover_outline or outline) if active else outline,
            )

        _ = control.bind("<Enter>", lambda _: update_pointer("enter"), add="+")
        _ = control.bind("<Leave>", lambda _: update_pointer("leave"), add="+")
        _ = control.bind("<ButtonPress-1>", lambda _: update_pointer("press"), add="+")
        _ = control.bind(
            "<ButtonRelease-1>", lambda _: update_pointer("release"), add="+"
        )
        return control

    progress = tk.Canvas(root, height=px(3), bg=border, highlightthickness=0)
    progress.pack(fill="x")
    progress_fill = progress.create_rectangle(0, 0, 0, px(3), fill=accent, width=0)
    content = tk.Frame(root, bg=background, padx=px(24), pady=px(19))
    content.pack(fill="both", expand=True)

    header = tk.Frame(content, bg=background)
    header.pack(fill="x", pady=(0, px(18)))
    shield = tk.Canvas(
        header, width=px(42), height=px(44), bg=background, highlightthickness=0
    )
    shield.pack(side="left", anchor="n", padx=(0, px(11)))
    shield.create_polygon(
        *map(px, (21, 2, 38, 8, 37, 23, 32, 33, 21, 41, 10, 33, 5, 23, 4, 8)),
        fill=colors["accent_bg"],
        outline=accent,
        width=px(1),
    )
    shield.create_arc(
        *map(px, (16, 12, 26, 23)),
        style="arc",
        start=0,
        extent=180,
        outline=accent,
        width=px(2),
    )
    shield.create_rectangle(*map(px, (14, 18, 28, 28)), fill=accent, width=0)
    shield.create_rectangle(
        *map(px, (20, 21, 22, 25)), fill=colors["accent_bg"], width=0
    )

    pill = tk.Canvas(
        header, width=px(66), height=px(28), bg=background, highlightthickness=0
    )
    pill.pack(side="right", anchor="n", padx=(px(9), 0))
    pill.create_polygon(
        *map(
            px,
            (1, 14, 1, 1, 20, 1, 46, 1, 65, 1, 65, 14, 65, 27, 46, 27, 20, 27, 1, 27),
        ),
        smooth=True,
        fill=surface,
    )
    countdown = pill.create_text(px(33), px(14), font=(mono, 11, "bold"), fill=accent)
    heading = tk.Frame(header, bg=background)
    heading.pack(side="left", fill="x", expand=True)
    label(
        heading, "Authorize Root Execution", background, text, ("Segoe UI", 17, "bold")
    ).pack(fill="x")
    label(
        heading,
        "Review target host and command before granting one-time sudo access.",
        background,
        muted,
        small_font,
        wrap=px(345),
    ).pack(fill="x", pady=(px(3), 0))

    context = tk.Frame(
        content, bg=surface, highlightthickness=px(1), highlightbackground=border
    )
    context.pack(fill="x", pady=(0, px(12)))
    row = tk.Frame(context, bg=surface, padx=px(12), pady=px(9))
    row.pack(fill="x")
    row.columnconfigure(0, weight=1)
    for column, (caption, value) in enumerate(
        (
            ("TARGET HOST", review.target),
            ("RUN AS", review.run_as),
            ("EXEC TIMEOUT", review.timeout),
        )
    ):
        cell = tk.Frame(row, bg=surface)
        cell.grid(
            row=0, column=column, sticky="nw", padx=(0, px(12)) if column < 2 else 0
        )
        label(cell, caption, surface, muted, label_font).pack(anchor="w")
        badge = column == 1
        value_label = label(
            cell,
            visible_line(value),
            colors["accent_bg"] if badge else surface,
            accent if badge else text,
            (mono, 10),
            wrap=px((265, 100, 100)[column]),
        )
        if badge:
            value_label.configure(padx=px(7), pady=px(1))
        value_label.pack(anchor="w", pady=(px(4), 0))
    tk.Frame(context, bg=border, height=px(1)).pack(fill="x")
    cwd = tk.Frame(context, bg=surface, padx=px(12), pady=px(8))
    cwd.pack(fill="x")
    label(cwd, "WORKING DIRECTORY (CWD)", surface, muted, label_font).pack(anchor="w")
    path = tk.StringVar(root, value=visible_line(review.cwd))
    tk.Entry(
        cwd,
        textvariable=path,
        state="readonly",
        readonlybackground=surface,
        fg=text,
        font=(mono, 10),
        width=1,
        borderwidth=0,
        highlightthickness=px(1),
        highlightbackground=surface,
        highlightcolor=accent,
        exportselection=False,
    ).pack(fill="x", pady=(px(3), 0))

    command_card = tk.Frame(
        content, bg=surface, highlightthickness=px(1), highlightbackground=border
    )
    command_card.pack(fill="x", pady=(0, px(14)))
    command_bar = tk.Frame(command_card, bg=surface, padx=px(12), pady=px(6))
    command_bar.pack(fill="x")
    label(command_bar, "COMMAND PAYLOAD", surface, muted, label_font).pack(side="left")
    segments = tk.Frame(command_bar, bg=border)
    segments.pack(side="right")

    command_body = tk.Frame(command_card, bg=colors["input"])
    command_body.pack(fill="x")
    details = tk.Text(
        command_body,
        width=1,
        height=6,
        wrap="char",
        font=(mono, 10),
        bg=colors["input"],
        fg=text,
        relief="flat",
        borderwidth=0,
        highlightthickness=px(1),
        highlightbackground=colors["input"],
        highlightcolor=accent,
        padx=px(11),
        pady=px(7),
        exportselection=False,
        takefocus=True,
    )
    details.pack(fill="x")
    details.tag_configure("executable", foreground=accent)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.layout(
        "Prompt.Vertical.TScrollbar",
        [
            (
                "Vertical.Scrollbar.trough",
                {
                    "sticky": "ns",
                    "children": [
                        ("Vertical.Scrollbar.thumb", {"sticky": "nswe"}),
                    ],
                },
            )
        ],
    )
    style.configure(
        "Prompt.Vertical.TScrollbar",
        arrowsize=px(7),
        borderwidth=0,
        background=border,
        troughcolor=colors["input"],
        lightcolor=border,
        darkcolor=border,
    )
    scrollbar = ttk.Scrollbar(
        command_body,
        orient="vertical",
        command=details.yview,
        style="Prompt.Vertical.TScrollbar",
        takefocus=False,
    )

    def scroll_position(first: str | float, last: str | float) -> None:
        start, end = float(first), float(last)
        scrollbar.set(start, end)
        if start == 0 and end == 1:
            scrollbar.place_forget()
        else:
            # Use the text's right padding so visibility never changes line wrapping.
            scrollbar.place(relx=1, x=-px(1), anchor="ne", relheight=1)

    details.configure(yscrollcommand=scroll_position)

    def move_focus(widget: tk.Misc | None) -> str:
        if widget is not None:
            widget.focus_set()
        return "break"

    details.bind("<Tab>", lambda _: move_focus(details.tk_focusNext()))
    details.bind("<Shift-Tab>", lambda _: move_focus(details.tk_focusPrev()))

    def render_command(raw: bool) -> None:
        details.configure(state="normal")
        details.delete("1.0", "end")
        if raw or not review.argv:
            details.insert("1.0", review.raw or "—")
        else:
            head, args = format_command(review.argv)
            details.insert("end", visible_line(head), "executable")
            details.insert("end", visible_line(args))
        details.configure(state="disabled")
        details.yview_moveto(0)
        for selected, segment in ((not raw, parsed_button), (raw, raw_button)):
            segment.configure(
                state="normal",
                bg=colors["accent_bg"] if selected else surface,
                fg=accent if selected else muted,
            )

    parsed_button = button(segments, "Parsed", lambda: render_command(False))
    parsed_button.pack(side="left")
    raw_button = button(segments, "Raw JSON", lambda: render_command(True))
    raw_button.pack(side="left")
    render_command(False)

    password_header = tk.Frame(content, bg=background)
    password_header.pack(fill="x")
    label(password_header, "Sudo Password", background, text, label_font).pack(
        side="left"
    )
    notice = label(password_header, "", background, colors["red"], small_font)
    notice.pack(side="right")
    password_box = tk.Frame(content, bg=colors["input"], highlightthickness=px(1))
    password_box.pack(fill="x", pady=(px(5), 0))
    secret = tk.StringVar(root)
    password = tk.Entry(
        password_box,
        textvariable=secret,
        show="*",
        exportselection=False,
        fg=text,
        bg=colors["input"],
        insertbackground=text,
        font=body_font,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
    )
    password.pack(side="left", fill="x", expand=True, padx=px(10), pady=px(8))

    def toggle_password() -> None:
        hidden = bool(password.cget("show"))
        password.configure(show="" if hidden else "*")
        reveal.configure(text="Hide" if hidden else "Show")

    reveal = button(
        password_box, "Show", toggle_password, colors["input"], muted, colors["input"]
    )
    reveal.configure(width=5, padx=0)
    reveal.pack(side="right", padx=px(4))

    def update_password_border() -> None:
        color = (
            colors["red"]
            if notice.cget("text")
            else accent
            if root.focus_get() == password
            else border
        )
        password_box.configure(highlightbackground=color, highlightcolor=color)

    def clear_error(*_: str) -> None:
        notice.configure(text="")
        update_password_border()

    secret.trace_add("write", clear_error)
    password.bind("<FocusIn>", lambda _: update_password_border())
    password.bind("<FocusOut>", lambda _: update_password_border())
    update_password_border()

    result = CANCELLED_EXIT_CODE
    deadline = 0.0
    timer_id: str | None = None

    def close() -> None:
        if timer_id is not None:
            root.after_cancel(timer_id)
        root.destroy()

    def expire() -> None:
        nonlocal result
        result = 3
        close()

    def approve() -> str:
        nonlocal result
        if monotonic() >= deadline:
            expire()
        else:
            value = password.get().encode("utf-8", errors="surrogatepass")
            if valid_password(value):
                sys.stdout.buffer.write(value)
                sys.stdout.buffer.flush()
                password.delete(0, "end")
                result = 0
                close()
            else:
                notice.configure(text=PASSWORD_ERROR)
                password.focus_set()
                update_password_border()
        return "break"

    footer = tk.Frame(content, bg=background)
    footer.pack(fill="x", pady=(px(16), 0))
    label(footer, "Enter Approve · Esc Cancel", background, muted, small_font).pack(
        side="left"
    )
    cancel_button = button(footer, "Cancel", close, hover_outline=muted)
    button(
        footer, "Approve & Run Once", approve, accent, colors["primary_text"], accent
    ).pack(side="right")
    cancel_button.pack(side="right", padx=px(8))

    def tick() -> None:
        nonlocal timer_id
        remaining = deadline - monotonic()
        if remaining <= 0:
            expire()
            return
        seconds = math.ceil(remaining)
        color = (
            colors["red"]
            if seconds <= 10
            else colors["amber"]
            if seconds <= 30
            else accent
        )
        pill.itemconfigure(
            countdown, text=f"{seconds // 60:02}:{seconds % 60:02}", fill=color
        )
        progress.itemconfigure(progress_fill, fill=color)
        progress.coords(
            progress_fill,
            0,
            0,
            progress.winfo_width() * remaining / TIMEOUT_SECONDS,
            px(3),
        )
        timer_id = root.after(40, tick)

    root.bind("<Return>", lambda _: approve())
    root.bind("<Escape>", lambda _: close())
    root.protocol("WM_DELETE_WINDOW", close)
    root.update_idletasks()
    width, height = px(560), root.winfo_reqheight()
    x = max(0, (root.winfo_screenwidth() - width) // 2)
    y = max(0, (root.winfo_screenheight() - height) // 2)
    root.geometry(f"{width}x{height}+{x}+{y}")
    root.deiconify()
    root.update_idletasks()
    if theme == "dark":
        dark = ctypes.c_int(1)
        hwnd = ctypes.c_void_p(int(root.wm_frame(), 0))
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        if set_attribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)) != 0:
            set_attribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
    root.lift()
    password.focus_force()
    deadline = monotonic() + TIMEOUT_SECONDS
    tick()
    root.mainloop()
    return result


def main() -> int:
    if os.name != "nt":
        return 2
    # Services can create invisible Tk windows on a noninteractive window station.
    user32 = ctypes.windll.user32
    user32.GetProcessWindowStation.restype = ctypes.c_void_p
    flags = (ctypes.c_uint32 * 3)()
    if (
        not user32.GetUserObjectInformationW(
            ctypes.c_void_p(user32.GetProcessWindowStation()),
            1,
            flags,
            ctypes.sizeof(flags),
            None,
        )
        or not flags[2] & 1
    ):
        return 2
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(1) != 0:
            user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        user32.SetProcessDPIAware()

    return show_prompt(parse_payload(sys.stdin.buffer.read()), windows_theme())


if __name__ == "__main__":
    sys.exit(main())
