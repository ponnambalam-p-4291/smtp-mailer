"""
Pure-Python stdlib SMTP sender fallback for SMTP Mailer.

Used automatically when Java is not installed on the machine, so colleagues on
Windows, macOS, or Linux can run the web UI with only Python 3 (no JDK needed).
Supports BASIC & OAUTH (XOAUTH2), STARTTLS / implicit SSL, HTML/plain body,
attachments, inline images, header-vs-envelope From, and raw .eml sending.
"""
import base64
import email.encoders
import email.mime.base
import email.mime.multipart
import email.mime.text
import email.utils
import io
import json
import mimetypes
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path


def _split_list(val: str) -> list:
    return [x.strip() for x in (val or "").split(",") if x.strip()]


def _as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")


def validate_header_name(name: str) -> str:
    n = (name or "").strip()
    if not n or not _HEADER_NAME_RE.match(n):
        raise ValueError(f"Invalid header name: '{name}' (use letters, digits, hyphens only)")
    return n


def validate_header_value(name: str, value: str) -> str:
    v = "" if value is None else str(value)
    if "\r" in v or "\n" in v:
        raise ValueError(f"Header '{name}' value must not contain CR or LF")
    return v


def resolve_header_ops(form: dict) -> tuple[list[tuple[str, str]], set[str]]:
    """Return (set_headers, remove_lower) from form shortcuts and custom header rows."""
    ordered: list[tuple[str, str]] = []
    remove_lower: set[str] = set()

    def put(name: str, value: str) -> None:
        n = validate_header_name(name)
        v = validate_header_value(n, value)
        nl = n.lower()
        ordered[:] = [(k, val) for k, val in ordered if k.lower() != nl]
        ordered.append((n, v))
        remove_lower.discard(nl)

    for row in form.get("headers") or []:
        if not isinstance(row, dict):
            continue
        raw_name = (row.get("name") or "").strip()
        if not raw_name:
            continue
        action = (row.get("action") or "set").strip().lower()
        if action == "remove":
            n = validate_header_name(raw_name)
            nl = n.lower()
            ordered[:] = [(k, val) for k, val in ordered if k.lower() != nl]
            remove_lower.add(nl)
        else:
            put(raw_name, (row.get("value") or "").strip())

    for key, hdr in (("inReplyTo", "In-Reply-To"), ("references", "References"), ("messageId", "Message-ID")):
        val = (form.get(key) or "").strip()
        if val:
            put(hdr, val)

    return ordered, remove_lower


def _fetch_oauth_token(cfg: dict) -> str:
    direct = (cfg.get("oauth.accessToken") or "").strip()
    if direct:
        return direct
    token_url = (cfg.get("oauth.tokenUrl") or "").strip()
    if not token_url:
        raise ValueError("oauth.tokenUrl is required for OAUTH mode.")
    grant = (cfg.get("oauth.grantType") or "client_credentials").strip()
    form = {"grant_type": grant}
    if cfg.get("oauth.clientId"):
        form["client_id"] = cfg["oauth.clientId"].strip()
    if cfg.get("oauth.clientSecret"):
        form["client_secret"] = cfg["oauth.clientSecret"].strip()
    if cfg.get("oauth.scope"):
        form["scope"] = cfg["oauth.scope"].strip()
    if grant == "refresh_token":
        if not cfg.get("oauth.refreshToken"):
            raise ValueError("oauth.refreshToken is required for refresh_token grant.")
        form["refresh_token"] = cfg["oauth.refreshToken"].strip()
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"OAuth token HTTP {e.code}: {detail}") from None
    token = data.get("access_token")
    if not token:
        raise RuntimeError("OAuth token response did not contain access_token.")
    return token


def _split_raw_eml(raw: bytes) -> tuple[bytes, bytes, bytes]:
    """Split raw .eml into (header_bytes, eol, body_bytes) without touching body bytes."""
    idx = raw.find(b"\r\n\r\n")
    if idx != -1:
        return raw[:idx], b"\r\n", raw[idx + 4:]
    idx = raw.find(b"\n\n")
    if idx != -1:
        return raw[:idx], b"\n", raw[idx + 2:]
    return raw, b"\r\n", b""


