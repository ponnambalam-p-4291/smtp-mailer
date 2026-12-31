package com.zoho.mailtools.smtp;

import jakarta.activation.DataHandler;
import jakarta.activation.FileDataSource;
import jakarta.mail.Message;
import jakarta.mail.Session;
import jakarta.mail.Transport;
import jakarta.mail.internet.InternetAddress;
import jakarta.mail.internet.MimeBodyPart;
import jakarta.mail.internet.MimeMessage;
import jakarta.mail.internet.MimeMultipart;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Properties;

/**
 * Command-line SMTP mailer.
 *
 * <p>Connection and credentials come from a {@code --config} properties file
 * (plain-text password or OAuth2); recipients, subject, body, attachments, and
 * inline images come from command-line arguments. Run with {@code --help} for usage.
 */
public final class SmtpMailer {

    /** Default file names, used when --config / --message are not given. */
    private static final String DEFAULT_CONFIG = "config.properties";
    private static final String DEFAULT_MESSAGE = "message.properties";

    public static void main(String[] rawArgs) {
        try {
            CliArgs args = CliArgs.parse(rawArgs);

            // Default to config.properties in the current directory when --config is absent.
            if (args.config == null) {
                args.config = DEFAULT_CONFIG;
            }

            // Message fields come from --message; else message.properties if it exists;
            // else the --config file itself (so one file can hold everything).
            // Command-line flags already set take precedence over the file.
            String msgSource;
            if (args.message != null) {
                msgSource = args.message;
            } else if (Files.isReadable(Path.of(DEFAULT_MESSAGE))) {
                msgSource = DEFAULT_MESSAGE;
            } else {
                msgSource = args.config;
            }
            if (Files.isReadable(Path.of(msgSource))) {
                Properties mp = new Properties();
                try (java.io.InputStream in = Files.newInputStream(Path.of(msgSource))) {
                    mp.load(in);
                }
                args.applyDefaultsFrom(mp);
            }
            args.validate();

            if (!Files.isReadable(Path.of(args.config))) {
                throw new IllegalArgumentException("Config file not found: " + args.config
                        + " (create config.properties here, or pass --config <file>)");
            }
            MailerConfig cfg = MailerConfig.load(Path.of(args.config));
            new SmtpMailer().send(cfg, args);
            System.out.println("Message sent to: " + String.join(", ", args.to));
        } catch (IllegalArgumentException e) {
            System.err.println("Error: " + e.getMessage());
            System.err.println("Run with --help for usage.");
            System.exit(2);
        } catch (Exception e) {
            System.err.println("Failed to send message: " + e.getMessage());
            e.printStackTrace();
            System.exit(1);
        }
    }

    public void send(MailerConfig cfg, CliArgs args) throws Exception {
        String secret = resolveSecret(cfg);
        if (cfg.authDebug) {
            printAuthDebug(cfg, secret);
        }

        Session session = Session.getInstance(buildSmtpProperties(cfg, args));
        // auth.debug also turns on Jakarta Mail's SMTP wire log (shows the AUTH exchange).
        session.setDebug(cfg.mailDebug);
        MimeMessage msg = buildMessage(session, cfg, args);

        try (Transport transport = session.getTransport("smtp")) {
            transport.connect(cfg.host, cfg.port, cfg.loginUser(), secret);
            msg.saveChanges();
            transport.sendMessage(msg, msg.getAllRecipients());
        }
    }

    /** For BASIC auth this is the password; for OAUTH it is a cached-or-fresh access token. */
    private String resolveSecret(MailerConfig cfg) throws IOException, InterruptedException {
        if (cfg.authMode == MailerConfig.AuthMode.OAUTH) {
            return new OAuthTokenProvider().accessToken(cfg);
        }
        return cfg.password;
    }

