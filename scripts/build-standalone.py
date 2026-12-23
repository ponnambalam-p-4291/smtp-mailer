#!/usr/bin/env python3
"""
Build the standalone native desktop SMTP Mailer app (pywebview + PyInstaller).

Outputs:
  macOS:   dist/SMTP Mailer.app  (+ dist/<name>.zip when --zip is passed)
  Windows: dist/<name>.exe
  Linux:   dist/<name>

Usage:
  python3 scripts/build-standalone.py --smoke-test
  python3 scripts/build-standalone.py --name SMTP-Mailer-macos-arm64 --zip --smoke-test
"""
import argparse
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DISPLAY_NAME = "SMTP Mailer"
BUNDLE_ID = "com.ponnambalam.smtpmailer"


def default_name() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        sys_name = "macos"
    arch = platform.machine().lower()
    arch_map = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
    arch = arch_map.get(arch, arch)
    return f"SMTP-Mailer-{sys_name}-{arch}"


def build(name: str, version: str, make_zip: bool) -> tuple[Path, Path]:
    """Return (executable_to_smoke_test, primary_dist_artifact)."""
    sep = ";" if os.name == "nt" else ":"
    is_mac = sys.platform == "darwin"
    is_win = os.name == "nt"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--paths", str(ROOT / "webapp"),
        "--add-data", f"{ROOT / 'webapp' / 'index.html'}{sep}webapp",
        "--hidden-import", "server",
        "--hidden-import", "imap_mailbox",
        "--hidden-import", "py_smtp",
        "--collect-all", "webview",
    ]

    if is_mac:
        # --onedir inside a .app bundle gives instant (<0.5s) startup on macOS!
        cmd.extend([
            "--onedir",
            "--name", APP_DISPLAY_NAME,
            "--osx-bundle-identifier", BUNDLE_ID,
            "--icon", str(ROOT / "assets" / "app-icon.icns"),
        ])
    elif is_win:
        cmd.extend([
            "--onefile",
            "--name", name,
            "--icon", str(ROOT / "assets" / "app-icon.ico"),
        ])
    else:
        cmd.extend([
            "--onefile",
            "--name", name,
        ])

    cmd.append(str(ROOT / "webapp" / "desktop.py"))

    print("Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    dist = ROOT / "dist"
    if is_mac:
        app_bundle = dist / f"{APP_DISPLAY_NAME}.app"
        if not app_bundle.is_dir():
            raise FileNotFoundError(f"Expected macOS app bundle not found: {app_bundle}")
        # Stamp version into Info.plist
        plist_path = app_bundle / "Contents" / "Info.plist"
        with plist_path.open("rb") as f:
            pl = plistlib.load(f)
        pl["CFBundleShortVersionString"] = version
        pl["CFBundleVersion"] = version
        pl["NSHighResolutionCapable"] = True
        with plist_path.open("wb") as f:
            plistlib.dump(pl, f)
        # Re-sign ad-hoc after Info.plist update
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)], check=True)

        exe = app_bundle / "Contents" / "MacOS" / APP_DISPLAY_NAME
        artifact = app_bundle
        if make_zip:
            zip_path = dist / f"{name}.zip"
            if zip_path.exists():
                zip_path.unlink()
            # Use ditto on macOS to preserve symlinks, permissions, and bundle metadata
            subprocess.run(
                ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_bundle), str(zip_path)],
                check=True,
            )
            size_mb = zip_path.stat().st_size / (1024 * 1024)
            print(f"Packaged {zip_path} ({size_mb:.1f} MB)", flush=True)
            artifact = zip_path
        else:
            print(f"Built {app_bundle}", flush=True)
        return exe, artifact

    exe = dist / (name + (".exe" if is_win else ""))
    if not exe.exists():
        raise FileNotFoundError(f"Expected binary not found: {exe}")
    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f"Built {exe} ({size_mb:.1f} MB)", flush=True)
    return exe, exe


def smoke_test(exe: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="smtp-mailer-smoke-") as tmp:
        res = subprocess.run(
            [str(exe), "--smoke-test", "--port", "16581", "--data-dir", tmp],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        print(res.stdout, end="", flush=True)
        if res.returncode != 0:
            raise RuntimeError(f"Smoke test failed with exit code {res.returncode}")
    print(f"Smoke test PASSED for {exe.name}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default=default_name())
    ap.add_argument("--version", default="0.2.0")
    ap.add_argument("--zip", action="store_true", help="Zip the macOS .app bundle for release distribution")
    ap.add_argument("--smoke-test", action="store_true")
    args = ap.parse_args()
    exe, _ = build(args.name, args.version, args.zip)
    if args.smoke_test:
        smoke_test(exe)


if __name__ == "__main__":
    main()
