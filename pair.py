#!/usr/bin/env python3
"""Appairage du compte Smart Life par QR code (methode Home Assistant).

Ne passe pas par le projet IoT Tuya : login direct sur le compte de l'app,
puis recuperation des cles locales des appareils.

    python pair.py start     # genere le QR (pair-qr.png)
    python pair.py poll      # attend le scan, puis ecrit les cles dans devices.json
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "pair-state.json"
QR_PNG = BASE / "pair-qr.png"
TOKEN_FILE = BASE / "pair-token.json"
CONFIG_PATH = BASE / "devices.json"

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"
QR_PREFIX = "tuyaSmart--qrLogin/?token="
ENDPOINTS = [
    ("eu", "https://apigw.tuyaeu.com"),
    ("we", "https://apigw-ueaz.tuyaeu.com"),
    ("us", "https://apigw.tuyaus.com"),
    ("cn", "https://apigw.tuyacn.com"),
    ("in", "https://apigw.tuyain.com"),
]


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {}


def save_state(data: dict) -> None:
    STATE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def make_png(content: str) -> bool:
    try:
        import qrcode
    except ImportError:
        return False
    img = qrcode.make(content)
    img = img.resize((680, 680))
    img.save(QR_PNG)
    return True


def cmd_start() -> int:
    from tuya_sharing import LoginControl

    user_code = (os.environ.get("TUYA_USER_CODE") or "").strip()
    state = load_state()
    if not user_code:
        user_code = state.get("user_code", "")
    if not user_code:
        print("ERREUR : User Code manquant (Smart Life > Moi > Compte et securite > User Code)")
        return 2

    resp = LoginControl().qr_code(CLIENT_ID, SCHEMA, user_code)
    if not resp.get("success"):
        print("ERREUR qr_code:", json.dumps(resp, ensure_ascii=False)[:400])
        return 1

    result = resp.get("result") or {}
    qr_token = result.get("qrcode") or result.get("qr_code") or result.get("token") or ""
    save_state({"user_code": user_code, "token": qr_token, "t": resp.get("t")})

    png = make_png(QR_PREFIX + qr_token) if qr_token else False
    print("QR genere" + (" -> " + str(QR_PNG) if png else " (pas de PNG)"))
    print("token:", "ok" if qr_token else "absent")
    return 0


def _local_ipv4(value) -> str:
    ip = (value or "").strip()
    parts = ip.split(".")
    if len(parts) != 4 or ":" in ip:
        return ""
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return ""
    if not all(0 <= n <= 255 for n in nums):
        return ""
    if ip.startswith(("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.",
                      "172.2", "172.30.", "172.31.")):
        return ip
    return ""


def fetch_devices(token_info: dict, user_code: str) -> list[dict]:
    from tuya_sharing import Manager, SharingTokenListener

    class SaveToken(SharingTokenListener):
        def update_token(self, new_token: dict):
            TOKEN_FILE.write_text(json.dumps(new_token, indent=2), encoding="utf-8")

    last_error = None
    for region, endpoint in ENDPOINTS:
        try:
            manager = Manager(CLIENT_ID, user_code, "room-lights", endpoint, token_info, SaveToken())
            manager.update_device_cache()
            devices = list(manager.device_map.values())
            if not devices:
                continue
            print(f"appareils trouves via {region}")
            out = []
            for d in devices:
                try:
                    version = float(str(getattr(d, "protocol_version", "3.3")))
                except (TypeError, ValueError):
                    version = 3.3
                out.append({
                    "name": (getattr(d, "name", "") or "").strip(),
                    "id": d.id,
                    "ip": _local_ipv4(getattr(d, "ip", "")),
                    "key": getattr(d, "local_key", "") or "",
                    "version": version,
                })
            return out
        except Exception as exc:
            last_error = f"{region}: {type(exc).__name__}"
    if last_error:
        print("dernier essai :", last_error)
    return []


def merge(cfg: dict, remote: list[dict]) -> tuple[int, int]:
    by_id = {str(d["id"]): d for d in remote if d.get("id")}
    matched = 0
    known = set()
    for dev in cfg.get("devices", []):
        known.add(str(dev["id"]))
        hit = by_id.get(str(dev["id"]))
        if not hit:
            continue
        matched += 1
        if hit.get("key"):
            dev["key"] = hit["key"]
        if hit.get("name"):
            dev["name"] = hit["name"]
        if not dev.get("ip") and hit.get("ip"):
            dev["ip"] = hit["ip"]

    added = 0
    for dev_id, hit in by_id.items():
        if dev_id in known or not hit.get("key"):
            continue
        cfg["devices"].append({
            "name": hit.get("name") or f"lampe {len(cfg['devices']) + 1}",
            "id": dev_id,
            "ip": hit.get("ip") or "",
            "key": hit["key"],
            "version": hit.get("version") or 3.5,
        })
        added += 1
    return matched, added


def cmd_poll(wait: int) -> int:
    from tuya_sharing import LoginControl

    state = load_state()
    if not state.get("token"):
        print("ERREUR : lance d'abord 'pair.py start'")
        return 2

    control = LoginControl()
    deadline = time.time() + wait
    last = ""
    while time.time() < deadline:
        ok, info = control.login_result(state["token"], CLIENT_ID, state["user_code"])
        if ok:
            token_info = {
                "t": info.get("t"),
                "uid": info.get("uid"),
                "expire_time": info.get("expire_time"),
                "access_token": info.get("access_token"),
                "refresh_token": info.get("refresh_token"),
            }
            TOKEN_FILE.write_text(json.dumps(token_info, indent=2), encoding="utf-8")
            print("compte connecte")
            remote = fetch_devices(token_info, state["user_code"])
            if not remote:
                print("aucun appareil recupere")
                return 3
            with open(CONFIG_PATH, encoding="utf-8-sig") as fh:
                cfg = json.load(fh)
            matched, added = merge(cfg, remote)
            with open(CONFIG_PATH, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(cfg, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            print(f"{len(remote)} appareil(s), {matched} reconnu(s), {added} ajoute(s).")
            print()
            print(f"{'nom':30} {'ip':15} cle")
            for dev in cfg.get("devices", []):
                print(f"{str(dev.get('name'))[:30]:30} {str(dev.get('ip')):15} {'ok' if dev.get('key') else '--'}")
            return 0

        msg = f"{info.get('code')} {info.get('msg')}" if isinstance(info, dict) else str(info)
        if msg != last:
            print("en attente :", msg)
            last = msg
        time.sleep(3)

    print("pas encore scanne")
    return 4


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "start"
    if action == "start":
        return cmd_start()
    if action == "poll":
        return cmd_poll(int(sys.argv[2]) if len(sys.argv) > 2 else 100)
    print("usage: pair.py [start|poll [secondes]]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
