"""
Mailbox helpers for the SMTP Mailer web UI: list, preview and delete mails.

Each mailbox has a protocol and an auth type:

  protocol  auth       how it connects
  --------  ---------  ------------------------------------------------------------
  imap      password   IMAP LOGIN with a password / app password
  imap      code       IMAP AUTHENTICATE XOAUTH2, token from a browser sign-in
                       (authorization code + PKCE, refresh token kept)
  imap      client     IMAP AUTHENTICATE XOAUTH2, app-only token (client credentials;
                       Microsoft needs the Exchange service principal set up)
  graph     client     Microsoft Graph, app-only token (Mail.ReadWrite application)
  graph     code       Microsoft Graph, token from a browser sign-in (delegated)

Accounts:
  * "smtp"  - the SMTP login from config.properties (auth.username / auth.password).
  * others  - saved in webapp/mailboxes.json (mode 0600). Passwords, client secrets and
              refresh tokens stay on this machine and are never sent to the browser.

Deleting:
  * mode "trash"     - move to the Trash / Deleted Items folder.
  * mode "permanent" - IMAP: set \\Deleted and expunge only those UIDs;
                       Graph: permanentDelete.
"""
import base64
import email
import email.header
import email.utils
import hashlib
import html
import imaplib
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import sys

import py_smtp

WEBAPP = Path(__file__).resolve().parent


def _default_store() -> Path:
    if os.environ.get("SMTP_MAILER_DATA_DIR"):
        return Path(os.environ["SMTP_MAILER_DATA_DIR"]) / "mailboxes.json"
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "config.properties").exists() or (exe_dir / "mailboxes.json").exists():
            return exe_dir / "mailboxes.json"
        return Path.home() / ".smtp-mailer" / "mailboxes.json"
    return WEBAPP / "mailboxes.json"


STORE = _default_store()


def set_store(path: Path) -> None:
    global STORE
    STORE = Path(path)
DEFAULT_HOST = "imap.zoho.com"
DEFAULT_PORT = 993
SUBJECT_MAX = 300          # characters shown in the list (subjects can be 200 KB)
BATCH = 50                 # UIDs fetched per IMAP FETCH command
GRAPH = "https://graph.microsoft.com/v1.0"
PENDING_TTL = 600          # seconds a browser sign-in may take

_UID_RE = re.compile(r"^\d{1,10}$")
_GRAPH_ID_RE = re.compile(r"^[A-Za-z0-9_=+/-]{1,512}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9.-]{1,100}$")
_CLIENT_RE = re.compile(r"^[A-Za-z0-9._~-]{1,200}$")
_REDIRECT_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{2,5})?/oauth/callback$")

PROVIDERS = {
    "microsoft": {
        "label": "Microsoft 365",
        "auth": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "imap_host": "outlook.office365.com",
        "scope": {
            ("imap", "code"): "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
            ("imap", "client"): "https://outlook.office365.com/.default",
            ("graph", "code"): "https://graph.microsoft.com/Mail.ReadWrite "
                               "https://graph.microsoft.com/Mail.ReadWrite.Shared offline_access",
            ("graph", "client"): "https://graph.microsoft.com/.default",
        },
        "extra": {"prompt": "select_account"},
    },
    "google": {
        "label": "Google",
        "auth": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "imap_host": "imap.gmail.com",
        "scope": {("imap", "code"): "https://mail.google.com/"},
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "custom": {"label": "Custom", "scope": {}, "extra": {}},
}


class MailboxError(Exception):
    pass


# ======================================================================
# account store
# ======================================================================

_LOCK = threading.Lock()


def _load_store() -> dict:
    if not STORE.exists():
        return {}
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_store(data: dict) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, STORE)
    try:
        os.chmod(STORE, 0o600)
    except OSError:
        pass


def _account_id(user: str, protocol: str, auth: str) -> str:
    # Plain IMAP keeps the bare address (the format used before OAuth support).
    return user if (protocol, auth) == ("imap", "password") else f"{protocol}-{auth}:{user}"


def _normalise(acc_id: str, a: dict) -> dict:
    protocol = a.get("protocol", "imap")
    auth = a.get("auth", "password")
    provider = a.get("provider", "microsoft" if protocol == "graph" else "")
    return {
        "id": acc_id, "user": a.get("user") or acc_id, "protocol": protocol, "auth": auth,
        "provider": provider, "tenant": a.get("tenant", ""), "clientId": a.get("clientId", ""),
        "clientSecret": a.get("clientSecret", ""), "refreshToken": a.get("refreshToken", ""),
        "authUrl": a.get("authUrl", ""), "tokenUrl": a.get("tokenUrl", ""), "scope": a.get("scope", ""),
        "host": a.get("host", DEFAULT_HOST), "port": int(a.get("port", DEFAULT_PORT)),
        "password": a.get("password", ""), "source": "saved",
    }