def _unfold_headers(head: bytes, eol: bytes) -> list[bytes]:
    logical = []
    for line in head.split(eol):
        if not line:
            continue
        if line[:1] in (b" ", b"\t") and logical:
            logical[-1] = logical[-1] + eol + line
        else:
            logical.append(line)
    return logical


def _header_value(logical: list[bytes], name: str) -> str:
    target = name.lower().encode("ascii")
    for h in logical:
        if b":" not in h:
            continue
        k, v = h.split(b":", 1)
        if k.strip().lower() == target:
            return v.replace(b"\r\n", b" ").replace(b"\n", b" ").decode("latin-1").strip()
    return ""


def _prepare_raw_eml(raw: bytes, form: dict, cfg: dict) -> tuple[bytes, str, list]:
    """Keep .eml body byte-for-byte; rewrite only supplied headers; always strip Bcc from wire bytes."""
    head, eol, body = _split_raw_eml(raw)
    logical = _unfold_headers(head, eol)

    ov_from = (form.get("from") or "").strip()
    ov_to = _split_list(form.get("to"))
    ov_cc = _split_list(form.get("cc"))
    ov_bcc = _split_list(form.get("bcc"))
    ov_reply = (form.get("replyTo") or "").strip()

    orig_from = _header_value(logical, "from")
    orig_to = _header_value(logical, "to")
    orig_cc = _header_value(logical, "cc")
    orig_bcc = _header_value(logical, "bcc")
    orig_msgid = _header_value(logical, "message-id")

    set_headers, remove_lower = resolve_header_ops(form)
    set_lower = {k.lower() for k, _ in set_headers}
    has_custom_msgid = "message-id" in set_lower
    remove_msgid = (not has_custom_msgid) and ("message-id" in remove_lower)

    drop = {b"bcc", b"message-id"}  # never transmit Bcc; randomize Message-ID unless overridden/removed
    if ov_from:
        drop.add(b"from")
    if ov_to:
        drop.add(b"to")
    if ov_cc:
        drop.add(b"cc")
    if ov_reply:
        drop.add(b"reply-to")
    for r in remove_lower:
        drop.add(r.encode("ascii"))
    for k in set_lower:
        drop.add(k.encode("ascii"))

    kept = []
    for h in logical:
        hname = h.split(b":", 1)[0].strip().lower() if b":" in h else h.strip().lower()
        if hname not in drop:
            kept.append(h)

    if ov_from and "from" not in set_lower:
        kept.append(b"From: " + ov_from.encode("utf-8"))
    if ov_to and "to" not in set_lower:
        kept.append(b"To: " + ", ".join(ov_to).encode("utf-8"))
    if ov_cc and "cc" not in set_lower:
        kept.append(b"Cc: " + ", ".join(ov_cc).encode("utf-8"))
    if ov_reply and "reply-to" not in set_lower:
        kept.append(b"Reply-To: " + ov_reply.encode("utf-8"))

    for k, v in set_headers:
        kept.append(f"{k}: {v}".encode("utf-8"))

    if not has_custom_msgid and not remove_msgid:
        # Generate a fresh unique Message-ID on every send (preserve original domain if valid)
        msgid_domain = "smtp-mailer.local"
        if "@" in orig_msgid:
            dom = orig_msgid.rsplit("@", 1)[-1].strip().rstrip(">").strip()
            if dom and all(c.isalnum() or c in ".-" for c in dom):
                msgid_domain = dom
        elif "@" in (ov_from or orig_from):
            _, parsed_addr = email.utils.parseaddr(ov_from or orig_from)
            if "@" in parsed_addr:
                msgid_domain = parsed_addr.rsplit("@", 1)[-1].strip()
        new_msgid = email.utils.make_msgid(domain=msgid_domain)
        kept.append(b"Message-ID: " + new_msgid.encode("ascii"))

    rebuilt = eol.join(kept) + eol + eol + body

    rcpt_sources = [
        ", ".join(ov_to) if ov_to else orig_to,
        ", ".join(ov_cc) if ov_cc else orig_cc,
        ", ".join(ov_bcc) if ov_bcc else orig_bcc,
    ]
    rcpts = [addr for _, addr in email.utils.getaddresses([s for s in rcpt_sources if s]) if addr]
    if not rcpts:
        raise ValueError("No recipients: the .eml has no To/Cc/Bcc and none were given.")

    env_override = (form.get("envelopeFrom") or "").strip()
    if env_override:
        env_from = env_override
    else:
        src_from = ov_from or orig_from or cfg.get("mail.from") or cfg.get("auth.username") or cfg.get("oauth.user") or ""
        _, parsed = email.utils.parseaddr(src_from)
        env_from = parsed or src_from

    return rebuilt, env_from, rcpts


