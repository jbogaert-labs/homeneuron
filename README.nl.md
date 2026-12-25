<p align="center">
  <img src="docs/assets/logo.svg" alt="HomeNeuron" width="96">
</p>

<h1 align="center">HomeNeuron</h1>

<p align="center">
  <b>Een webinterface om lokale AI-modellen op je eigen hardware te draaien en te beheren: modellen, GPU, gebruik en de apps die ze gebruiken.</b><br>
  <a href="README.md">English</a> · Nederlands
</p>

<p align="center">
  <a href="https://github.com/jbogaert-labs/homeneuron/releases"><img src="https://img.shields.io/github/v/release/jbogaert-labs/homeneuron?include_prereleases" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/jbogaert-labs/homeneuron" alt="License"></a>
  <!-- Activated after the security test round:
  <a href="https://scorecard.dev/viewer/?uri=github.com/jbogaert-labs/homeneuron"><img src="https://api.scorecard.dev/projects/github.com/jbogaert-labs/homeneuron/badge" alt="OpenSSF Scorecard"></a>
  <a href="https://github.com/jbogaert-labs/homeneuron/actions/workflows/codeql.yml"><img src="https://github.com/jbogaert-labs/homeneuron/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
  -->
</p>

<p align="center">
  <a href="https://docs.jbogaert.be/homeneuron/index.nl/"><b>📖 Documentatie</b></a> ·
  <a href="https://github.com/jbogaert-labs/homeneuron/issues">💬 Vragen & ideeën</a> ·
  <a href="https://github.com/sponsors/Jonasz1996">💖 Sponsor</a> ·
  <a href="https://buymeacoffee.com/jbogaertlabs">☕ Trakteer me op een koffie</a>
</p>

<p align="center">
  <img src="docs/assets/screenshots/nl/overview.png" alt="HomeNeuron overzicht" width="900">
</p>

<details>
<summary>Meer screenshots</summary>

| | |
|---|---|
| ![Actieve modellen](docs/assets/screenshots/nl/active-models.png) | ![Modelbibliotheek](docs/assets/screenshots/nl/model-library.png) |
| ![GPU](docs/assets/screenshots/nl/gpu.png) | ![Gebruik](docs/assets/screenshots/nl/usage.png) |
| ![Diensten](docs/assets/screenshots/nl/services.png) | ![Plugins](docs/assets/screenshots/nl/plugins.png) |

</details>

> [!WARNING]
> **Nieuwe naam.** HomeNeuron heette tot en met versie 0.6 Lokale AI. Alleen de zichtbare naam en de repository zijn anders: het containerimage, de paden, diensten en instellingen heten nog steeds `lokale-ai`.

> **Vroege fase.** HomeNeuron bedient elke dag de AI-functies van mijn andere apps, maar het is jonge software. Verwacht ingrijpende wijzigingen vóór v1.0.

## Belangrijkste functies

- **Actieve modellen**: wat Ollama geladen heeft (VRAM/CPU), welke apps het gebruikten, laden op vraag, ontladen met getypte bevestiging.
- **Modelbibliotheek**: modellen downloaden met een controle van de schijfruimte, grootte en laatste gebruiker zien, verwijderen met bevestiging.
- **GPU-overzicht**: VRAM, belasting, temperatuur en vermogen, welk proces de GPU gebruikt, en een optioneel tijdslotplan.
- **Gebruik per app**: requests en tokens per client over 1 uur tot 30 dagen, zodat je ziet welke app je AI gebruikt.
- **Diensten**: status van de AI-diensten op de machine, waarvoor elke dienst dient en wie hem gebruikt, starten/stoppen/herstarten met bevestiging. Beschermde diensten blijven op slot.
- **Plugins**: AI-diensten installeren met één klik (Ollama, Open WebUI, Whisper, Wyoming Whisper/Piper), instellingen en API-sleutels later aanpassen. Sleutels blijven op de machine.
- **Alles blijft lokaal**: geen cloud-AI, geen telemetrie. Lokale login met MFA; SSO (OIDC, bv. Authentik) als optionele extra die alleen aan bestaande accounts koppelt.
- Interface in het Engels en het Nederlands, ingebouwde pagina **Over & updates**.