def _smtp_account(load_props, config_path: Path):
    cfg = load_props(config_path)
    user = cfg.get("auth.username", "")
    if not user:
        return None
    acc = _normalise("smtp", {"user": user, "host": DEFAULT_HOST, "port": DEFAULT_PORT,
                              "password": cfg.get("auth.password", "")})
    acc["source"] = "SMTP login (config.properties)"
    return acc


def _accounts(load_props, config_path: Path) -> dict:
    out = {}
    smtp = _smtp_account(load_props, config_path)
    if smtp:
        out["smtp"] = smtp
    for acc_id, a in _load_store().items():
        out[acc_id] = _normalise(acc_id, a)
    return out


def _has_credentials(a: dict) -> bool:
    if a["auth"] == "password":
        return bool(a["password"])
    if a["auth"] == "client":
        return bool(a["clientId"] and a["clientSecret"])
    return bool(a["refreshToken"])


def list_accounts(load_props, config_path: Path) -> list:
    return [{"id": a["id"], "user": a["user"], "protocol": a["protocol"], "auth": a["auth"],
             "provider": a["provider"], "tenant": a["tenant"], "clientId": a["clientId"],
             "authUrl": a["authUrl"], "tokenUrl": a["tokenUrl"], "scope": a["scope"],
             "host": a["host"], "port": a["port"], "source": a["source"],
             "canEdit": a["source"] == "saved", "canRemove": a["source"] == "saved",
             "hasPassword": _has_credentials(a)}
            for a in _accounts(load_props, config_path).values()]


def _validate_form(form: dict) -> dict:
    """Check and normalise the mailbox fields that the browser sends."""
    user = (form.get("user") or "").strip()
    if not _EMAIL_RE.match(user):
        raise MailboxError("Enter a valid mailbox address.")
    protocol = form.get("protocol") or "imap"
    auth = form.get("auth") or "password"
    if (protocol, auth) not in {("imap", "password"), ("imap", "code"), ("imap", "client"),
                                ("graph", "client"), ("graph", "code")}:
        raise MailboxError("Unsupported connection type.")
    provider = form.get("provider") or ("microsoft" if protocol == "graph" or auth == "client" else "microsoft")
    if protocol == "graph" or auth == "client":
        provider = "microsoft" if provider not in ("microsoft", "custom") or protocol == "graph" else provider
    if auth == "password":
        provider = ""
    elif provider not in PROVIDERS:
        raise MailboxError("Unknown OAuth provider.")
    out = {"user": user, "protocol": protocol, "auth": auth, "provider": provider}
    if protocol == "imap":
        default_host = PROVIDERS.get(provider, {}).get("imap_host", DEFAULT_HOST) if provider else DEFAULT_HOST
        host = (form.get("host") or default_host).strip()
        if not re.match(r"^[A-Za-z0-9.-]{1,253}$", host):
            raise MailboxError("Invalid IMAP host.")
        out["host"] = host
        out["port"] = int(form.get("port") or DEFAULT_PORT)
    if auth != "password":
        client_id = (form.get("clientId") or "").strip()
        if not _CLIENT_RE.match(client_id):
            raise MailboxError("Enter the client (application) ID.")
        out["clientId"] = client_id
        if provider == "microsoft":
            tenant = (form.get("tenant") or "common").strip()
            if not _TENANT_RE.match(tenant):
                raise MailboxError("Invalid tenant. Use the tenant ID, the domain, or 'common'.")
            if auth == "client" and tenant in ("common", "organizations", "consumers"):
                raise MailboxError("App (client credentials) needs the real tenant ID or domain, not 'common'.")
            out["tenant"] = tenant
        if provider == "custom":
            for key in ("authUrl", "tokenUrl"):
                url = (form.get(key) or "").strip()
                if key == "authUrl" and auth == "client":
                    continue
                if not url.startswith("https://") or len(url) > 500:
                    raise MailboxError(f"Enter an https {'authorization' if key == 'authUrl' else 'token'} URL.")
                out[key] = url
            scope = (form.get("scope") or "").strip()
            if not scope or len(scope) > 500:
                raise MailboxError("Enter the OAuth scope.")
            out["scope"] = scope
    return out


