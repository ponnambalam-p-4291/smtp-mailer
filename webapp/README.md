# SMTP Mailer — Web UI

A local web form for the `smtp-mailer` tool. It shows every option that the
`run.sh` script supports. It builds the command line and runs the mailer.

It is **self-contained**: a bundled jar with all dependencies ships at
`webapp/lib/smtp-mailer.jar`, so it needs only Python 3 and a JDK — no Maven and
no `~/.m2`.

## Run as a service (starts at every boot)

```bash
webapp/service/install-service.sh
```

This installs a macOS LaunchAgent (`com.zoho.smtpmailer`) that starts the server
at every login/boot and restarts it if it exits. No sudo needed. Then open
`http://127.0.0.1:6570/`.

- Port: `PORT=7000 webapp/service/install-service.sh`.
- Logs: `webapp/logs/service.log` and `service.error.log`.
- Remove: `webapp/service/uninstall-service.sh`.
- Status: `launchctl print gui/$(id -u)/com.zoho.smtpmailer`.

For a system-wide service that starts before any user logs in, install the same
plist as a LaunchDaemon in `/Library/LaunchDaemons` (needs sudo) instead.

## How it fits together

```
  Boot / Login
       |
       v
  launchd  --reads-->  ~/Library/LaunchAgents/com.zoho.smtpmailer.plist
       |
       | starts (RunAtLoad), restarts if it exits (KeepAlive)
       v
  python3 webapp/server.py --port 6570
       |
       | runs the mailer with
       v
  webapp/lib/smtp-mailer.jar   <-- all dependencies inside (no Maven)
       |
       v
  http://127.0.0.1:6570/   +   logs -> webapp/logs/service.log
```

## Start by hand (no service)

```bash
python3 webapp/server.py
```

Then open `http://127.0.0.1:6570/`. Use `--port` to change the port.

## What it does

1. The form prefills from `config.properties` and `message.properties`.
2. You change the fields that you want.
3. "Send email" builds the command and runs the mailer.
4. The "Send log" shows a live progress list for each send:
   Message loaded -> Connected to SMTP server -> Authenticated -> Mail sent,
   or a red step with the exception if it fails. Each send is one entry
   (newest first); click a row to open the command and the full SMTP log.

Note: each send turns on the SMTP wire log so the progress can be shown. If you
also tick "Auth debug", the log prints the password in clear text, so untick it
unless you are troubleshooting a login.

## Send a raw .eml

Use the "Raw .eml file" card at the top to upload a complete message. The tool
sends it **byte-for-byte**. The body is never parsed as MIME, so a malformed
message (for example a declared multipart boundary that never appears, which
otherwise fails with "Missing start boundary") still transmits intact. The
subject, body, attachments, inline parts and Message-ID stay exactly as they are.
Only these headers are overridden, and only when you fill them in:

- From (and "Raw From"), To, Cc, Bcc, Reply-To.
- Envelope From still sets the SMTP return-path that SPF checks.

When an eml is loaded, the subject / body / attachment fields are disabled,
because the eml already carries that content. This maps to the new `--eml`
option in the CLI.

## Rebuild the bundled jar after code changes

The server prefers the self-contained `webapp/lib/smtp-mailer.jar`. It needs no
Maven and no `~/.m2`. After you change the Java source, recompile against the
fat jar and refresh the bundle:

```bash
javac -cp target/smtp-mailer.jar -d target/classes $(find src/main/java -name '*.java')
```

```bash
cp target/smtp-mailer.jar webapp/lib/smtp-mailer.jar && jar uf webapp/lib/smtp-mailer.jar -C target/classes com
```

If the service is running, restart it to load the new jar:

```bash
launchctl kickstart -k gui/$(id -u)/com.zoho.smtpmailer
```

## Important facts

- The server listens on `127.0.0.1` only. It is not open to the network.
- The browser never receives your secrets. A password or a client secret stays
  on the server. If you leave a secret field empty, the server uses the value
  from `config.properties`.
- The server writes a temporary config file (mode 600) for each send. It deletes
  the file after the send.
- File paths (attachments, inline images, body file) are read on this machine.

## Requirements

- Python 3 (standard library only; no packages to install).
- A JDK 11 or later (to run the bundled jar).

No Maven and no `~/.m2` are needed. The dependencies ship inside
`webapp/lib/smtp-mailer.jar`. Maven is needed only if you want to rebuild that
fat jar from scratch (`mvn -q clean package`), which you do not need for normal
use.
