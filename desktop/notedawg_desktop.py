"""NoteDawg desktop shell: the PWA in its own native window.

On Windows, pywebview can use the WebView2 runtime.

Install in the Python environment that runs this launcher:

    python -m pip install pywebview

Run the Python wrapper directly:

    python desktop/notedawg_desktop.py

If pywebview is missing this falls back to opening the default browser.
"""

from __future__ import annotations

import os

TITLE = "NoteDawg"
URL = os.environ.get("NOTEDAWG_URL") or "http://127.0.0.1:8090/"


def main() -> int:
    try:
        import webview
    except ImportError:
        # No native window support installed; a browser tab beats nothing.
        import webbrowser

        webbrowser.open(URL)
        return 0

    webview.create_window(
        TITLE,
        URL,
        width=1380,
        height=920,
        min_size=(900, 600),
        background_color="#1f1915",
        text_select=False,
        confirm_close=False,
    )
    # gui=None lets pywebview pick the best backend, which is EdgeChromium
    # (WebView2) on Windows 11.
    webview.start(gui=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