def save_account(form: dict) -> dict:
    """Save or update a password or app (client credentials) mailbox."""
    acc = _validate_form(form)
    if acc["auth"] == "code":
        raise MailboxError("Sign-in mailboxes are saved after the sign-in. Use 'Sign in'.")
    acc_id = _account_id(acc["user"], acc["protocol"], acc["auth"])
    original_id = (form.get("originalId") or "").strip()
    if original_id == "smtp":
        raise MailboxError("The default SMTP login comes from config.properties; add a separate saved mailbox instead.")
    with _LOCK:
        data = _load_store()
        old = data.get(original_id) if original_id and original_id in data else data.get(acc_id, {})
        if acc["auth"] == "password":
            acc["password"] = form.get("password") or old.get("password", "")
            if not acc["password"]:
                raise MailboxError("Enter the password (an app password for Zoho).")
        else:
            acc["clientSecret"] = form.get("clientSecret") or old.get("clientSecret", "")
            if not acc["clientSecret"]:
                raise MailboxError("Enter the client secret.")
        if original_id and original_id != acc_id:
            data.pop(original_id, None)
            _TOKENS.pop(original_id, None)
        data[acc_id] = acc
        _save_store(data)
    _TOKENS.pop(acc_id, None)
    return {"ok": True, "id": acc_id}


def remove_account(form: dict) -> dict:
    acc_id = (form.get("id") or form.get("user") or "").strip()
    if not acc_id:
        raise MailboxError("Choose a mailbox to remove.")
    if acc_id == "smtp":
        raise MailboxError("The default SMTP login comes from config.properties and cannot be deleted here.")
    with _LOCK:
        data = _load_store()
        if acc_id not in data:
            raise MailboxError("Mailbox not found.")
        data.pop(acc_id, None)
        _save_store(data)
    _TOKENS.pop(acc_id, None)
    return {"ok": True, "id": acc_id}


# ======================================================================
# OAuth
# ======================================================================

_TOKENS = {}        # account id -> (access token, expiry epoch)
_PENDING = {}       # state -> {"acc": {...}, "verifier": str, "redirect": str, "secret": str, "at": float}
_OAUTH_RESULTS = {} # state -> {"ok": bool, "id": str, "message": str, "at": float}


def _endpoints(acc: dict) -> dict:
    if acc["provider"] == "custom":
        return {"auth": acc.get("authUrl", ""), "token": acc.get("tokenUrl", ""), "scope": acc.get("scope", ""), "extra": {}}
    p = PROVIDERS[acc["provider"]]
    tenant = acc.get("tenant") or "common"
    return {"auth": p["auth"].format(tenant=tenant), "token": p["token"].format(tenant=tenant),
            "scope": p["scope"].get((acc["protocol"], acc["auth"]), ""), "extra": p["extra"]}


def _http(method: str, url: str, token: str = None, data=None, form: dict = None, timeout: int = 60):
    headers = {"Accept": "application/json", "User-Agent": "smtp-mailer-mailboxes"}
    body = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, body, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        msg = raw[:300]
        try:
            j = json.loads(raw)
            err = j.get("error")
            if isinstance(err, dict):
                msg = f"{err.get('code', '')}: {err.get('message', '')}"
            else:
                msg = j.get("error_description") or str(err)
        except (json.JSONDecodeError, AttributeError):
            pass
        raise MailboxError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}: {msg.strip()[:400]}") from None
    except urllib.error.URLError as e:
        raise MailboxError(f"Cannot reach {urllib.parse.urlsplit(url).netloc}: {e.reason}") from None


def _token(acc: dict) -> str:
    cached = _TOKENS.get(acc["id"])
    if cached and cached[1] - 60 > time.time():
        return cached[0]
    ep = _endpoints(acc)
    if not ep["token"]:
        raise MailboxError("No token URL for this mailbox.")
    if acc["auth"] == "client":
        form = {"grant_type": "client_credentials", "client_id": acc["clientId"],
                "client_secret": acc["clientSecret"], "scope": ep["scope"]}
    else:
        if not acc["refreshToken"]:
            raise MailboxError("This mailbox is not signed in. Open + Mailbox and sign in again.")
        form = {"grant_type": "refresh_token", "client_id": acc["clientId"],
                "refresh_token": acc["refreshToken"], "scope": ep["scope"]}
        if acc["clientSecret"]:
            form["client_secret"] = acc["clientSecret"]
    j = _http("POST", ep["token"], form=form)
    if not j.get("access_token"):
        raise MailboxError("The token response has no access token.")
    new_refresh = j.get("refresh_token")
    if acc["auth"] == "code" and new_refresh and new_refresh != acc["refreshToken"] and acc["source"] == "saved":
        with _LOCK:                                   # keep the rotated refresh token
            data = _load_store()
            if acc["id"] in data:
                data[acc["id"]]["refreshToken"] = new_refresh
                _save_store(data)
        acc["refreshToken"] = new_refresh
    _TOKENS[acc["id"]] = (j["access_token"], time.time() + int(j.get("expires_in") or 3600))
    return j["access_token"]


