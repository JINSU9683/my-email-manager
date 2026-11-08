"""tkinter는 별도 Python 프로세스에서 실행해 서버/COM 스레드와 분리한다."""

from __future__ import annotations

import json
import subprocess
import sys


def browse_pst() -> list[str]:
    completed = subprocess.run(
        [sys.executable, "-m", "mailmgr.app.build.dialogs"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    paths: list[str] = json.loads(completed.stdout)
    return paths


def main() -> None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        paths = filedialog.askopenfilenames(
            parent=root, title="PST 파일 선택", filetypes=[("Outlook PST", "*.pst")]
        )
        print(json.dumps(list(paths), ensure_ascii=True))
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
