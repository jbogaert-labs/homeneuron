# Changelog

## Unreleased

### Changed
- The repository is now `jbogaert-labs/homeneuron` and the guide is at `docs.jbogaert.be/homeneuron/`. Settings with the old name of the repository keep working. The container image, the service names and the paths stay the same.

## 0.9.1

### Fixed
- Updates keep working when the repository on GitHub gets another name.

## 0.9.0

### Added
- `lokale-ai backup` puts the database, settings, keys, plugins and service settings in one file. The installer runs it every day (`LAI_BACKUP_DIR`).
- `LAI_AUDIT_DAYS` sets how long the audit log is kept.

### Changed
- Only one app can use a data directory at a time, and an older version refuses a database that a newer one has changed. In Docker a copy of the database is kept before a new version changes it.
- `/healthz` notices a database that is gone, replaced or not readable.
- Open WebUI, when newly installed from the Plugins page, listens on this machine only. The guide explains how to open it from another computer. Existing installations keep their setting.
- Setting up two-factor authentication, or a new authenticator, logs out your other browsers, like a new password does.
- The session gets a new key after the two-factor code and after a new password.
- A login in the browser is now a cookie together with a key that stays in the page. A session from before the update keeps working until it ends (after 12 hours by default) or until you choose Account > Log out everywhere. Whoever uses http and https, or two ports, at the same time logs in on each, and the last login counts. For a script that logs in through the API the cookie is enough, as before.
- Linking your account to SSO is finished in the same session that started it. After a change of SSO provider (`LAI_OIDC_ISSUER`) everyone links their account again.
- A browser where you logged in before has its own limit for two-factor codes, as it already had for passwords. With a new password or authenticator, also after a reset by an administrator, only browsers that log in again have one.
- The metering proxy does not pass on cookies, and requests to other services do not keep them.
- The first-run page always asks for the setup token, also when the accounts were removed from the database while the app runs.

### Fixed
- Usage: no requests are counted twice when the app stops while it reads the log, and the hour when summer time ends is counted correctly.
- Cleaning up a lot of old data no longer holds up the app, and the space is given back. The crash log keeps at most 500 different errors, of which at most 100 from browsers.
- An update that needs more than 30 seconds for a large database is no longer taken for a failure.
- Plugins: without Docker, or without its Compose plugin, an installation says what is missing instead of showing a system error.
- In a container, the hint for an Ollama that is not reachable no longer asks to open Ollama to the whole network when that is not needed.
- The one-line install also works when `/tmp` is mounted `noexec`, and the installer looks for Ollama at the address in `LAI_OLLAMA_URL`.
- A `LAI_PROXY_KEY` with accents or other letters outside ASCII works.
- The update log no longer shows colour codes.
- Before two-factor authentication is set up, Running models no longer says that there are no models, and the crash log page no longer keeps loading. Opening an admin page as a viewer goes to the overview.
- Services: an app that got a name later is listed once under "Used by". The audit log says that an installation started, not that it succeeded. Download sizes follow the language of the interface.

### Security
- Hardening of logins, sessions, two-factor authentication and single sign-on. Updating is recommended.

## 0.8.0

### Added
- Your own look under Admin > Appearance: an accent colour from a palette or colour picker, a background picture with adjustable strength that can be switched off, and a logo. Without a choice everything stays as it is.
- Light, dark or automatic, chosen per browser at the bottom of the menu.
- The Services page only shows Start, Restart and Stop for units that the app may control, and explains how to add the others. It says so when the root helper does not run.
- "Use another account" on the two-factor screen.
- Unknown or unreadable states are named instead of guessed: a failed check for updates, a metering proxy that does not run, an authenticator secret that no longer matches `LAI_SECRET_KEY`, tokens that were not measured.
- `LAI_RETENTION_DAYS=0` keeps usage and charts for ever.
- The Dutch installation guide has the full table of settings.

