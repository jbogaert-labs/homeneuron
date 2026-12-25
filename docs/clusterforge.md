# ClusterForge role: HomeNeuron

*[Nederlands](clusterforge.nl.md)*

Specification for a ClusterForge (CF) role/package that installs, configures, updates and backs up
HomeNeuron on one host. HomeNeuron is a **single-instance** app (SQLite, talks to the local Ollama and
GPU), so the role targets one host, not a cluster with a VIP. It must keep working on its own when
ClusterForge is down: CF only runs the steps below, nothing at runtime depends on CF.

## Target host

| Requirement | Why |
|---|---|
| Debian 12/13 or Ubuntu 24.04+ (LXC or VM), systemd | service units |
| `python3` >= 3.11 with `python3-venv`, `curl` | installer builds a venv from bundled wheels |
| Ollama on the same host (`http://127.0.0.1:11434`) | the app's subject |
| `nvidia-smi` (optional) | GPU plugin |
| Docker + compose plugin (optional) | only for services installed from the in-app catalog |
| Outbound internet (optional) | not needed: the bundle is offline. Only the Model library needs registry.ollama.ai |

## Artifact

GitHub release of `jbogaert-labs/homeneuron` (public repo), tag `v<version>`:

* `lokale-ai-bundle-<version>.tar.gz` + `lokale-ai-bundle-<version>.tar.gz.sha256`
  (source + wheels for Python 3.11-3.14 on x86_64 and aarch64)
* Container image `ghcr.io/jbogaert-labs/lokale-ai:v<version>` (no root helper/catalog inside a container)

The role pins a version (spec parameter `version`, e.g. `0.9.1`), never `latest`.

## Spec parameters (suggested)

| Parameter | Default | Maps to |
|---|---|---|
| `version` | latest tested | release tag |
| `port` | `8095` | `--port` / `LAI_PORT` |
| `public_url` | empty | `LAI_PUBLIC_URL` (e.g. `https://lokaleai.example`) |
| `tls_port` | `port` + 1 | `--set LAI_TLS_PORT=…`; direct HTTPS for when the proxy is down, `0` = off. Open it in the firewall when CF manages that |
| `secure_cookies` | auto | on when the public URL is https (`LAI_SECURE_COOKIES`) |
| `oidc_issuer`, `oidc_client_id` | empty | `LAI_OIDC_ISSUER`, `LAI_OIDC_CLIENT_ID` (public client, PKCE) |
| `oidc_client_secret` | empty, **secret** | `LAI_OIDC_CLIENT_SECRET` (only for confidential clients) |
| `proxy_enabled` | `false` | `LAI_PROXY_ENABLED` (metering proxy on `LAI_PROXY_PORT`, 11435) |
| `models_dir` | auto | `LAI_OLLAMA_MODELS_DIR` |
| `manage_firewall` | `true` | without it the role passes `--no-firewall` |
| `hsts` | `false` | `LAI_HSTS=1` only when the app itself is served over HTTPS without a proxy that sets HSTS |
| `admin_user` | `admin` | `--admin-user` (first install only) |

Secrets go into `/etc/lokale-ai.env` (root:lokaleai, 0640) through `--set`; they never appear in
the UI, the API or the audit log.

## Install and update (same command)

```bash
V=0.9.1
cd /tmp && curl -fsSLO https://github.com/jbogaert-labs/homeneuron/releases/download/v$V/lokale-ai-bundle-$V.tar.gz \
  && curl -fsSLO https://github.com/jbogaert-labs/homeneuron/releases/download/v$V/lokale-ai-bundle-$V.tar.gz.sha256 \
  && sha256sum -c lokale-ai-bundle-$V.tar.gz.sha256 && tar xzf lokale-ai-bundle-$V.tar.gz
/tmp/lokale-ai-$V/deploy/install.sh --managed-by clusterforge --port 8095 \
  --set LAI_PUBLIC_URL=https://lokaleai.example --set LAI_OIDC_ISSUER=... --set LAI_OIDC_CLIENT_ID=lokale-ai
```

