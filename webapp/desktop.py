#!/usr/bin/env python3
"""
SMTP Mailer — Native Desktop App (pywebview).

Runs the local HTTP/SMTP/IMAP/Graph server in a background thread and opens
the UI inside the OS's native WebView (WKWebView on macOS, WebView2 on Windows,
WebKitGTK on Linux) — zero Electron/Chromium bloat.

  python3 webapp/desktop.py
  python3 webapp/desktop.py --port 6570 --data-dir ~/.smtp-mailer
"""
import argparse
import json
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

# Ensure sibling modules (server, imap_mailbox, py_smtp) resolve in source & frozen runs
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import server


def _bind_server(host: str, preferred_port: int):
    """Bind preferred_port (default 6570 so saved OAuth redirect URIs keep working);
    fall back to an ephemeral port if preferred_port is busy."""
    try:
        return server.Server((host, preferred_port), server.Handler)
    except OSError:
        return server.Server((host, 0), server.Handler)


def _run_smoke_test(url: str) -> None:
    """Verify embedded HTTP server + bundled UI + APIs without requiring a GUI display."""
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"{url}/api/defaults", timeout=2) as r:
                data = json.loads(r.read().decode("utf-8"))
                assert data["runtime"]["desktop"] is True, data
                break
        except Exception:
            time.sleep(0.1)
    else:
        raise RuntimeError("Embedded server did not respond in time.")

    with urllib.request.urlopen(f"{url}/", timeout=3) as r:
        body = r.read().decode("utf-8")
        assert r.status == 200 and "SMTP Mailer" in body

    with urllib.request.urlopen(f"{url}/mailbox", timeout=3) as r:
        assert r.status == 200

    req = urllib.request.Request(
        f"{url}/api/mailbox/accounts",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as r:
        res = json.loads(r.read().decode("utf-8"))
        assert res.get("ok") is True, res

    print("Desktop smoke test PASSED", flush=True)


def main():
    ap = argparse.ArgumentParser(description="SMTP Mailer native desktop app")
    ap.add_argument("--port", type=int, default=6570)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--data-dir", default=None,
                    help="Directory for config.properties, mailboxes.json, and WebView storage")
    ap.add_argument("--smoke-test", action="store_true",
                    help="Start server, verify HTTP endpoints, and exit without opening a window")
    args = ap.parse_args()

    server.DESKTOP_MODE = True
    data_dir = server.configure_data_dir(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    httpd = _bind_server(args.host, args.port)
    actual_port = httpd.server_address[1]
    url = f"http://{args.host}:{actual_port}/"

    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        if args.smoke_test:
            _run_smoke_test(url)
            return

        try:
            import webview
        except Exception as e:
            print(f"pywebview unavailable ({e}); opening in default browser: {url}", flush=True)
            webbrowser.open(url)
            t.join()
            return

        storage_dir = data_dir / "webview"
        storage_dir.mkdir(parents=True, exist_ok=True)

        webview.create_window(
            title="SMTP Mailer",
            url=url,
            width=1280,
            height=820,
            min_size=(900, 620),
            resizable=True,
            text_select=True,
        )
        try:
            webview.start(private_mode=False, storage_path=str(storage_dir))
        except Exception as e:
            # Graceful fallback on headless or minimal Linux installs lacking GTK/WebKit
            print(f"Native WebView failed to start ({e}); falling back to browser: {url}", flush=True)
            webbrowser.open(url)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