### Changed
- `--no-firewall` and `--allow-from` are stored (`LAI_FIREWALL`, `LAI_ALLOW_FROM`), and later updates keep the choice.
- `--rollback` restores the database that belongs to the previous version and first makes a backup of the current one, so it can be undone. Without room for that backup it stops; `--rollback --no-backup` goes back anyway.
- An update checks the free disk space first, and only one install, update or rollback runs at a time.
- `--uninstall --purge` also deletes the stored settings of catalog services that no longer have containers.
- User names are no longer case-sensitive when you log in.
- The app limits the size of a request and how long it may take to arrive. A restart no longer waits for requests that are still open: they get 10 seconds.
- The metering proxy only answers to local host names while it listens on this machine alone without a key, as Ollama does. Set `LAI_PROXY_KEY` to use another name.

### Fixed
- Installer: a full disk no longer leaves half a backup, a stopped app or a database without its latest changes. Damaged backups are never restored.
- Installer: a failed update restores the previous version together with its settings, database and units; a failed first install leaves nothing behind. A port that is in use is refused before anything changes. An address in `LAI_HOST` that does not answer no longer keeps the installer waiting for minutes.
- Updates: an interrupted update no longer blocks the next one, and "up to date" is only shown when the newest version is known.
- Services: rows that were added or edited by hand, and services that are only down for a moment, are no longer removed. Renamed services do not come back twice or lose their unit, and changes show at once.
- Catalog: a failed reinstall keeps existing data, a port that another program uses no longer counts as an installed service, and what you typed survives a refresh of the page.
- Metering proxy: a port that is in use no longer stops the app. Failed, aborted and very large requests are counted, and so are apps that call Ollama directly next to the proxy.
- Usage: a slow or very long Ollama log no longer loses requests, and a restart no longer counts the last ones twice.
- Ollama: embedding models can be loaded, the Load list also works without the Model library plugin, and a connection error gives a clear message.
- Models: finished downloads leave the list, "Download anyway" is available after a size check, a download can be cancelled during that check, and free space is not shown when it cannot be measured.
- Plugin settings with a wrong structure are refused instead of breaking a page, also when they were stored by an older version. One wrong entry does not hide the others.
- The command line tool names a missing database or unreadable settings file instead of creating an empty database.
- An unknown address shows a page instead of JSON, and `/healthz` also answers `HEAD` requests of monitoring tools.
- A slow answer no longer replaces the page or the period you chose after it, a double click sends one request, and requests no longer pile up when the server is slow.
- Without a connection the app says so and tries again by itself. Logging out is only shown when it worked.
- Dialogs close when you leave the page, Enter confirms, and Escape puts the keyboard back where it was.
- Accessibility: better contrast, words for status dots, spoken messages, and a title per page.
- Numbers follow the language of the interface (4,9 GB in Dutch). The Overview loads faster on a slow connection.
- A stylesheet that a reverse proxy adds to the page (nginx `sub_filter`) works again. Since 0.6.0 the page was compressed, which kept the proxy from changing it.

### Security
- Hardening of the installer and the plugin system.
- Account changes that happen at the same moment are handled one after the other.

## 0.7.0

### Changed
- The app is now called **HomeNeuron**. Only the visible name changed: the repository, the container image, paths, services, settings and the API are still called `lokale-ai`, and an update keeps everything as it is.
- New two-factor registrations show as HomeNeuron in the authenticator app. Existing ones keep working under the old name.
- The services list and the plugins show LabStrike and LabSentry under their new names. Entries stored under the earlier names are recognised, and protection rules with those names keep working.

### Fixed
- The installer no longer prints a harmless `find` message while it moves older database backups.

## 0.6.0