## Snel starten

**Linux** (Debian 12/13, Ubuntu 24.04+, Proxmox-LXC, … met systemd):
```bash
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

Op een kale Debian: eerst `apt install curl`; als root laat je `sudo` weg.

Zet `-s -- --with-ollama` na `sudo bash` om ook Ollama te installeren. Het script haalt de nieuwste release
op, controleert de checksum, installeert wat ontbreekt (`python3-venv`, `curl`) en start HomeNeuron op poort 8095.
Hetzelfde commando opnieuw draaien werkt bij; je instellingen in `/etc/lokale-ai.env` blijven staan en de
database wordt eerst geback-upt. De laatste regels tonen het adres en hoe je het eerste beheerderswachtwoord leest.
Na de eerste aanmelding kies je een eigen wachtwoord en stel je tweestapsverificatie in met een QR-code.

## Vereisten

HomeNeuron zelf heeft ongeveer 90 MB schijf en 60 tot 80 MB RAM nodig (0.6.0 op een kale Debian 13), met korte
pieken van 200 tot 330 MB bij het aanmelden. Ollama neemt ongeveer 3 GB schijf; de modellen bepalen de rest.

| | Minimum | Aanbevolen |
|---|---|---|
| CPU | 1 core (amd64 of arm64) | 4+ cores |
| RAM | 512 MB + grootte van het model | 8 GB+ (afhankelijk van het model) |
| Schijf | 200 MB, plus 3 GB voor Ollama en de modellen | 50 GB+ voor meerdere modellen |
| Software | Linux met systemd, Python 3.11+, Ollama (of `--with-ollama`) | Docker met de Compose-plugin, voor de plugins in containers |
| Proxmox-LXC | unprivileged, met nesting en keyctl aan | |
| GPU | niet nodig (kleine modellen draaien op de CPU) | NVIDIA-GPU met 8 GB+ VRAM |

Ter vergelijking: `qwen3:0.6b` ≈ 0,5 GB, een 8B-model ≈ 5-6 GB.

## Andere manieren om te installeren

- **Offline bundel**: download `lokale-ai-bundle-<versie>.tar.gz` uit de releases en draai `deploy/install.sh`; alle Python-pakketten zitten erin. Zie [Installatie](docs/install.nl.md).
- **Docker**: [`docker-compose.yml`](docker-compose.yml) draait het container-image naast een Ollama op de host.
- **Bestaande Ollama elders**: zet `LAI_OLLAMA_URL` naar die server.
- **ClusterForge**: rolspecificatie in [docs/clusterforge.nl.md](docs/clusterforge.nl.md).

## Documentatie

[Documentatiesite](https://docs.jbogaert.be/homeneuron/index.nl/) ·
[Installatie en beheer](docs/install.nl.md) ·
[Een plugin schrijven](docs/plugins.nl.md) ·
[ClusterForge-rol](docs/clusterforge.nl.md) ·
[Changelog](CHANGELOG.md)

## Beveiliging

Een kwetsbaarheid gevonden? Open **geen** publieke issue. Meld het privé zoals beschreven in [SECURITY.nl.md](SECURITY.nl.md).

## Steun het project

HomeNeuron is gratis. Heb je er iets aan, dan kan je me [💖 sponsoren op GitHub](https://github.com/sponsors/Jonasz1996) of [☕ trakteren op een koffie](https://buymeacoffee.com/jbogaertlabs). Zo blijven de updates komen.

## Over dit project

Gebouwd door een systeembeheerder als homelabhobby, ontwikkeld met hulp van AI (Claude) en dagelijks getest op een Proxmox-cluster met meerdere nodes.
De code is grotendeels "gevibecodet" met Claude: ik ontwerp, test en draai het, de AI schrijft het meeste van de code. Bekijk het zoals elk jong project voor je het belangrijke gegevens toevertrouwt.

## Licentie

[GNU AGPL-3.0](LICENSE). Je mag het gebruiken, aanpassen en delen; bied je een aangepaste versie aan als dienst, dan moet je je wijzigingen ook delen.
