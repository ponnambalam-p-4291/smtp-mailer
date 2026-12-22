package com.zoho.mailtools.smtp;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Properties;

/**
 * Server + credential configuration, loaded from a {@code .properties} file
 * (default {@code config.properties}, or any file passed with {@code --config}).
 *
 * <p>This is the single place that decides how the mailer authenticates:
 * <ul>
 *   <li>{@code auth.mode=BASIC} — SMTP login with {@code auth.username} + {@code auth.password}.</li>
 *   <li>{@code auth.mode=OAUTH} — an OAuth2 access token used with the SMTP {@code XOAUTH2}
 *       mechanism. The token is either supplied directly ({@code oauth.accessToken}) or
 *       fetched from {@code oauth.tokenUrl} using {@code oauth.grantType}
 *       (default {@code client_credentials}) with {@code oauth.clientId},
 *       {@code oauth.clientSecret} and {@code oauth.scope}.</li>
 * </ul>
 *
 * <p>Any value in the file may be overridden by an environment variable of the same key
 * with dots replaced by underscores and upper-cased, e.g. {@code auth.password}
 * &rarr; {@code AUTH_PASSWORD}, {@code oauth.clientSecret} &rarr; {@code OAUTH_CLIENTSECRET}.
 * This keeps secrets out of the file when desired.
 */
public final class MailerConfig {

    /** BASIC = username/password; OAUTH = OAuth2 access token via XOAUTH2. */
    public enum AuthMode { BASIC, OAUTH }

    // --- SMTP connection ---
    public final String host;
    public final int port;
    public final boolean startTls;   // STARTTLS on a plain port (usually 587)
    public final boolean ssl;        // implicit TLS / SMTPS (usually 465)

    // --- authentication ---
    public final AuthMode authMode;

    // BASIC
    public final String username;
    public final String password;

    // OAUTH
    public final String oauthUser;         // mailbox address used as the SMTP login
    public final String oauthTokenUrl;     // token endpoint of your identity provider
    public final String oauthClientId;
    public final String oauthClientSecret;
    public final String oauthScope;
    public final String oauthGrantType;    // client_credentials (default) | refresh_token
    public final String oauthRefreshToken; // only for grantType=refresh_token
    public final String oauthAccessToken;  // optional: use directly, skip the token request
    public final String oauthMechanism;    // SMTP SASL mechanism, default XOAUTH2
    public final String oauthTokenCache;   // cache file for the fetched token ("" / off = disabled)

    // --- diagnostics ---
    public final boolean authDebug;        // print the credentials / XOAUTH2 header + SMTP wire log
    public final boolean mailDebug;        // print the credentials / XOAUTH2 header + SMTP wire log

    // --- envelope default ---
    public final String from;

    private MailerConfig(Properties p) {
        this.host = require(p, "smtp.host");
        this.port = Integer.parseInt(p.getProperty("smtp.port", "587").trim());
        this.startTls = bool(p, "smtp.starttls", true);
        this.ssl = bool(p, "smtp.ssl", false);

        this.authMode = parseAuthMode(p.getProperty("auth.mode", "BASIC"));

        this.username = p.getProperty("auth.username");
        this.password = p.getProperty("auth.password");

        this.oauthUser = p.getProperty("oauth.user");
        this.oauthTokenUrl = p.getProperty("oauth.tokenUrl");
        this.oauthClientId = p.getProperty("oauth.clientId");
        this.oauthClientSecret = p.getProperty("oauth.clientSecret");
        this.oauthScope = p.getProperty("oauth.scope");
        this.oauthGrantType = p.getProperty("oauth.grantType", "client_credentials").trim();
        this.oauthRefreshToken = p.getProperty("oauth.refreshToken");
        this.oauthAccessToken = p.getProperty("oauth.accessToken");
        this.oauthMechanism = p.getProperty("oauth.mechanism", "XOAUTH2").trim();
        this.oauthTokenCache = p.getProperty("oauth.tokenCache", ".oauth-token.properties").trim();

        this.authDebug = bool(p, "auth.debug", false);
        this.mailDebug = bool(p, "mail.debug", false);

        this.from = p.getProperty("mail.from",
                authMode == AuthMode.OAUTH ? oauthUser : username);

        validate();
    }