**Please read before updating**
- There is a direct HTTPS address, `https://<host>:8096` (web port + 1), with a certificate made by the installer. Logging in works there without the reverse proxy; the browser warns once about the certificate. The installer opens the port in ufw for the same sources as the web port. `LAI_TLS_PORT=0` switches it off.
- SSO needs `LAI_PUBLIC_URL`. Without it SSO is off; the local login keeps working.
- Database backups from before 0.5.0 move from the data directory to `/var/lib/lokale-ai-backups`.
- The database is rewritten once at the first start. That takes a few seconds, and needs about the size of the database as free space.
- Detailed measurements are kept for 48 hours; older charts use one average and one peak per hour.
- Your list of protected services stays as it is. On a new install it is empty.

### Added
- First steps after a new install: your own password, two-factor authentication with a QR code, then the overview.
- The installer ends with the address, the user name and how to read the first password.
- Progress bar while a service is installed or updated, and a question before an installation starts.
- Charts show the values at the moment you point at, tap or select with the arrow keys.
- `/healthz` reports a full disk.
- Documentation: Uninstall and Troubleshooting.
- Container images can be pulled with and without the `v` (`0.6.0`, `v0.6.0`).

### Changed
- Plugins: Ollama comes first, and services of other apps are only shown when they are on the machine. Language and voice of the speech services follow the language of the interface.
- Phones: one top bar with a menu, a card per table row, larger fields and buttons, charts at their real width.
- Speed: charts no longer hold up the rest of the app, pages are compressed, and far fewer programs are started in the background. The database takes less space.
- Docker: starts on machines without an NVIDIA card. The GPU part of the Compose file is a comment now.
- The installer no longer asks for the name of the first administrator: it is `admin`, or the name after `--admin-user`.
- Installer options are `--uninstall` and `--rollback`. The old names keep working.
- The "Buy me a coffee" link is shown again. `LAI_BMC_URL=off` and `LAI_SPONSOR_URL=off` hide the links.
- An account created by an administrator chooses its own password at the first login.

### Fixed
- The one-line installation no longer waits two minutes for an answer that could not arrive.
- Setting up two-factor authentication no longer starts over after one wrong code.
- A full disk and unreadable characters give a clear message instead of an internal error.
- Changing a password works with characters such as é, ë and €.
- Many logins at the same time no longer slow down the app.
- In a container, a missing Ollama gives advice that works there.
- The Updates page only says "Restarting" when the app really restarts.

### Security
- Hardening from separate AI-assisted security reviews of the login, SSO, the installer, the root helper and the release process.
- GitHub Actions are pinned by commit, and the bundle, installer and image use fixed package versions with hashes.

## 0.5.0

Fixes from a separate AI-assisted security review (no new features).

**Please read before updating**
- Over HTTPS (`LAI_PUBLIC_URL=https://…`) the session cookie is now `Secure` with the `__Host-` prefix, also when an old settings file still said `LAI_SECURE_COOKIES=0`: log in via the https address, not `http://<ip>:8095`. Everyone is logged out once.
- An SSO login now asks for this app's MFA code when the account has MFA. Set `LAI_OIDC_TRUST_MFA=1` only if your identity provider enforces MFA itself.
- The root helper only controls units listed in `/etc/lokale-ai/units.allow` (written once by the installer from the services you already manage) and the catalog's own units. Add new units there as root.
- The metering proxy listens on `127.0.0.1` by default; to open it to the network set `LAI_PROXY_HOST=0.0.0.0` and `LAI_PROXY_KEY`.

**High**
- The installer and self-update (root) no longer read or write through the service user's data directory. Database backups go to `/var/lib/lokale-ai-backups` (root only), made and restored as the service user; pruning only touches names the installer made; the update runs in its own directory and never installs an older version.

