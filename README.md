# freebox-mcp

Serveur MCP qui permet à une IA (Claude Desktop, Claude Code…) de lire et modifier les
réglages d'une Freebox via l'**API officielle Freebox OS**, et non via l'interface web.

Testé avec une Freebox Mini 4K (API v16).

> **AI agents (Hermes, Claude Code…)**: follow [AGENT_INSTALL.md](AGENT_INSTALL.md) to install
> and register this server.

Projet indépendant, non affilié à Free ni à Iliad. « Freebox » est une marque de Free.

## Outils exposés

| Outil | Rôle |
|---|---|
| `freebox_status` | Modèle, version de l'API, état de l'association, droits accordés |
| `freebox_pair` | Associe le serveur à la box (une seule fois, validation sur la box) |
| `freebox_overview` | Résumé : système, connexion, Wi-Fi, réseau local, nombre d'appareils |
| `freebox_list_devices` | Appareils du réseau local (nom, MAC, IP, Wi-Fi/Ethernet) |
| `freebox_list_endpoints` | Tous les appels documentés par **ton** firmware |
| `freebox_api_doc` | Recherche dans la doc de la box (noms de champs exacts, exemples) |
| `freebox_get` | Lecture de n'importe quel objet (`wifi/config/`, `fw/redir/`…) |
| `freebox_write` | Modification : `PUT`, `POST`, `DELETE` (avec garde-fous) |
| `freebox_history` | Journal des modifications faites par l'IA |
| `freebox_undo` | Annule une modification du journal |

La documentation vient directement de la box (`http://mafreebox.freebox.fr/doc/index.html`).
Elle correspond donc toujours au firmware installé.

## Garde-fous

- **Aperçu avant les changements sensibles.** Cela concerne le Wi-Fi, les redirections de ports,
  la DMZ, l'accès distant, l'IP du réseau local ou le mode bridge, le DHCP, le VPN, le partage de
  fichiers, le redémarrage et toutes les suppressions. Le serveur renvoie d'abord le diff et le
  risque, sans rien appliquer. L'IA doit te les montrer et rappeler avec `confirm=true` après ton accord.
- **Interdits dans tous les cas** : formatage de disque, modification de RAID, appels d'authentification.
  Tu peux en ajouter avec `FREEBOX_MCP_DENY` (voir plus bas).
- **Journal.** Chaque écriture est enregistrée dans `~/.freebox-mcp/journal/`, avec l'état d'avant.
  `freebox_undo` peut donc revenir en arrière (au mieux).
- **Demande d'autorisation.** Les outils d'écriture sont marqués « destructifs ». Claude te demande
  donc l'autorisation avant chaque appel, sauf si tu l'autorises une fois pour toutes.
- **Mode lecture seule** : avec `FREEBOX_MCP_MODE=read_only`, aucun outil d'écriture n'est exposé.

Limite à connaître : `confirm=true` est une convention, pas un verrou. C'est la demande
d'autorisation de Claude qui te laisse le dernier mot. Ne l'autorise donc pas en « toujours »
pour `freebox_write` si tu veux garder la main.

## Installation

Prérequis :
- [uv](https://docs.astral.sh/uv/) ;
- le **Python officiel de python.org** (3.10 ou plus), par exemple `winget install Python.Python.3.12`.

Le projet préfère un Python déjà installé (`python-preference = "system"`). Raison : le contrôle
des applications de Windows (Smart App Control) bloque les fichiers non signés du Python que
télécharge uv. Pour la même raison, le serveur se lance avec `python -m freebox_mcp` plutôt
qu'avec l'exécutable `freebox-mcp.exe` généré.

Place le dossier à un chemin court (par ex. `C:\outils\freebox-mcp`), sinon certains fichiers
de l'environnement Python dépassent la limite de 260 caractères de Windows. Ensuite, dans ce dossier :

```powershell
uv sync
```

### Claude Code

```powershell
claude mcp add freebox --scope user -- uv run --directory "C:\outils\freebox-mcp" python -m freebox_mcp
```

### Claude Desktop

Dans `%APPDATA%\Claude\claude_desktop_config.json` :

```json
{
  "mcpServers": {
    "freebox": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\outils\\freebox-mcp", "python", "-m", "freebox_mcp"]
    }
  }
}
```

## Première utilisation

1. Demande à Claude : « associe-toi à ma Freebox ». Il appelle `freebox_pair`.
2. **Sur l'écran de la Freebox Server**, accepte la demande « Freebox MCP (assistant IA) »
   avec la flèche droite puis OK.
3. Dans Freebox OS (`http://mafreebox.freebox.fr`) > Paramètres de la Freebox > Gestion des
   accès > onglet Applications, ouvre « Freebox MCP » et coche les droits voulus.
   Le plus important est **Modification des réglages de la Freebox**, sans lequel aucune écriture
   ne passe. Tu peux retirer l'accès à tout moment depuis ce même écran.

Le jeton d'application est stocké dans `~/.freebox-mcp/token.json`. C'est un secret : ne le partage pas.

## Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `FREEBOX_URL` | `http://mafreebox.freebox.fr` | Adresse de la box |
| `FREEBOX_MCP_MODE` | `write` | `read_only` pour n'exposer que la lecture |
| `FREEBOX_MCP_DENY` | (vide) | Préfixes interdits, séparés par des virgules, ex. `system/,fw/dmz` |
| `FREEBOX_MCP_HOME` | `~/.freebox-mcp` | Dossier du jeton et du journal |
| `FREEBOX_CA_FILE` | (vide) | Certificat d'autorité pour une adresse en `https://` |

Le serveur doit tourner sur un appareil **du réseau local** de la box. Par défaut, l'API passe en
HTTP sur ce réseau local :
- le jeton d'application ne circule qu'une fois, lors de l'association ;
- ensuite, seule une signature HMAC est envoyée pour ouvrir une session ;
- mais le jeton de session (temporaire) circule en clair sur le réseau local.

## Tests

```powershell
uv run python -m pytest -q
```

Les tests utilisent une fausse box et ne touchent pas à la vraie.
