# Installing freebox-mcp — instructions for AI agents

You are an agent (Hermes, Claude Code, or any MCP-capable agent) asked to install this MCP server
so you can read and change the settings of the user's Freebox. Follow the steps in order, run each
check, and stop and report to the user if a check fails. Two steps need the human
(physical action on the box, and a permission in the Freebox web UI): you cannot do them yourself.

## 0. Requirements

- The machine running the server must be **on the Freebox's local network**.
  Check: `curl http://mafreebox.freebox.fr/api_version` must return JSON containing `"api_version"`.
  If it does not, stop: the server cannot work from this machine.
- `git`, [`uv`](https://docs.astral.sh/uv/) and Python ≥ 3.10.

Install what is missing:

| OS | Command |
|---|---|
| Windows | `winget install --id Git.Git -e` · `winget install --id astral-sh.uv -e` · `winget install --id Python.Python.3.12 -e` |
| macOS | `brew install git uv python@3.12` |
| Debian/Ubuntu | `sudo apt install -y git python3` then `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

On Windows, open a new shell afterwards (or reload `PATH`) so the new commands are found.
Ask the user before installing software if your own rules require it.

## 1. Clone to a short path

```bash
# Linux / macOS
git clone https://github.com/Lucas-Rosenzweig/freebox-mcp.git ~/.local/share/freebox-mcp
cd ~/.local/share/freebox-mcp
```

```powershell
# Windows: keep the path short (Windows 260-character path limit breaks the virtualenv otherwise)
git clone https://github.com/Lucas-Rosenzweig/freebox-mcp.git C:\tools\freebox-mcp
cd C:\tools\freebox-mcp
```

Below, `<DIR>` means the **absolute** path of this folder.

## 2. Install and check

```bash
uv sync
uv run python -m pytest -q          # expect: "8 passed" (offline tests, the real box is not touched)
uv run python -c "import freebox_mcp.server; print('ok')"
```

Windows-specific failures:
- `ImportError: DLL load failed while importing _ssl` or "application control policy blocked this
  file": Windows Smart App Control blocks the unsigned Python that uv downloads. Install the official
  Python (`winget install --id Python.Python.3.12 -e`), delete `<DIR>\.venv`, run `uv sync` again.
- `FileNotFoundError` deep inside `.venv`: the path is too long. Move the clone to `C:\tools\freebox-mcp`.
- Always launch with `python -m freebox_mcp`, not with the generated `freebox-mcp.exe` (may be blocked).

## 3. Register the server

The server speaks MCP over **stdio**. Command to run:

```
uv run --directory <DIR> python -m freebox_mcp
```

### Hermes Agent

Add this to `~/.hermes/config.yaml` (merge with an existing `mcp_servers` section if there is one):

```yaml
mcp_servers:
  freebox:
    command: "uv"
    args: ["run", "--directory", "<DIR>", "python", "-m", "freebox_mcp"]
    timeout: 180   # freebox_pair may wait up to ~2 minutes for the user to accept on the box
```

Then run `/reload mcp` in Hermes (or start a new session) and check it with `hermes mcp test freebox`.
On Windows, write `<DIR>` with forward slashes or doubled backslashes inside YAML quotes,
e.g. `"C:/tools/freebox-mcp"`.

### Claude Code

```bash
claude mcp add freebox --scope user -- uv run --directory "<DIR>" python -m freebox_mcp
```

### Any other MCP client

Use `command: uv` and `args: ["run", "--directory", "<DIR>", "python", "-m", "freebox_mcp"]`.

Optional environment variables: `FREEBOX_MCP_MODE=read_only` (no write tools),
`FREEBOX_MCP_DENY=system/,fw/dmz` (forbidden path prefixes), `FREEBOX_URL`, `FREEBOX_MCP_HOME`.

## 4. Pair with the box (needs the human)

1. Call the tool `freebox_status`. It should show the box model and `"association": "aucune"`.
2. Call `freebox_pair`. Then **tell the user**: "Accept the request *Freebox MCP (assistant IA)* on
   the Freebox Server's front screen (right arrow, then OK)."
3. If it returns `pending`, call `freebox_pair` again after the user says they accepted.
   `denied` / `timeout` → call `freebox_pair` with `restart=true`.
4. When it returns `granted`, **tell the user** to open `http://mafreebox.freebox.fr` →
   Paramètres de la Freebox → Gestion des accès → Applications → "Freebox MCP" and enable
   **Modification des réglages de la Freebox** (plus any other rights they want). Without it,
   reads work but every write fails with `insufficient_rights`.
5. Call `freebox_status` again: `droits.settings` must be `true`.

The app token is stored in `~/.freebox-mcp/token.json`. It is a secret: never print it, commit it or
send it anywhere.

## 5. Using it

Typical flow for a change:
1. `freebox_get` the object (e.g. `wifi/config/`, `fw/redir/`).
2. `freebox_api_doc` / `freebox_list_endpoints` for exact field names on this firmware.
3. `freebox_write` with only the fields to change.

Sensitive operations (Wi-Fi, port forwarding, DMZ, remote access, LAN IP / bridge mode, DHCP, VPN,
reboot, any DELETE) first return a preview with `confirmation_requise: true`. **Show the preview and
the risk to the user and only call again with `confirm=true` after they explicitly agree.**
Changing Wi-Fi or LAN settings can cut your own connection to the box.

Every applied change is journaled: `freebox_history` lists them, `freebox_undo <id>` reverts one.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `not_paired` | Run step 4. |
| `insufficient_rights` | Enable the missing right in Freebox OS (step 4.4). |
| `invalid_token` / pairing `unknown` | The app was revoked in Freebox OS: `freebox_pair` with `restart=true`. |
| `ratelimited` | Too many auth errors: wait a few minutes. |
| `uid_mismatch` | A different Freebox answers than the one paired: re-pair on purpose or fix `FREEBOX_URL`. |
| Box unreachable | Not on the Freebox LAN, or the Freebox is in bridge mode. |
