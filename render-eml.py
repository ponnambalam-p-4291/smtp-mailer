#!/usr/bin/env python3
"""
render-eml.py - render an .eml like a mail client that performs NO sanitization.

Purpose
-------
A reference "vulnerable client" for security testing. It parses an .eml and
renders its HTML body and its attachment filenames VERBATIM - no HTML escaping,
no sanitization, no CSP. If a payload would execute in a client that fails to
encode its output, it executes here too. Use it to confirm whether a given
payload is actually dangerous, and to compare against how your product renders
the same message (which SHOULD encode it).

Safety
------
* Only run this on .eml files from your OWN authorized tests, never on untrusted
  real email - by design it will execute whatever script the message contains.
* Output is written to a local .html file and opened as file:// so scripts run
  in an opaque file origin (they cannot read your logged-in sessions on other
  sites). alert(document.domain) will show the file origin, which is the proof.

Usage
-----
  ./render-eml.py message.eml                 # render + open in browser
  ./render-eml.py message.eml --out out.html  # write to a specific file
  ./render-eml.py message.eml --no-open       # write only, print the path
  ./render-eml.py message.eml --body-only     # skip the headers/attachments panel
"""
import argparse
import email
import email.policy
import os
import sys
import tempfile
import webbrowser


def pick_parts(msg):
    """Return (html_body, text_body, [attachments]) from a parsed message."""
    html_body = None
    text_body = None
    attachments = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if disp == "attachment" or filename:
            try:
                payload = part.get_payload(decode=True) or b""
            except Exception:
                payload = b""
            attachments.append({
                "filename": filename if filename is not None else "(no name)",
                "ctype": ctype,
                "size": len(payload),
            })
            continue
        if ctype == "text/html" and html_body is None:
            html_body = part.get_content()
        elif ctype == "text/plain" and text_body is None:
            text_body = part.get_content()
    return html_body, text_body, attachments


def esc(s):
    """Minimal escaping - used ONLY for the chrome of the harness page, never for
    the message content being tested."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def build_page(msg, html_body, text_body, attachments, body_only):
    hdr = {k: msg.get(k, "") for k in ("From", "To", "Cc", "Subject", "Date")}

    # The message body is injected RAW (no sanitization) - this is the point.
    if html_body is not None:
        body_html = html_body
        body_kind = "text/html (rendered raw)"
    elif text_body is not None:
        body_html = "<pre>%s</pre>" % esc(text_body)
        body_kind = "text/plain (shown as text)"
    else:
        body_html = "<em>(no text/html or text/plain body part)</em>"
        body_kind = "none"

    panel = ""
    if not body_only:
        # Header values are escaped so the panel stays readable, EXCEPT we also
        # show each attachment filename rendered RAW, since an unencoded
        # attachment name is itself a common client-side sink under test.
        rows = "".join(
            "<tr><td>%s</td><td>%s</td><td style='text-align:right'>%d B</td>"
            "<td class='raw'>%s</td></tr>" % (
                esc(a["filename"]), esc(a["ctype"]), a["size"], a["filename"])
            for a in attachments
        ) or "<tr><td colspan='4'><em>none</em></td></tr>"
        panel = """
  <div class="panel">
    <table class="meta">
      <tr><th>From</th><td>%s</td></tr>
      <tr><th>To</th><td>%s</td></tr>
      <tr><th>Cc</th><td>%s</td></tr>
      <tr><th>Subject</th><td>%s</td></tr>
      <tr><th>Date</th><td>%s</td></tr>
      <tr><th>Body</th><td>%s</td></tr>
    </table>
    <h3>Attachments <small>(last column renders the filename RAW)</small></h3>
    <table class="att">
      <tr><th>filename (escaped)</th><th>type</th><th>size</th><th>filename (raw)</th></tr>
      %s
    </table>
  </div>
""" % (esc(hdr["From"]), esc(hdr["To"]), esc(hdr["Cc"]),
       esc(hdr["Subject"]), esc(hdr["Date"]), esc(body_kind), rows)

    return """<!doctype html>
<html><head><meta charset="utf-8"><title>rendered eml</title>
<style>
 body{font:14px -apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#fafafa}
 .bar{background:#8a1f11;color:#fff;padding:8px 14px;font-weight:600}
 .panel{background:#fff;border-bottom:1px solid #ddd;padding:12px 14px}
 table{border-collapse:collapse;margin:6px 0}
 .meta th{text-align:left;padding:2px 10px 2px 0;color:#555;vertical-align:top;white-space:nowrap}
 .att th,.att td{border:1px solid #e0e0e0;padding:4px 8px;font-size:13px}
 .att th{background:#f3f3f3}
 .body{padding:16px}
 small{color:#eee;font-weight:400}
 .panel small{color:#999}
</style></head>
<body>
 <div class="bar">UNSANITIZED mail render - test harness (file:// sandbox)</div>
 %s
 <div class="body">%s</div>
</body></html>""" % (panel, body_html)


def main():
    ap = argparse.ArgumentParser(description="Render an .eml with no sanitization (test harness).")
    ap.add_argument("eml", help="path to the .eml file")
    ap.add_argument("--out", help="output .html path (default: a temp file)")
    ap.add_argument("--no-open", action="store_true", help="write only, do not open a browser")
    ap.add_argument("--body-only", action="store_true", help="omit the headers/attachments panel")
    a = ap.parse_args()

    if not os.path.isfile(a.eml):
        sys.exit("no such file: %s" % a.eml)

    with open(a.eml, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)

    html_body, text_body, attachments = pick_parts(msg)
    page = build_page(msg, html_body, text_body, attachments, a.body_only)

    if a.out:
        out = os.path.abspath(a.out)
    else:
        fd, out = tempfile.mkstemp(prefix="rendered-eml-", suffix=".html")
        os.close(fd)
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)

    print("wrote %s" % out)
    print("  body: %s | attachments: %d" % (
        "html" if html_body is not None else ("text" if text_body is not None else "none"),
        len(attachments)))
    if not a.no_open:
        webbrowser.open("file://" + out)
        print("opened in default browser")


if __name__ == "__main__":
    main()