**Medium**
- The metering proxy refuses percent-encoded paths (`api%252Fpull` was decoded again by Ollama), only passes the endpoints clients need unless `LAI_PROXY_ALLOW_MANAGE=1`, listens on 127.0.0.1 by default, has an optional key, and only accepts `X-Client-Name` values that are configured client names.
- Linking SSO needs the password (and the MFA code) through a POST and a one-time ticket, never overwrites an existing link, and is removed by a password change and by "sign out everywhere". SSO login keeps MFA (see above).
- The root helper fails closed (allow-list + catalog units), refuses protected services itself (root-owned `/etc/lokale-ai/protected`, also adopted stacks), checks every catalog value against its declared type (port, number, version, address, URL, directory under allowed roots), and passes `--` before unit names.

**Low**
- Secure + `__Host-` session cookie over HTTPS (see above).
- LA-06: `LAI_FORWARDED_ALLOW_IPS=*` is ignored, with a warning; a warning when a public URL is set without a trusted proxy address (all users would share the proxy's address for the login limits).
- The release workflow is read-only by default, write tokens only in the release job, and the bundle gets signed build provenance (`gh attestation verify`). The self-update only accepts bundles from the configured repository's releases.
- Setting up the first MFA authenticator also needs the password.
- MFA seeds are sealed in the database with `LAI_SECRET_KEY` (made by the installer; older seeds are sealed at start), scrypt cost raised to N=2^17 (older hashes upgraded at the next login), the installer's first-admin password must be changed at the first login (also after an admin sets someone's password), and the setup token is no longer written to the journal.

**Info**
- Service health checks are shared between users (one round per 10 s), a forced update check is admin-only and limited to once a minute, viewers no longer trigger catalog reconciling, GPU processes show only the program name.
- Crash reports and the pre-filled GitHub issue also remove IP addresses, host names, mail addresses and user directories.
- The OIDC issuer in the metadata must match `LAI_OIDC_ISSUER`, endpoints must use https, pending logins are capped.
- Catalog services get a listen address (Whisper ASR, which has no login, defaults to 127.0.0.1); `install.sh --allow-from` narrows the ufw rule.
- Stricter systemd unit (seccomp `@system-service`, no capabilities, limited address families, hostname/kernel-log protection); in a container only the refused part is relaxed.
- Patterns no longer accept a trailing newline, case-insensitive unique user names, setup token compared safely, the admin password reset uses a password dialog instead of `prompt()`.

## 0.4.2

Bugfixes and security, no new features:

- Updates: an empty `LAI_UPDATE_REPO` (written by older installers) and the old repository name now mean the official repository, so "About & updates" sees new releases again. `LAI_UPDATE_REPO=off` turns the check off.
- About: the uptime reads "5 h 52 min" / "2 d 7 h" instead of "351.9 min".
- Model library: two tags of the same model (e.g. `x:8b` and `x:latest`) are counted once and marked "same files as …"; usage of either tag counts for both.
- Services: a client that is only an IP address gets a hint (admins: a link) to name it under Admin > Plugins > Usage.
- Security: the API description moved from the public `/openapi.json` to `/api/openapi.json` (signed-in users only).
- Security: `/.well-known/security.txt` (RFC 9116) points to GitHub private vulnerability reporting and SECURITY.md.
- Security: the metering proxy normalises the path before its checks, so `api//pull`, `API/Pull` or `x/../api/pull` can no longer slip past the block on management endpoints; a bad Content-Length gives 400 instead of 500; the client name header is cleaned.
- Security: history and usage endpoints reject a negative, endless or non-numeric time span; plugin settings of type JSON are capped at 100 KB.
- Installer: a new install asks for the name of the first admin (default `admin` only without a terminal or when nothing is typed).
- Installer: checks like `ufw status | grep -q` no longer race with `pipefail` (shellcheck clean).

## 0.4.1

Review of 0.4.0 (bugfixes and security, no new features):

- Security: the self-update log and status are now written by root into `/var/lib/lokale-ai-update` (root-owned) instead of the app's own data directory. Before, the app user could replace those files with links, so the root update script would write to a file of its choosing.
- The per-address limit on browser error reports no longer grows without bound.
- Dutch: the services tidy message reads "statuscontrole".
- Tests: no network access (model registry pointed at a closed port) and the log-collector test no longer fails when a second boundary passes.

