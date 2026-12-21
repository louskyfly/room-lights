#!/usr/bin/env python3
"""Diagnostic du pont Muse (Supabase) et test local des effets room-lights.

Usage :
    python muse_test.py            # etat du pont + empreinte SHA-256 du jeton
    python muse_test.py probe      # un appel RPC sans rien declencher ni modifier
    python muse_test.py done       # test local : effet vert (via /event)
    python muse_test.py need       # test local : effet orange
    python muse_test.py error      # test local : effet rouge

Le jeton et la cle anon ne sont jamais affiches.
"""

from __future__ import annotations

import sys
import urllib.request

from muse_bridge import (
    CONFIG_PATH,
    RPC_PATH,
    _RpcError,
    _post_rpc,
    _row_id,
    _row_signal,
    _row_timestamp,
    _rows_from_payload,
    load_or_create_config,
    token_fingerprint,
)

LOCAL_EVENT = {"done": "success", "need": "attention", "error": "failed"}


def local_server_running() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8799/health", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def show_status(cfg: dict) -> None:
    print("Pont Muse (Supabase)")
    print("  actif          :", "oui" if cfg.get("enabled", True) is not False else "non")
    print("  URL            :", str(cfg.get("supabase_url") or "").rstrip("/") + RPC_PATH)
    print("  cle anon       :", "presente" if str(cfg.get("supabase_anon_key") or "").strip() else "absente")
    print("  intervalle     :", cfg.get("poll_interval_s", 3.0), "s")
    print("  dernier id     :", cfg.get("last_id", "(pas encore initialise)"))
    print("  empreinte jeton:", token_fingerprint(cfg.get("token", "")))


def probe(cfg: dict) -> int:
    last = cfg.get("last_id")
    since = int(last) if isinstance(last, int) and not isinstance(last, bool) else 0
    try:
        payload = _post_rpc(cfg, since)
        rows = _rows_from_payload(payload)
    except _RpcError as exc:
        print(f"RPC en echec : {exc}")
        return 1
    print(f"RPC OK : {len(rows)} ligne(s) depuis l'id {since}")
    for row in rows[:10]:
        rid = _row_id(row)
        print(f"  #{rid} signal={_row_signal(row)!r} horodatage={_row_timestamp(row)}")
    return 0


def send_local_event(signal: str) -> int:
    if not local_server_running():
        print("Le serveur room-lights ne repond pas sur 127.0.0.1:8799.")
        print("Demarre-le d'abord (start.bat ou python service.py), puis relance ce test.")
        return 1
    event = LOCAL_EVENT[signal]
    req = urllib.request.Request(
        "http://127.0.0.1:8799/event",
        data=('{"event":"%s"}' % event).encode("ascii"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception:
        print("Echec de l'envoi au serveur local.")
        return 1
    print(f"Signal local '{signal}' -> effet '{event}' envoye.")
    print("La lampe doit repondre dans les 2 secondes.")
    return 0


def main() -> int:
    try:
        cfg = load_or_create_config(CONFIG_PATH)
    except Exception:
        print("Configuration locale illisible (muse_bridge.local.json).")
        return 1
    args = sys.argv[1:]
    if not args:
        show_status(cfg)
        return 0
    if len(args) != 1:
        print(__doc__.strip())
        return 2
    arg = args[0].strip().lower()
    if arg == "status":
        show_status(cfg)
        return 0
    if arg == "probe":
        show_status(cfg)
        return probe(cfg)
    if arg in LOCAL_EVENT:
        return send_local_event(arg)
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
