# HomeNeuron

A web interface to run and manage local AI models on your own hardware: models, GPU, usage and the apps that
use them. Everything stays local: no cloud AI, no telemetry.

![HomeNeuron overview](assets/screenshots/overview.png)

!!! warning "Early stage"
    HomeNeuron serves the AI features of my other apps every day, but it is young software. Expect breaking
    changes before v1.0.

!!! note "New name"
    HomeNeuron was called Lokale AI up to version 0.6. The repository, the container image, paths, services and
    settings are still called `lokale-ai`.

## Install in one line

Linux (Debian 12/13, Ubuntu 24.04+, Proxmox LXC, … with systemd):

```bash
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

Add `-s -- --with-ollama` after `sudo bash` to install Ollama too. Running the same command again updates
HomeNeuron; your settings are kept. Details, the offline bundle and Docker: [Installation and operation](install.md).

| English | Nederlands |
|---|---|
| [Installation and operation](install.md) | [Installatie en beheer](install.nl.md) |
| [Writing a plugin](plugins.md) | [Een plugin schrijven](plugins.nl.md) |
| [ClusterForge role](clusterforge.md) | [ClusterForge-rol](clusterforge.nl.md) |

Source code and releases: [github.com/jbogaert-labs/homeneuron](https://github.com/jbogaert-labs/homeneuron)