    /**
     * Prints exactly what will be presented to the SMTP AUTH command, so the login can be
     * debugged: the username/password for BASIC, or the access token and the XOAUTH2 SASL
     * string (raw and base64) for OAUTH. Enabled by {@code auth.debug=true}. Prints secrets
     * in clear text to stderr — use only for local troubleshooting.
     */
    private void printAuthDebug(MailerConfig cfg, String secret) {
        java.io.PrintStream o = System.err;
        o.println("===== auth.debug =====");
        o.println("auth.mode   : " + cfg.authMode);
        o.println("smtp        : " + cfg.host + ":" + cfg.port
                + " (starttls=" + cfg.startTls + ", ssl=" + cfg.ssl + ")");
        o.println("login user  : " + cfg.loginUser());
        if (cfg.authMode == MailerConfig.AuthMode.OAUTH) {
            String mech = (cfg.oauthMechanism == null || cfg.oauthMechanism.isBlank())
                    ? "XOAUTH2" : cfg.oauthMechanism.trim();
            o.println("mechanism   : " + mech);
            o.println("access token: " + secret);
            // The SASL XOAUTH2 initial client response Jakarta Mail sends (^A = 0x01):
            String sasl = "user=" + cfg.loginUser() + "\u0001auth=Bearer " + secret + "\u0001\u0001";
            o.println("XOAUTH2 raw : " + sasl.replace("\u0001", "^A"));
            o.println("XOAUTH2 b64 : "
                    + Base64.getEncoder().encodeToString(sasl.getBytes(StandardCharsets.UTF_8)));
        } else {
            o.println("username    : " + cfg.username);
            o.println("password    : " + cfg.password);
            // The AUTH PLAIN initial response form (empty authzid, ^@ = NUL):
            String plain = "\u0000" + cfg.loginUser()
                    + "\u0000" + (cfg.password == null ? "" : cfg.password);
            o.println("AUTH PLAIN b64: "
                    + Base64.getEncoder().encodeToString(plain.getBytes(StandardCharsets.UTF_8)));
        }
        o.println("======================");
    }

    private Properties buildSmtpProperties(MailerConfig cfg, CliArgs args) {
        Properties p = new Properties();
        p.put("mail.smtp.host", cfg.host);
        p.put("mail.smtp.port", String.valueOf(cfg.port));
        p.put("mail.smtp.auth", "true");

        // SMTP envelope MAIL FROM (return-path), set independently of the From: header.
        // This is the identity SPF checks. When unset, Jakarta Mail derives the envelope
        // from the From: header instead.
        if (args.envelopeFrom != null && !args.envelopeFrom.isBlank()) {
            p.put("mail.smtp.from", args.envelopeFrom.trim());
        }
        p.put("mail.smtp.connectiontimeout", "30000");
        p.put("mail.smtp.timeout", "60000");
        p.put("mail.smtp.writetimeout", "60000");

        if (cfg.startTls) {
            p.put("mail.smtp.starttls.enable", "true");
            p.put("mail.smtp.starttls.required", "true");
        }
        if (cfg.ssl) {
            p.put("mail.smtp.ssl.enable", "true");
        }
        // Modern TLS only.
        p.put("mail.smtp.ssl.protocols", "TLSv1.2 TLSv1.3");

        if (cfg.authMode == MailerConfig.AuthMode.OAUTH) {
            // Use an OAuth SASL mechanism (XOAUTH2 by default) with the access token as
            // the "password". Force it on so the client never falls back to LOGIN/PLAIN.
            String mech = (cfg.oauthMechanism == null || cfg.oauthMechanism.isBlank())
                    ? "XOAUTH2" : cfg.oauthMechanism.trim();
            p.put("mail.smtp.auth.mechanisms", mech);
            p.put("mail.smtp.auth.login.disable", "true");
            p.put("mail.smtp.auth.plain.disable", "true");
        }
        return p;
    }

