# Installation and operation

*[Nederlands](install.nl.md)* · [Back to README](https://github.com/jbogaert-labs/homeneuron#readme)

## Safety

* Read-only towards other services. Nothing is unloaded, deleted or reconfigured without an explicit
  admin action with MFA, and unload/delete need the model name typed as confirmation.
* The metering proxy is **off** by default. Clients only pass through it once you point them at it.
* Root actions go through a small root helper (`lokale-ai-helper`) with a fixed list of operations.
* No telemetry. The app only goes online by itself to look for a new version on GitHub (`LAI_UPDATE_REPO=off` stops that);
  the size check of a model asks `registry.ollama.ai`. Runs as its own unprivileged user with systemd sandboxing.
* Sends its own security headers (CSP, frame-ancestors, nosniff, Referrer-Policy, Permissions-Policy),
  so it is also safe without a reverse proxy. HSTS is off by default because a proxy usually sets it;
  turn it on with `LAI_HSTS=1` when the app itself is served over HTTPS.

## Install (bare metal / LXC)

Needs Debian 12/13 or Ubuntu 24.04+ with systemd and `python3` >= 3.11 (the installer adds
`python3-venv` and `curl` with apt when they are missing). Ollama runs on the same machine: install it
yourself, add `--with-ollama`, or install it later under Plugins. In a Proxmox LXC: use an unprivileged container with
nesting and keyctl enabled. One line, with internet:

```bash
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

It downloads the latest release, checks the checksum and runs the installer (options such as
`--port 8095` or `--version 0.9.1` go after `sudo bash -s --`). On a minimal Debian: `apt install curl` first; as
root, leave out `sudo`.

### Offline bundle

Download `lokale-ai-bundle-<version>.tar.gz` from the releases, check the `.sha256`, then:

```bash
tar xzf lokale-ai-bundle-<version>.tar.gz
cd lokale-ai-<version>
sudo ./deploy/install.sh            # add --port 8095 to change the port
```

The bundle contains all Python wheels, so no internet access is needed on the box. The first admin
password is written to `/root/lokale-ai-admin.txt`; the last lines of the installer show the address to open and
how to read it. After the first login you choose your own password, then scan a QR code to set up two-factor
authentication. Delete the file after that. The first administrator is called `admin`; `--admin-user NAME` picks another name. Settings live in `/etc/lokale-ai.env` (see [deploy/lokale-ai.env.example](https://github.com/jbogaert-labs/homeneuron/blob/main/deploy/lokale-ai.env.example)).

Roll back to the previous version: `sudo /opt/lokale-ai/current/deploy/install.sh --rollback`. The database goes back to
the backup that belongs to that version. What changed since then is kept in a backup too, so running `--rollback` again
returns to where you were. Without room for that backup nothing is rolled back; `--rollback --no-backup` goes back anyway
and drops what changed. When an update fails, the old version, its settings and its database come back by themselves. An
update needs free space of about three times the size of the database and refuses to start without it.

The installer speaks English or Dutch: it follows `LAI_LANG` or the system locale (`nl_*` gives Dutch), and `--lang en|nl` picks one, also for the one-line install (`sudo bash -s -- --lang nl`).
Settings without editing the file: `--set LAI_PUBLIC_URL=https://...` (repeatable).

Managed by ClusterForge: see [docs/clusterforge.md](clusterforge.md) ([Nederlands](clusterforge.nl.md)).

### Docker

```bash
docker run -d --name lokale-ai --restart unless-stopped --network host -v lokale-ai:/data \
  -e LAI_PROXY_ENABLED=1 ghcr.io/jbogaert-labs/lokale-ai:v0.9.1
```

Or use [`docker-compose.yml`](https://github.com/jbogaert-labs/homeneuron/blob/main/docker-compose.yml). For the GPU
view on a machine with an NVIDIA card and the NVIDIA Container Toolkit, add `--gpus all` (in the Compose file:
uncomment the GPU block). Everything else works without it. The container cannot install other services: run
Ollama on the host or in its own container, and set `LAI_OLLAMA_URL` when it is not at `http://127.0.0.1:11434`.

## Backup and restore

`lokale-ai backup` puts everything in one file: the database, the settings with their keys, external plugins, what the
app may control, the certificate, and the settings of catalog services. The file holds keys, so keep it private. The
data of catalog services is in Docker volumes (`lai-<name>_*`) and is not part of it; neither are the models of Ollama.

The installer sets up a daily backup in `/var/lib/lokale-ai-backups/daily`, and the newest 7 are kept. That is the same
machine: set `LAI_BACKUP_DIR` in `/etc/lokale-ai.env` to another disk or a mounted share, or to `off`. By hand:
`sudo /opt/lokale-ai/current/venv/bin/lokale-ai backup /mnt/backup`.

To restore, also on a new machine: install the same version (or a newer one), then

```bash
sudo systemctl stop lokale-ai
sudo rm -f /var/lib/lokale-ai/lokaleai.db-wal /var/lib/lokale-ai/lokaleai.db-shm
sudo tar -xzpf lokale-ai-<date>.tar.gz -C /
sudo systemctl start lokale-ai
```

Did you put back only a copy of the database? Then make it readable for the app with
`sudo chown lokaleai: /var/lib/lokale-ai/lokaleai.db`.

In Docker, `docker exec lokale-ai lokale-ai backup` writes to `/data/backups`; copy it out with
`docker cp lokale-ai:/data/backups ./`. Keep your Compose file or `docker run` command too: the settings are in there. To restore:

```bash
docker stop lokale-ai
docker run --rm -i -v lokale-ai:/data ghcr.io/jbogaert-labs/lokale-ai:v<version> \
  sh -c 'rm -f /data/lokaleai.db-wal /data/lokaleai.db-shm && tar -xzf - -C /' < lokale-ai-<date>.tar.gz
docker start lokale-ai
```

With Compose the volume has the project name in front: `docker volume ls` shows it.

## Uninstall

```bash
sudo /opt/lokale-ai/current/deploy/install.sh --uninstall          # keeps the data and the settings
sudo /opt/lokale-ai/current/deploy/install.sh --uninstall --purge  # deletes them too
```

`--purge` also deletes the settings and keys of services from the Plugins page that no longer have containers. Services
that you installed there and that still exist keep running and keep their settings; remove those there first if you no longer need them.
Docker: `docker rm -f lokale-ai`, and `docker volume rm lokale-ai` to delete the data.

## Troubleshooting

| Problem | What to do |
|---|---|
| The page does not open | `systemctl status lokale-ai` shows whether it runs, `journalctl -u lokale-ai -n 50` why not |
| "Port 8095 is in use" | See what uses it with `ss -ltnp`, or install with `--port 8195` |
| It works on the server, not from another computer | A firewall. With ufw active the installer opens the port for private networks; `--allow-from 192.168.1.0/24` sets who may reach it. Open TCP 8095 (and 8096) yourself in any other firewall |
| Ollama is not reachable | `systemctl status ollama`. Does it run elsewhere? Set `LAI_OLLAMA_URL` in `/etc/lokale-ai.env` and run `systemctl restart lokale-ai` |
| Token counts are missing, or "the metering proxy does not run" | The Usage page names the reason: usually another program uses port 11435. Choose another one with `LAI_PROXY_PORT` and restart |
| No GPU data | `nvidia-smi` must work on the server itself; in an LXC the NVIDIA devices have to be passed through |
| "The disk is full" | Remove models you do not use, or free up space elsewhere. `/healthz` reports `"disk": "full"` until there is room again |
| Cannot log in, lost the authenticator | See [Lost MFA or password](#lost-mfa-or-password) |

## Metering proxy

Set `LAI_PROXY_ENABLED=1`. The proxy listens on `LAI_PROXY_PORT` (default 11435) and forwards
everything to Ollama. Point a client at it instead of port 11434 and its requests are counted with
model and tokens. Name clients by IP under Admin > Plugins > Usage, or let them send an
`X-Client-Name` header. Move clients one at a time.

> **Who can use the proxy.** It listens on `LAI_PROXY_HOST`, by default `127.0.0.1` (apps on this machine
> only). To open it to the network set `LAI_PROXY_HOST=0.0.0.0` and also `LAI_PROXY_KEY`: clients then send
> `Authorization: Bearer <key>` (OpenAI-style clients have a field for it) or `X-LAI-Proxy-Key`. ufw is not
> opened for it. Without `LAI_PROXY_ALLOW_MANAGE=1` only the endpoints clients need are passed on
> (`/api/generate`, `/api/chat`, `/api/embed(dings)`, `/api/tags`, `/api/show`, `/api/ps`, `/api/version`,
> `/v1/...`); pull, delete, create, copy, push and blobs are refused, as are encoded paths. `X-Client-Name`
> only counts when it is one of the names under Admin > Plugins > Usage.

## Updates

Admin > Updates shows the current and the newest version with its release notes, and updates with one
click: the database is backed up first and the previous version comes back automatically if the new one
does not start. The update log is shown live. Managed by ClusterForge (`--managed-by clusterforge`): the
button is locked; update through ClusterForge (see [ClusterForge role](clusterforge.md)). In Docker:
`docker compose pull && docker compose up -d`. Started with `docker run`? Pull the new image, `docker rm -f
lokale-ai` (the data stays in the volume) and run the same command with the new version. When a new version changes the
database, it first keeps a copy next to it (`/data/lokaleai.db.v<number>.bak`). An older version refuses a database that a
newer one has changed: to go back, stop the container, delete `lokaleai.db-wal` and `lokaleai.db-shm`, and put that copy in
the place of `lokaleai.db`.

## Appearance

Admin > Appearance sets the accent colour, a background picture and a logo for everyone. They also show on the login
page. "Show the background" switches the picture off and keeps it; "Standard colour" and "Remove picture" go back to the
standard look. Light, dark or automatic is chosen per browser, at the bottom of the menu. The pictures are stored in the
database, so they are part of its backups.

## Crash log

Admin > Crash log keeps errors from the server, background jobs and the browser for 90 days, at most 500 different ones (on by
default, can be turned off). Export it as JSON or text, or open a pre-filled GitHub issue from an entry.
Passwords, tokens and keys are masked; check the text before you post it. Nothing is sent by itself.

## Lost MFA or password

Another administrator can reset it under Admin > Users. As the only administrator, on the box:

```bash
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-mfa USER
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-password USER
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin list
```

In Docker: `docker exec -it lokale-ai lokale-ai admin reset-mfa USER`.

## First start without an installer (Docker)

Without `LAI_ADMIN_USER`/`LAI_ADMIN_PASSWORD`, the first-run page asks for a one-time setup token. It is
printed in the log (`docker logs lokale-ai`) and stored in `setup-token` in the data folder, so nobody else
on the network can claim the admin account first.

## Settings (`/etc/lokale-ai.env`)

| Variable | Default | What it does |
|---|---|---|
| `LAI_HOST` / `LAI_PORT` | `0.0.0.0` / `8095` | Web interface address and port |
| `LAI_TLS_PORT` | set by the installer (`LAI_PORT` + 1) | Direct HTTPS address next to `LAI_PORT`; `0` = off |
| `LAI_TLS_CERT` / `LAI_TLS_KEY` | `/etc/lokale-ai/tls/cert.pem` / `key.pem` | Your own certificate for that address (readable for the `lokaleai` group) |
| `LAI_FIREWALL` / `LAI_ALLOW_FROM` | set by the installer | Whether the installer manages the ufw rules (`1`/`0`), and for which networks. `--no-firewall` and `--allow-from` change them; later updates keep the choice |
| `LAI_DATA_DIR` | `/var/lib/lokale-ai` | Data directory, for Docker and development. An installation made by the installer always uses the default (backups: `/var/lib/lokale-ai-backups`, update log: `/var/lib/lokale-ai-update`) |
| `LAI_OLLAMA_URL` | `http://127.0.0.1:11434` | The Ollama to manage |
| `LAI_OLLAMA_MODELS_DIR` | auto | Model folder, for the free-disk check |
| `LAI_OLLAMA_LOG_CMD` | `journalctl -u ollama -o cat --no-pager` | Where Ollama's request log is read (`true` = off) |
| `LAI_NVIDIA_SMI` | `nvidia-smi` | GPU data command |
| `LAI_PROXY_ENABLED` / `LAI_PROXY_PORT` | `0` / `11435` | Metering proxy |
| `LAI_PROXY_HOST` | `127.0.0.1` | Metering proxy address (`0.0.0.0` = the whole network) |
| `LAI_PROXY_KEY` | empty | Key the proxy requires (`Authorization: Bearer <key>` or `X-LAI-Proxy-Key`) |
| `LAI_PROXY_ALLOW_MANAGE` | `0` | Allow pull/delete/create through the proxy |
| `LAI_RETENTION_DAYS` | `30` | How many days usage and charts are kept; `0` = for ever |
| `LAI_AUDIT_DAYS` | `365` | How many days the audit log is kept; `0` = for ever |
| `LAI_BACKUP_DIR` | `/var/lib/lokale-ai-backups/daily` | Where the daily backup goes; `off` = no daily backup (see [Backup and restore](#backup-and-restore)) |
| `LAI_SESSION_HOURS` | `12` | Login session length |
| `LAI_SECURE_COOKIES` | on when `LAI_PUBLIC_URL` is https | Cookies only over HTTPS |
| `LAI_HSTS` | `0` | HSTS header from the app itself |
| `LAI_PUBLIC_URL` | empty | Public address (required for SSO) |
| `LAI_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse proxies whose `X-Forwarded-For` is trusted. Set it to your proxy's address, or every user shares the proxy's address for the login limits. `*` and very wide networks are ignored |
| `LAI_SECRET_KEY` | made by the installer | Seals the MFA seeds in the database; keep it with the settings. Empty: a key file `secret.key` in the data directory. To change it: put the old value in `LAI_SECRET_KEY_OLD`, restart once, remove that line |
| `LAI_OIDC_TRUST_MFA` | `0` | `1` = an SSO login skips this app's own MFA (only if the identity provider enforces MFA) |
| `LAI_OIDC_ISSUER` / `_CLIENT_ID` / `_CLIENT_SECRET` / `_LABEL` | empty / `SSO` | Optional SSO. With another issuer, everyone links their account again |
| `LAI_UPDATE_REPO` | `jbogaert-labs/homeneuron` | Release source; `off` = no update check |
| `LAI_ISSUE_REPO` | `jbogaert-labs/homeneuron` | Where "Report on GitHub" opens an issue |
| `LAI_MANAGED_BY` | empty (`docker` in the image) | `clusterforge` / `docker`: no self-update |
| `LAI_SPONSOR_URL` / `LAI_BMC_URL` | the project's pages | Sponsor buttons (`off` = hidden) |
| `LAI_ALLOW_EXTERNAL_PLUGINS` | `0` | Allow installing plugin zips |
| `LAI_ADMIN_USER` / `LAI_ADMIN_PASSWORD` | empty | First admin when there are no users yet |
| `LAI_HELPER_SOCKET` | `/run/lokale-ai-helper/helper.sock` | Root helper socket |

### Behind a reverse proxy

Set `LAI_PUBLIC_URL` to the address people open and `LAI_FORWARDED_ALLOW_IPS` to the address of the proxy. In Nginx
Proxy Manager the standard settings are fine, except for the time limit below (add it under Advanced). For plain nginx:

```nginx
location / {
    proxy_pass http://10.0.0.5:8095;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 30m;    # a background picture or a plugin; nginx allows 1 MB by itself
    proxy_read_timeout 330s;     # loading a large model; nginx gives up after 60 seconds by itself
}
```

The app sends the security headers itself, so the proxy does not have to add them. Only add HSTS in one of the two places.

### When the reverse proxy is down

With an https `LAI_PUBLIC_URL` the session cookie needs HTTPS, so logging in at `http://<host>:8095` cannot
work. Use one of these:

- `https://<host>:8096`: the direct HTTPS address. It has a certificate made by the installer, so the browser
  warns once. The installer renews it during an update when it runs out within 90 days.
- An SSH tunnel: `ssh -L 8095:127.0.0.1:8095 <host>`, then open `http://localhost:8095`.

### Which services the app may control

The root helper only starts, stops and restarts the units listed one per line in
`/etc/lokale-ai/units.allow` (root-owned, written once by the installer from the services the app already
managed), plus the units of the shipped catalog such as `ollama.service`. System units (network, SSH,
firewall, VPN, storage, …) are always refused, and so is any unit whose name contains a word from
`/etc/lokale-ai/protected` (empty on a new install; one word per line). To manage a new service from the
web app, add its unit to `units.allow` as root and reload the page. The Services page shows no buttons for a unit that is
not on the list, and names it below the table.

## Plugins

Built-in plugins can be switched on and off and configured under Admin > Plugins. External plugins
(zip with `manifest.json`, `plugin.py`, `ui.js`) can be installed from the dashboard when
`LAI_ALLOW_EXTERNAL_PLUGINS=1`. See [docs/plugins.md](plugins.md) ([Nederlands](plugins.nl.md)).

### Open WebUI from another computer

A new Open WebUI listens on `127.0.0.1`: only the machine itself can open it. Two ways to use it from another computer:

- An SSH tunnel: `ssh -L 3080:127.0.0.1:3080 <host>`, then open `http://localhost:3080`.
- Open it to the network: create your account first (for example through the tunnel), then set the listen address to
  `0.0.0.0` under Plugins > Open WebUI > Settings and choose "Save and restart". Open it at `http://<host>:3080`. With a
  firewall on the machine, allow the port for your network: `sudo ufw allow proto tcp from 192.168.1.0/24 to any port 3080`.

Installations that were already there keep their listen address, also after an update.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
pytest && ruff check .
python -m tests.fake_ollama 11999 &      # fake Ollama for local testing
LAI_DATA_DIR=./data LAI_OLLAMA_URL=http://127.0.0.1:11999 LAI_NVIDIA_SMI=tests/fixtures/nvidia-smi lokale-ai
```
