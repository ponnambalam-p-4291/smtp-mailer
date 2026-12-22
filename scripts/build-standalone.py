#!/usr/bin/env python3
"""
Build a standalone, zero-dependency SMTP Mailer executable using PyInstaller.

  python3 scripts/build-standalone.py
  python3 scripts/build-standalone.py --name smtp-mailer-macos-arm64 --smoke-test
"""
import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def default_name() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        sys_name = "macos"
    arch = platform.machine().lower()
    arch_map = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
    arch = arch_map.get(arch, arch)
    return f"smtp-mailer-{sys_name}-{arch}"


def build(name: str) -> Path:
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name", name,
        "--paths", str(ROOT / "webapp"),
        "--add-data", f"{ROOT / 'webapp' / 'index.html'}{sep}webapp",
        "--hidden-import", "imap_mailbox",
        "--hidden-import", "py_smtp",
        str(ROOT / "webapp" / "server.py"),
    ]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    exe = ROOT / "dist" / (name + (".exe" if os.name == "nt" else ""))
    if not exe.exists():
        raise FileNotFoundError(f"Expected binary not found: {exe}")
    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f"Built {exe} ({size_mb:.1f} MB)")
    return exe


def smoke_test(exe: Path) -> None:
    port = 16579
    with tempfile.TemporaryDirectory(prefix="smtp-mailer-smoke-") as tmp:
        proc = subprocess.Popen(
            [str(exe), "--no-open", "--port", str(port), "--data-dir", tmp],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            ready = False
            last_err = ""
            for _ in range(120):
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    raise RuntimeError(f"Binary exited prematurely ({proc.returncode}):\n{out}")
                try:
                    with urllib.request.urlopen(f"{url}/api/defaults", timeout=1) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        assert data["runtime"]["engine"] == "python", data
                        ready = True
                        break
                except Exception as e:
                    last_err = str(e)
                    time.sleep(0.25)
            if not ready:
                raise RuntimeError(f"Timed out waiting for standalone binary to start ({last_err}).")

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

            print(f"Smoke test PASSED for {exe.name}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default=default_name())
    ap.add_argument("--smoke-test", action="store_true")
    args = ap.parse_args()
    exe = build(args.name)
    if args.smoke_test:
        smoke_test(exe)


if __name__ == "__main__":
    main()