(or, with internet: `deploy/get.sh --version $V --managed-by clusterforge ...`, which does the
download + checksum + install in one go).

What `install.sh` does, idempotently:

1. Online SQLite backup to `/var/lib/lokale-ai-backups/<timestamp>/` (root only, keeps 5).
2. New release in `/opt/lokale-ai/releases/<version>-<timestamp>/` (keeps 3), `current` / `previous` symlinks.
3. Units `lokale-ai.service` (user `lokaleai`, sandboxed), `lokale-ai-helper.service` (root helper, unix
   socket `/run/lokale-ai-helper/helper.sock`), `lokale-ai-update.path` (self-update, inert when managed).
4. Opens the web port and the direct HTTPS port in an active ufw for private networks (skip with `--no-firewall`;
   later updates keep that choice).
5. Waits up to 30 s for `/healthz`; if it does not come up it **rolls back automatically** and exits non-zero.

`--managed-by clusterforge` sets `LAI_MANAGED_BY=clusterforge`: the self-update button under
*Admin > Updates* is locked and the page explains how to update through ClusterForge instead (pin the
new version in the spec, run the update). An update from the web interface would make the host run a
version the spec does not know, so the role must always pass `--managed-by clusterforge`.

First install only: the first admin password is written to `/root/lokale-ai-admin.txt` (0600).
The role must **not** print or collect it; the owner reads it on the host, logs in, sets up MFA.

## Health

`GET http://127.0.0.1:<port>/healthz` → `200 {"ok": true, "version": "x.y.z"}`. Use this as the
health gate after install/update and for monitoring. `systemctl is-active lokale-ai lokale-ai-helper`.

## Rollback and removal

* Roll back (release + database): `/opt/lokale-ai/current/deploy/install.sh --rollback`
* Remove, keep data: `/opt/lokale-ai/current/deploy/install.sh --uninstall`
* Remove everything: `... --uninstall --purge`

## Backup (CF backup integration)

Simplest: `/opt/lokale-ai/current/venv/bin/lokale-ai backup <directory>` makes one file with every path below, and
`tar -xzpf <file> -C /` puts it back (see [Backup and restore](install.md#backup-and-restore)). Path by path:

| Path | What | How |
|---|---|---|
| `/var/lib/lokale-ai/lokaleai.db` | users, settings, history | `sqlite3 lokaleai.db ".backup /dest/lokaleai.db"` (online, safe while running; needs the `sqlite3` package) |
| `/var/lib/lokale-ai/plugins/` | external plugins, when used | copy the directory |
| `/var/lib/lokale-ai/secret.key` | key for the MFA secrets, only without `LAI_SECRET_KEY` | file copy (0600) |
| `/etc/lokale-ai.env` | settings + secrets | file copy (keep 0640) |
| `/etc/lokale-ai/` | `units.allow` and `protected` (what the app may control), `tls/` (certificate) | copy the directory with its permissions |
| `/var/lib/lokale-ai-services/` | catalog services (compose + `.env` with keys, 0600) | file copy; Docker volumes `lai-<id>_*` hold their data |

Restore: install the same version, stop `lokale-ai`, delete `lokaleai.db-wal` and `lokaleai.db-shm`, put back
the paths above, `chown lokaleai:` what goes in `/var/lib/lokale-ai`, start. Keep a standby host stopped until the first one is off,
and do not put the database on a network share (NFS, SMB): SQLite cannot lock it safely there. Always restore the database and `/etc/lokale-ai.env` together: without the same `LAI_SECRET_KEY`
the MFA secrets cannot be read and MFA has to be reset.

## Monitoring (Zabbix / ntfy)

* HTTP check on `/healthz` (expect `"ok": true`), alarm after 2 failures.
* Units `lokale-ai`, `lokale-ai-helper` active.
* Optional: Ollama `GET /api/version`.

## What the role must not do

* Restart Docker or Ollama, or touch other apps on the host (the in-app protected list keeps the app
  itself away from e.g. LabStrike and LabSentry).
* Unload models or delete models.
* Print secrets or the first admin password in job logs.