    private MimeMessage buildMessage(Session session, MailerConfig cfg, CliArgs args)
            throws Exception {
        if (args.eml != null) {
            return buildFromEml(session, cfg, args);
        }
        Map<String, String> effectiveHeaders = resolveHeaders(args);
        String customMsgId = findHeaderIgnoreCase(effectiveHeaders, "Message-ID");
        boolean removeMsgId = customMsgId == null && containsIgnoreCase(args.removeHeaders, "Message-ID");

        MimeMessage msg = (customMsgId != null || removeMsgId)
                ? new CustomIdMimeMessage(session, customMsgId, removeMsgId)
                : new MimeMessage(session);

        String from = args.from != null ? args.from : cfg.from;
        setFromHeader(msg, from, args.rawFrom);
        if (args.replyTo != null) {
            msg.setReplyTo(InternetAddress.parse(args.replyTo));
        }
        msg.setRecipients(Message.RecipientType.TO, toAddresses(args.to));
        if (!args.cc.isEmpty()) {
            msg.setRecipients(Message.RecipientType.CC, toAddresses(args.cc));
        }
        if (!args.bcc.isEmpty()) {
            msg.setRecipients(Message.RecipientType.BCC, toAddresses(args.bcc));
        }
        msg.setSubject(resolveSubject(args), "UTF-8");
        msg.setSentDate(new java.util.Date());

        String bodyText = resolveBody(args);
        applyContent(msg, args, bodyText);

        for (String name : args.removeHeaders) {
            msg.removeHeader(name);
        }
        for (Map.Entry<String, String> e : effectiveHeaders.entrySet()) {
            msg.setHeader(e.getKey(), e.getValue());
        }
        return msg;
    }

    private static Map<String, String> resolveHeaders(CliArgs args) {
        Map<String, String> out = new java.util.LinkedHashMap<String, String>();
        for (Map.Entry<String, String> e : args.customHeaders.entrySet()) {
            CliArgs.putHeaderIgnoreCase(out, e.getKey(), e.getValue());
        }
        if (args.inReplyTo != null && !args.inReplyTo.isBlank()) {
            CliArgs.putHeaderIgnoreCase(out, "In-Reply-To", args.inReplyTo.trim());
        }
        if (args.references != null && !args.references.isBlank()) {
            CliArgs.putHeaderIgnoreCase(out, "References", args.references.trim());
        }
        if (args.messageId != null && !args.messageId.isBlank()) {
            CliArgs.putHeaderIgnoreCase(out, "Message-ID", args.messageId.trim());
        }
        return out;
    }

    private static String findHeaderIgnoreCase(Map<String, String> map, String name) {
        for (Map.Entry<String, String> e : map.entrySet()) {
            if (e.getKey().equalsIgnoreCase(name)) return e.getValue();
        }
        return null;
    }

    private static boolean containsIgnoreCase(List<String> list, String name) {
        for (String s : list) {
            if (s.equalsIgnoreCase(name)) return true;
        }
        return false;
    }

    private static final class CustomIdMimeMessage extends MimeMessage {
        private final String customMessageId;
        private final boolean removeMessageId;

        CustomIdMimeMessage(Session session, String customMessageId, boolean removeMessageId) {
            super(session);
            this.customMessageId = customMessageId;
            this.removeMessageId = removeMessageId;
        }

        @Override
        protected void updateMessageID() throws jakarta.mail.MessagingException {
            if (customMessageId != null) {
                setHeader("Message-ID", customMessageId);
            } else if (removeMessageId) {
                removeHeader("Message-ID");
            } else {
                super.updateMessageID();
            }
        }
    }