## 0.4.0

Code review round: bug fixes, security hardening, a self-update page and a crash reporter.

New in Admin:

- **Updates** tab: current and newest version, the release notes of every newer version, one-click update with a live update log (also across the restart), and how to update through ClusterForge without damaging the cluster. The button is locked when managed by ClusterForge or in Docker (shows `docker compose pull` instead). Sponsor buttons (GitHub Sponsors, Buy me a coffee) on Updates and About.
- **Crash log** tab: errors from the server, background jobs and the browser are kept (grouped, 90 days), can be turned off, exported as JSON or text, and each entry opens a pre-filled GitHub issue. Passwords, tokens and keys are masked.
- Users: change role, reset MFA or password of another user, typed confirmation before deleting. Account: replace your authenticator (needs the password), log out everywhere, repeat the new password.

Fixes:

- Ollama installed from Plugins showed as down under Services and could not be started/stopped (native entries now use `ollama.service`; existing rows are repaired automatically).
- Ollama installed from Plugins can now be updated there; an update keeps the current `OLLAMA_HOST` instead of resetting it to 127.0.0.1. The install check follows `OLLAMA_HOST`; uninstall also removes Ollama's GPU libraries.
- Metering proxy: token counts are no longer lost on long non-streamed answers; large uploads are streamed; an unreachable Ollama gives 502.
- After a session expired, the login page did not come back until a reload.
- Adding a known product from "Find services" failed with "Invalid input".
- Saving plugin settings in Admin no longer overwrites the services list (only changed fields are sent), and the automatic tidy-up can no longer undo an edit made at the same time.
- A failed "Save and restart" of a container plugin now also restores its compose file.
- "Keep loaded: -1" (until Ollama restarts) works; durations need a unit.
- `LAI_UPDATE_REPO=` (empty) now really turns the update check off.
- Installer: health check on `LAI_HOST` when set to one address, clear message when the port is taken, the first admin password never stays in the settings file, releases are cleaned up in version order, rollback removes a stale database WAL; `--purge` also removes the admin password file.
- Smaller: SSO errors no longer give a 500, MFA codes with non-ASCII digits are refused cleanly, quick page switches no longer show the wrong plugin, the Plugins page no longer wipes a form while a job runs, services added by hand stay in the list, temperature and power charts on the GPU page, `limit=-1` on the audit log, port and value checks before installing a plugin.
- Remaining English texts translated (time ranges, automatic tidy-up messages in the audit log, usage sources).

Security:

- Login rate limiting can no longer be bypassed with spaces around the username, and is also counted per IP; at most three password hashes run at the same time (a burst of logins could push the service over its memory limit).
- Metering proxy: `LAI_PROXY_HOST` sets its own address; Ollama management endpoints (pull, delete, create, copy, push, blobs) are refused unless `LAI_PROXY_ALLOW_MANAGE=1`. **Breaking** if a client pulled models through the proxy.
- First start without a bootstrap admin (Docker) asks for a one-time setup token from the log.
- TOTP codes cannot be replayed; failed MFA attempts are logged; sessions are stored hashed (everyone logs in again once) and other sessions end on a password change.
- SSO state is bound to the browser and a link must be finished by the same account.
- Root helper: many more system units refused (network, VPN, firewall, storage, rescue…), optional allowlist `/etc/lokale-ai/units.allow`, callers checked by uid/gid.
- `LAI_FORWARDED_ALLOW_IPS` for a reverse proxy on another host; login IPs in the audit log; secure cookies automatic with an https `LAI_PUBLIC_URL`.
- Account recovery from the command line: `lokale-ai admin reset-mfa|reset-password|create-admin|list`.

Other:

