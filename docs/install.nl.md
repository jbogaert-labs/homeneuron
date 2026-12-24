# Installatie en beheer

*[English](install.md)* · [Terug naar README](https://github.com/jbogaert-labs/homeneuron/blob/main/README.nl.md)

## Veiligheid

* Alleen lezen tegenover andere diensten. Niets wordt ontladen, verwijderd of aangepast zonder
  expliciete actie van een beheerder met MFA; ontladen en verwijderen vragen de getypte modelnaam.
* De meetproxy staat standaard **uit**. Clients gaan er pas door als jij ze ernaar laat wijzen.
* Geen telemetrie. De app gaat alleen vanzelf online om op GitHub te kijken of er een nieuwe versie is
  (`LAI_UPDATE_REPO=off` zet dat uit); de groottecontrole van een model vraagt `registry.ollama.ai`. Draait als eigen gebruiker zonder rechten, met systemd-sandboxing.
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
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

Dat haalt de nieuwste release op, controleert de checksum en start de installer (opties zoals
`--port 8095` of `--version 0.9.1` komen na `sudo bash -s --`). Op een kale Debian: eerst
`apt install curl`; als root laat je `sudo` weg.

### Offline bundel

Download `lokale-ai-bundle-<versie>.tar.gz` uit de releases, controleer de `.sha256` en:

```bash
tar xzf lokale-ai-bundle-<versie>.tar.gz
cd lokale-ai-<versie>
sudo ./deploy/install.sh            # voeg --port 8095 toe om de poort te wijzigen
```

Alle Python-wheels zitten in de bundel, dus de machine heeft geen internet nodig. Het eerste
beheerderswachtwoord staat in `/root/lokale-ai-admin.txt`; de laatste regels van de installer tonen het adres en hoe
je het leest. Na de eerste aanmelding kies je een eigen wachtwoord en scan je een QR-code voor
tweestapsverificatie. Wis het bestand daarna. De eerste beheerder heet `admin`; met `--admin-user NAAM` kies je een andere naam. Instellingen
staan in `/etc/lokale-ai.env` (zie [deploy/lokale-ai.env.example](https://github.com/jbogaert-labs/homeneuron/blob/main/deploy/lokale-ai.env.example)).

Terug naar de vorige versie: `sudo /opt/lokale-ai/current/deploy/install.sh --rollback`. De database gaat terug naar de
back-up die bij die versie hoort. Wat sindsdien veranderde, wordt ook geback-upt: nog eens `--rollback` brengt je terug
waar je was. Is er geen plaats voor die back-up, dan wordt er niets teruggezet; `--rollback --no-backup` gaat toch terug en
laat de wijzigingen vallen. Mislukt een update, dan komen de oude versie, haar instellingen en haar database vanzelf terug.
Een update heeft ongeveer drie keer de grootte van de database aan vrije ruimte nodig en begint anders niet.

De installer spreekt Nederlands of Engels: hij volgt `LAI_LANG` of de systeemtaal (`nl_*` geeft Nederlands), en `--lang en|nl` kiest er een, ook bij de installatie in één regel (`sudo bash -s -- --lang nl`).
Instellingen zonder het bestand te bewerken: `--set LAI_PUBLIC_URL=https://...` (meermaals te gebruiken).

Beheerd door ClusterForge: zie [docs/clusterforge.nl.md](clusterforge.nl.md).

### Docker

```bash
docker run -d --name lokale-ai --restart unless-stopped --network host -v lokale-ai:/data \
  -e LAI_PROXY_ENABLED=1 ghcr.io/jbogaert-labs/lokale-ai:v0.9.1
```

Of gebruik [`docker-compose.yml`](https://github.com/jbogaert-labs/homeneuron/blob/main/docker-compose.yml). Voor de
GPU-weergave op een machine met een NVIDIA-kaart en de NVIDIA Container Toolkit: voeg `--gpus all` toe (in het
Compose-bestand: haal het GPU-blok uit commentaar). Al de rest werkt zonder. De container kan geen andere diensten
installeren: draai Ollama op de host of in een eigen container, en stel `LAI_OLLAMA_URL` in als die niet op
`http://127.0.0.1:11434` staat.

## Back-up en terugzetten

`lokale-ai backup` zet alles in één bestand: de database, de instellingen met hun sleutels, externe plugins, wat de app
mag bedienen, het certificaat, en de instellingen van catalogusdiensten. Er staan sleutels in, dus houd het privé. De
gegevens van catalogusdiensten zitten in Docker-volumes (`lai-<naam>_*`) en horen er niet bij, net als de modellen van Ollama.

De installer zet een dagelijkse back-up klaar in `/var/lib/lokale-ai-backups/daily` en bewaart de laatste 7. Dat is
dezelfde machine: zet `LAI_BACKUP_DIR` in `/etc/lokale-ai.env` op een andere schijf of een gekoppelde share, of op `off`. Met de
hand: `sudo /opt/lokale-ai/current/venv/bin/lokale-ai backup /mnt/backup`.

Terugzetten, ook op een nieuwe machine: installeer dezelfde versie (of een nieuwere), en dan

```bash
sudo systemctl stop lokale-ai
sudo rm -f /var/lib/lokale-ai/lokaleai.db-wal /var/lib/lokale-ai/lokaleai.db-shm
sudo tar -xzpf lokale-ai-<datum>.tar.gz -C /
sudo systemctl start lokale-ai
```

Zette je alleen een kopie van de database terug? Maak ze dan leesbaar voor de app met
`sudo chown lokaleai: /var/lib/lokale-ai/lokaleai.db`.

In Docker schrijft `docker exec lokale-ai lokale-ai backup` naar `/data/backups`; kopieer het eruit met
`docker cp lokale-ai:/data/backups ./`. Bewaar ook je Compose-bestand of `docker run`-commando: daar staan de instellingen in. Terugzetten:

```bash
docker stop lokale-ai
docker run --rm -i -v lokale-ai:/data ghcr.io/jbogaert-labs/lokale-ai:v<versie> \
  sh -c 'rm -f /data/lokaleai.db-wal /data/lokaleai.db-shm && tar -xzf - -C /' < lokale-ai-<datum>.tar.gz
docker start lokale-ai
```

Met Compose staat de projectnaam voor de naam van het volume: `docker volume ls` toont hem.

## Verwijderen

```bash
sudo /opt/lokale-ai/current/deploy/install.sh --uninstall          # gegevens en instellingen blijven
sudo /opt/lokale-ai/current/deploy/install.sh --uninstall --purge  # wist ze ook
```

`--purge` wist ook de instellingen en sleutels van diensten uit de pagina Plugins die geen containers meer hebben. Diensten
die je daar installeerde en die nog bestaan, blijven draaien en houden hun instellingen; verwijder ze daar eerst als je ze niet meer nodig
hebt. Docker: `docker rm -f lokale-ai`, en `docker volume rm lokale-ai` om de gegevens te wissen.

## Problemen oplossen

| Probleem | Wat te doen |
|---|---|
| De pagina opent niet | `systemctl status lokale-ai` toont of de app draait, `journalctl -u lokale-ai -n 50` waarom niet |
| "Poort 8095 is in gebruik" | Kijk met `ss -ltnp` wie hem gebruikt, of installeer met `--port 8195` |
| Het werkt op de server, niet vanaf een andere computer | Een firewall. Staat ufw aan, dan opent de installer de poort voor privénetwerken; `--allow-from 192.168.1.0/24` bepaalt wie erbij mag. Open TCP 8095 (en 8096) zelf in een andere firewall |
| Ollama is niet bereikbaar | `systemctl status ollama`. Draait die elders? Stel `LAI_OLLAMA_URL` in `/etc/lokale-ai.env` in en voer `systemctl restart lokale-ai` uit |
| Er zijn geen tokens, of "de meetproxy draait niet" | De pagina Gebruik noemt de reden: meestal gebruikt een ander programma poort 11435. Kies een andere met `LAI_PROXY_PORT` en herstart |
| Geen GPU-gegevens | `nvidia-smi` moet op de server zelf werken; in een LXC moeten de NVIDIA-apparaten doorgegeven zijn |
| "De schijf is vol" | Verwijder modellen die je niet gebruikt of maak elders plaats. `/healthz` meldt `"disk": "full"` tot er weer plaats is |
| Aanmelden lukt niet, authenticator kwijt | Zie [MFA of wachtwoord kwijt](#mfa-of-wachtwoord-kwijt) |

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
`docker compose pull && docker compose up -d`. Gestart met `docker run`? Haal de nieuwe image op, `docker rm -f
lokale-ai` (de gegevens blijven in het volume) en voer hetzelfde commando uit met de nieuwe versie. Past een nieuwe versie
de database aan, dan bewaart ze eerst een kopie ernaast (`/data/lokaleai.db.v<nummer>.bak`). Een oudere versie weigert een
database die een nieuwere heeft aangepast: om terug te gaan stop je de container, wis je `lokaleai.db-wal` en
`lokaleai.db-shm`, en zet je die kopie op de plaats van `lokaleai.db`.

## Uiterlijk

Onder Beheer > Uiterlijk stel je de accentkleur, een achtergrondafbeelding en een logo in voor iedereen. Ze staan ook op
de aanmeldpagina. "Achtergrond tonen" zet de afbeelding uit en bewaart ze; met "Standaardkleur" en "Afbeelding
verwijderen" ga je terug naar het standaarduiterlijk. Licht, donker of automatisch kies je per browser, onderaan het menu.
De afbeeldingen zitten in de database en dus ook in de back-ups ervan.

## Crashlog

Beheer > Crashlog bewaart fouten van de server, achtergrondtaken en de browser 90 dagen, hooguit 500 verschillende (standaard aan,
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

## Instellingen (`/etc/lokale-ai.env`)

| Variabele | Standaard | Wat het doet |
|---|---|---|
| `LAI_HOST` / `LAI_PORT` | `0.0.0.0` / `8095` | Adres en poort van de webinterface |
| `LAI_TLS_PORT` | gezet door de installer (`LAI_PORT` + 1) | Rechtstreeks https-adres naast `LAI_PORT`; `0` = uit |
| `LAI_TLS_CERT` / `LAI_TLS_KEY` | `/etc/lokale-ai/tls/cert.pem` / `key.pem` | Je eigen certificaat voor dat adres (leesbaar voor de groep `lokaleai`) |
| `LAI_FIREWALL` / `LAI_ALLOW_FROM` | gezet door de installer | Of de installer de ufw-regels beheert (`1`/`0`), en voor welke netwerken. `--no-firewall` en `--allow-from` wijzigen ze; latere updates houden de keuze |
| `LAI_DATA_DIR` | `/var/lib/lokale-ai` | Datamap, voor Docker en ontwikkeling. Een installatie met de installer gebruikt altijd de standaard (back-ups: `/var/lib/lokale-ai-backups`, updatelog: `/var/lib/lokale-ai-update`) |
| `LAI_OLLAMA_URL` | `http://127.0.0.1:11434` | De Ollama die je beheert |
| `LAI_OLLAMA_MODELS_DIR` | automatisch | Modelmap, voor de controle van de vrije schijfruimte |
| `LAI_OLLAMA_LOG_CMD` | `journalctl -u ollama -o cat --no-pager` | Waar de requestlog van Ollama gelezen wordt (`true` = uit) |
| `LAI_NVIDIA_SMI` | `nvidia-smi` | Commando voor GPU-gegevens |
| `LAI_PROXY_ENABLED` / `LAI_PROXY_PORT` | `0` / `11435` | Meetproxy |
| `LAI_PROXY_HOST` | `127.0.0.1` | Adres van de meetproxy (`0.0.0.0` = het hele netwerk) |
| `LAI_PROXY_KEY` | leeg | Sleutel die de proxy vraagt (`Authorization: Bearer <sleutel>` of `X-LAI-Proxy-Key`) |
| `LAI_PROXY_ALLOW_MANAGE` | `0` | Pull/delete/create via de proxy toelaten |
| `LAI_RETENTION_DAYS` | `30` | Hoeveel dagen gebruik en grafieken bewaard blijven; `0` = voor altijd |
| `LAI_AUDIT_DAYS` | `365` | Hoeveel dagen het auditlog bewaard blijft; `0` = voor altijd |
| `LAI_BACKUP_DIR` | `/var/lib/lokale-ai-backups/daily` | Waar de dagelijkse back-up komt; `off` = geen dagelijkse back-up (zie [Back-up en terugzetten](#back-up-en-terugzetten)) |
| `LAI_SESSION_HOURS` | `12` | Duur van een aanmelding |
| `LAI_SECURE_COOKIES` | aan als `LAI_PUBLIC_URL` https is | Cookies alleen over HTTPS |
| `LAI_HSTS` | `0` | HSTS-header van de app zelf |
| `LAI_PUBLIC_URL` | leeg | Publiek adres (verplicht voor SSO) |
| `LAI_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse proxies waarvan `X-Forwarded-For` vertrouwd wordt. Zet hier het adres van je proxy, anders delen alle gebruikers zijn adres voor de aanmeldlimieten. `*` en heel brede netwerken worden genegeerd |
| `LAI_SECRET_KEY` | gemaakt door de installer | Verzegelt de MFA-sleutels in de database; bewaar hem samen met de instellingen. Leeg: een sleutelbestand `secret.key` in de datamap. Wijzigen: zet de oude waarde in `LAI_SECRET_KEY_OLD`, herstart één keer, haal die regel weg |
| `LAI_OIDC_TRUST_MFA` | `0` | `1` = een SSO-login slaat de eigen MFA van de app over (alleen als de identiteitsprovider MFA afdwingt) |
| `LAI_OIDC_ISSUER` / `_CLIENT_ID` / `_CLIENT_SECRET` / `_LABEL` | leeg / `SSO` | Optionele SSO. Met een andere issuer koppelt iedereen zijn account opnieuw |
| `LAI_UPDATE_REPO` | `jbogaert-labs/homeneuron` | Bron van de releases; `off` = geen updatecontrole |
| `LAI_ISSUE_REPO` | `jbogaert-labs/homeneuron` | Waar "Melden op GitHub" een issue opent |
| `LAI_MANAGED_BY` | leeg (`docker` in de image) | `clusterforge` / `docker`: geen zelfupdate |
| `LAI_SPONSOR_URL` / `LAI_BMC_URL` | de pagina's van het project | Sponsorknoppen (`off` = verborgen) |
| `LAI_ALLOW_EXTERNAL_PLUGINS` | `0` | Plugin-zips laten installeren |
| `LAI_ADMIN_USER` / `LAI_ADMIN_PASSWORD` | leeg | Eerste beheerder zolang er geen gebruikers zijn |
| `LAI_HELPER_SOCKET` | `/run/lokale-ai-helper/helper.sock` | Socket van de root-helper |

### Achter een reverse proxy

Zet `LAI_PUBLIC_URL` op het adres dat mensen openen en `LAI_FORWARDED_ALLOW_IPS` op het adres van de proxy. In Nginx
Proxy Manager zijn de standaardinstellingen goed, op de tijdslimiet hieronder na (zet die bij Advanced). Voor gewone nginx:

```nginx
location / {
    proxy_pass http://10.0.0.5:8095;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 30m;    # een achtergrond of een plugin; nginx laat zelf 1 MB toe
    proxy_read_timeout 330s;     # een groot model laden; nginx geeft het zelf na 60 seconden op
}
```

De app stuurt de beveiligingskoppen zelf mee, dus de proxy hoeft dat niet te doen. Zet HSTS maar op één van de twee plaatsen.

### Als de reverse proxy plat ligt

Met een https-adres in `LAI_PUBLIC_URL` heeft de sessiecookie HTTPS nodig. Aanmelden op `http://<host>:8095`
kan dan niet. Gebruik een van deze:

- `https://<host>:8096`: het rechtstreekse https-adres. Het certificaat is door de installer gemaakt, dus de
  browser waarschuwt eenmalig. De installer vernieuwt het bij een update als het binnen 90 dagen verloopt.
- Een SSH-tunnel: `ssh -L 8095:127.0.0.1:8095 <host>`, en open dan `http://localhost:8095`.

### Welke diensten de app mag bedienen

De root-helper start, stopt en herstart alleen de units in
`/etc/lokale-ai/units.allow` (één per regel, van root; de installer schrijft hem één keer met de diensten die
de app al beheerde) en de units uit de meegeleverde catalogus zoals `ollama.service`. Systeemunits (netwerk,
SSH, firewall, VPN, opslag, …) worden altijd geweigerd, net als elke unit met een woord uit
`/etc/lokale-ai/protected` in de naam (leeg bij een nieuwe installatie; één woord per regel). Wil je een nieuwe dienst
vanuit de webapp beheren, zet zijn unit dan als root in `units.allow` en laad de pagina opnieuw. De pagina Diensten
toont geen knoppen voor een unit die niet op de lijst staat, en noemt hem onder de tabel.

## Plugins

Ingebouwde plugins zet je aan en uit en stel je in onder Beheer > Plugins. Externe plugins (zip met
`manifest.json`, `plugin.py`, `ui.js`) kan je vanuit het dashboard installeren als
`LAI_ALLOW_EXTERNAL_PLUGINS=1`. Zie [docs/plugins.nl.md](plugins.nl.md).

### Open WebUI vanaf een andere computer

Een nieuwe Open WebUI luistert op `127.0.0.1`: alleen de machine zelf kan hem openen. Vanaf een andere computer kan het op twee manieren:

- Een SSH-tunnel: `ssh -L 3080:127.0.0.1:3080 <host>`, en open daarna `http://localhost:3080`.
- Openzetten voor het netwerk: maak eerst je account aan (bijvoorbeeld via de tunnel), zet daarna het luisteradres op
  `0.0.0.0` onder Plugins > Open WebUI > Instellingen en kies "Opslaan en herstarten". Open hem op `http://<host>:3080`. Staat er
  een firewall op de machine, laat de poort dan toe voor je netwerk: `sudo ufw allow proto tcp from 192.168.1.0/24 to any port 3080`.

Installaties die er al waren, houden hun luisteradres, ook na een update.

## Ontwikkelen

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
pytest && ruff check .
python -m tests.fake_ollama 11999 &      # nep-Ollama om lokaal te testen
LAI_DATA_DIR=./data LAI_OLLAMA_URL=http://127.0.0.1:11999 LAI_NVIDIA_SMI=tests/fixtures/nvidia-smi lokale-ai
```