def oauth_start(form: dict) -> dict:
    """Begin a browser sign-in. Returns the authorization URL to open."""
    acc = _validate_form(form)
    if acc["auth"] != "code":
        raise MailboxError("Sign-in is only for the sign-in connection types.")
    redirect = (form.get("redirectUri") or "").strip()
    if not _REDIRECT_RE.match(redirect):
        raise MailboxError("Invalid redirect URI.")
    ep = _endpoints(acc)
    now = time.time()
    for k in [k for k, v in _PENDING.items() if now - v["at"] > PENDING_TTL]:
        _PENDING.pop(k, None)
    for k in [k for k, v in _OAUTH_RESULTS.items() if now - v["at"] > PENDING_TTL]:
        _OAUTH_RESULTS.pop(k, None)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    acc_id = _account_id(acc["user"], acc["protocol"], acc["auth"])
    original_id = (form.get("originalId") or "").strip()
    store = _load_store()
    old = store.get(original_id) if original_id and original_id in store else store.get(acc_id, {})
    _PENDING[state] = {"acc": acc, "verifier": verifier, "redirect": redirect, "at": now,
                       "originalId": original_id,
                       "secret": form.get("clientSecret") or old.get("clientSecret", "")}
    params = {"client_id": acc["clientId"], "response_type": "code", "redirect_uri": redirect,
              "scope": ep["scope"], "state": state, "code_challenge": challenge,
              "code_challenge_method": "S256", "login_hint": acc["user"]}
    params.update(ep["extra"])
    return {"ok": True, "url": ep["auth"] + "?" + urllib.parse.urlencode(params), "id": acc_id, "state": state}


def oauth_status(form: dict) -> dict:
    """Poll whether a browser sign-in flow has completed (used by desktop WebView)."""
    state = (form.get("state") or "").strip()
    if not state:
        return {"ok": True, "done": False}
    res = _OAUTH_RESULTS.pop(state, None)
    if res:
        return {"ok": True, "done": True, "success": res["ok"], "id": res["id"], "message": res["message"]}
    return {"ok": True, "done": False}


def oauth_callback(query: str) -> str:
    """Finish a browser sign-in; returns a small HTML page for the sign-in tab."""
    q = urllib.parse.parse_qs(query)
    state = (q.get("state") or [""])[0]

    def finish(ok: bool, text: str, acc_id: str = "") -> str:
        if state:
            _OAUTH_RESULTS[state] = {"ok": ok, "id": acc_id, "message": text, "at": time.time()}
        return _callback_page(ok, text, acc_id)

    pending = _PENDING.pop(state, None)
    if not pending or time.time() - pending["at"] > PENDING_TTL:
        return finish(False, "The sign-in expired or is unknown. Start it again from the Mailboxes page.")
    if q.get("error"):
        desc = (q.get("error_description") or q.get("error"))[0]
        return finish(False, f"The provider refused the sign-in: {desc[:400]}")
    code = (q.get("code") or [""])[0]
    if not code:
        return finish(False, "No authorization code came back.")
    acc = pending["acc"]
    ep = _endpoints(acc)
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": pending["redirect"],
            "client_id": acc["clientId"], "code_verifier": pending["verifier"], "scope": ep["scope"]}
    if pending["secret"]:
        form["client_secret"] = pending["secret"]
    try:
        j = _http("POST", ep["token"], form=form)
    except MailboxError as e:
        return finish(False, str(e))
    if not j.get("refresh_token"):
        return finish(False, "The provider gave no refresh token. Make sure the scope includes "
                             "offline_access (Microsoft) or access_type=offline (Google).")
    acc_id = _account_id(acc["user"], acc["protocol"], acc["auth"])
    original_id = pending.get("originalId") or ""
    acc.update({"refreshToken": j["refresh_token"], "clientSecret": pending["secret"]})
    with _LOCK:
        data = _load_store()
        if original_id and original_id != acc_id and original_id != "smtp":
            data.pop(original_id, None)
            _TOKENS.pop(original_id, None)
        data[acc_id] = acc
        _save_store(data)
    if j.get("access_token"):
        _TOKENS[acc_id] = (j["access_token"], time.time() + int(j.get("expires_in") or 3600))
    return finish(True, f"{acc['user']} is connected. You can close this tab and return to SMTP Mailer.", acc_id)


def _callback_page(ok: bool, text: str, acc_id: str = "") -> str:
    payload = json.dumps({"type": "mailbox-oauth", "ok": ok, "id": acc_id, "message": text})
    payload = payload.replace("<", "\\u003c")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="color-scheme" content="light dark"><title>{'Connected' if ok else 'Sign-in failed'}</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:90vh;margin:0}}