def _build_mime(form: dict, cfg: dict, root: Path) -> tuple[bytes, str, list]:
    """Return (raw_bytes, envelope_from, recipients)."""
    eml_b64 = form.get("emlB64")
    eml_path = (form.get("emlPath") or "").strip()
    if eml_b64 or eml_path:
        raw = base64.b64decode(eml_b64.split(",", 1)[-1]) if eml_b64 else (
            Path(eml_path) if Path(eml_path).is_absolute() else root / eml_path
        ).read_bytes()
        return _prepare_raw_eml(raw, form, cfg)

    to_list = _split_list(form.get("to"))
    cc_list = _split_list(form.get("cc"))
    bcc_list = _split_list(form.get("bcc"))
    from_hdr = (form.get("from") or cfg.get("mail.from") or cfg.get("auth.username") or cfg.get("oauth.user") or "").strip()
    env_from = (form.get("envelopeFrom") or "").strip()
    if not env_from:
        _, parsed = email.utils.parseaddr(from_hdr)
        env_from = parsed or from_hdr

    if not to_list:
        raise ValueError("To is required.")

    subject_file = (form.get("subjectFile") or "").strip()
    if subject_file:
        p = Path(subject_file) if Path(subject_file).is_absolute() else root / subject_file
        lines = p.read_text(encoding="utf-8").splitlines()
        subject = lines[0] if lines else ""
    else:
        subject = form.get("subject") or ""

    body_file = (form.get("bodyFile") or "").strip()
    if body_file:
        p = Path(body_file) if Path(body_file).is_absolute() else root / body_file
        body = p.read_text(encoding="utf-8")
    else:
        body = form.get("body") or ""

    subtype = "html" if _as_bool(form.get("html")) else "plain"
    body_part = email.mime.text.MIMEText(body, subtype, "utf-8")

    inlines = _split_list(form.get("inline"))
    attaches = _split_list(form.get("attach"))

    if inlines:
        related = email.mime.multipart.MIMEMultipart("related")
        related.attach(body_part)
        for spec in inlines:
            if "=" in spec:
                cid, fpath = spec.split("=", 1)
            else:
                fpath = spec
                cid = Path(fpath).name
            p = Path(fpath.strip())
            if not p.is_absolute():
                p = root / p
            ctype, _ = mimetypes.guess_type(str(p))
            maintype, sub = (ctype or "application/octet-stream").split("/", 1)
            part = email.mime.base.MIMEBase(maintype, sub)
            part.set_payload(p.read_bytes())
            email.encoders.encode_base64(part)
            part.add_header("Content-ID", f"<{cid.strip()}>")
            part.add_header("Content-Disposition", "inline", filename=p.name)
            related.attach(part)
        content = related
    else:
        content = body_part

    if attaches:
        msg = email.mime.multipart.MIMEMultipart("mixed")
        msg.attach(content)
        for fpath in attaches:
            p = Path(fpath)
            if not p.is_absolute():
                p = root / p
            ctype, _ = mimetypes.guess_type(str(p))
            maintype, sub = (ctype or "application/octet-stream").split("/", 1)
            part = email.mime.base.MIMEBase(maintype, sub)
            part.set_payload(p.read_bytes())
            email.encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=p.name)
            msg.attach(part)
    else:
        msg = content

    if from_hdr:
        msg["From"] = from_hdr
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    if (form.get("replyTo") or "").strip():
        msg["Reply-To"] = form["replyTo"].strip()
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid()

    set_headers, remove_lower = resolve_header_ops(form)
    for r in remove_lower:
        del msg[r]
    for k, v in set_headers:
        del msg[k]
        msg[k] = v

    rcpts = [addr for _, addr in email.utils.getaddresses(to_list + cc_list + bcc_list) if addr]
    if not rcpts:
        raise ValueError("No valid recipient addresses found.")
    return msg.as_bytes(), env_from, rcpts


