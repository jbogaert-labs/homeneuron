<p align="center">
  <img src="docs/assets/logo.svg" alt="HomeNeuron" width="96">
</p>

<h1 align="center">HomeNeuron</h1>

<p align="center">
  <b>A web interface to run and manage local AI models on your own hardware: models, GPU, usage and the apps that use them.</b><br>
  English · <a href="README.nl.md">Nederlands</a>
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
  <a href="https://docs.jbogaert.be/homeneuron/"><b>📖 Documentation</b></a> ·
  <a href="https://github.com/jbogaert-labs/homeneuron/issues">💬 Questions & ideas</a> ·
  <a href="https://github.com/sponsors/Jonasz1996">💖 Sponsor</a> ·
  <a href="https://buymeacoffee.com/jbogaertlabs">☕ Buy me a coffee</a>
</p>

<p align="center">
  <img src="docs/assets/screenshots/overview.png" alt="HomeNeuron overview" width="900">
</p>

<details>
<summary>More screenshots</summary>

| | |
|---|---|
| ![Active models](docs/assets/screenshots/active-models.png) | ![Model library](docs/assets/screenshots/model-library.png) |
| ![GPU](docs/assets/screenshots/gpu.png) | ![Usage](docs/assets/screenshots/usage.png) |
| ![Services](docs/assets/screenshots/services.png) | ![Plugins](docs/assets/screenshots/plugins.png) |

</details>

> [!WARNING]
> **New name.** HomeNeuron was called Lokale AI up to version 0.6. Only the visible name and the repository changed: the container image, paths, services and settings are still called `lokale-ai`.

> **Early stage.** HomeNeuron serves the AI features of my other apps every day, but it is young software. Expect breaking changes before v1.0.

## Key features

- **Running models**: what Ollama has loaded (VRAM/CPU), which apps used it, load on demand, unload with typed confirmation.
- **Model library**: download models with a disk-space check, see size and who used them last, delete with confirmation.
- **GPU view**: VRAM, load, temperature and power, which process uses the GPU, and an optional time-slot plan.
- **Usage per app**: requests and tokens per client from 1 hour to 30 days, so you see which app uses your AI.
- **Services**: health of the AI services on the box, what each one is for and who uses it, start/stop/restart with confirmation. Protected services stay locked.
- **Plugins**: install AI services in one click (Ollama, Open WebUI, Whisper, Wyoming Whisper/Piper), change settings and API keys later. Keys stay on the box.
- **Everything stays local**: no cloud AI, no telemetry. Local login with MFA; SSO (OIDC, e.g. Authentik) as an optional extra that only links to existing accounts.
- English and Dutch interface, built-in **About & updates**.

## Quick start

**Linux** (Debian 12/13, Ubuntu 24.04+, Proxmox LXC, … with systemd):
```bash
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

On a minimal Debian: `apt install curl` first; as root, leave out `sudo`.

Add `-s -- --with-ollama` after `sudo bash` to install Ollama too. The script downloads the latest release,
checks its checksum, installs what is missing (`python3-venv`, `curl`) and starts HomeNeuron on port 8095.
Running the same command again updates it; your settings in `/etc/lokale-ai.env` are kept and the database is
backed up first. The last lines show the address and how to read the first admin password. After the first login
you choose your own password and set up two-factor authentication with a QR code.

## Requirements

HomeNeuron itself needs about 90 MB of disk and 60 to 80 MB of RAM (0.6.0 on a bare Debian 13), with short peaks of
 200 to 330 MB while people log in. Ollama takes about 3 GB of disk; the models are what count.

| | Minimum | Recommended |
|---|---|---|
| CPU | 1 core (amd64 or arm64) | 4+ cores |
| RAM | 512 MB + model size | 8 GB+ (depends on the model) |
| Disk | 200 MB, plus 3 GB for Ollama and the models | 50 GB+ for several models |
| Software | Linux with systemd, Python 3.11+, Ollama (or `--with-ollama`) | Docker with the Compose plugin, for the container-based plugins |
| Proxmox LXC | unprivileged, with nesting and keyctl enabled | |
| GPU | not needed (small models run on CPU) | NVIDIA GPU with 8 GB+ VRAM |

For reference: `qwen3:0.6b` ≈ 0.5 GB, an 8B model ≈ 5-6 GB.

## Other ways to install

- **Offline bundle**: download `lokale-ai-bundle-<version>.tar.gz` from the releases and run `deploy/install.sh`; all Python packages are inside. See [Installation](docs/install.md).
- **Docker**: [`docker-compose.yml`](docker-compose.yml) runs the container image next to an Ollama on the host.
- **Existing Ollama elsewhere**: set `LAI_OLLAMA_URL` to that server.
- **ClusterForge**: role specification in [docs/clusterforge.md](docs/clusterforge.md).

## Documentation

[Documentation site](https://docs.jbogaert.be/homeneuron/) ·
[Installation and operation](docs/install.md) ·
[Writing a plugin](docs/plugins.md) ·
[ClusterForge role](docs/clusterforge.md) ·
[Changelog](CHANGELOG.md)

## Security

Found a vulnerability? Please **do not** open a public issue. Report it privately as described in [SECURITY.md](SECURITY.md).

## Support the project

HomeNeuron is free. If it helps you, you can [💖 sponsor me on GitHub](https://github.com/sponsors/Jonasz1996) or [☕ buy me a coffee](https://buymeacoffee.com/jbogaertlabs). It keeps the updates coming.

## About this project

Built by a sysadmin as a homelab hobby, developed with the help of AI (Claude) and tested daily on a multi-node Proxmox cluster.
The code is largely "vibe-coded" with Claude: I design, test and run it, the AI writes most of the code. Review it like you would any young project before trusting it with important data.

## License

[GNU AGPL-3.0](LICENSE). You may use, change and share it; if you offer a modified version as a service, you must share your changes too.
