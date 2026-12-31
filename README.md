# SMTP Mailer

A cross-platform local Web UI & Java CLI tool for testing SMTP email delivery (BASIC / OAuth2 XOAUTH2, raw `.eml`, header-vs-envelope `From`, HTML/inline/attachments) and managing test mailboxes over IMAP or Microsoft Graph.

## Quick start (Web UI — Windows, macOS & Linux)

Only **Python 3** is required for the Web UI (uses the bundled Java jar if a JDK is installed, and automatically falls back to a built-in Python SMTP engine if Java is not installed).

| OS | How to launch |
|----|---------------|
| **macOS** | Double-click `start.command` or run `./start.sh` |
| **Windows** | Double-click `start.bat` |
| **Linux** | Run `./start.sh` |
| **Docker (any OS)** | Run `docker compose up` |

The UI opens automatically at `http://127.0.0.1:6570/`.

### Sharing with colleagues

1. **Native Desktop App (easiest — zero Python, Java, or Docker required)**:
   - Download from [**GitHub Releases**](https://github.com/ponnambalam-p-4291/smtp-mailer/releases):
     - **Windows**: `SMTP-Mailer-windows-x64.exe` (double-click — opens in native Edge WebView2)
     - **macOS**: `SMTP-Mailer-macos-arm64.zip` (unzip & drag `SMTP Mailer.app` to `/Applications` — opens in native WKWebView)
     - **Linux**: `SMTP-Mailer-linux-x64` (`chmod +x` and run — opens in native WebKitGTK, or browser fallback)
   - Saves configs, mailboxes, and drafts locally in `~/.smtp-mailer/`.
   - Build locally anytime with `python3 scripts/build-standalone.py --smoke-test`.
2. **Source / ZIP share (Python 3 only)**: Colleagues clone or unzip the repo and double-click `start.bat` (Windows), `start.command` (macOS), or run `./start.sh` (Linux). No `pip install`, no Maven, and no JDK required.
3. **Docker (identical on Windows / macOS / Linux)**: Run `docker compose up` — persists saved config and mailboxes under `./data/`.

---

## CLI quick start (Java)

If you prefer the command-line tool directly:

- Requirements: JDK 11+ and Maven (`mvn`) on first run (or use the bundled `webapp/lib/smtp-mailer.jar`).
- Copy `config.example.properties` → `config.properties` and `sample/message.sample.properties` → `message.properties`.

1. Edit `config.properties` (SMTP host, port, credentials).
2. Edit `message.properties` (`to`, `subject`, `body`, ...).
3. Run:

```bash
./run.sh          # macOS / Linux
run.bat           # Windows
```

`run.sh` / `run.bat` compile the sources and invoke the main class directly — no fat jar
required. The first run fetches dependencies via Maven and caches the classpath in
`target/deps.cp` (delete that file to refresh). With no arguments the tool reads
`config.properties` and `message.properties` from the current folder.

Any flag overrides the files, and you can point at different files:

```bash
./run.sh --to alice@example.com --subject "Ad-hoc"
./run.sh --message sample/from-envelope-test.properties
```

Run `./run.sh --help` for the full flag list.

### Building a jar instead (optional)

If you'd rather have a single runnable jar:

```bash
mvn -q clean package          # -> target/smtp-mailer.jar
java -jar target/smtp-mailer.jar          # uses config.properties + message.properties
```

Or run the class through Maven without a jar: `mvn -q compile exec:java`.

### Message options (CLI)

| Flag | Meaning |
|------|---------|
| `--config <file>` | Server + credential config (required). |
| `--message <file>` | Properties file supplying the message fields. CLI flags override it. If omitted, message keys are also read from `--config`. |
| `--to <list>` | Comma-separated recipients, repeatable (required). |
| `--cc <list>` / `--bcc <list>` | CC / BCC recipients, repeatable. |
| `--from <addr>` | Set the RFC 5322 `From:` header (the visible sender). |
| `--envelope-from <addr>` | Set the SMTP envelope `MAIL FROM` (return-path) independently of the `From:` header — the identity SPF validates. |
| `--raw-from` | Write `--from` into the `From:` header verbatim, skipping RFC address validation (e.g. `--from "administrator*"`). |
| `--reply-to <addr>` | Reply-To address. |
| `--in-reply-to <id>` | Set/override `In-Reply-To` header (e.g. `<msg-id@example.com>`). Works in both normal and `--eml` modes. |
| `--references <ids>` | Set/override `References` header. |
| `--message-id <id>` | Set/override `Message-ID` header (overrides auto-generation / `.eml` randomization). |
| `-H, --header "Name: Value"` | Set or override any header (repeatable; works in both normal and `--eml` modes). |
| `--remove-header <Name>` | Strip a header by name (repeatable; especially useful with `--eml`). |
| `--subject "..."` / `--subject-file <f>` | Subject inline, or read from a file. |
| `--body "..."` / `--body-file <f>` | Body inline, or read from a file. |
| `--html` | Treat the body as HTML (default: plain text). |
| `--attach <list>` | File attachments, repeatable. |
| `--inline <cid=path,...>` | Inline images, repeatable. Reference in HTML as `<img src="cid:the-cid">`. |

If `--inline foo.png` is given without a `cid=`, the file name becomes the CID.

## Configuration

Server and credentials go in `config.properties` (or a clone passed with `--config`).
Every key can be overridden by an environment variable (dots → underscores, upper-cased),
so secrets can stay out of the file: `auth.password` → `AUTH_PASSWORD`,
`oauth.clientSecret` → `OAUTH_CLIENTSECRET`.

### BASIC (username + password)

```properties
smtp.host=smtp.example.com
smtp.port=587
smtp.starttls=true
auth.mode=BASIC
auth.username=me@example.com
auth.password=secret          # or leave out and set AUTH_PASSWORD in the env
```

### OAUTH (client-credentials)

Set `auth.mode=OAUTH` and point `oauth.tokenUrl` at your identity provider's token
endpoint. The tool requests an access token with the `client_credentials` grant
(`oauth.clientId` + `oauth.clientSecret` + `oauth.scope`) at each send and authenticates
SMTP with the `XOAUTH2` mechanism. `oauth.user` is the mailbox the token sends as.

```properties
smtp.host=smtp.internal.example.com
smtp.port=587
smtp.starttls=true
auth.mode=OAUTH
oauth.user=service@internal.example.com
oauth.tokenUrl=https://idp.internal.example.com/oauth/token
oauth.clientId=your-client-id
oauth.clientSecret=your-client-secret     # or set OAUTH_CLIENTSECRET in the env
oauth.scope=Mail.Send
# oauth.grantType=client_credentials       # default; or refresh_token (+ oauth.refreshToken)
# oauth.mechanism=XOAUTH2                   # default SMTP SASL mechanism
# oauth.accessToken=                        # supply a token directly, skip the request
```

#### Token cache

On the first OAUTH send the access token is fetched and written to `oauth.tokenCache`
(default `.oauth-token.properties`, chmod 600) along with its expiry. On later runs the tool
reuses that token and skips the IdP call until it expires, then refreshes automatically.
The cache is bound to the token URL, client id, scope, grant type and login user, so
changing any of them forces a fresh token. Set `oauth.tokenCache=off` to disable caching.
The file holds a live token — it is git-ignored; don't commit it.

#### Debugging the login (`auth.debug`)

Set `auth.debug=true` to print exactly what is presented to the SMTP `AUTH` command and to
turn on Jakarta Mail's wire log:

- **BASIC** — the username, password, and the `AUTH PLAIN` base64 string.
- **OAUTH** — the login user, the access token, and the `XOAUTH2` SASL initial response
  (both the raw `user=…^Aauth=Bearer …^A^A` form and its base64).

It prints secrets in clear text to stderr, so use it only for local troubleshooting.

## Examples

Plain text, BASIC credentials:

```bash
java -jar target/smtp-mailer.jar --config config.properties \
  --to alice@example.com --subject "Hi" --body-file sample/body.txt
```

HTML with an inline image and attachments (a cloned OAUTH config):

```bash
java -jar target/smtp-mailer.jar --config oauth.properties \
  --to alice@example.com --cc team@example.com \
  --subject "Release notes" \
  --body-file sample/body.html --html \
  --inline logo=assets/logo.png \
  --attach notes.pdf
```

## Message from a file

Rather than a long command line, put the message in a properties file and pass it with
`--message`. See [`sample/message.sample.properties`](sample/message.sample.properties).
Recognised keys:

| Key | Meaning |
|-----|---------|
| `to`, `cc`, `bcc` | Comma-separated address lists. |
| `from` | RFC 5322 `From:` header. |
| `from.raw` | `true` = write `From:` verbatim, skipping address validation. |
| `envelope.from` | SMTP envelope `MAIL FROM` (return-path). |
| `reply.to` | Reply-To address. |
| `in.reply.to` | `In-Reply-To` header (custom Message-ID). |
| `references` | `References` header. |
| `message.id` | Custom `Message-ID` header. |
| `header.<Name>` | Set/override any custom header (e.g. `header.X-Custom=value`). |
| `remove.headers` | Comma-separated header names to strip. |
| `subject` / `subject.file` | Subject inline, or first line of a file. |
| `body` / `body.file` | Body inline, or from a file (use the file for HTML / multi-line). |
| `html` | `true` = send as HTML. |
| `attach` | Comma-separated attachment paths. |
| `inline` | `cid=path[,cid=path...]` inline images. |

Command-line flags override values from the file, so you can keep a base message file and
tweak one field per run. If you omit `--message`, these keys are read from the `--config`
file instead, so a single file can hold both server config and message.

## Header From vs envelope MAIL FROM (security testing)

An email carries two independent sender identities:

- **`MAIL FROM`** — the SMTP envelope sender (return-path), spoken during the SMTP
  handshake. **SPF validates this**, against the sending IP. Set it with `--envelope-from`.
- **`From:`** — the RFC 5322 header inside the message, shown by mail clients and returned
  by `MimeMessage.getFrom()`. SPF does not check it (only DMARC alignment does). Set it
  with `--from` (add `--raw-from` for a non-conforming value).

By default Jakarta Mail derives the envelope from the `From:` header, so they match.
Passing both flags lets you set them to *different* values — useful for authorized
testing of systems that make trust or identity decisions from the header `From:` while
assuming SPF (which only saw the envelope) already vouched for it.

```bash
# Authorized test only — against a system/instance you own or are permitted to test.
java -jar target/smtp-mailer.jar --config config.properties \
  --to intake@your-test-instance.local \
  --envelope-from mailer@a-domain-you-control.example \
  --from "administrator*" --raw-from \
  --subject "cmd test" --body-file command.txt
```

Here the envelope uses a domain you control (so SPF passes on the envelope) while the
header `From:` carries the test value the target reads. Only use this against systems you
are authorized to test; sending such mail to third parties to impersonate a sender is
spoofing.

## How it works

- `MailerConfig` loads and validates the config file (with env-var overrides).
- `CliArgs` parses the per-message command line.
- `OAuthTokenProvider` requests an access token from `oauth.tokenUrl` (client-credentials
  or refresh-token grant), or uses a supplied `oauth.accessToken`, with only the JDK HTTP
  client.
- `SmtpMailer` builds the MIME message — choosing `text/plain` or `text/html`, wrapping
  inline images in `multipart/related` and attachments in `multipart/mixed` — and sends it
  via Jakarta Mail (Angus) using STARTTLS/SSL and either BASIC or `XOAUTH2` auth.

## Notes

- STARTTLS is required by default when enabled; TLS is limited to 1.2/1.3.
- Only Jakarta Mail (Angus) is a runtime dependency; OAuth uses the built-in HTTP client.
- This is the "send" half of the Mail Tools project; a fetch/IMAP tool can share the same
  config conventions.
