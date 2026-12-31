#!/usr/bin/env python3
"""
SMTP Mailer web UI.

A tiny local-only web front-end for the smtp-mailer CLI. It exposes every option
the script supports (server/auth config + per-message fields) as a form, builds
the matching command line, invokes the prebuilt jar, and streams the result back.

  python3 webapp/server.py            # http://127.0.0.1:6566
  python3 webapp/server.py --port 7000

Bound to 127.0.0.1 only. It reads config.properties / message.properties for its
default values and never sends secrets to the browser (only whether one is set).
"""
import argparse
import http.server
import json
import os
import platform
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path

import imap_mailbox as mailbox_api
import py_smtp

FROZEN = getattr(sys, "frozen", False)
DESKTOP_MODE = False
if FROZEN:
    _MEI = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    WEBAPP = (_MEI / "webapp") if (_MEI / "webapp" / "index.html").exists() else _MEI
    ROOT = Path.cwd()
    _EXE_DIR = Path(sys.executable).resolve().parent
    if os.environ.get("SMTP_MAILER_DATA_DIR"):
        DATA_DIR = Path(os.environ["SMTP_MAILER_DATA_DIR"])
    elif (_EXE_DIR / "config.properties").exists() or (_EXE_DIR / "mailboxes.json").exists():
        DATA_DIR = _EXE_DIR
    else:
        DATA_DIR = Path.home() / ".smtp-mailer"
else:
    ROOT = Path(__file__).resolve().parent.parent          # the smtp-mailer project
    WEBAPP = Path(__file__).resolve().parent
    DATA_DIR = Path(os.environ["SMTP_MAILER_DATA_DIR"]) if os.environ.get("SMTP_MAILER_DATA_DIR") else None

CONFIG_FILE = (DATA_DIR / "config.properties") if DATA_DIR else (ROOT / "config.properties")
MESSAGE_FILE = (DATA_DIR / "message.properties") if DATA_DIR else (ROOT / "message.properties")
BUNDLED_JAR = WEBAPP / "lib" / "smtp-mailer.jar"   # self-contained; shipped with the app
JAR = ROOT / "target" / "smtp-mailer.jar"
CLASSES = ROOT / "target" / "classes"
MAIN = "com.zoho.mailtools.smtp.SmtpMailer"


def java_bin() -> str | None:
    """Find an executable java binary across macOS, Linux, and Windows."""
    exe = "java.exe" if os.name == "nt" else "java"
    jh = os.environ.get("JAVA_HOME")
    if jh and (Path(jh) / "bin" / exe).exists():
        return str(Path(jh) / "bin" / exe)
    found = shutil.which("java")
    if found:
        return found
    if os.name == "nt":
        roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Java",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Eclipse Adoptium",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft",
        ]
    else:
        roots = [
            Path("/Library/Java/JavaVirtualMachines"),
            Path("/opt/homebrew/opt"),
            Path("/usr/lib/jvm"),
            Path("/usr/libexec"),
        ]
    for b in roots:
        if b.is_dir():
            for pat in (f"*/bin/{exe}", f"*/Contents/Home/bin/{exe}"):
                for j in b.glob(pat):
                    return str(j)
    return None


def has_build() -> bool:
    return BUNDLED_JAR.exists() or JAR.exists() or (CLASSES.is_dir() and any(CLASSES.rglob("*.class")))


def can_run_java() -> bool:
    if FROZEN:
        return bool(java_bin() and BUNDLED_JAR.exists())
    return bool(java_bin() and has_build())


def java_cmd() -> list:
    """Run the mailer. Prefer the self-contained bundled jar (needs no Maven / .m2).
    Fall back to freshly compiled classes over the build jar for local development."""
    jb = java_bin() or "java"
    if BUNDLED_JAR.exists():
        return [jb, "-jar", str(BUNDLED_JAR)]
    if CLASSES.is_dir() and any(CLASSES.rglob("*.class")) and JAR.exists():
        return [jb, "-cp", f"{CLASSES}{os.pathsep}{JAR}", MAIN]
    return [jb, "-jar", str(JAR)]

# Server/auth keys written into the temp --config file, in a sensible order.
CONFIG_KEYS = [
    "smtp.host", "smtp.port", "smtp.starttls", "smtp.ssl",
    "auth.mode", "auth.username", "auth.password",
    "oauth.user", "oauth.tokenUrl", "oauth.clientId", "oauth.clientSecret",
    "oauth.scope", "oauth.grantType", "oauth.refreshToken", "oauth.mechanism",
    "oauth.accessToken", "oauth.tokenCache",
    "auth.debug", "mail.debug", "mail.from",
]
SECRET_KEYS = {"auth.password", "oauth.clientSecret", "oauth.accessToken", "oauth.refreshToken"}


