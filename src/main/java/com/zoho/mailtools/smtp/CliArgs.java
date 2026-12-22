package com.zoho.mailtools.smtp;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Parses the per-message command line. All fields may instead be supplied in a
 * properties file (see {@link #applyDefaultsFrom}); command-line flags take precedence.
 *
 * <pre>
 *   --config &lt;file&gt;         server + credential config (default: config.properties)
 *   --message &lt;file&gt;        message fields as properties (default: message.properties)
 *   --to a@x.com,b@y.com    comma-separated recipients; repeatable
 *   --cc c@z.com            comma-separated CC; repeatable
 *   --bcc d@z.com           comma-separated BCC; repeatable
 *   --from me@x.com         RFC 5322 From: header
 *   --envelope-from a@x.com SMTP envelope MAIL FROM (return-path); SPF checks this
 *   --raw-from              write --from into the From: header verbatim (no validation)
 *   --reply-to a@x.com      Reply-To address
 *   --subject "..."         subject
 *   --subject-file f.txt    read subject from a file (first line)
 *   --body "..."            inline body text
 *   --body-file f.html      read body from a file
 *   --html                  treat the body as HTML (default: plain text)
 *   --attach f1,f2          file attachments; repeatable
 *   --inline cid=path,...   inline images referenced in HTML as cid:cid; repeatable
 * </pre>
 *
 * <p>Written for Java 11 (no switch expressions / text blocks).
 */
public final class CliArgs {

    public String config;
    /** Optional properties file supplying the message fields (see applyDefaultsFrom). */
    public String message;
    /**
     * Optional raw RFC 822 {@code .eml} file. When set, the message is parsed from this
     * file and sent as-is; only the From / To / Cc / Bcc (and Reply-To) headers are
     * overridden from the values below. Body, subject, attachments and inline images are
     * taken verbatim from the eml.
     */
    public String eml;
    public final List<String> to = new ArrayList<String>();
    public final List<String> cc = new ArrayList<String>();
    public final List<String> bcc = new ArrayList<String>();
    public String from;
    /** SMTP envelope MAIL FROM (mail.smtp.from), independent of the header From. */
    public String envelopeFrom;
    /** Set the From: header literally, bypassing RFC address validation (testing). */
    public boolean rawFrom = false;
    public String replyTo;
    public String subject;
    public String subjectFile;
    public String body;
    public String bodyFile;
    public boolean html = false;
    public final List<String> attachments = new ArrayList<String>();
    /** cid -> file path, preserving order. */
    public final Map<String, String> inlineImages = new LinkedHashMap<String, String>();

    public static CliArgs parse(String[] args) {
        CliArgs a = new CliArgs();
        for (int i = 0; i < args.length; i++) {
            String arg = args[i];
            if (arg.equals("--config")) {
                a.config = next(args, ++i, arg);
            } else if (arg.equals("--message")) {
                a.message = next(args, ++i, arg);
            } else if (arg.equals("--eml")) {
                a.eml = next(args, ++i, arg);
            } else if (arg.equals("--to")) {
                a.to.addAll(split(next(args, ++i, arg)));
            } else if (arg.equals("--cc")) {
                a.cc.addAll(split(next(args, ++i, arg)));
            } else if (arg.equals("--bcc")) {
                a.bcc.addAll(split(next(args, ++i, arg)));
            } else if (arg.equals("--from")) {
                a.from = next(args, ++i, arg);
            } else if (arg.equals("--envelope-from")) {
                a.envelopeFrom = next(args, ++i, arg);
            } else if (arg.equals("--raw-from")) {
                a.rawFrom = true;
            } else if (arg.equals("--reply-to")) {
                a.replyTo = next(args, ++i, arg);
            } else if (arg.equals("--subject")) {
                a.subject = next(args, ++i, arg);
            } else if (arg.equals("--subject-file")) {
                a.subjectFile = next(args, ++i, arg);
            } else if (arg.equals("--body")) {
                a.body = next(args, ++i, arg);
            } else if (arg.equals("--body-file")) {
                a.bodyFile = next(args, ++i, arg);
            } else if (arg.equals("--html")) {
                a.html = true;
            } else if (arg.equals("--attach")) {
                a.attachments.addAll(split(next(args, ++i, arg)));
            } else if (arg.equals("--inline")) {
                addInline(a, next(args, ++i, arg));
            } else if (arg.equals("-h") || arg.equals("--help")) {
                printUsage();
                System.exit(0);
            } else {
                throw new IllegalArgumentException("Unknown argument: " + arg);
            }
        }
        return a;
    }

    public void validate() {
        if (config == null) {
            throw new IllegalArgumentException("--config is required");
        }
        // In eml mode the message (recipients, subject, body) comes from the eml file;
        // the address flags only override its headers, so none of them is required.
        if (eml != null) {
            if (body != null || bodyFile != null || subject != null || subjectFile != null
                    || !attachments.isEmpty() || !inlineImages.isEmpty() || html) {
                throw new IllegalArgumentException(
                        "--eml sends a complete message; body/subject/attach/inline/html cannot be combined with it "
                        + "(only --from/--to/--cc/--bcc/--reply-to/--envelope-from override its headers)");
            }
            return;
        }
        if (to.isEmpty()) {
            throw new IllegalArgumentException("At least one recipient is required (--to or 'to' in the message file)");
        }
        if (body == null && bodyFile == null) {
            throw new IllegalArgumentException("Provide message text (--body/--body-file or body/body.file in the message file)");
        }
        if (body != null && bodyFile != null) {
            throw new IllegalArgumentException("Use only one of body or body.file");
        }
        if (subject != null && subjectFile != null) {
            throw new IllegalArgumentException("Use only one of subject or subject.file");
        }
    }

    /**
     * Fills any field not already set on the command line from a message properties file,
     * so a whole message can live in one file. Command-line flags take precedence.
     *
     * <p>Recognised keys (all optional): to, cc, bcc, from, from.raw, envelope.from,
     * reply.to, subject, subject.file, body, body.file, html, attach, inline.
     */
    public void applyDefaultsFrom(java.util.Properties p) {
        if (eml == null)           eml = trimToNull(p.getProperty("eml"));
        // In eml mode the message comes from the eml file; don't pull subject/body/etc.
        // defaults out of the message/config properties (they would collide with --eml).
        // Header overrides in eml mode are taken only from explicit command-line flags.
        if (eml != null)           return;
        if (to.isEmpty())          to.addAll(split(p.getProperty("to", "")));
        if (cc.isEmpty())          cc.addAll(split(p.getProperty("cc", "")));
        if (bcc.isEmpty())         bcc.addAll(split(p.getProperty("bcc", "")));
        if (from == null)          from = trimToNull(p.getProperty("from"));
        if (envelopeFrom == null)  envelopeFrom = trimToNull(p.getProperty("envelope.from"));
        if (!rawFrom)              rawFrom = Boolean.parseBoolean(p.getProperty("from.raw", "false"));
        if (replyTo == null)       replyTo = trimToNull(p.getProperty("reply.to"));
        if (subject == null)       subject = trimToNull(p.getProperty("subject"));
        if (subjectFile == null)   subjectFile = trimToNull(p.getProperty("subject.file"));
        if (body == null)          body = blankToNull(p.getProperty("body"));
        if (bodyFile == null)      bodyFile = trimToNull(p.getProperty("body.file"));
        if (!html)                 html = Boolean.parseBoolean(p.getProperty("html", "false"));
        if (attachments.isEmpty()) attachments.addAll(split(p.getProperty("attach", "")));
        if (inlineImages.isEmpty()) {
            String inl = p.getProperty("inline");
            if (inl != null && !inl.trim().isEmpty()) {
                addInline(this, inl);
            }
        }
    }

    private static String trimToNull(String s) {
        return (s == null || s.trim().isEmpty()) ? null : s.trim();
    }

    private static String blankToNull(String s) {
        return (s == null || s.trim().isEmpty()) ? null : s;
    }

    private static void addInline(CliArgs a, String value) {
        // Format: cid=path[,cid=path...]  (cid optional; defaults to file name)
        for (String part : split(value)) {
            int eq = part.indexOf('=');
            if (eq > 0) {
                a.inlineImages.put(part.substring(0, eq).trim(), part.substring(eq + 1).trim());
            } else {
                String path = part.trim();
                String name = path.substring(path.replace('\\', '/').lastIndexOf('/') + 1);
                a.inlineImages.put(name, path);
            }
        }
    }

    private static List<String> split(String csv) {
        List<String> out = new ArrayList<String>();
        if (csv == null) return out;
        for (String s : csv.split(",")) {
            String t = s.trim();
            if (!t.isEmpty()) out.add(t);
        }
        return out;
    }

    private static String next(String[] args, int i, String flag) {
        if (i >= args.length) {
            throw new IllegalArgumentException("Missing value after " + flag);
        }
        return args[i];
    }

    public static void printUsage() {
        String nl = System.lineSeparator();
        StringBuilder u = new StringBuilder();
        u.append("SMTP Mailer - send a configurable email over SMTP.").append(nl).append(nl);
        u.append("Usage:").append(nl);
        u.append("  run.sh [options]        (or: java -cp <cp> com.zoho.mailtools.smtp.SmtpMailer [options])").append(nl).append(nl);
        u.append("With no options it reads config.properties and message.properties from the").append(nl);
        u.append("current directory. Options override values from those files.").append(nl).append(nl);
        u.append("Options:").append(nl);
        u.append("  --config <file>       Server + credential config. Default: config.properties").append(nl);
        u.append("  --message <file>      Message fields as properties. Default: message.properties").append(nl);
        u.append("  --eml <file>          Send a raw .eml verbatim; From/To/Cc/Bcc/Reply-To flags override its headers.").append(nl);
        u.append("  --to <list>           Comma-separated recipients (repeatable).").append(nl);
        u.append("  --cc <list>           Comma-separated CC (repeatable).").append(nl);
        u.append("  --bcc <list>          Comma-separated BCC (repeatable).").append(nl);
        u.append("  --from <addr>         RFC 5322 From: header (the visible sender).").append(nl);
        u.append("  --envelope-from <a>   SMTP envelope MAIL FROM (return-path); SPF validates this.").append(nl);
        u.append("  --raw-from            Write --from into From: verbatim, skipping validation.").append(nl);
        u.append("  --reply-to <addr>     Reply-To address.").append(nl);
        u.append("  --subject \"...\"       Subject line.").append(nl);
        u.append("  --subject-file <f>    Read the subject from a file (first line).").append(nl);
        u.append("  --body \"...\"          Inline message body.").append(nl);
        u.append("  --body-file <f>       Read the message body from a file.").append(nl);
        u.append("  --html                Treat the body as HTML (default: plain text).").append(nl);
        u.append("  --attach <list>       File attachments (repeatable).").append(nl);
        u.append("  --inline <list>       Inline images as cid=path (repeatable).").append(nl);
        u.append("  -h, --help            Show this help.").append(nl).append(nl);
        u.append("Config keys: see config.sample.properties. Message keys: see sample/message.sample.properties.").append(nl);
        System.out.println(u.toString());
    }
}
