# Installatie en beheer

*[English](install.md)* · [Terug naar README](https://github.com/jbogaert-labs/lokale-ai/blob/main/README.nl.md)

## Veiligheid

* Alleen lezen tegenover andere diensten. Niets wordt ontladen, verwijderd of aangepast zonder
  expliciete actie van een beheerder met MFA; ontladen en verwijderen vragen de getypte modelnaam.
* De meetproxy staat standaard **uit**. Clients gaan er pas door als jij ze ernaar laat wijzen.
* Geen telemetrie. Draait als eigen gebruiker zonder rechten, met systemd-sandboxing.
* Acties die root nodig hebben gaan via een kleine root-helper (`lokale-ai-helper`) met een vaste
  lijst handelingen: systemd-units starten/stoppen (nooit ssh, docker, Proxmox, firewall of zichzelf)
  en alleen stacks uit de meegeleverde catalogus beheren.
* Stuurt zelf security-headers mee (CSP, frame-ancestors, nosniff, Referrer-Policy, Permissions-Policy),
  dus ook veilig zonder reverse proxy. HSTS staat standaard uit omdat een proxy dat meestal zet; zet
  het aan met `LAI_HSTS=1` als de app zelf via HTTPS bereikbaar is.

## Installeren (bare metal / LXC)

Nodig: Debian 12/13 of Ubuntu 24.04+ met systemd en `python3` >= 3.11 (de installer zet
`python3-venv` en `curl` zelf met apt als ze ontbreken). Ollama draait op dezelfde machine: installeer
het zelf, voeg `--with-ollama` toe, of installeer het later onder Plugins. In één regel, met internet:

```bash
curl -fsSL https://docs.jbogaert.be/lokale-ai/install.sh | sudo bash
```

Dat haalt de nieuwste release op, controleert de checksum en start de installer (opties zoals
`--port 8095` of `--version 0.2.2` komen na `sudo bash -s --`).

### Offline bundel

Download `lokale-ai-bundle-<versie>.tar.gz` uit de releases, controleer de `.sha256` en:

```bash
tar xzf lokale-ai-bundle-<versie>.tar.gz
cd lokale-ai-<versie>
sudo ./deploy/install.sh            # voeg --port 8095 toe om de poort te wijzigen
```

Alle Python-wheels zitten in de bundel, dus de machine heeft geen internet nodig. Het eerste
beheerderswachtwoord staat in `/root/lokale-ai-admin.txt`. Meld aan, stel MFA in onder Account en
wijzig het wachtwoord. Een nieuwe installatie vraagt de naam van de beheerder (`--admin-user NAAM` zet hem zonder vragen; zonder terminal wordt het `admin`). Instellingen
staan in `/etc/lokale-ai.env` (zie [deploy/lokale-ai.env.example](https://github.com/jbogaert-labs/lokale-ai/blob/main/deploy/lokale-ai.env.example)).

Terug naar de vorige versie (met database): `sudo /opt/lokale-ai/current/deploy/install.sh --terug`.
Verwijderen: `sudo /opt/lokale-ai/current/deploy/install.sh --verwijder` (gegevens blijven; `--purge` wist ze ook).

De installer spreekt Nederlands of Engels: hij volgt `LAI_LANG` of de systeemtaal (`nl_*` geeft Nederlands), en `--lang en|nl` (alias `--taal`) kiest er een, ook bij de installatie in één regel (`sudo bash -s -- --lang nl`).
Instellingen zonder het bestand te bewerken: `--set LAI_PUBLIC_URL=https://...` (meermaals te gebruiken).

Beheerd door ClusterForge: zie [docs/clusterforge.nl.md](clusterforge.nl.md).

### Docker

```bash
docker run -d --name lokale-ai --network host --gpus all -v lokale-ai:/data \
  -e LAI_PROXY_ENABLED=1 ghcr.io/jbogaert-labs/lokale-ai:v<versie>
```

## Meetproxy

Zet `LAI_PROXY_ENABLED=1`. De proxy luistert op `LAI_PROXY_PORT` (standaard 11435) en stuurt alles
door naar Ollama. Laat een client naar die poort wijzen in plaats van 11434 en zijn requests worden
geteld met model en tokens. Benoem clients per IP onder Beheer > Plugins > Gebruik, of laat ze een
`X-Client-Name`-header meesturen. Zet clients één voor één over.

> **Wie de proxy mag gebruiken.** Hij luistert op `LAI_PROXY_HOST`, standaard `127.0.0.1` (alleen apps op
> deze machine). Open je hem voor het netwerk met `LAI_PROXY_HOST=0.0.0.0`, zet dan ook `LAI_PROXY_KEY`:
> clients sturen dan `Authorization: Bearer <sleutel>` (OpenAI-achtige clients hebben er een veld voor) of
> `X-LAI-Proxy-Key`. ufw wordt er niet voor geopend. Zonder `LAI_PROXY_ALLOW_MANAGE=1` gaan alleen de
> endpoints door die clients nodig hebben (`/api/generate`, `/api/chat`, `/api/embed(dings)`, `/api/tags`,
> `/api/show`, `/api/ps`, `/api/version`, `/v1/...`); pull, delete, create, copy, push en blobs worden
> geweigerd, net als gecodeerde paden. `X-Client-Name` telt alleen als het een van de namen is onder
> Beheer > Plugins > Gebruik.

## Updates

Beheer > Updates toont de huidige en de nieuwste versie met de release-notes en werkt bij met één klik:
de database wordt eerst geback-upt en de vorige versie komt automatisch terug als de nieuwe niet start.
De updatelog loopt live mee. Beheerd door ClusterForge (`--managed-by clusterforge`): de knop is
vergrendeld; werk bij via ClusterForge (zie [ClusterForge-rol](clusterforge.nl.md)). In Docker:
`docker compose pull && docker compose up -d`.

## Crashlog

Beheer > Crashlog bewaart fouten van de server, achtergrondtaken en de browser 90 dagen (standaard aan,
uit te zetten). Exporteer als JSON of tekst, of open vanuit een fout een vooraf ingevulde GitHub-issue.
Wachtwoorden, tokens en sleutels worden gemaskeerd; kijk de tekst na voor je hem plaatst. Er wordt niets
vanzelf verstuurd.

## MFA of wachtwoord kwijt

Een andere beheerder kan het resetten onder Beheer > Gebruikers. Ben je de enige beheerder, dan op de machine:

```bash
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-mfa GEBRUIKER
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-password GEBRUIKER
sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin list
```

In Docker: `docker exec -it lokale-ai lokale-ai admin reset-mfa GEBRUIKER`.

## Eerste start zonder installer (Docker)

Zonder `LAI_ADMIN_USER`/`LAI_ADMIN_PASSWORD` vraagt de eerste pagina een eenmalig installatietoken. Het
staat in de log (`docker logs lokale-ai`) en in `setup-token` in de datamap, zodat niemand anders op het
netwerk eerst het beheerdersaccount kan claimen.

## Instellingen

Alle variabelen staan in de tabel in de [Engelse versie](install.md#settings-etclokale-aienv); de
belangrijkste nieuwe: `LAI_PROXY_HOST`, `LAI_PROXY_ALLOW_MANAGE`, `LAI_FORWARDED_ALLOW_IPS`,
`LAI_ISSUE_REPO`, `LAI_SPONSOR_URL`/`LAI_BMC_URL`, `LAI_SESSION_HOURS`. `LAI_UPDATE_REPO=off` zet de
updatecheck uit. Nieuw in 0.5.0: `LAI_SECRET_KEY` (verzegelt de MFA-sleutels in de database, de installer maakt hem),
`LAI_OIDC_TRUST_MFA=1` (SSO-login slaat de eigen MFA over, alleen als je identiteitsprovider MFA afdwingt),
`LAI_PROXY_KEY` en `LAI_FORWARDED_ALLOW_IPS` = het adres van je reverse proxy (`*` wordt genegeerd). De root-helper start, stopt en herstart alleen de units in
`/etc/lokale-ai/units.allow` (één per regel, van root; de installer schrijft hem één keer met de diensten die
de app al beheerde) en de units uit de meegeleverde catalogus zoals `ollama.service`. Systeemunits (netwerk,
SSH, firewall, VPN, opslag, …) worden altijd geweigerd, net als elke unit met een woord uit
`/etc/lokale-ai/protected` in de naam (standaard: pentest, orchestrator, aiverslag). Wil je een nieuwe dienst
vanuit de webapp beheren, zet zijn unit dan als root in `units.allow`.

## Plugins

Ingebouwde plugins zet je aan en uit en stel je in onder Beheer > Plugins. Externe plugins (zip met
`manifest.json`, `plugin.py`, `ui.js`) kan je vanuit het dashboard installeren als
`LAI_ALLOW_EXTERNAL_PLUGINS=1`. Zie [docs/plugins.nl.md](plugins.nl.md).

## Ontwikkelen

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
pytest && ruff check .
python -m tests.fake_ollama 11999 &      # nep-Ollama om lokaal te testen
LAI_DATA_DIR=./data LAI_OLLAMA_URL=http://127.0.0.1:11999 LAI_NVIDIA_SMI=tests/fixtures/nvidia-smi lokale-ai
```
