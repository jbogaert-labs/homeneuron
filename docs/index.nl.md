# HomeNeuron

Een webinterface om lokale AI-modellen op je eigen hardware te draaien en te beheren: modellen, GPU, gebruik en
de apps die ze gebruiken. Alles blijft lokaal: geen cloud-AI, geen telemetrie.

![HomeNeuron overzicht](assets/screenshots/nl/overview.png)

!!! warning "Vroege fase"
    HomeNeuron bedient elke dag de AI-functies van mijn andere apps, maar het is jonge software. Verwacht
    ingrijpende wijzigingen vóór v1.0.

!!! note "Nieuwe naam"
    HomeNeuron heette tot en met versie 0.6 Lokale AI. De repository, het containerimage, de paden, diensten en
    instellingen heten nog steeds `lokale-ai`.

## Installeren in één regel

Linux (Debian 12/13, Ubuntu 24.04+, Proxmox-LXC, … met systemd):

```bash
curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
```

Zet `-s -- --with-ollama` na `sudo bash` om ook Ollama te installeren. Hetzelfde commando opnieuw draaien werkt
HomeNeuron bij; je instellingen blijven staan. Details, de offline bundel en Docker:
[Installatie en beheer](install.nl.md).

| Nederlands | English |
|---|---|
| [Installatie en beheer](install.nl.md) | [Installation and operation](install.md) |
| [Een plugin schrijven](plugins.nl.md) | [Writing a plugin](plugins.md) |
| [ClusterForge-rol](clusterforge.nl.md) | [ClusterForge role](clusterforge.md) |

Broncode en releases: [github.com/jbogaert-labs/homeneuron](https://github.com/jbogaert-labs/homeneuron)