    /** The SMTP login name for the current auth mode. */
    public String loginUser() {
        if (authMode == AuthMode.OAUTH) {
            return !isBlank(oauthUser) ? oauthUser : from;
        }
        return username;
    }

    /** True when a token cache file should be used (oauth.tokenCache not blank / off / none). */
    public boolean tokenCacheEnabled() {
        if (isBlank(oauthTokenCache)) return false;
        String v = oauthTokenCache.trim().toLowerCase();
        return !v.equals("off") && !v.equals("none") && !v.equals("false");
    }

    /** Accepts BASIC (or the legacy synonym PLAIN) and OAUTH (or OAUTH2). */
    private static AuthMode parseAuthMode(String raw) {
        String m = raw == null ? "" : raw.trim().toUpperCase();
        if (m.isEmpty() || m.equals("BASIC") || m.equals("PLAIN")) {
            return AuthMode.BASIC;
        }
        if (m.equals("OAUTH") || m.equals("OAUTH2")) {
            return AuthMode.OAUTH;
        }
        throw new IllegalArgumentException(
                "auth.mode must be BASIC or OAUTH (got: " + raw + ")");
    }

    public static MailerConfig load(Path file) throws IOException {
        Properties p = new Properties();
        try (InputStream in = Files.newInputStream(file)) {
            p.load(in);
        }
        applyEnvOverrides(p);
        return new MailerConfig(p);
    }

    /** For each known key, an env var (KEY_WITH_UNDERSCORES, upper-cased) wins if set. */
    private static void applyEnvOverrides(Properties p) {
        String[] keys = {
                "smtp.host", "smtp.port", "smtp.starttls", "smtp.ssl",
                "auth.mode", "auth.username", "auth.password",
                "oauth.user", "oauth.tokenUrl", "oauth.clientId", "oauth.clientSecret",
                "oauth.scope", "oauth.grantType", "oauth.refreshToken",
                "oauth.accessToken", "oauth.mechanism", "oauth.tokenCache",
                "auth.debug",
                "mail.from"
        };
        for (String key : keys) {
            String envKey = key.replace('.', '_').toUpperCase();
            String val = System.getenv(envKey);
            if (val != null && !val.isBlank()) {
                p.setProperty(key, val);
            }
        }
    }

    private void validate() {
        if (authMode == AuthMode.BASIC) {
            if (isBlank(username) || password == null) {
                throw new IllegalArgumentException(
                        "auth.mode=BASIC requires auth.username and auth.password");
            }
            return;
        }

        // OAUTH
        boolean haveToken = !isBlank(oauthAccessToken);
        if (!haveToken) {
            if (isBlank(oauthTokenUrl)) {
                throw new IllegalArgumentException(
                        "auth.mode=OAUTH requires oauth.tokenUrl (or a direct oauth.accessToken)");
            }
            String grant = oauthGrantType == null ? "" : oauthGrantType.toLowerCase();
            if (grant.equals("client_credentials")) {
                if (isBlank(oauthClientId) || isBlank(oauthClientSecret)) {
                    throw new IllegalArgumentException(
                            "oauth.grantType=client_credentials requires oauth.clientId and oauth.clientSecret");
                }
            } else if (grant.equals("refresh_token")) {
                if (isBlank(oauthClientId) || isBlank(oauthRefreshToken)) {
                    throw new IllegalArgumentException(
                            "oauth.grantType=refresh_token requires oauth.clientId and oauth.refreshToken");
                }
            } else {
                throw new IllegalArgumentException(
                        "Unsupported oauth.grantType: " + oauthGrantType
                        + " (supported: client_credentials, refresh_token)");
            }
        }
        if (isBlank(loginUser())) {
            throw new IllegalArgumentException(
                    "auth.mode=OAUTH requires a login identity: set oauth.user (or mail.from) to the "
                    + "mailbox address used for the SMTP XOAUTH2 login.");
        }
    }

    private static String require(Properties p, String key) {
        String v = p.getProperty(key);
        if (isBlank(v)) {
            throw new IllegalArgumentException("Missing required config key: " + key);
        }
        return v.trim();
    }

    private static boolean bool(Properties p, String key, boolean def) {
        String v = p.getProperty(key);
        return v == null ? def : Boolean.parseBoolean(v.trim());
    }

    private static boolean isBlank(String s) {
        return s == null || s.isBlank();
    }
}
