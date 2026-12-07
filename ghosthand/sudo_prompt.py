"""One Windows desktop approval. stdin and stdout are private child pipes."""

import ctypes
import os
import sys

TIMEOUT_SECONDS = 120
# Python uses exit code 1 for uncaught exceptions.
CANCELLED_EXIT_CODE = 4


def valid_password(value: bytes) -> bool:
    return 1 <= len(value) <= 127 and not any(c in value for c in (0, 10, 13))


def main() -> int:
    if os.name != "nt":
        return 2
    import tkinter as tk
    from tkinter import scrolledtext, ttk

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

    review = sys.stdin.buffer.read().decode("ascii")
    root = tk.Tk(useTk=False)
    root.loadtk()
    root.title("Ghosthand — approve one remote root command")
    ttk.Label(
        root, text="Review this request before authorizing execution as root."
    ).pack()
    details = scrolledtext.ScrolledText(root, width=85, height=15, wrap="char")
    details.pack(fill="both", expand=True)
    details.insert("1.0", review)
    details.configure(state="disabled")
    ttk.Label(root, text="Sudo password").pack()
    password = ttk.Entry(root, show="*", exportselection=False)
    password.pack(fill="x")
    notice = ttk.Label(root)
    notice.pack()
    result = CANCELLED_EXIT_CODE

    def approve():
        nonlocal result
        value = password.get().encode("utf-8")
        if not valid_password(value):
            notice.configure(text="Enter 1–127 UTF-8 bytes without NUL or line breaks.")
            return
        password.delete(0, "end")
        sys.stdout.buffer.write(value)
        sys.stdout.buffer.flush()
        result = 0
        root.destroy()

    def expire():
        nonlocal result
        result = 3
        root.destroy()

    ttk.Button(root, text="Approve and run once", command=approve).pack(side="right")
    ttk.Button(root, text="Cancel", command=root.destroy).pack(side="right")
    root.bind("<Escape>", lambda _: root.destroy())
    root.after(TIMEOUT_SECONDS * 1000, expire)
    root.mainloop()
    return result


if __name__ == "__main__":
    sys.exit(main())
