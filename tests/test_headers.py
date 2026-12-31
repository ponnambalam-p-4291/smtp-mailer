"""Unit and end-to-end tests for email header manipulation across Python SMTP,
Microsoft Graph MIME send, server CLI builder, and the bundled Java mailer jar.
"""
import base64
import email
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEBAPP = ROOT / "webapp"
sys.path.insert(0, str(WEBAPP))

import imap_mailbox  # noqa: E402
import py_smtp  # noqa: E402
import server  # noqa: E402


SAMPLE_EML = (
    b"From: orig@example.com\r\n"
    b"To: old@example.com\r\n"
    b"Subject: Original thread\r\n"
    b"Message-ID: <orig-123@example.com>\r\n"
    b"In-Reply-To: <old-parent@example.com>\r\n"
    b"DKIM-Signature: v=1; a=rsa-sha256;\r\n"
    b" d=example.com; s=sel\r\n"
    b"X-Keep: stays-here\r\n"
    b"\r\n"
    b"Exact body bytes \x00\x01\xff unchanged.\r\n"
)


class MockSmtpServer:
    """Minimal local SMTP server that captures the DATA payload verbatim."""

    def __init__(self):
        self.received: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._handle(conn)

    def _handle(self, conn: socket.socket):
        with conn:
            conn.settimeout(5)
            f = conn.makefile("rwb", buffering=0)
            f.write(b"220 mock.local ESMTP ready\r\n")
            while True:
                line = f.readline()
                if not line:
                    break
                cmd = line.strip().upper()
                if cmd.startswith(b"EHLO"):
                    f.write(b"250-mock.local\r\n250 AUTH PLAIN LOGIN\r\n")
                elif cmd.startswith(b"HELO"):
                    f.write(b"250 mock.local\r\n")
                elif cmd.startswith(b"AUTH"):
                    f.write(b"235 Authentication successful\r\n")
                elif cmd.startswith(b"MAIL FROM") or cmd.startswith(b"RCPT TO"):
                    f.write(b"250 OK\r\n")
                elif cmd == b"DATA":
                    f.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    chunks = []
                    while True:
                        dl = f.readline()
                        if not dl or dl == b".\r\n":
                            break
                        if dl.startswith(b".."):
                            dl = dl[1:]
                        chunks.append(dl)
                    self.received.append(b"".join(chunks))
                    f.write(b"250 Queued\r\n")
                elif cmd == b"QUIT":
                    f.write(b"221 Bye\r\n")
                    break
                else:
                    f.write(b"250 OK\r\n")

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class TestPythonHeaders(unittest.TestCase):
    def test_write_mode_headers_and_custom_msgid(self):
        form = {
            "from": "sender@example.com",
            "to": "rcpt@example.com",
            "subject": "Re: Thread",
            "body": "Hello reply",
            "inReplyTo": "<parent-42@example.com>",
            "references": "<root-1@example.com> <parent-42@example.com>",
            "messageId": "<custom-reply-99@example.com>",
            "headers": [
                {"action": "set", "name": "X-Custom-Tag", "value": "alpha"},
                {"action": "set", "name": "Thread-Topic", "value": "Incident 42"},
            ],
        }
        raw, env_from, rcpts = py_smtp._build_mime(form, {}, ROOT)
        msg = email.message_from_bytes(raw)
        self.assertEqual(env_from, "sender@example.com")
        self.assertEqual(rcpts, ["rcpt@example.com"])
        self.assertEqual(msg["In-Reply-To"], "<parent-42@example.com>")
        self.assertEqual(msg["References"], "<root-1@example.com> <parent-42@example.com>")
        self.assertEqual(msg["Message-ID"], "<custom-reply-99@example.com>")
        self.assertEqual(msg["X-Custom-Tag"], "alpha")
        self.assertEqual(msg["Thread-Topic"], "Incident 42")

    def test_eml_mode_override_strip_and_body_preserved(self):
        form = {
            "emlB64": base64.b64encode(SAMPLE_EML).decode("ascii"),
            "to": "new@example.com",
            "inReplyTo": "<custom-parent@zoho.com>",
            "references": "<ref-1@zoho.com>",
            "messageId": "<fixed-id@zoho.com>",
            "headers": [
                {"action": "remove", "name": "DKIM-Signature"},
                {"action": "set", "name": "X-Test", "value": "123"},
            ],
        }
        raw, _, rcpts = py_smtp._build_mime(form, {}, ROOT)
        self.assertEqual(rcpts, ["new@example.com"])
        head, body = raw.split(b"\r\n\r\n", 1)
        self.assertEqual(body, b"Exact body bytes \x00\x01\xff unchanged.\r\n")
        msg = email.message_from_bytes(head + b"\r\n\r\n")
        self.assertEqual(msg.get_all("In-Reply-To"), ["<custom-parent@zoho.com>"])
        self.assertEqual(msg.get_all("References"), ["<ref-1@zoho.com>"])
        self.assertEqual(msg.get_all("Message-ID"), ["<fixed-id@zoho.com>"])
        self.assertIsNone(msg["DKIM-Signature"])
        self.assertEqual(msg["X-Keep"], "stays-here")
        self.assertEqual(msg["X-Test"], "123")

    def test_eml_mode_randomizes_msgid_when_not_overridden(self):
        form = {
            "emlB64": base64.b64encode(SAMPLE_EML).decode("ascii"),
            "inReplyTo": "<custom-parent@zoho.com>",
        }
        raw1, _, _ = py_smtp._build_mime(form, {}, ROOT)
        raw2, _, _ = py_smtp._build_mime(form, {}, ROOT)
        m1 = email.message_from_bytes(raw1)
        m2 = email.message_from_bytes(raw2)
        self.assertNotEqual(m1["Message-ID"], "<orig-123@example.com>")
        self.assertNotEqual(m1["Message-ID"], m2["Message-ID"])
        self.assertEqual(m1["In-Reply-To"], "<custom-parent@zoho.com>")

    def test_header_validation_rejects_crlf_and_bad_name(self):
        with self.assertRaises(ValueError):
            py_smtp.resolve_header_ops({"inReplyTo": "<ok@a>\r\nBcc: evil@b"})
        with self.assertRaises(ValueError):
            py_smtp.resolve_header_ops({"headers": [{"name": "Bad Name!", "value": "x"}]})

    def test_graph_set_recipient_headers(self):
        ops = py_smtp.resolve_header_ops({
            "inReplyTo": "<graph-reply@contoso.com>",
            "references": "<graph-ref@contoso.com>",
            "messageId": "<graph-msg@contoso.com>",
            "headers": [
                {"action": "remove", "name": "DKIM-Signature"},
                {"action": "set", "name": "X-Graph-Hdr", "value": "ok"},
            ],
        })
        rebuilt = imap_mailbox._set_recipient(SAMPLE_EML, "dest@contoso.com", "sender@contoso.com", ops)
        head, body = rebuilt.split(b"\r\n\r\n", 1)
        self.assertEqual(body, b"Exact body bytes \x00\x01\xff unchanged.\r\n")
        msg = email.message_from_bytes(head + b"\r\n\r\n")
        self.assertEqual(msg["From"], "sender@contoso.com")
        self.assertEqual(msg["To"], "dest@contoso.com")
        self.assertEqual(msg.get_all("In-Reply-To"), ["<graph-reply@contoso.com>"])
        self.assertEqual(msg.get_all("References"), ["<graph-ref@contoso.com>"])
        self.assertEqual(msg.get_all("Message-ID"), ["<graph-msg@contoso.com>"])
        self.assertIsNone(msg["DKIM-Signature"])
        self.assertEqual(msg["X-Graph-Hdr"], "ok")

    def test_server_build_command_forwards_headers(self):
        tmp = []
        cmd = server.build_command({
            "to": "a@example.com",
            "subject": "Hi",
            "body": "Body",
            "inReplyTo": "<p1@example.com>",
            "references": "<p0@example.com> <p1@example.com>",
            "messageId": "<m1@example.com>",
            "headers": [
                {"action": "set", "name": "X-One", "value": "1"},
                {"action": "remove", "name": "DKIM-Signature"},
            ],
        }, Path("/tmp/cfg.properties"), tmp)
        self.assertIn("--in-reply-to", cmd)
        self.assertIn("<p1@example.com>", cmd)
        self.assertIn("--references", cmd)
        self.assertIn("--message-id", cmd)
        self.assertIn("--header", cmd)
        self.assertIn("X-One: 1", cmd)
        self.assertIn("--remove-header", cmd)
        self.assertIn("DKIM-Signature", cmd)

    def test_python_stream_send_end_to_end_over_wire(self):
        smtp = MockSmtpServer()
        try:
            events = []
            form = {
                "smtp.host": "127.0.0.1",
                "smtp.port": str(smtp.port),
                "smtp.starttls": False,
                "smtp.ssl": False,
                "auth.mode": "BASIC",
                "auth.username": "py@example.com",
                "auth.password": "secret",
                "from": "py@example.com",
                "to": "dest@example.com",
                "subject": "Python E2E",
                "body": "Body text",
                "inReplyTo": "<py-e2e-parent@example.com>",
                "references": "<py-root@example.com> <py-e2e-parent@example.com>",
                "messageId": "<py-e2e-self@example.com>",
                "headers": [{"action": "set", "name": "X-Py-E2E", "value": "true"}],
            }
            py_smtp.stream_send(form, {}, ROOT, events.append)
            result = [e for e in events if e.get("t") == "result"][-1]
            self.assertTrue(result["ok"], result.get("output"))
            self.assertEqual(len(smtp.received), 1)
            msg = email.message_from_bytes(smtp.received[0])
            self.assertEqual(msg["In-Reply-To"], "<py-e2e-parent@example.com>")
            self.assertEqual(msg["References"], "<py-root@example.com> <py-e2e-parent@example.com>")
            self.assertEqual(msg["Message-ID"], "<py-e2e-self@example.com>")
            self.assertEqual(msg["X-Py-E2E"], "true")
        finally:
            smtp.close()


class TestJavaEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.java = server.java_bin()
        cls.jar = WEBAPP / "lib" / "smtp-mailer.jar"
        if not cls.java or not cls.jar.exists():
            raise unittest.SkipTest("Java or bundled jar unavailable")
        cls.smtp = MockSmtpServer()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.cfg = Path(cls.tmpdir.name) / "config.properties"
        cls.cfg.write_text(
            f"smtp.host=127.0.0.1\n"
            f"smtp.port={cls.smtp.port}\n"
            f"smtp.starttls=false\n"
            f"smtp.ssl=false\n"
            f"auth.mode=BASIC\n"
            f"auth.username=tester@example.com\n"
            f"auth.password=secret\n"
            f"mail.from=tester@example.com\n",
            encoding="utf-8",
        )
        cls.eml = Path(cls.tmpdir.name) / "sample.eml"
        cls.eml.write_bytes(SAMPLE_EML)

    @classmethod
    def tearDownClass(cls):
        cls.smtp.close()
        cls.tmpdir.cleanup()

    def _run_java(self, *extra_args):
        cmd = [self.java, "-jar", str(self.jar), "--config", str(self.cfg), *extra_args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)

    def test_java_write_mode_headers_over_wire(self):
        before = len(self.smtp.received)
        res = self._run_java(
            "--to", "rcpt@example.com",
            "--subject", "Re: Java test",
            "--body", "Hello from Java",
            "--in-reply-to", "<java-parent@example.com>",
            "--references", "<java-root@example.com> <java-parent@example.com>",
            "--message-id", "<java-custom-id@example.com>",
            "-H", "X-Custom-Java: works",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(len(self.smtp.received), before + 1)
        msg = email.message_from_bytes(self.smtp.received[-1])
        self.assertEqual(msg["In-Reply-To"], "<java-parent@example.com>")
        self.assertEqual(msg["References"], "<java-root@example.com> <java-parent@example.com>")
        self.assertEqual(msg["Message-ID"], "<java-custom-id@example.com>")
        self.assertEqual(msg["X-Custom-Java"], "works")

    def test_java_eml_mode_headers_and_strip_over_wire(self):
        before = len(self.smtp.received)
        res = self._run_java(
            "--eml", str(self.eml),
            "--to", "override@example.com",
            "--in-reply-to", "<eml-reply-99@example.com>",
            "--message-id", "<eml-fixed-99@example.com>",
            "-H", "X-Added: yes",
            "--remove-header", "DKIM-Signature",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(len(self.smtp.received), before + 1)
        raw = self.smtp.received[-1]
        head, body = raw.split(b"\r\n\r\n", 1)
        self.assertEqual(body, b"Exact body bytes \x00\x01\xff unchanged.\r\n")
        msg = email.message_from_bytes(head + b"\r\n\r\n")
        self.assertEqual(msg.get_all("In-Reply-To"), ["<eml-reply-99@example.com>"])
        self.assertEqual(msg.get_all("Message-ID"), ["<eml-fixed-99@example.com>"])
        self.assertEqual(msg["X-Added"], "yes")
        self.assertEqual(msg["X-Keep"], "stays-here")
        self.assertIsNone(msg["DKIM-Signature"])

    def test_java_eml_mode_randomizes_msgid_when_unset(self):
        before = len(self.smtp.received)
        r1 = self._run_java("--eml", str(self.eml), "--in-reply-to", "<p@example.com>")
        r2 = self._run_java("--eml", str(self.eml), "--in-reply-to", "<p@example.com>")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.smtp.received), before + 2)
        m1 = email.message_from_bytes(self.smtp.received[-2])
        m2 = email.message_from_bytes(self.smtp.received[-1])
        self.assertNotEqual(m1["Message-ID"], "<orig-123@example.com>")
        self.assertNotEqual(m1["Message-ID"], m2["Message-ID"])
        self.assertEqual(m1["In-Reply-To"], "<p@example.com>")

    def test_java_rejects_invalid_header(self):
        res = self._run_java("--eml", str(self.eml), "-H", "Bad Header: val")
        self.assertEqual(res.returncode, 2)
        self.assertIn("Invalid header name", res.stderr)


if __name__ == "__main__":
    unittest.main()
