#!/usr/bin/env python3
"""Trouve la bonne region / signature Tuya, recupere les cles locales,
et les injecte dans devices.json. N'affiche jamais les cles.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "devices.json"

REGIONS = ["eu", "we", "us", "ue", "cn", "in", "sg"]


def clean(value: str) -> str:
    return (value or "").strip().strip('"').strip("'").replace("\n", "").replace("\r", "")


def merge(cfg: dict, remote: list) -> tuple[int, int]:
    by_id = {str(d.get("id")): d for d in remote if d.get("id")}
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
            "version": float(hit.get("version") or 3.5),
        })
        added += 1
    return matched, added


def main() -> int:
    access_id = clean(os.environ.get("TUYA_ACCESS_ID", ""))
    secret = clean(os.environ.get("TUYA_ACCESS_SECRET", ""))
    if not access_id or not secret:
        print("ERREUR : identifiants manquants")
        return 2

    import tinytuya

    cloud = None
    region_used = None
    uid = None

    for region in REGIONS:
        for algo in (True, False):
            cand = tinytuya.Cloud(apiRegion=region, apiKey=access_id, apiSecret=secret,
                                  forceIPv4=True, new_sign_algorithm=algo)
            token = cand._gettoken()
            if isinstance(token, dict) or not token:
                continue
            info = cand._tuyaplatform("token?grant_type=1")
            uid = (info.get("result") or {}).get("uid") if isinstance(info, dict) else None
            cloud, region_used = cand, region
            print(f"connexion OK : region={region} signature={'nouvelle' if algo else 'ancienne'} uid={uid or '-'}")
            break
        if cloud:
            break

    if not cloud:
        print("Aucune region n'accepte ces identifiants (erreur 911 'sign invalid' partout).")
        print("A verifier :")
        print("  - tu as bien copie l'Access SECRET (pas l'Access ID) en entier, sans espace")
        print("  - le projet existe toujours et n'a pas ete supprime/regénere")
        print("  - cote iot.tuya.com > projet > Overview, les deux valeurs sont cote a cote")
        return 1

    remote = []
    try:
        remote = cloud.getdevices(verbose=False)
    except Exception as exc:
        print("getdevices ERREUR :", exc)
    if (not remote or not isinstance(remote, list)) and uid:
        try:
            remote = cloud._get_all_devices(uid=uid).get("result", [])
        except Exception as exc:
            print("_get_all_devices ERREUR :", exc)
    if not isinstance(remote, list):
        remote = []

    if not remote:
        print("0 appareil dans le compte, meme connecte.")
        print("  Devices > Link Tuya App Account : le compte affiche-t-il tes 2 lampes ?")
        return 3

    with open(CONFIG_PATH, encoding="utf-8-sig") as fh:
        cfg = json.load(fh)
    matched, added = merge(cfg, remote)
    with open(CONFIG_PATH, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    print(f"{len(remote)} appareil(s) vus par l'API, {matched} reconnu(s), {added} ajoute(s).")
    print()
    print(f"{'nom':30} {'ip':15} cle")
    for dev in cfg.get("devices", []):
        print(f"{str(dev.get('name'))[:30]:30} {str(dev.get('ip')):15} {'ok' if dev.get('key') else '--'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