    /**
     * Sends a raw {@code .eml} file <b>byte-for-byte</b>. The message body is never parsed
     * as MIME, so malformed messages (for example a declared multipart boundary that never
     * appears — {@code jakarta.mail.internet.ParseException: Missing start boundary}) still
     * transmit intact. Only the address headers the user supplied are overridden, rewritten
     * directly in the raw header text: {@code From}, {@code To}, {@code Cc}, {@code Bcc} and
     * {@code Reply-To}. When a flag is not given, the eml's own header is left untouched.
     *
     * <p>{@code Bcc} is always stripped from the transmitted bytes but still used for the
     * SMTP envelope. The envelope MAIL FROM is {@code --envelope-from} if set, else the
     * {@code From} header. The original {@code Message-ID} and every other header and byte
     * are preserved exactly.
     */
    private MimeMessage buildFromEml(Session session, MailerConfig cfg, CliArgs args)
            throws Exception {
        Path emlPath = Path.of(args.eml);
        if (!Files.isReadable(emlPath)) {
            throw new IOException("eml file not readable: " + args.eml);
        }
        byte[] raw = Files.readAllBytes(emlPath);

        // Split headers / body at the first blank line, keeping the exact EOL and body bytes.
        int hdrEnd = -1, bodyStart = -1;
        String eol = "\r\n";
        for (int i = 0; i + 3 < raw.length; i++) {
            if (raw[i] == '\r' && raw[i + 1] == '\n' && raw[i + 2] == '\r' && raw[i + 3] == '\n') {
                hdrEnd = i + 2; bodyStart = i + 4; eol = "\r\n"; break;
            }
        }
        if (bodyStart < 0) {
            for (int i = 0; i + 1 < raw.length; i++) {
                if (raw[i] == '\n' && raw[i + 1] == '\n') { hdrEnd = i + 1; bodyStart = i + 2; eol = "\n"; break; }
            }
        }
        if (bodyStart < 0) { hdrEnd = raw.length; bodyStart = raw.length; }

        String headerBlock = new String(raw, 0, hdrEnd, java.nio.charset.StandardCharsets.ISO_8859_1);
        byte[] body = java.util.Arrays.copyOfRange(raw, bodyStart, raw.length);

        // Fold continuation lines into logical headers (ISO-8859-1 keeps bytes 1:1).
        java.util.List<String> logical = new java.util.ArrayList<String>();
        for (String ln : headerBlock.split(java.util.regex.Pattern.quote(eol), -1)) {
            if (ln.isEmpty()) continue;
            char c0 = ln.charAt(0);
            if ((c0 == ' ' || c0 == '\t') && !logical.isEmpty()) {
                logical.set(logical.size() - 1, logical.get(logical.size() - 1) + eol + ln);
            } else {
                logical.add(ln);
            }
        }

        // Verbatim mode: keep the eml's own From unless --from is given explicitly
        // (do NOT fall back to the config's default From / login user).
        String fromOverride = args.from;
        boolean ovFrom = fromOverride != null && !fromOverride.isBlank();
        boolean ovTo = !args.to.isEmpty(), ovCc = !args.cc.isEmpty(), ovBcc = !args.bcc.isEmpty();
        boolean ovReply = args.replyTo != null;

        String origTo = headerValue(logical, "to");
        String origCc = headerValue(logical, "cc");
        String origBcc = headerValue(logical, "bcc");
        String origFrom = headerValue(logical, "from");
        String origMsgId = headerValue(logical, "message-id");

        Map<String, String> effectiveHeaders = resolveHeaders(args);
        String customMsgId = findHeaderIgnoreCase(effectiveHeaders, "Message-ID");
        boolean removeMsgId = customMsgId == null && containsIgnoreCase(args.removeHeaders, "Message-ID");

        java.util.Set<String> drop = new java.util.HashSet<String>();
        drop.add("bcc");                        // never transmit Bcc
        drop.add("message-id");                 // randomize per send unless overridden or removed
        if (ovFrom)  drop.add("from");
        if (ovTo)    drop.add("to");
        if (ovCc)    drop.add("cc");
        if (ovReply) drop.add("reply-to");
        for (String r : args.removeHeaders) {
            drop.add(r.toLowerCase(Locale.ROOT));
        }
        for (String k : effectiveHeaders.keySet()) {
            drop.add(k.toLowerCase(Locale.ROOT));
        }

        java.util.List<String> kept = new java.util.ArrayList<String>();
        for (String h : logical) {
            int colon = h.indexOf(':');
            String name = (colon > 0 ? h.substring(0, colon) : h).trim().toLowerCase(Locale.ROOT);
            if (!drop.contains(name)) kept.add(h);
        }
        if (ovFrom)  kept.add("From: " + fromOverride);
        if (ovTo)    kept.add("To: " + String.join(", ", args.to));
        if (ovCc)    kept.add("Cc: " + String.join(", ", args.cc));
        if (ovReply) kept.add("Reply-To: " + args.replyTo);
        for (Map.Entry<String, String> e : effectiveHeaders.entrySet()) {
            kept.add(e.getKey() + ": " + e.getValue());
        }
        if (customMsgId == null && !removeMsgId) {
            String msgIdDomain = "smtp-mailer.local";
            if (origMsgId != null && origMsgId.contains("@")) {
                String dom = origMsgId.substring(origMsgId.lastIndexOf('@') + 1).replace(">", "").trim();
                if (!dom.isEmpty() && dom.matches("[A-Za-z0-9.-]+")) {
                    msgIdDomain = dom;
                }
            }
            kept.add("Message-ID: <" + java.util.UUID.randomUUID() + "@" + msgIdDomain + ">");
        }

        String newHeaderBlock = String.join(eol, kept) + eol + eol;  // terminate last header + blank line
        byte[] headerBytes = newHeaderBlock.getBytes(java.nio.charset.StandardCharsets.ISO_8859_1);
        byte[] finalRaw = new byte[headerBytes.length + body.length];
        System.arraycopy(headerBytes, 0, finalRaw, 0, headerBytes.length);
        System.arraycopy(body, 0, finalRaw, headerBytes.length, body.length);

        // Envelope recipients (RCPT TO): To + Cc + Bcc, overridden or original.
        java.util.List<jakarta.mail.Address> recips = new java.util.ArrayList<jakarta.mail.Address>();
        addRecips(recips, ovTo ? String.join(",", args.to) : origTo);
        addRecips(recips, ovCc ? String.join(",", args.cc) : origCc);
        addRecips(recips, ovBcc ? String.join(",", args.bcc) : origBcc);
        if (recips.isEmpty()) {
            throw new IllegalArgumentException(
                    "No recipients: the eml has no To/Cc/Bcc and none were given with --to/--cc/--bcc");
        }

        // Envelope MAIL FROM: --envelope-from wins (also set as mail.smtp.from), else the From header.
        String envFrom = (args.envelopeFrom != null && !args.envelopeFrom.isBlank())
                ? args.envelopeFrom.trim()
                : (ovFrom ? fromOverride : (origFrom != null ? origFrom : cfg.from));

        return new RawMessage(session, finalRaw, recips.toArray(new jakarta.mail.Address[0]), envFrom);
    }