def load_props(path: Path) -> dict:
    """Minimal .properties reader (key=value, ignores comments / blanks)."""
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s[0] in "#!":
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def defaults() -> dict:
    """Prefill values for the form: config + message files, secrets masked."""
    cfg = load_props(CONFIG_FILE)
    msg = load_props(MESSAGE_FILE)
    # Merge message keys that may also live in config.
    safe_cfg = {}
    for k, v in cfg.items():
        if k in SECRET_KEYS:
            safe_cfg[k] = ""  # never leak the secret value
        else:
            safe_cfg[k] = v
    has_secret = {k: bool(cfg.get(k)) for k in SECRET_KEYS}
    return {
        "config": safe_cfg,
        "message": msg,
        "hasSecret": has_secret,
        "runtime": {
            "engine": "java" if can_run_java() else "python",
            "hasJava": False if FROZEN else bool(java_bin()),
            "hasBuild": has_build(),
            "platform": platform.system(),
            "desktop": DESKTOP_MODE,
        },
    }


def save_config_defaults(form: dict) -> dict:
    """Persist server/auth defaults to CONFIG_FILE (mode 0600),
    keeping existing secrets when left blank in the UI."""
    cfg_path = CONFIG_FILE
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    saved = load_props(cfg_path)
    lines = ["# Saved from SMTP Mailer web UI."]
    for k in CONFIG_KEYS:
        raw = form.get(k)
        if isinstance(raw, bool):
            v = "true" if raw else "false"
        else:
            v = (raw or "").strip()
        if not v and k in SECRET_KEYS:
            v = saved.get(k, "")
        if v == "":
            continue
        lines.append(f"{k}={v}")
    tmp = cfg_path.with_suffix(".properties.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, cfg_path)
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return {"ok": True, "defaults": defaults()}


def build_config_file(form: dict, force_mail_debug: bool = False) -> Path:
    """Write a temp --config properties file from the form; reuse saved secrets
    when a secret field was left blank. With force_mail_debug the SMTP wire log is
    turned on so the server can report connection progress (it prints no secrets)."""
    saved = load_props(CONFIG_FILE)
    fd, name = tempfile.mkstemp(prefix="smtp-web-cfg-", suffix=".properties")
    os.close(fd)
    p = Path(name)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    lines = ["# Generated by the SMTP Mailer web UI (temporary; deleted after send)."]
    for k in CONFIG_KEYS:
        raw = form.get(k)
        if isinstance(raw, bool):           # checkboxes (starttls, ssl, debug) arrive as JSON bools
            v = "true" if raw else "false"
        else:
            v = (raw or "").strip()
        if k == "mail.debug" and force_mail_debug:
            v = "true"
        if not v and k in SECRET_KEYS:
            v = saved.get(k, "")          # keep the existing secret
        if v == "":
            continue
        lines.append(f"{k}={v}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def write_temp_text(text: str, suffix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix="smtp-web-", suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return Path(name)


def redact(cmd: list, cfg_path: Path) -> str:
    """A copy of the command line safe to show (temp paths labelled)."""
    def label(c):
        if c == str(cfg_path):
            return "<config>"
        if c.startswith(tempfile.gettempdir()) and c.endswith(".eml"):
            return "<uploaded.eml>"
        return shell_quote(c)
    return " ".join(label(c) for c in cmd)


def shell_quote(s: str) -> str:
    if s and re.fullmatch(r"[A-Za-z0-9_\-./@:=]+", s):
        return s
    return "'" + s.replace("'", "'\\''") + "'"


def write_temp_eml(form: dict, tmp: list) -> Path:
    """Decode an uploaded .eml (base64 in emlB64) to a temp file, or use emlPath."""
    import base64
    b64 = form.get("emlB64")
    if b64:
        raw = base64.b64decode(b64.split(",", 1)[-1])  # tolerate a data: URL prefix
        fd, name = tempfile.mkstemp(prefix="smtp-web-", suffix=".eml")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        p = Path(name)
        tmp.append(p)
        return p
    path = (form.get("emlPath") or "").strip()
    if path:
        return Path(path)
    return None


def build_command(form: dict, cfg_path: Path, tmp: list) -> list:
    cmd = java_cmd() + ["--config", str(cfg_path)]

    def add_list(flag, value):
        v = (value or "").strip()
        if v:
            cmd.extend([flag, v])

    add_list("--to", form.get("to"))
    add_list("--cc", form.get("cc"))
    add_list("--bcc", form.get("bcc"))

    if (form.get("from") or "").strip():
        cmd.extend(["--from", form["from"].strip()])
    if (form.get("envelopeFrom") or "").strip():
        cmd.extend(["--envelope-from", form["envelopeFrom"].strip()])
    if form.get("rawFrom"):
        cmd.append("--raw-from")
    if (form.get("replyTo") or "").strip():
        cmd.extend(["--reply-to", form["replyTo"].strip()])
    if (form.get("inReplyTo") or "").strip():
        cmd.extend(["--in-reply-to", form["inReplyTo"].strip()])
    if (form.get("references") or "").strip():
        cmd.extend(["--references", form["references"].strip()])
    if (form.get("messageId") or "").strip():
        cmd.extend(["--message-id", form["messageId"].strip()])
    for row in form.get("headers") or []:
        if not isinstance(row, dict):
            continue
        name = (row.get("name") or "").strip()
        if not name:
            continue
        action = (row.get("action") or "set").strip().lower()
        if action == "remove":
            cmd.extend(["--remove-header", name])
        else:
            val = (row.get("value") or "").strip()
            cmd.extend(["--header", f"{name}: {val}"])

    # EML mode: send the file verbatim; the address and header flags above override its headers.
    # No subject/body/attachment/inline/html may be combined with --eml.
    eml = write_temp_eml(form, tmp)
    if eml is not None:
        cmd.extend(["--eml", str(eml)])
        return cmd

    # Subject: inline text or a file path.
    if (form.get("subjectFile") or "").strip():
        cmd.extend(["--subject-file", form["subjectFile"].strip()])
    elif (form.get("subject") or "") != "":
        cmd.extend(["--subject", form["subject"]])

    # Body: inline text or a file path.
    if (form.get("bodyFile") or "").strip():
        cmd.extend(["--body-file", form["bodyFile"].strip()])
    else:
        body = form.get("body", "")
        if body != "":
            cmd.extend(["--body", body])

    if form.get("html"):
        cmd.append("--html")

    add_list("--attach", form.get("attach"))
    add_list("--inline", form.get("inline"))
    return cmd


def _extract_error(output: str) -> str:
    """Pull a concise exception summary out of the mailer/Java output."""
    lines = [l.rstrip() for l in output.splitlines()]
    picks = []
    for l in lines:
        s = l.strip()
        if s.startswith("Error:") or s.startswith("Failed to send message:") \
                or "Exception" in s or "AuthenticationFailed" in s or s.startswith("535") \
                or s.startswith("530") or "Couldn't connect" in s:
            picks.append(s)
        if len(picks) >= 3:
            break
    if picks:
        return "  ".join(dict.fromkeys(picks))[:400]
    # last non-empty line as a fallback
    for l in reversed(lines):
        if l.strip():
            return l.strip()[:400]
    return "Send failed (no diagnostic output)."


def stream_send(form: dict, emit) -> None:
    """Run the mailer and emit NDJSON progress events as it goes:
       {"t":"step","key":...,"label":...,"state":"active|done|fail","detail":...}
       {"t":"result","ok":..,"code":..,"command":..,"output":..}
    """
    def step(key, label, state, detail=None):
        ev = {"t": "step", "key": key, "label": label, "state": state}
        if detail:
            ev["detail"] = detail
        emit(ev)

    if not can_run_java():
        saved = load_props(CONFIG_FILE)
        py_smtp.stream_send(form, saved, ROOT, emit)
        return

    tmp = []
    cfg_path = build_config_file(form, force_mail_debug=True)
    tmp.append(cfg_path)
    try:
        cmd = build_command(form, cfg_path, tmp)
        shown = redact(cmd, cfg_path)
        is_eml = bool(form.get("emlB64") or (form.get("emlPath") or "").strip())
        step("load", "Message loaded" + (" (.eml)" if is_eml else ""), "done")
        step("conn", "Connecting to SMTP server…", "active")

        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        out = []
        connected = False
        authed = False
        sent = False
        for line in proc.stdout:
            out.append(line)
            low = line.lower()
            if not connected and ("connected to host" in low or line.strip().startswith("220")):
                connected = True
                step("conn", "Connected to SMTP server", "done")
                step("auth", "Authenticating…", "active")
            if connected and not authed and ("235 " in line or "authentication successful" in low):
                authed = True
                step("auth", "Authenticated", "done")
                step("send", "Sending message…", "active")
            if "message sent to:" in low:
                sent = True

        proc.wait()
        code = proc.returncode
        output = "".join(out).strip() or "(no output)"
        ok = code == 0

        if ok:
            if not authed:   # some servers skip an explicit 235 in the captured log
                step("auth", "Authenticated", "done")
            step("send", "Mail sent", "done")
        else:
            detail = _extract_error(output)
            if not connected:
                step("conn", "Could not connect to SMTP server", "fail", detail)
            elif not authed:
                step("auth", "Authentication failed", "fail", detail)
            else:
                step("send", "Mail failed to send", "fail", detail)
        emit({"t": "result", "ok": ok, "code": code, "command": shown, "output": output})
    except Exception as e:  # noqa
        emit({"t": "step", "key": "send", "label": "Mailer error", "state": "fail",
              "detail": f"{type(e).__name__}: {e}"})
        emit({"t": "result", "ok": False, "code": None, "command": "", "output": f"{type(e).__name__}: {e}"})
    finally:
        for f in tmp:
            try:
                f.unlink()
            except OSError:
                pass


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html", "/mailbox", "/mailbox.html"):
            html = (WEBAPP / "index.html").read_text(encoding="utf-8")
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/api/defaults":
            return self._send(200, json.dumps(defaults()))
        if path.startswith("/oauth/callback"):
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            return self._send(200, mailbox_api.oauth_callback(query), "text/html; charset=utf-8")
        self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if self.path == "/api/open-external":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, json.dumps({"ok": False, "error": "Bad JSON"}))
            url = (body.get("url") or "").strip()
            if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
                return self._send(400, json.dumps({"ok": False, "error": "Disallowed URL scheme"}))
            opened = webbrowser.open(url)
            return self._send(200, json.dumps({"ok": bool(opened)}))
        if self.path == "/api/config/save":
            length = int(self.headers.get("Content-Length", 0))
            try:
                form = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, json.dumps({"ok": False, "error": "Bad JSON"}))
            try:
                return self._send(200, json.dumps(save_config_defaults(form)))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)}))
        if self.path.startswith("/api/mailbox/"):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._send(415, json.dumps({"ok": False, "error": "JSON only"}))
            length = int(self.headers.get("Content-Length", 0))
            try:
                form = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, json.dumps({"ok": False, "error": "Bad JSON"}))
            result = mailbox_api.handle(self.path, form, load_props, CONFIG_FILE)
            return self._send(200, json.dumps(result))
        if self.path != "/api/send":
            return self._send(404, json.dumps({"error": "not found"}))
        length = int(self.headers.get("Content-Length", 0))
        try:
            form = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, json.dumps({"ok": False, "output": "Bad JSON"}))
        # Stream newline-delimited JSON progress events as the send runs.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def emit(obj):
            try:
                self.wfile.write((json.dumps(obj) + "\n").encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        try:
            stream_send(form, emit)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # quieter console
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def configure_data_dir(data_dir: str | Path | None) -> Path:
    global DATA_DIR, CONFIG_FILE, MESSAGE_FILE
    if data_dir:
        DATA_DIR = Path(data_dir).expanduser().resolve()
        CONFIG_FILE = DATA_DIR / "config.properties"
        MESSAGE_FILE = DATA_DIR / "message.properties"
        mailbox_api.set_store(DATA_DIR / "mailboxes.json")
    return CONFIG_FILE.parent


def _already_running(host: str, port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/defaults", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    global DATA_DIR, CONFIG_FILE, MESSAGE_FILE
    ap = argparse.ArgumentParser(description="SMTP Mailer local web UI")
    ap.add_argument("--port", type=int, default=6570)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", dest="open_browser", action="store_true", default=FROZEN,
                    help="Open the UI in the default browser (default for standalone binary)")
    ap.add_argument("--no-open", dest="open_browser", action="store_false",
                    help="Do not automatically open the browser")
    ap.add_argument("--data-dir", default=None,
                    help="Directory for config.properties and mailboxes.json")
    args = ap.parse_args()

    if args.data_dir:
        DATA_DIR = Path(args.data_dir).expanduser().resolve()
        CONFIG_FILE = DATA_DIR / "config.properties"
        MESSAGE_FILE = DATA_DIR / "message.properties"
        mailbox_api.set_store(DATA_DIR / "mailboxes.json")

    url = f"http://{args.host}:{args.port}/"
    try:
        httpd = Server((args.host, args.port), Handler)
    except OSError as e:
        if args.open_browser and _already_running(args.host, args.port):
            print(f"SMTP Mailer is already running at {url} — opening browser.")
            webbrowser.open(url)
            return
        print(f"Cannot bind to {url} ({e}). Is SMTP Mailer already running?", file=sys.stderr)
        sys.exit(1)

    with httpd:
        engine = "bundled jar" if (java_bin() and BUNDLED_JAR.exists()) else ("target build" if can_run_java() else "built-in Python SMTP (standalone)")
        print(f"SMTP Mailer web UI  ->  {url}", flush=True)
        print(f"Data:    {CONFIG_FILE.parent}", flush=True)
        print(f"Engine:  {engine}", flush=True)
        if not FROZEN and java_bin():
            print(f"Java:    {java_bin()}", flush=True)
        if args.open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
