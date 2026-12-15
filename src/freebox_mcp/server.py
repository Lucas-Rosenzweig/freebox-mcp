"""MCP server exposing the Freebox OS API to an AI model."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .client import FreeboxClient, FreeboxError, normalize_path
from .docs import DocIndex
from .safety import Journal, classify, diff, mode

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("freebox_mcp")

MAX_OUT = 60_000
PAIRING_TTL = 5 * 60  # a pending request older than this is restarted

INSTRUCTIONS = """\
Ce serveur pilote une Freebox via son API officielle (Freebox OS).

Méthode conseillée pour modifier un réglage :
1. freebox_get sur l'objet (ex. "wifi/config/", "fw/redir/") pour lire l'état actuel.
2. Si besoin, freebox_api_doc / freebox_list_endpoints pour les champs exacts de ce firmware.
3. freebox_write avec seulement les champs à changer.

Les changements sensibles (Wi-Fi, ports, DMZ, accès distant, IP du réseau, DHCP, VPN,
redémarrage, suppressions) reviennent d'abord en aperçu : montre le diff et le risque à
l'utilisateur, et ne rappelle avec confirm=true qu'après son accord explicite.
Attention : modifier le Wi-Fi ou le réseau local peut couper la connexion de ce PC à la box.
Chaque écriture est journalisée : freebox_history et freebox_undo permettent de revenir en arrière.
Si l'API répond "insufficient_rights", l'utilisateur doit activer le droit dans Freebox OS >
Paramètres > Gestion des accès > Applications.
"""

mcp = MCPServer("freebox", instructions=INSTRUCTIONS, version="0.1.0")

_client: FreeboxClient | None = None
_doc: DocIndex | None = None
_journal = Journal()

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

# GET endpoints that change state or open streams: not allowed through freebox_get.
GET_BLOCKLIST = re.compile(r"(delete_all|mark_all_as_read|/console|/vnc|^ws/|^login/)")


def client() -> FreeboxClient:
    global _client
    if _client is None:
        _client = FreeboxClient()
    return _client


async def doc() -> DocIndex:
    global _doc
    if _doc is None:
        _doc = DocIndex(await client().fetch_doc_html())
    return _doc


def out(data: Any) -> str:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=1, default=str)
    if len(text) > MAX_OUT:
        text = text[:MAX_OUT] + f"\n[…tronqué : {len(text)} caractères au total. Demande un objet plus précis.]"
    return text


def err(e: Exception) -> str:
    code = getattr(e, "code", None)
    return out({"erreur": str(e), **({"code": code} if code else {})})


# ---------------------------------------------------------------- status & pairing


@mcp.tool(annotations=READ)
async def freebox_status() -> str:
    """Box model, API version, pairing state, granted permissions and server mode (read_only/write)."""
    c = client()
    info: dict[str, Any] = {"mode": mode(), "url": c.base_url}
    try:
        api = await c.api_info()
        info["box"] = {k: api.get(k) for k in ("box_model_name", "device_name", "api_version", "https_available")}
    except Exception as e:  # noqa: BLE001
        info["box"] = f"injoignable : {e}"
        return out(info)
    stored = c.store.load()
    info["association"] = stored.get("status", "aucune")
    if c.is_paired():
        try:
            await c.ensure_session()
            info["droits"] = c.permissions
            if not c.permissions.get("settings"):
                info["à_faire"] = ("Le droit 'Modification des réglages de la Freebox' est désactivé : "
                                   "active-le dans Freebox OS > Paramètres > Gestion des accès > Applications.")
        except FreeboxError as e:
            info["session"] = str(e)
    else:
        info["à_faire"] = "Appelle freebox_pair pour associer ce serveur à la box."
    return out(info)


@mcp.tool()
async def freebox_pair(wait_seconds: int = 45, restart: bool = False) -> str:
    """Pair this MCP server with the Freebox (needed once). The user must accept the request on the
    box itself (screen/buttons of the Freebox Server). Call again if it is still pending."""
    c = client()
    try:
        stored = c.store.load()
        status = "none"
        if stored.get("track_id") and not restart:
            status = await c.pairing_status()
            if status == "granted":
                return out({"statut": "granted", "message": "Déjà associé à la box."})
            if status == "pending" and time.time() - stored.get("requested_at", 0) > PAIRING_TTL:
                status = "expired"
        if status != "pending":
            await c.start_pairing()
        deadline = time.monotonic() + max(0, min(wait_seconds, 110))
        while True:
            status = await c.pairing_status()
            if status != "pending" or time.monotonic() >= deadline:
                break
            await asyncio.sleep(2)
    except Exception as e:  # noqa: BLE001
        return err(e)

    messages = {
        "pending": ("En attente : l'utilisateur doit accepter la demande sur l'écran de la Freebox Server "
                    "(flèche droite puis OK). Rappelle freebox_pair ensuite."),
        "granted": ("Association réussie. Pour pouvoir modifier les réglages, l'utilisateur doit activer "
                    "le droit 'Modification des réglages de la Freebox' (et les autres utiles) dans Freebox OS > "
                    "Paramètres > Gestion des accès > Applications > " + "Freebox MCP."),
        "denied": "Demande refusée sur la box. Rappelle freebox_pair avec restart=true pour recommencer.",
        "timeout": "Demande expirée sans validation. Rappelle freebox_pair avec restart=true.",
        "unknown": "Jeton inconnu ou révoqué. Rappelle freebox_pair avec restart=true.",
    }
    return out({"statut": status, "message": messages.get(status, status)})


# ---------------------------------------------------------------- convenience reads


@mcp.tool(annotations=READ)
async def freebox_overview() -> str:
    """One-call summary: system, Internet connection, Wi-Fi, LAN mode and number of connected devices."""
    c = client()
    result: dict[str, Any] = {}
    picks = {
        "système": ("system/", ["model_info", "firmware_version", "uptime", "board_name", "temp_cpub", "fan_rpm"]),
        "connexion": ("connection/", ["state", "type", "media", "ipv4", "ipv6", "rate_down", "rate_up",
                                      "bandwidth_down", "bandwidth_up"]),
        "wifi": ("wifi/config/", None),
        "réseau_local": ("lan/config/", ["mode", "ip", "name", "name_dns", "name_mdns"]),
    }
    for label, (path, keys) in picks.items():
        try:
            data = await c.get(path)
            if keys and isinstance(data, dict):
                data = {k: data[k] for k in keys if k in data}
                if "model_info" in data and isinstance(data["model_info"], dict):
                    data["model_info"] = data["model_info"].get("pretty_name", data["model_info"])
            result[label] = data
        except Exception as e:  # noqa: BLE001
            result[label] = f"erreur : {e}"
    try:
        hosts = await c.get("lan/browser/pub/") or []
        result["appareils_actifs"] = sum(1 for h in hosts if h.get("active"))
        result["appareils_connus"] = len(hosts)
    except Exception as e:  # noqa: BLE001
        result["appareils"] = f"erreur : {e}"
    return out(result)


@mcp.tool(annotations=READ)
async def freebox_list_devices(active_only: bool = True) -> str:
    """Devices seen on the local network (name, MAC, IPv4, type, Wi-Fi/Ethernet, last activity).
    The 'id' is what lan/browser/pub/{id}/ and DHCP static leases expect."""
    try:
        hosts = await client().get("lan/browser/pub/") or []
    except Exception as e:  # noqa: BLE001
        return err(e)
    rows = []
    for h in hosts:
        if active_only and not h.get("active"):
            continue
        ipv4 = [l3.get("addr") for l3 in h.get("l3connectivities", []) or []
                if l3.get("af") == "ipv4" and l3.get("active")]
        ap = h.get("access_point") or {}
        rows.append({
            "id": h.get("id"),
            "nom": h.get("primary_name"),
            "mac": (h.get("l2ident") or {}).get("id"),
            "ipv4": ipv4,
            "type": h.get("host_type"),
            "fabricant": h.get("vendor_name"),
            "liaison": ap.get("connectivity_type") or ap.get("type"),
            "actif": h.get("active"),
            "dernière_activité": h.get("last_activity"),
        })
    rows.sort(key=lambda r: (not r["actif"], str(r["nom"]).lower()))
    return out({"total": len(rows), "appareils": rows})


# ---------------------------------------------------------------- API discovery


@mcp.tool(annotations=READ)
async def freebox_list_endpoints(contains: str = "") -> str:
    """List every API endpoint this box's firmware documents (method, path, doc section).
    Filter with e.g. contains="wifi" or "redir". Paths are relative: use them as-is with freebox_get/write,
    replacing {placeholders}."""
    try:
        rows = (await doc()).list_endpoints(contains)
    except Exception as e:  # noqa: BLE001
        return err(e)
    return out(f"{len(rows)} endpoint(s)\n" + "\n".join(rows))


@mcp.tool(annotations=READ)
async def freebox_api_doc(query: str, max_chars: int = 12000) -> str:
    """Search the API documentation served by the box (exact field names, types, allowed values,
    examples). Example queries: "PortForwardingConfig", "wifi bss", "dhcp static lease"."""
    try:
        return out((await doc()).search(query, max_chars=max(1000, min(max_chars, MAX_OUT))))
    except Exception as e:  # noqa: BLE001
        return err(e)


# ---------------------------------------------------------------- generic access


@mcp.tool(annotations=READ)
async def freebox_get(path: str, params: dict[str, Any] | None = None) -> str:
    """Read any API object, e.g. "wifi/config/", "wifi/bss/", "fw/redir/", "dhcp/static_lease/",
    "connection/config/", "lan/browser/pub/". Path is relative to /api/vN/."""
    try:
        p = normalize_path(path)
        if GET_BLOCKLIST.search(p):
            return out({"erreur": f"'{p}' n'est pas une simple lecture : utilise freebox_write si c'est voulu."})
        return out(await client().get(p, params=params))
    except Exception as e:  # noqa: BLE001
        return err(e)


async def _current(path: str) -> Any:
    try:
        return await client().get(path)
    except Exception:  # noqa: BLE001  (no GET for this path, or it failed: no snapshot)
        return None


async def _write(method: str, path: str, body: Any, confirm: bool, undo_of: str | None = None) -> str:
    method = method.upper()
    if method not in {"POST", "PUT", "DELETE"}:
        return out({"erreur": "method doit être POST, PUT ou DELETE."})
    try:
        p = normalize_path(path)
    except FreeboxError as e:
        return err(e)
    verdict = classify(method, p)
    if not verdict.allowed:
        return out({"erreur": f"Refusé par le serveur MCP : {verdict.reason}."})

    before = await _current(p) if method in {"PUT", "DELETE"} else None
    changes = diff(before, body) if method == "PUT" and before is not None and body is not None else None

    if verdict.sensitive and not confirm:
        return out({
            "appliqué": False,
            "confirmation_requise": True,
            "risque": verdict.reason,
            "requête": {"method": method, "path": p, "body": body},
            "changements": changes,
            "état_actuel": before if changes is None else "(voir changements)",
            "suite": "Montre ceci à l'utilisateur. S'il accepte explicitement, rappelle avec confirm=true.",
        })

    entry: dict[str, Any] = {"method": method, "path": p, "body": body, "before": before}
    if undo_of:
        entry["undo_of"] = undo_of
    try:
        result = await client().request(method, p, body)
    except Exception as e:  # noqa: BLE001
        entry.update(ok=False, error=str(e))
        _journal.record(entry)
        return err(e)
    entry.update(ok=True, result=result)
    entry_id = _journal.record(entry)
    return out({"appliqué": True, "journal_id": entry_id, "changements": changes, "résultat": result})


if mode() == "write":

    @mcp.tool(annotations=WRITE)
    async def freebox_write(
        method: Literal["POST", "PUT", "DELETE"],
        path: str,
        body: dict[str, Any] | list[Any] | None = None,
        confirm: bool = False,
    ) -> str:
        """Change a setting or trigger an action. PUT updates an object (send only changed fields),
        POST creates or triggers (e.g. "fw/redir/", "system/reboot/"), DELETE removes.
        Sensitive operations first return a preview with confirmation_requise: show it to the user and
        only call again with confirm=true once they explicitly agree. Every applied change is journaled."""
        return await _write(method, path, body, confirm)

    @mcp.tool(annotations=WRITE)
    async def freebox_undo(entry_id: str, confirm: bool = False) -> str:
        """Revert a journaled change (see freebox_history): PUT restores the previous object,
        POST deletes what was created, DELETE re-creates what was removed. Best effort."""
        try:
            e = _journal.get(entry_id)
        except (KeyError, FileNotFoundError):
            return out({"erreur": f"Entrée de journal inconnue : {entry_id}"})
        if not e.get("ok"):
            return out({"erreur": "Cette écriture avait échoué : rien à annuler."})
        method, path, before, result = e["method"], e["path"], e.get("before"), e.get("result")
        if method == "PUT" and isinstance(before, dict):
            return await _write("PUT", path, before, confirm, undo_of=entry_id)
        if method == "POST" and isinstance(result, dict) and "id" in result:
            return await _write("DELETE", f"{path.rstrip('/')}/{result['id']}", None, confirm, undo_of=entry_id)
        if method == "DELETE" and isinstance(before, dict):
            parent = path.rstrip("/").rsplit("/", 1)[0] + "/"
            body = {k: v for k, v in before.items() if k not in {"id", "host", "hostname"}}
            return await _write("POST", parent, body, confirm, undo_of=entry_id)
        return out({"erreur": "Annulation automatique impossible pour cette entrée (pas d'état sauvegardé).",
                    "entrée": {k: e.get(k) for k in ("method", "path", "body", "before")}})


@mcp.tool(annotations=READ)
async def freebox_history(limit: int = 20) -> str:
    """Latest changes made through this server (id, time, method, path, success). Use an id with freebox_undo."""
    return out({"dossier": str(_journal.root), "entrées": _journal.list(max(1, min(limit, 200)))})


def main() -> None:
    log.info("Freebox MCP started (mode %s)", mode())
    mcp.run()


if __name__ == "__main__":
    main()
