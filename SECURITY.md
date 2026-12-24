# Security policy

*[Nederlands](SECURITY.nl.md)*

Please report vulnerabilities privately through GitHub's "Report a vulnerability" (Security tab)
instead of a public issue. You get an answer within a week.

The code gets regular AI-assisted security reviews. No human third party has audited this project yet.

Design notes: sessions are server-side (HttpOnly, SameSite=Lax cookies), the cookie of a login in the browser
only counts together with a key that stays in the page (not for other apps on the same machine), state-changing API calls
need a custom header (CSRF), passwords use scrypt, admin actions need TOTP MFA, strict CSP and the
other security headers are sent by the app itself (HSTS optional with `LAI_HSTS=1`), no inline
scripts, the service runs unprivileged with systemd sandboxing, sessions are stored hashed, TOTP codes
cannot be replayed, and there is no telemetry. Only two outbound calls exist: the update check (GitHub API,
off with `LAI_UPDATE_REPO=off`) and the model size check (`registry.ollama.ai`) when an admin asks for it.