- Container plugins can be updated (pull newer images and recreate); a stack found on disk but unknown to the database is picked up again; port conflicts are checked before installing.
- Model downloads check free space on the server and can be cancelled.
- `/healthz` checks the database. Static files are revalidated, so browsers never keep old JavaScript after an update.
- Database migrations, extra indexes; release notes per version, tests before a release, Python 3.14 in CI, Dependabot and CodeQL.
- Docs: all settings in one table, proxy warning, recovery, Ubuntu 24.04+ (22.04 has Python 3.10).

## 0.3.7

Server and installer fully bilingual (EN/NL):

- Audit log on the Admin page shows every action in the UI language (was the raw code such as `catalog_install`); the code stays visible as a tooltip.
- Errors that carry tool output are no longer English-only: a failed plugin install, update, removal or service action shows "Failed"/"Mislukt" followed by the exit code and the relevant output lines, and errors passed on from Ollama start with "Ollama returned an error"/"Ollama gaf een fout". A bare 404 from the API is translated too.
- Model downloads show their progress ("Fetching manifest", "Downloading", "Verifying", ...) in the UI language instead of Ollama's English status lines.
- Installer (`install.sh`, and the one-line `get.sh`) speaks English or Dutch: it follows `LAI_LANG` or the system locale (`nl_*`), or choose with `--lang en|nl` (alias `--taal`). `--help` is available in both languages.
- Container image: published as `ghcr.io/jbogaert-labs/lokale-ai` with both `v<version>` and `latest` tags; docker-compose.yml and the docs point to the organisation image (was the old `jonasz1996` image).
- New tests keep audit actions and error codes translated in both languages.

## 0.3.6

Web app fully bilingual (EN/NL):

- Services installed from the catalog show their name and "Used for" text in the UI language (was always English). Existing installs switch automatically; text you wrote yourself stays as it is.
- The last fixed labels in the UI are translated too ("plugin" chip on Services, "Model" column on Models and Ollama).
- New test `tests/test_i18n.py` keeps the EN and NL texts in step: core dictionaries, plugin texts, catalog manifests and every `t('…')` key used in the UI.

## 0.3.5

- Ollama plugin (and `--with-ollama`): installs `zstd` and `curl` with apt when missing; the official installer needs zstd on a bare Debian.
- A failed plugin install or update shows the error lines and exit code instead of the installer's last progress line.

## 0.3.4

Fixes from the one-line install test on a fresh Debian 13:

- Releases are tagged `v<version>` (a release was published as `main`), and `get.sh` picks the newest `v` release.
- The installer adds `python3-venv` and `curl` with apt when missing, and falls back to PyPI when the bundled wheels do not fit the Python version. The bundle now also carries wheels for Python 3.14.
- `--with-ollama` installs Ollama with the official installer; without it the installer and the Ollama/Models pages point to the Ollama plugin.
- Language switch (EN/NL) on the login page; the default follows the browser language.
- Admin page shows a notice with a link to Account when MFA is not set up yet (was a silent 403).
- Free disk space is shown even when the models directory is not configured.

## 0.3.3

- Security headers sent by the app itself, also without a reverse proxy: stricter CSP (`object-src 'none'`, `base-uri 'none'`, `form-action 'self'`), Permissions-Policy, Cross-Origin-Opener/Resource-Policy. HSTS optional with `LAI_HSTS=1` (off by default because a proxy such as NPM sets it).
- Fully bilingual EN/NL: every error code from the API has an English and Dutch message (was shown as a raw code), validation and network errors are translated, the "Name" column in Services is translated. A test keeps error codes and translations in step.
- Dutch documentation: README.nl.md complete (Docker, plugins, development), docs/clusterforge.nl.md, docs/plugins.nl.md, SECURITY.md in both languages.

## 0.3.2

Bugfixes from the production web check:

- Services: Ollama clients (IP addresses such as 127.0.0.1) are no longer listed as services; they stay under Usage. Existing client rows are tidied away automatically.
- Services: the Ollama row counts all its requests (was 0).
- Plugins: the old own LLM API is no longer offered as a catalog entry.
- GPU: a process whose PID lives in another namespace (LXC) no longer shows as "[Not Found]"; it is attributed to Ollama when Ollama has a model loaded.
- Models: total size counts a model with two tags once; a hint explains that "Last used by" needs the metering proxy.
- Overview: tokens show "–" with "metering proxy off" instead of 0 when the proxy is off.
- Updates: the update repository defaults to Jonasz1996/lokale-ai.
- Installer: `--admin-user NAME` sets the name of the first admin on new installs.

## 0.3.1

- Catalog: ModLab AI worker is now installable (image `ghcr.io/jonasz1996/modlab-ai-worker:1.0.0`, uses the host NVIDIA driver without nvidia-container-toolkit). An existing install is still detected and managed.

## 0.3.0

- Every service is a plugin in the Plugins page: "On this machine" (installed or already running) and "Available to install".
- New catalog kinds: **native** (installed with a shipped script, e.g. Ollama with the official installer; models are never deleted) and **existing app** (detected by unit/port and managed from Services, e.g. an own LLM API, the ModLab worker; protected apps such as AI report and the pentest orchestrator are shown only).
- Services: a "plugin" link per row, start/stop/restart for existing compose stacks declared in the catalog, "Used by" shown as a list with "this machine" translated.

## 0.2.3

- Standalone install in one line: `deploy/get.sh` downloads a release, checks the checksum and installs.
- Installer: `--set LAI_*=value` (settings without editing the file), `--no-firewall`, `--verwijder`/`--uninstall` (with `--purge`).
- docs/clusterforge.md: full ClusterForge role specification (parameters, install/update, health, backup, rollback).
- CI tests a full systemd install, update, rollback and removal.

## 0.2.2

- Services: an old generic entry on the same local port as a recognised service is removed automatically.

## 0.2.1

- Services keep themselves up to date: new AI services (known products and AI systemd units such as an own LLM API) are added automatically, services whose unit is gone are removed, and port-only guesses that do not answer like that product disappear. Removed by hand stays removed.
- "Used for" is filled automatically (known products, the unit's own systemd description) and a new "Used by" column shows who uses a service (for Ollama: the clients of the last 7 days, by name).
- Renaming a client IP in Services also names it in Usage.
- The Catalog page is now "Plugins": all active plugins with on/off, and the services you can install.

## 0.2.0

- New root helper (`lokale-ai-helper.service`, unix socket, fixed operations only). The web app itself stays unprivileged.
- Services: start, stop and restart with typed confirmation. Protected services (default: pentest, orchestrator, AI-verslag) cannot be touched from here. Each service has a "Used for" description, can be renamed or removed from the list.
- Find services: known ports only count when the health path really answers, and unit names match whole words (no more "llama.cpp" on `ollama.service`).
- New plugin Catalog: install AI services as Docker Compose stacks (Open WebUI, Whisper ASR, Wyoming Whisper, Wyoming Piper), change their settings later, remove them. API keys are stored only in the stack's `.env` (mode 0600, root) and are never shown again.

## 0.1.2

- Services: "Find services" discovers AI services on the box (listening ports, systemd units, GPU processes, Ollama clients) and adds the selected ones. Runs automatically when no services are configured yet.

## 0.1.1

- Model library no longer fails when Ollama's model folder is not readable for the service user.
- OIDC works with public clients (PKCE, no secret).
- Installer opens the web port in an active ufw for private networks.
- Login page no longer shows an empty sidebar.

## 0.1.0 (unreleased)

First version: core (local login + TOTP, optional OIDC linking, roles, audit log, EN/NL, About &
updates with self-update and ClusterForge block), plugin system (built-in + external zip), plugins
Running models, Model library, GPU, Usage (log reader + optional metering proxy) and Services.
Offline install bundle with rollback, Docker image.