main{{max-width:460px;padding:24px;text-align:center}}h1{{font-size:18px;color:{'#15803d' if ok else '#be123c'}}}</style>
</head><body><main><h1>{'Mailbox connected' if ok else 'Sign-in failed'}</h1><p>{html.escape(text)}</p>
<p><a href="/mailbox">Back to Mailboxes</a></p></main>
<script>try{{new BroadcastChannel('mailboxes').postMessage({payload});}}catch(e){{}}
{'setTimeout(()=>{try{window.close()}catch(e){}},1500);' if ok else ''}</script></body></html>"""


# ======================================================================
# IMAP
# ======================================================================

def _imap_connect(acc: dict) -> imaplib.IMAP4_SSL:
    if not _has_credentials(acc):
        raise MailboxError("No credentials saved for this mailbox.")
    try:
        conn = imaplib.IMAP4_SSL(acc["host"], acc["port"], ssl_context=ssl.create_default_context(), timeout=60)
    except OSError as e:
        raise MailboxError(f"Cannot connect to {acc['host']}: {e}") from None
    try:
        if acc["auth"] == "password":
            conn.login(acc["user"], acc["password"])
        else:
            token = _token(acc)
            blob = f"user={acc['user']}\x01auth=Bearer {token}\x01\x01".encode()
            conn.authenticate("XOAUTH2", lambda _challenge: blob)
    except imaplib.IMAP4.error as e:
        _logout(conn)
        _TOKENS.pop(acc["id"], None)
        raise MailboxError(f"IMAP login failed: {e}") from None
    return conn


def _logout(conn):
    try:
        conn.logout()
    except Exception:
        pass


def _quote(folder: str) -> str:
    if not folder or len(folder) > 200 or any(c in folder for c in "\r\n\0"):
        raise MailboxError("Invalid folder name.")
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\) (?:"(?P<sep>[^"]*)"|NIL) (?P<name>.+)$')


def _imap_folders(conn) -> list:
    typ, data = conn.list()
    out = []
    for raw in data or []:
        if not isinstance(raw, bytes):
            continue
        m = _LIST_RE.match(raw)
        if not m:
            continue
        name = m.group("name").decode("utf-8", "replace").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        out.append({"name": name, "id": name, "flags": m.group("flags").decode("ascii", "replace")})
    return out


def _decode(value) -> str:
    if value is None:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:
        return str(value)


def _short(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def _parse_fetch(data) -> dict:
    out = {}
    for part in data or []:
        if not isinstance(part, tuple):
            continue
        meta = part[0].decode("ascii", "replace")
        m = re.search(r"UID (\d+)", meta)
        if not m:
            continue
        size = re.search(r"RFC822\.SIZE (\d+)", meta)
        out[m.group(1)] = {"size": int(size.group(1)) if size else None,
                           "seen": "\\Seen" in meta, "hdr": part[1]}
    return out


def _imap_row(uid, info) -> dict:
    if info is None:
        return {"uid": uid, "subject": "", "from": "", "to": "", "date": "", "size": None,
                "seen": None, "unreadable": True}
    msg = email.message_from_bytes(info["hdr"] or b"")
    subject = _decode(msg.get("Subject"))
    return {"uid": uid, "subject": _short(subject, SUBJECT_MAX) if subject else "(no subject)",
            "subjectLength": len(subject), "from": _short(_decode(msg.get("From")), 120),
            "to": _short(_decode(msg.get("To")), 120), "date": msg.get("Date", ""),
            "messageId": _short(msg.get("Message-ID", ""), 160), "size": info["size"],
            "seen": info["seen"], "unreadable": False}


FETCH_ITEMS = "(UID RFC822.SIZE FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])"


def _imap_list(acc, folder, limit) -> dict:
    conn = _imap_connect(acc)
    try:
        typ, data = conn.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise MailboxError(f"Cannot open folder {folder}.")
        total = int(data[0] or 0)
        typ, data = conn.uid("SEARCH", None, "ALL")
        uids = (data[0] or b"").decode().split()
        uids = uids[-limit:][::-1]                       # newest first
        info = {}
        for i in range(0, len(uids), BATCH):
            chunk = uids[i:i + BATCH]
            try:
                typ, data = conn.uid("FETCH", ",".join(chunk), FETCH_ITEMS)
                if typ != "OK":
                    raise imaplib.IMAP4.error(str(data))
                info.update(_parse_fetch(data))
            except imaplib.IMAP4.error:
                for uid in chunk:                       # one bad mail must not hide the others
                    try:
                        typ, data = conn.uid("FETCH", uid, FETCH_ITEMS)
                        if typ == "OK":
                            info.update(_parse_fetch(data))
                    except imaplib.IMAP4.error:
                        pass
        rows = [_imap_row(u, info.get(u)) for u in uids]
        return {"ok": True, "folder": folder, "total": total, "shown": len(rows), "messages": rows}
    finally:
        _logout(conn)


def _imap_trash(conn) -> str:
    folders = _imap_folders(conn)
    for f in folders:
        if "\\Trash" in f["flags"]:
            return f["name"]
    for f in folders:
        if f["name"].lower() in ("trash", "deleted items", "deleted messages", "[gmail]/trash"):
            return f["name"]
    return ""


def _imap_delete(acc, folder, mode, uids) -> dict:
    if any(not _UID_RE.match(u) for u in uids):
        raise MailboxError("Invalid mail id.")
    conn = _imap_connect(acc)
    try:
        typ, _ = conn.select(_quote(folder))
        if typ != "OK":
            raise MailboxError(f"Cannot open folder {folder}.")
        uid_set = ",".join(uids)
        if mode == "trash":
            trash = _imap_trash(conn)
            if not trash:
                raise MailboxError("No Trash folder found. Use permanent delete.")
            if trash == folder:
                raise MailboxError("The mails are already in Trash. Use permanent delete.")
            typ, data = conn.uid("MOVE", uid_set, _quote(trash))
            if typ != "OK":
                typ, data = conn.uid("COPY", uid_set, _quote(trash))
                if typ != "OK":
                    raise MailboxError(f"Move to {trash} failed: {data}")
                conn.uid("STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)")
                _expunge(conn, uid_set)
            note = f"Moved to {trash}."
        else:
            typ, data = conn.uid("STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)")
            if typ != "OK":
                raise MailboxError(f"Delete failed: {data}")
            _expunge(conn, uid_set)
            note = "Deleted permanently."
        return {"ok": True, "count": len(uids), "note": note}
    finally:
        _logout(conn)


def _expunge(conn, uid_set):
    # UID EXPUNGE (UIDPLUS) removes only these mails; plain EXPUNGE is the fallback.
    try:
        typ, _ = conn.uid("EXPUNGE", uid_set)
        if typ == "OK":
            return
    except imaplib.IMAP4.error:
        pass
    conn.expunge()


MAX_APPEND = 40 * 1024 * 1024       # bytes per uploaded eml


def _imap_append(acc, folder, raws) -> dict:
    conn = _imap_connect(acc)
    try:
        done = 0
        for raw in raws:
            # No flags: the mail arrives unread, as a fetcher expects a new mail.
            typ, data = conn.append(_quote(folder), None, imaplib.Time2Internaldate(time.time()), raw)
            if typ != "OK":
                raise MailboxError(f"Upload failed after {done} mail(s): {data}")
            done += 1
        return {"ok": True, "count": done, "note": f"Uploaded to {folder}."}
    finally:
        _logout(conn)


# ======================================================================
# Microsoft Graph
# ======================================================================

def _graph_base(acc) -> str:
    return f"{GRAPH}/users/{urllib.parse.quote(acc['user'], safe='@')}"


def _gid(value: str) -> str:
    if not _GRAPH_ID_RE.match(value or ""):
        raise MailboxError("Invalid id.")
    return urllib.parse.quote(value, safe="")


def _graph_folders(acc) -> list:
    token = _token(acc)
    url = _graph_base(acc) + "/mailFolders?" + urllib.parse.urlencode(
        {"$top": "100", "$expand": "childFolders($top=100)"})
    out = []
    while url and len(out) < 500:
        j = _http("GET", url, token)
        for f in j.get("value", []):
            out.append({"name": f["displayName"], "id": f["id"], "flags": ""})
            for c in f.get("childFolders") or []:
                out.append({"name": f"{f['displayName']}/{c['displayName']}", "id": c["id"], "flags": ""})
        url = j.get("@odata.nextLink")
    return out


def _addr(x) -> str:
    e = (x or {}).get("emailAddress") or {}
    name, address = e.get("name") or "", e.get("address") or ""
    return f"{name} <{address}>" if name and name != address else address


def _graph_list(acc, folder, limit) -> dict:
    token = _token(acc)
    fid = _gid(folder or "inbox")
    base = _graph_base(acc)
    info = _http("GET", f"{base}/mailFolders/{fid}?$select=displayName,totalItemCount", token)
    params = {"$top": str(min(limit, 100)), "$orderby": "receivedDateTime desc",
              "$select": "id,subject,from,toRecipients,receivedDateTime,isRead,internetMessageId",
              "$expand": "singleValueExtendedProperties($filter=id eq 'Integer 0x0E08')"}
    url = f"{base}/mailFolders/{fid}/messages?" + urllib.parse.urlencode(params)
    rows = []
    while url and len(rows) < limit:
        j = _http("GET", url, token)
        for m in j.get("value", []):
            subject = m.get("subject") or ""
            size = None
            for p in m.get("singleValueExtendedProperties") or []:
                try:
                    size = int(p.get("value"))
                except (TypeError, ValueError):
                    pass
            rows.append({"uid": m["id"], "subject": _short(subject, SUBJECT_MAX) if subject else "(no subject)",
                         "subjectLength": len(subject), "from": _short(_addr(m.get("from")), 120),
                         "to": _short(", ".join(_addr(r) for r in m.get("toRecipients") or []), 120),
                         "date": m.get("receivedDateTime", ""), "messageId": _short(m.get("internetMessageId", ""), 160),
                         "size": size, "seen": m.get("isRead"), "unreadable": False})
        url = j.get("@odata.nextLink")
    rows = rows[:limit]
    return {"ok": True, "folder": info.get("displayName", folder), "total": info.get("totalItemCount", len(rows)),
            "shown": len(rows), "messages": rows}


def _graph_delete(acc, folder, mode, uids) -> dict:
    token = _token(acc)
    if mode == "trash" and (folder or "").lower() == "deleteditems":
        raise MailboxError("The mails are already in Deleted Items. Use permanent delete.")
    path = f"/users/{urllib.parse.quote(acc['user'], safe='@')}/messages/"
    failed = []
    for i in range(0, len(uids), 20):                 # Graph $batch takes up to 20 requests
        chunk = uids[i:i + 20]
        reqs = []
        for n, uid in enumerate(chunk):
            if mode == "trash":
                reqs.append({"id": str(n), "method": "POST", "url": path + _gid(uid) + "/move",
                             "headers": {"Content-Type": "application/json"},
                             "body": {"destinationId": "deleteditems"}})
            else:
                reqs.append({"id": str(n), "method": "POST", "url": path + _gid(uid) + "/permanentDelete"})
        j = _http("POST", GRAPH + "/$batch", token, data={"requests": reqs})
        for r in j.get("responses", []):
            if int(r.get("status", 500)) >= 300:
                err = ((r.get("body") or {}).get("error") or {}).get("message", "")
                failed.append(f"{r.get('status')} {err}".strip())
    ok_count = len(uids) - len(failed)
    note = "Moved to Deleted Items." if mode == "trash" else "Deleted permanently."
    if failed:
        note += f" {len(failed)} failed: {failed[0][:200]}"
    return {"ok": ok_count > 0 or not uids, "count": ok_count, "note": note,
            **({"error": note} if ok_count == 0 else {})}


# ======================================================================
# dispatch
# ======================================================================

def _account(load_props, config_path, form) -> dict:
    acc = _accounts(load_props, config_path).get(form.get("account", ""))
    if not acc:
        raise MailboxError("Unknown mailbox.")
    return acc


def list_folders(load_props, config_path, form) -> dict:
    acc = _account(load_props, config_path, form)
    if acc["protocol"] == "graph":
        return {"ok": True, "folders": _graph_folders(acc)}
    conn = _imap_connect(acc)
    try:
        return {"ok": True, "folders": _imap_folders(conn)}
    finally:
        _logout(conn)


def list_messages(load_props, config_path, form) -> dict:
    acc = _account(load_props, config_path, form)
    limit = max(1, min(int(form.get("limit") or 200), 2000))
    if acc["protocol"] == "graph":
        return _graph_list(acc, form.get("folder") or "inbox", limit)
    return _imap_list(acc, form.get("folder") or "INBOX", limit)


def delete_messages(load_props, config_path, form) -> dict:
    acc = _account(load_props, config_path, form)
    mode = form.get("mode") or "trash"
    uids = [str(u) for u in (form.get("uids") or [])]
    if not uids:
        raise MailboxError("Select at least one mail.")
    if mode not in ("trash", "permanent"):
        raise MailboxError("Invalid delete mode.")
    if acc["protocol"] == "graph":
        return _graph_delete(acc, form.get("folder") or "inbox", mode, uids)
    return _imap_delete(acc, form.get("folder") or "INBOX", mode, uids)


def append_messages(load_props, config_path, form) -> dict:
    acc = _account(load_props, config_path, form)
    if acc["protocol"] != "imap":
        raise MailboxError("Upload .eml works with IMAP mailboxes only.")
    raws = []
    for item in form.get("emls") or []:
        try:
            raw = base64.b64decode(item, validate=True)
        except (ValueError, TypeError):
            raise MailboxError("A file is not valid base64.") from None
        if not raw or len(raw) > MAX_APPEND:
            raise MailboxError("Each eml must be between 1 byte and 40 MB.")
        raws.append(raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))   # IMAP needs CRLF
    if not raws:
        raise MailboxError("Choose at least one .eml file.")
    return _imap_append(acc, form.get("folder") or "INBOX", raws)


MAX_GRAPH_MIME = 3 * 1024 * 1024    # Graph sendMail with MIME: request limit is 4 MB after base64


def _set_recipient(raw: bytes, to: str, frm: str = "", header_ops: tuple | None = None) -> bytes:
    """Replace To, Cc, Bcc, and Message-ID (and From/Sender with frm, if given), plus any
    custom header sets/removals. Other header bytes stay untouched."""
    set_headers, remove_lower = header_ops if header_ops is not None else ([], set())
    set_lower = {k.lower() for k, _ in set_headers}
    has_custom_msgid = "message-id" in set_lower
    remove_msgid = (not has_custom_msgid) and ("message-id" in remove_lower)

    raw = raw.replace(b"\r\n", b"\n")
    head, sep, body = raw.partition(b"\n\n")
    drop = {b"to", b"cc", b"bcc", b"message-id"}
    if frm:
        drop.update({b"from", b"sender", b"reply-to"})
    for r in remove_lower:
        drop.add(r.encode("ascii"))
    for k in set_lower:
        drop.add(k.encode("ascii"))

    out, skip = [], False
    for line in head.split(b"\n"):
        if line[:1] in (b" ", b"\t"):
            if not skip:
                out.append(line)
            continue
        skip = line.split(b":", 1)[0].strip().lower() in drop
        if not skip:
            out.append(line)
    if frm and "from" not in set_lower:
        out.append(b"From: " + frm.encode("utf-8"))
    if "to" not in set_lower:
        out.append(b"To: " + to.encode("utf-8"))
    for k, v in set_headers:
        out.append(f"{k}: {v}".encode("utf-8"))
    if not has_custom_msgid and not remove_msgid:
        dom = frm.rsplit("@", 1)[-1].strip() if "@" in frm else "smtp-mailer.local"
        out.append(b"Message-ID: " + email.utils.make_msgid(domain=dom).encode("ascii"))
    return (b"\n".join(out) + b"\n\n" + body).replace(b"\n", b"\r\n")


def _graph_send_mime(acc, to, raws, header_ops: tuple | None = None) -> dict:
    token = _token(acc)
    url = _graph_base(acc) + "/sendMail"
    done = 0
    for raw in raws:
        req = urllib.request.Request(url, base64.b64encode(_set_recipient(raw, to, acc["user"], header_ops)), {
            "Authorization": "Bearer " + token, "Content-Type": "text/plain",
            "User-Agent": "smtp-mailer-mailboxes"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read()
        except urllib.error.HTTPError as e:
            raise MailboxError(f"Send failed after {done} mail(s): HTTP {e.code} "
                               f"{e.read().decode('utf-8', 'replace')[:300]}") from None
        done += 1
    return {"ok": True, "count": done, "note": f"Sent {done} mail(s) from {acc['user']} to {to} through Graph."}


def send_mime(load_props, config_path, form) -> dict:
    acc = _account(load_props, config_path, form)
    if acc["protocol"] != "graph":
        raise MailboxError("Send .eml works with Graph mailboxes only.")
    to = (form.get("to") or "").strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}", to):
        raise MailboxError("Give one valid To address.")
    try:
        header_ops = py_smtp.resolve_header_ops(form)
    except ValueError as e:
        raise MailboxError(str(e)) from None
    raws = []
    for item in form.get("emls") or []:
        try:
            raw = base64.b64decode(item, validate=True)
        except (ValueError, TypeError):
            raise MailboxError("A file is not valid base64.") from None
        if not raw or len(raw) > MAX_GRAPH_MIME:
            raise MailboxError("Each eml must be between 1 byte and 3 MB for Graph.")
        raws.append(raw)
    if not raws:
        raise MailboxError("Choose at least one .eml file.")
    return _graph_send_mime(acc, to, raws, header_ops)


def test_account(load_props, config_path, form) -> dict:
    res = list_folders(load_props, config_path, form)
    count = len(res.get("folders") or [])
    return {"ok": True, "folders": count, "note": f"Connection OK ({count} folder{'s' if count != 1 else ''})."}


def handle(path: str, form: dict, load_props, config_path: Path) -> dict:
    try:
        if path == "/api/mailbox/accounts":
            return {"ok": True, "accounts": list_accounts(load_props, config_path)}
        if path == "/api/mailbox/save":
            return save_account(form)
        if path == "/api/mailbox/remove":
            return remove_account(form)
        if path == "/api/mailbox/test":
            return test_account(load_props, config_path, form)
        if path == "/api/mailbox/oauth/start":
            return oauth_start(form)
        if path == "/api/mailbox/oauth/status":
            return oauth_status(form)
        if path == "/api/mailbox/folders":
            return list_folders(load_props, config_path, form)
        if path == "/api/mailbox/list":
            return list_messages(load_props, config_path, form)
        if path == "/api/mailbox/delete":
            return delete_messages(load_props, config_path, form)
        if path == "/api/mailbox/append":
            return append_messages(load_props, config_path, form)
        if path == "/api/mailbox/send-mime":
            return send_mime(load_props, config_path, form)
        return {"ok": False, "error": "not found"}
    except MailboxError as e:
        return {"ok": False, "error": str(e)}
    except (imaplib.IMAP4.error, OSError, ValueError, KeyError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