    private static void addRecips(java.util.List<jakarta.mail.Address> out, String list) throws Exception {
        if (list == null || list.isBlank()) return;
        for (InternetAddress a : InternetAddress.parse(list, false)) {
            out.add(a);
        }
    }

    /** First matching header's value, unfolded; null if absent. */
    private static String headerValue(java.util.List<String> logical, String name) {
        String lname = name.toLowerCase(Locale.ROOT);
        for (String h : logical) {
            int colon = h.indexOf(':');
            if (colon <= 0) continue;
            if (h.substring(0, colon).trim().toLowerCase(Locale.ROOT).equals(lname)) {
                return h.substring(colon + 1).replace("\r\n", " ").replace("\n", " ").trim();
            }
        }
        return null;
    }

    /**
     * A message transmitted byte-for-byte from a raw {@code .eml}. It never parses the body,
     * so malformed MIME still sends. Recipients and the envelope sender are supplied explicitly.
     */
    private static final class RawMessage extends MimeMessage {
        private final byte[] raw;
        private final jakarta.mail.Address[] recips;
        private final String envFrom;

        RawMessage(Session s, byte[] raw, jakarta.mail.Address[] recips, String envFrom)
                throws jakarta.mail.MessagingException {
            super(s);
            this.raw = raw; this.recips = recips; this.envFrom = envFrom;
        }

        @Override public jakarta.mail.Address[] getAllRecipients() { return recips; }

        @Override public jakarta.mail.Address[] getFrom() {
            if (envFrom == null || envFrom.isBlank()) return null;
            try { return InternetAddress.parse(envFrom, false); }
            catch (Exception e) { return null; }
        }

        @Override public void saveChanges() { /* keep the raw bytes intact */ }

        @Override public void writeTo(java.io.OutputStream os) throws java.io.IOException {
            os.write(raw); os.flush();
        }

        @Override public void writeTo(java.io.OutputStream os, String[] ignoreList) throws java.io.IOException {
            os.write(raw); os.flush();
        }
    }

