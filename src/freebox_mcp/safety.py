"""Guard rails: which writes are sensitive or forbidden, and a journal of every change."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .client import home_dir

# (method regex, path regex, why it is sensitive). Paths are normalized ("fw/redir/3").
SENSITIVE_RULES: list[tuple[str, str, str]] = [
    ("DELETE", r".*", "suppression de données ou d'une règle"),
    (".*", r"^system/(reboot|shutdown)", "redémarre ou éteint la box : coupe Internet, le Wi-Fi et la TV"),
    (".*", r"^connection/config", "accès à distance, ping, WoL, API à distance : peut exposer la box sur Internet"),
    (".*", r"^connection/(ipv6|ddns|aggregation|lte)", "configuration de la connexion Internet"),
    (".*", r"^fw/dmz", "la DMZ expose tout un appareil sur Internet"),
    ("POST|PUT", r"^fw/(redir|incoming)", "ouvre ou modifie des ports vers Internet"),
    (".*", r"^lan/(config|routes)", "IP de la box ou mode bridge : peut couper l'accès au réseau local et à la box"),
    (".*", r"^dhcp/config", "peut casser l'attribution des adresses IP du réseau"),
    (".*", r"^dhcpv6/", "peut casser l'adressage IPv6"),
    (".*", r"^wifi/(config|ap/|bss|temp_disable|mac_filter|planning|steering|custom_keys?)", "peut couper ou changer le Wi-Fi (appareils déconnectés)"),
    (".*", r"^(vpn|vpn_client)/", "VPN : accès au réseau depuis l'extérieur ou routage du trafic"),
    (".*", r"^(upnpigd|ftp|netshare|tftp)/", "service réseau pouvant exposer la box ou des fichiers"),
    (".*", r"^(sfp|standby|switch)/", "matériel réseau ou mise en veille : peut couper la connexion"),
    ("POST", r"^freeplug/.*/reset", "réinitialise un Freeplug"),
    (".*", r"^fs/(rm|mv|rename|repair)", "modifie ou supprime des fichiers"),
    (".*", r"^(storage|vm)/", "disques ou machines virtuelles"),
    (".*", r"^call/log/delete_all", "efface tout le journal d'appels"),
]

# Never allowed through the generic tool, whatever confirm says (irreversible data loss).
# Extra prefixes can be added with FREEBOX_MCP_DENY="prefix1,prefix2".
DEFAULT_DENY: list[tuple[str, str, str]] = [
    (".*", r"^storage/disk/[^/]+/format", "formatage d'un disque"),
    ("POST|PUT|DELETE", r"^storage/raid", "modification d'une grappe RAID"),
    (".*", r"^login/", "l'authentification est gérée par le serveur MCP"),
]


@dataclass
class Verdict:
    allowed: bool
    sensitive: bool
    reason: str = ""


def _match(rules: list[tuple[str, str, str]], method: str, path: str) -> str | None:
    for m, p, why in rules:
        if re.fullmatch(m, method) and re.search(p, path):
            return why
    return None


def classify(method: str, path: str) -> Verdict:
    method = method.upper()
    why = _match(DEFAULT_DENY, method, path)
    if why:
        return Verdict(False, True, why)
    for prefix in filter(None, (s.strip().strip("/") for s in os.environ.get("FREEBOX_MCP_DENY", "").split(","))):
        if path.startswith(prefix):
            return Verdict(False, True, f"bloqué par FREEBOX_MCP_DENY ({prefix})")
    why = _match(SENSITIVE_RULES, method, path)
    return Verdict(True, bool(why), why or "")


def mode() -> str:
    """'read_only' registers no write tool; 'write' (default) does."""
    m = os.environ.get("FREEBOX_MCP_MODE", "write").strip().lower()
    return "read_only" if m in {"read_only", "readonly", "ro", "lecture"} else "write"


def diff(before: Any, after: Any) -> dict[str, Any]:
    """Keys the body would change, compared with the current object."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {"avant": before, "après": after}
    out: dict[str, Any] = {}
    for k, v in after.items():
        if isinstance(v, dict) and isinstance(before.get(k), dict):
            sub = diff(before[k], v)
            if sub:
                out[k] = sub
        elif before.get(k) != v:
            out[k] = {"avant": before.get(k, "<absent>"), "après": v}
    return out


class Journal:
    """One JSON file per change, under ~/.freebox-mcp/journal/."""

    def __init__(self, root: Path | None = None):
        self.root = root or home_dir() / "journal"

    def record(self, entry: dict[str, Any]) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n = 0
        while (self.root / f"{stamp}-{n}.json").exists():
            n += 1
        entry_id = f"{stamp}-{n}"
        entry = {"id": entry_id, "time": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}
        (self.root / f"{entry_id}.json").write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        return entry_id

    def get(self, entry_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"\d{8}-\d{6}-\d+", entry_id):
            raise KeyError(entry_id)
        return json.loads((self.root / f"{entry_id}.json").read_text(encoding="utf-8"))

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        def order(p: Path) -> tuple[str, int]:
            stamp, _, n = p.stem.rpartition("-")
            return stamp, int(n) if n.isdigit() else 0

        files = sorted(self.root.glob("*.json"), key=order, reverse=True)[:limit]
        out = []
        for f in files:
            e = json.loads(f.read_text(encoding="utf-8"))
            out.append({k: e.get(k) for k in ("id", "time", "method", "path", "ok", "error", "undo_of")})
        return out