def stream_send(form: dict, saved_cfg: dict, root: Path, emit) -> None:
    """Send mail via stdlib smtplib and emit the same NDJSON progress events."""
    def step(key, label, state, detail=None):
        ev = {"t": "step", "key": key, "label": label, "state": state}
        if detail:
            ev["detail"] = detail
        emit(ev)

    cfg = {}
    for k in (
        "smtp.host", "smtp.port", "smtp.starttls", "smtp.ssl",
        "auth.mode", "auth.username", "auth.password",
        "oauth.user", "oauth.tokenUrl", "oauth.clientId", "oauth.clientSecret",
        "oauth.scope", "oauth.grantType", "oauth.refreshToken", "oauth.mechanism",
        "oauth.accessToken", "mail.from", "auth.debug", "mail.debug",
    ):
        v = form.get(k)
        if isinstance(v, bool):
            cfg[k] = "true" if v else "false"
        else:
            s = (v or "").strip()
            if not s and k in ("auth.password", "oauth.clientSecret", "oauth.accessToken", "oauth.refreshToken"):
                s = saved_cfg.get(k, "")
            cfg[k] = s

    host = cfg.get("smtp.host") or ""
    if not host:
        step("conn", "SMTP host is required", "fail", "Configure smtp.host in Server & Auth.")
        emit({"t": "result", "ok": False, "code": 2, "command": "(built-in Python SMTP)", "output": "Error: smtp.host is required."})
        return
    use_ssl = _as_bool(cfg.get("smtp.ssl"))
    use_starttls = _as_bool(cfg.get("smtp.starttls"))
    port = int(cfg.get("smtp.port") or (465 if use_ssl else 587))
    auth_mode = (cfg.get("auth.mode") or "BASIC").upper()
    log_buf = io.StringIO()
    connected = False
    authed = False

    try:
        raw, env_from, rcpts = _build_mime(form, cfg, root)
        is_eml = bool(form.get("emlB64") or (form.get("emlPath") or "").strip())
        step("load", "Message loaded" + (" (.eml)" if is_eml else "") + " [Python SMTP]", "done")
        step("conn", f"Connecting to {host}:{port}…", "active")

        ctx = ssl.create_default_context()
        with redirect_stderr(log_buf):
            smtp = smtplib.SMTP_SSL(host, port, timeout=60, context=ctx) if use_ssl else smtplib.SMTP(host, port, timeout=60)
            smtp.set_debuglevel(1)
            try:
                smtp.ehlo()
                if use_starttls and not use_ssl:
                    smtp.starttls(context=ctx)
                    smtp.ehlo()
                connected = True
                step("conn", f"Connected to {host}:{port}", "done")
                step("auth", "Authenticating…", "active")

                if auth_mode == "OAUTH":
                    user = cfg.get("oauth.user") or cfg.get("auth.username") or ""
                    token = _fetch_oauth_token(cfg)
                    auth_str = f"user={user}\x01auth=Bearer {token}\x01\x01".encode("utf-8")
                    b64 = base64.b64encode(auth_str).decode("ascii")
                    code, resp = smtp.docmd("AUTH", f"XOAUTH2 {b64}")
                    if code != 235:
                        raise smtplib.SMTPAuthenticationError(code, resp)
                else:
                    user = cfg.get("auth.username") or ""
                    pwd = cfg.get("auth.password") or ""
                    if user:
                        smtp.login(user, pwd)

                authed = True
                step("auth", "Authenticated", "done")
                step("send", "Sending message…", "active")
                smtp.sendmail(env_from, rcpts, raw)
            finally:
                try:
                    smtp.quit()
                except Exception:
                    pass

        step("send", "Mail sent", "done")
        out = log_buf.getvalue().strip()
        summary = f"Message sent to: {', '.join(rcpts)}"
        emit({
            "t": "result",
            "ok": True,
            "code": 0,
            "command": f"python3 built-in smtplib -> {host}:{port} ({auth_mode})",
            "output": (out + "\n\n" + summary).strip(),
        })
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        if not connected:
            step("conn", "Could not connect to SMTP server", "fail", detail)
        elif not authed:
            step("auth", "Authentication failed", "fail", detail)
        else:
            step("send", "Mail failed to send", "fail", detail)
        out = (log_buf.getvalue().strip() + "\n" + detail).strip()
        emit({
            "t": "result",
            "ok": False,
            "code": 1,
            "command": f"python3 built-in smtplib -> {host}:{port} ({auth_mode})",
            "output": out,
        })