    /**
     * Assembles the MIME body. Structure depends on what is present:
     * <ul>
     *   <li>plain body only &rarr; a simple text/plain or text/html part</li>
     *   <li>+ inline images &rarr; multipart/related (HTML + image parts by Content-ID)</li>
     *   <li>+ attachments &rarr; multipart/mixed wrapping the above</li>
     * </ul>
     */
    private void applyContent(MimeMessage msg, CliArgs args, String bodyText)
            throws Exception {

        MimeBodyPart bodyPart = new MimeBodyPart();
        if (args.html) {
            bodyPart.setContent(bodyText, "text/html; charset=UTF-8");
        } else {
            bodyPart.setText(bodyText, "UTF-8");
        }

        // multipart/related when there are inline images.
        MimeMultipart related = null;
        if (!args.inlineImages.isEmpty()) {
            related = new MimeMultipart("related");
            related.addBodyPart(bodyPart);
            for (Map.Entry<String, String> e : args.inlineImages.entrySet()) {
                related.addBodyPart(inlinePart(e.getKey(), e.getValue()));
            }
        }

        if (!args.attachments.isEmpty()) {
            MimeMultipart mixed = new MimeMultipart("mixed");
            MimeBodyPart contentPart = new MimeBodyPart();
            if (related != null) {
                contentPart.setContent(related);
            } else if (args.html) {
                contentPart.setContent(bodyText, "text/html; charset=UTF-8");
            } else {
                contentPart.setText(bodyText, "UTF-8");
            }
            mixed.addBodyPart(contentPart);
            for (String path : args.attachments) {
                mixed.addBodyPart(attachmentPart(path));
            }
            msg.setContent(mixed);
        } else if (related != null) {
            msg.setContent(related);
        } else if (args.html) {
            msg.setContent(bodyText, "text/html; charset=UTF-8");
        } else {
            msg.setText(bodyText, "UTF-8");
        }
    }

    private MimeBodyPart inlinePart(String cid, String pathStr) throws Exception {
        Path path = Path.of(pathStr);
        if (!Files.isReadable(path)) {
            throw new IOException("Inline image not readable: " + pathStr);
        }
        MimeBodyPart part = new MimeBodyPart();
        FileDataSource ds = new FileDataSource(path.toFile());
        part.setDataHandler(new DataHandler(ds));
        part.setContentID("<" + cid + ">");
        part.setDisposition(MimeBodyPart.INLINE);
        part.setFileName(path.getFileName().toString());
        part.setHeader("Content-Type", guessImageContentType(pathStr));
        return part;
    }

    private MimeBodyPart attachmentPart(String pathStr) throws Exception {
        Path path = Path.of(pathStr);
        if (!Files.isReadable(path)) {
            throw new IOException("Attachment not readable: " + pathStr);
        }
        MimeBodyPart part = new MimeBodyPart();
        part.attachFile(path.toFile());   // sets filename, disposition=attachment, type
        return part;
    }

    private InternetAddress[] toAddresses(List<String> list) throws Exception {
        return InternetAddress.parse(String.join(",", list));
    }

    /**
     * Sets the RFC 5322 {@code From:} header.
     *
     * <p>Normally the value is parsed as an internet address. With {@code raw=true}, or
     * when the value is not a valid address, it is written to the header verbatim via
     * {@code setHeader}. This lets header-vs-envelope tests use non-conforming values
     * such as {@code administrator*} without the tool rejecting them; the SMTP envelope
     * sender is controlled separately with {@code --envelope-from}.
     */
    private void setFromHeader(MimeMessage msg, String from, boolean raw) throws Exception {
        if (raw) {
            msg.setHeader("From", from);
            return;
        }
        try {
            msg.setFrom(new InternetAddress(from));
        } catch (Exception parseFailure) {
            // Not a valid RFC address: fall back to a literal header rather than erroring.
            msg.setHeader("From", from);
        }
    }

    private String resolveSubject(CliArgs args) throws IOException {
        if (args.subjectFile != null) {
            String content = Files.readString(Path.of(args.subjectFile), StandardCharsets.UTF_8);
            int nl = content.indexOf('\n');
            return (nl >= 0 ? content.substring(0, nl) : content).strip();
        }
        return args.subject != null ? args.subject : "";
    }

    private String resolveBody(CliArgs args) throws IOException {
        if (args.bodyFile != null) {
            return Files.readString(Path.of(args.bodyFile), StandardCharsets.UTF_8);
        }
        return args.body;
    }

    private String guessImageContentType(String path) {
        String lower = path.toLowerCase(Locale.ROOT);
        if (lower.endsWith(".png"))  return "image/png";
        if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
        if (lower.endsWith(".gif"))  return "image/gif";
        if (lower.endsWith(".bmp"))  return "image/bmp";
        if (lower.endsWith(".webp")) return "image/webp";
        if (lower.endsWith(".svg"))  return "image/svg+xml";
        return "application/octet-stream";
    }
}
