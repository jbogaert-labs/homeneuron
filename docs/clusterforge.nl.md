# ClusterForge-rol: HomeNeuron

*[English](clusterforge.md)*

Specificatie voor een ClusterForge-rol (CF) of -pakket dat HomeNeuron op één host installeert,
instelt, bijwerkt en back-upt. HomeNeuron is een app met **één instantie** (SQLite, praat met de
lokale Ollama en GPU), dus de rol richt zich op één host, niet op een cluster met een VIP. De app moet
zelfstandig blijven werken als ClusterForge plat ligt: CF voert alleen de stappen hieronder uit, niets
hangt tijdens het draaien van CF af.

## Doelhost

| Vereiste | Waarom |
|---|---|
| Debian 12/13 of Ubuntu 24.04+ (LXC of VM), systemd | service-units |
| `python3` >= 3.11 met `python3-venv`, `curl` | de installer bouwt een venv uit meegeleverde wheels |
| Ollama op dezelfde host (`http://127.0.0.1:11434`) | waar de app over gaat |
| `nvidia-smi` (optioneel) | GPU-plugin |
| Docker + compose-plugin (optioneel) | alleen voor diensten die je vanuit de app-catalogus installeert |
| Uitgaand internet (optioneel) | niet nodig: de bundel werkt offline. Alleen de Modelbibliotheek heeft registry.ollama.ai nodig |

## Artefact

GitHub-release van `jbogaert-labs/homeneuron` (publieke repo), tag `v<versie>`:

* `lokale-ai-bundle-<versie>.tar.gz` + `lokale-ai-bundle-<versie>.tar.gz.sha256`
  (broncode + wheels voor Python 3.11-3.14 op x86_64 en aarch64)
* Container-image `ghcr.io/jbogaert-labs/lokale-ai:v<versie>` (zonder root-helper/catalogus in een container)

De rol pint een versie (spec-parameter `version`, bv. `0.9.1`), nooit `latest`.

## Spec-parameters (voorstel)

| Parameter | Standaard | Wordt |
|---|---|---|
| `version` | laatst geteste | release-tag |
| `port` | `8095` | `--port` / `LAI_PORT` |
| `public_url` | leeg | `LAI_PUBLIC_URL` (bv. `https://lokaleai.example`) |
| `tls_port` | `port` + 1 | `--set LAI_TLS_PORT=…`; rechtstreekse HTTPS voor als de proxy plat ligt, `0` = uit. Open hem in de firewall als CF die beheert |
| `secure_cookies` | auto | aan als de publieke URL https is (`LAI_SECURE_COOKIES`) |
| `oidc_issuer`, `oidc_client_id` | leeg | `LAI_OIDC_ISSUER`, `LAI_OIDC_CLIENT_ID` (public client, PKCE) |
| `oidc_client_secret` | leeg, **geheim** | `LAI_OIDC_CLIENT_SECRET` (alleen voor confidential clients) |
| `proxy_enabled` | `false` | `LAI_PROXY_ENABLED` (meetproxy op `LAI_PROXY_PORT`, 11435) |
| `models_dir` | automatisch | `LAI_OLLAMA_MODELS_DIR` |
| `manage_firewall` | `true` | zonder geeft de rol `--no-firewall` mee |
| `hsts` | `false` | `LAI_HSTS=1` alleen als de app zelf via HTTPS draait zonder proxy die HSTS zet |
| `admin_user` | `admin` | `--admin-user` (alleen bij de eerste installatie) |

Geheimen gaan via `--set` naar `/etc/lokale-ai.env` (root:lokaleai, 0640); ze verschijnen nooit in de
interface, de API of het auditlog.

## Installeren en bijwerken (zelfde commando)

```bash
V=0.9.1
cd /tmp && curl -fsSLO https://github.com/jbogaert-labs/homeneuron/releases/download/v$V/lokale-ai-bundle-$V.tar.gz \
  && curl -fsSLO https://github.com/jbogaert-labs/homeneuron/releases/download/v$V/lokale-ai-bundle-$V.tar.gz.sha256 \
  && sha256sum -c lokale-ai-bundle-$V.tar.gz.sha256 && tar xzf lokale-ai-bundle-$V.tar.gz
/tmp/lokale-ai-$V/deploy/install.sh --managed-by clusterforge --port 8095 \
  --set LAI_PUBLIC_URL=https://lokaleai.example --set LAI_OIDC_ISSUER=... --set LAI_OIDC_CLIENT_ID=lokale-ai
```

(of, met internet: `deploy/get.sh --version $V --managed-by clusterforge ...`, dat downloaden,
checksum en installeren in één keer doet).

Wat `install.sh` doet, idempotent:

1. Online SQLite-back-up naar `/var/lib/lokale-ai-backups/<tijdstempel>/` (alleen root, houdt er 5).
2. Nieuwe release in `/opt/lokale-ai/releases/<versie>-<tijdstempel>/` (houdt er 3), symlinks `current` / `previous`.
3. Units `lokale-ai.service` (gebruiker `lokaleai`, gesandboxed), `lokale-ai-helper.service` (root-helper,
   unix-socket `/run/lokale-ai-helper/helper.sock`), `lokale-ai-update.path` (zelfupdate, doet niets als CF beheert).
4. Opent de webpoort en de rechtstreekse HTTPS-poort in een actieve ufw voor privénetwerken (overslaan met `--no-firewall`;
   de keuze blijft bij latere updates).
5. Wacht tot 30 s op `/healthz`; komt de app niet op, dan **zet hij automatisch terug** en stopt met een foutcode.

`--managed-by clusterforge` zet `LAI_MANAGED_BY=clusterforge`: de zelfupdateknop onder *Beheer > Updates*
is vergrendeld en de pagina legt uit hoe je via ClusterForge bijwerkt (nieuwe versie vastzetten in de spec,
update starten). Een update vanuit de webinterface laat de host een versie draaien die de spec niet kent,
dus de rol geeft altijd `--managed-by clusterforge` mee.

Alleen bij de eerste installatie: het eerste beheerderswachtwoord komt in `/root/lokale-ai-admin.txt`
(0600). De rol mag het **niet** tonen of ophalen; de eigenaar leest het op de host, meldt aan en stelt
MFA in.

## Gezondheid

`GET http://127.0.0.1:<poort>/healthz` → `200 {"ok": true, "version": "x.y.z"}`. Gebruik dit als
gezondheidspoort na installeren/bijwerken en voor monitoring. `systemctl is-active lokale-ai lokale-ai-helper`.

## Terugzetten en verwijderen

* Terugzetten (release + database): `/opt/lokale-ai/current/deploy/install.sh --rollback`
* Verwijderen, gegevens houden: `/opt/lokale-ai/current/deploy/install.sh --uninstall`
* Alles verwijderen: `... --uninstall --purge`

## Back-up (CF-back-upintegratie)

Het eenvoudigst: `/opt/lokale-ai/current/venv/bin/lokale-ai backup <map>` maakt één bestand met elk pad hieronder, en
`tar -xzpf <bestand> -C /` zet het terug (zie [Back-up en terugzetten](install.nl.md#back-up-en-terugzetten)). Pad per pad:

| Pad | Wat | Hoe |
|---|---|---|
| `/var/lib/lokale-ai/lokaleai.db` | gebruikers, instellingen, geschiedenis | `sqlite3 lokaleai.db ".backup /doel/lokaleai.db"` (online, veilig terwijl de app draait; het pakket `sqlite3` is nodig) |
| `/var/lib/lokale-ai/plugins/` | externe plugins, als je die gebruikt | map kopiëren |
| `/var/lib/lokale-ai/secret.key` | sleutel voor de MFA-geheimen, alleen zonder `LAI_SECRET_KEY` | bestand kopiëren (0600) |
| `/etc/lokale-ai.env` | instellingen + geheimen | bestand kopiëren (0640 houden) |
| `/etc/lokale-ai/` | `units.allow` en `protected` (wat de app mag bedienen), `tls/` (certificaat) | map kopiëren met rechten |
| `/var/lib/lokale-ai-services/` | catalogusdiensten (compose + `.env` met sleutels, 0600) | bestanden kopiëren; Docker-volumes `lai-<id>_*` bevatten hun gegevens |

Terugzetten: installeer dezelfde versie, stop `lokale-ai`, wis `lokaleai.db-wal` en `lokaleai.db-shm`, zet de
paden hierboven terug, doe `chown lokaleai:` op wat in `/var/lib/lokale-ai` komt, start. Laat een standby-machine uit tot de
eerste uit staat, en zet de database niet op een netwerkschijf (NFS, SMB): SQLite kan ze daar niet veilig vergrendelen. Zet database en `/etc/lokale-ai.env` altijd samen terug: zonder dezelfde `LAI_SECRET_KEY` zijn de
MFA-sleutels onleesbaar en moet MFA gereset worden.

## Monitoring (Zabbix / ntfy)

* HTTP-check op `/healthz` (verwacht `"ok": true`), alarm na 2 mislukkingen.
* Units `lokale-ai` en `lokale-ai-helper` actief.
* Optioneel: Ollama `GET /api/version`.

## Wat de rol niet mag doen

* Docker of Ollama herstarten, of andere apps op de host aanraken (de beschermde lijst in de app houdt
  de app zelf weg van bv. LabStrike en LabSentry).
* Modellen ontladen of verwijderen.
* Geheimen of het eerste beheerderswachtwoord tonen in joblogs.
