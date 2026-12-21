#!/usr/bin/env python3
"""room-lights — fait reagir les lampes Tuya/LSC a la fin d'un tour OpenCode.

Le plugin OpenCode (plugins/room-lights) envoie un POST sur /event, ce service
applique l'effet configure, puis restaure l'etat d'avant.

Usage:
    python service.py                 # demarre le service (port 8799)
    python service.py --test          # joue l'effet "success" une fois
    python service.py --test failed   # joue l'effet "failed" une fois
    python service.py --devices       # liste les lampes et leur etat
"""

from __future__ import annotations

import argparse
import atexit
import colorsys
import hmac
import json
import logging
import math
import random
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from muse_bridge import start_bridge

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "devices.json"
MODES_PATH = BASE / "modes.json"
REMOTE_CONFIG_PATH = BASE / "remote.local.json"
LOG_PATH = BASE / "room-lights.log"

lock = threading.Lock()
last_run: dict[str, float] = {}
_effect_lock = threading.Lock()  # un seul effet a la fois par lampe
_control_lock = threading.Lock()  # une seule commande manuelle / scenario a la fois
_active_modes: dict[str, str] = {}  # id lampe -> nom du mode natif en cours
_shutting_down = threading.Event()  # arret du PC / du service : plus d'effets, remise a blanc

# Etat neutre au repos : blanc, eteint, sans couleur memorisee. Quand le PC
# s'eteint, les lampes sont remises ainsi pour qu'Alexa reparte proprement
# (sinon elles se rallument dans la derniere couleur d'un scenario ou effet).
CLEAN_WHITE_PAYLOAD = {
    "20": False,
    "21": "white",
    "22": 1000,   # luminosite blanc (10-1000)
    "23": 500,    # temperature neutre (0-1000)
    "24": "0000000003e8",  # HSV blanc pur, pour ne garder aucune ancienne couleur
}

_handlers: list[logging.Handler] = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
if sys.stderr is not None:  # pythonw n'a pas de console
    _handlers.append(logging.StreamHandler())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
    handlers=_handlers,
)
log = logging.getLogger("room-lights")


# --------------------------------------------------------------------------- config

def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8-sig") as fh:
        return json.load(fh)


def devices(cfg: dict) -> list[dict]:
    return [d for d in cfg.get("devices", []) if d.get("key")]


# --------------------------------------------------------------------------- couleur

# --------------------------------------------------------------------------- tuya

def connect(dev_cfg: dict):
    import tinytuya

    dev = tinytuya.BulbDevice(
        dev_id=dev_cfg["id"],
        address=dev_cfg["ip"],
        local_key=dev_cfg["key"],
        version=float(dev_cfg.get("version", 3.5)),
        connection_timeout=3,
        connection_retry_limit=1,
        connection_retry_delay=0.3,
        send_retry_limit=1,
    )
    dev.set_socketPersistent(True)
    dev.set_socketTimeout(2)
    return dev


def snapshot(dev) -> dict:
    """Etat d'avant, uniquement les datapoints qu'on va toucher."""
    try:
        response = dev.status()
        dps = response.get("dps") if isinstance(response, dict) else None
        if not isinstance(dps, dict):
            err = response.get("Err") if isinstance(response, dict) else type(response).__name__
            log.warning("snapshot impossible : reponse invalide (%s)", err)
            raise RuntimeError("reponse invalide")
    except Exception as exc:  # lampe hors ligne : pas grave, on n'aura rien a restaurer
        if not isinstance(exc, RuntimeError):
            log.warning("snapshot impossible : %s", exc)
        raise
    keep = {"20": dps.get("20"), "21": dps.get("21"), "22": dps.get("22"),
            "23": dps.get("23"), "24": dps.get("24"), "46": dps.get("46"),
            "47": dps.get("47"), "53": dps.get("53")}
    return {k: v for k, v in keep.items() if v is not None}


def restore(dev, state: dict) -> None:
    if not state:
        return
    writable = ("20", "21", "22", "23", "24")
    data = {k: v for k, v in state.items() if k in writable}
    if not data:
        return
    try:
        dev.set_multiple_values(data)
    except Exception as exc:
        log.warning("restauration impossible : %s", exc)


def hex_colour(rgb: list[int], level: float) -> str:
    """DP 24 : HHHHSSSSVVVV, H en degres, S et V sur 1000.

    tinytuya ne detecte pas cette bande (detect_bulb = None), donc set_hsv refuse
    d'ecrire. On compose la valeur nous-memes et on ecrit les datapoints a la main.
    """
    r, g, b = (max(0, min(255, int(c))) / 255.0 for c in rgb)
    hue, sat, _ = colorsys.rgb_to_hsv(r, g, b)
    value = max(0.0, min(1.0, level))
    return f"{round(hue * 360):04x}{round(sat * 1000):04x}{round(value * 1000):04x}"


def hsv_of(rgb: list[int]) -> tuple[float, float]:
    r, g, b = (max(0, min(255, int(c))) / 255.0 for c in rgb)
    hue, sat, _ = colorsys.rgb_to_hsv(r, g, b)
    return hue, sat


def hex_hsv(hue: float, sat: float, level: float) -> str:
    hue = max(0.0, min(1.0, hue))
    sat = max(0.0, min(1.0, sat))
    level = max(0.0, min(1.0, level))
    return f"{round(hue * 360):04x}{round(sat * 1000):04x}{round(level * 1000):04x}"


# --- materiel garde ouvert et etat mis en cache --------------------------------
# Ouvrir une socket a chaque effet coutait ~200 ms avant la premiere lumiere.
# On garde les connexions et on rafraichit l'etat de fond en fond.

_devices: dict[str, object] = {}
_states: dict[str, dict] = {}
_in_effect: set[str] = set()
_dev_lock = threading.Lock()
# fenetre de verification : apres un effet termine eteint, on surveille que la lampe
# l'est vraiment restee (une ecriture Tuya peut se perdre)
_verify: dict[str, float] = {}
_fail_until: dict[str, float] = {}  # lampes injoignables : ignorees quelques secondes


def _is_failed(dev_id: str) -> bool:
    return time.time() < _fail_until.get(dev_id, 0.0)


def _mark_failed(dev_id: str, seconds: float = 4.0) -> None:
    if not _is_failed(dev_id):
        log.warning("lampe %s : injoignable, ignoree %.0f s", dev_id, seconds)
    _fail_until[dev_id] = time.time() + seconds
    _devices.pop(dev_id, None)


def _clear_failed(dev_id: str) -> None:
    _fail_until.pop(dev_id, None)


def schedule_verify(targets: list[dict], seconds: float = 12.0) -> None:
    deadline = time.time() + seconds
    for d in targets:
        _verify[d["id"]] = deadline


def watchdog(interval: float = 1.5) -> None:
    """Garde-fou : si une lampe est encore allumee apres la fin d'un effet, on l'eteint."""
    while True:
        time.sleep(interval)
        try:
            if _shutting_down.is_set():
                return
            if _runner["name"] or _effect_lock.locked():
                continue
            if not _control_lock.acquire(blocking=False):
                continue
            try:
                if _runner["name"] or _effect_lock.locked():
                    continue
                if not _effect_lock.acquire(blocking=False):
                    continue
                try:
                    now = time.time()
                    cfg = load_config()
                    for d in devices(cfg):
                        did = d["id"]
                        deadline = _verify.get(did)
                        if not deadline:
                            continue
                        if now > deadline:
                            _verify.pop(did, None)
                            continue
                        if _active_modes.get(did):
                            # un mode natif choisi a la main a pris la main : ne pas l'eteindre
                            _verify.pop(did, None)
                            continue
                        if _is_failed(did) or not d.get("ip"):
                            continue
                        _mark_busy([d])
                        try:
                            try:
                                state = snapshot(device_for(d))
                            except Exception:
                                _devices.pop(did, None)
                                continue
                            if state.get("20"):
                                log.info("garde-fou : %s encore allumee, extinction", d.get("name"))
                                fade_out([d], 400)
                                _states.setdefault(did, {}).update({"20": False})
                            else:
                                _states.setdefault(did, {}).update(state)
                                _verify.pop(did, None)
                        finally:
                            _unmark_busy([d])
                finally:
                    _effect_lock.release()
            finally:
                _control_lock.release()
        except Exception as exc:
            log.warning("garde-fou : %s", exc)


def device_for(dev_cfg: dict):
    with _dev_lock:
        dev = _devices.get(dev_cfg["id"])
        if dev is None:
            dev = connect(dev_cfg)
            _devices[dev_cfg["id"]] = dev
        return dev


def refresh_state(dev_cfg: dict) -> dict:
    dev = device_for(dev_cfg)
    try:
        state = snapshot(dev)
    except Exception:
        _mark_failed(dev_cfg["id"], 8.0)
        return {}
    if state:
        _clear_failed(dev_cfg["id"])
        # certaines reponses Tuya sont partielles : on complete sans effacer
        # les infos deja connues (longueur, points, etc.)
        _states.setdefault(dev_cfg["id"], {}).update(state)
    # une reponse valide mais sans aucun de nos datapoints n'est pas une panne :
    # on garde le dernier etat connu sans marquer la lampe hors ligne.
    _clear_failed(dev_cfg["id"])
    return state


def watch_states(interval: float = 25.0) -> None:
    """Suit l'etat reel des lampes pour pouvoir restaurer sans lire au dernier moment."""
    while not _shutting_down.is_set():
        try:
            for dev_cfg in devices(load_config()):
                if not dev_cfg.get("ip"):
                    continue
                with _dev_lock:
                    busy = dev_cfg["id"] in _in_effect
                if busy:  # ne jamais memoriser la couleur de notre propre effet
                    continue
                try:
                    refresh_state(dev_cfg)
                except Exception:
                    _devices.pop(dev_cfg["id"], None)
        except Exception as exc:
            log.warning("veille d'etat : %s", exc)
        time.sleep(interval)


def write_payload(targets: list[dict], payload: dict) -> None:
    def one(d):
        did = d["id"]
        if _is_failed(did):
            return
        was_failed = _is_failed(did)
        try:
            response = device_for(d).set_multiple_values(payload)
            if isinstance(response, dict) and response.get("Err"):
                raise RuntimeError(str(response.get("Err")))
            _clear_failed(did)
            # pour que l'interface suive en direct, sans perdre les infos de decoupe
            _states.setdefault(did, {}).update(payload)
            _active_modes.pop(did, None)
        except Exception as exc:
            if not was_failed:
                log.warning("%s : lampe injoignable (%s), ignoree un instant",
                            d.get("name"), type(exc).__name__)
            _mark_failed(did, 4.0)

    fan_out(one, targets)


def glide(targets: list[dict], start: tuple[float, float, float],
          end: tuple[float, float, float], ms: int,
          stop: threading.Event | None = None) -> None:
    """Transition douce, cadencee sur l'horloge murale.

    Les teintes ne se melangent jamais : quand la couleur change, la luminosite
    descend, la nouvelle teinte est posee pendant que la bande est presque
    eteinte, puis la luminosite remonte. On evite ainsi les couleurs
    intermediaires (rouge -> rose -> bleu) tout en gardant un fondu fluide.
    """
    if ms <= 0:
        return
    h0, s0, l0 = start
    h1, s1, l1 = end
    dh = ((h1 - h0 + 0.5) % 1.0) - 0.5
    frames = max(2, min(8, int(ms / 140) + 1))
    colour_changed = abs(dh) > 0.015 or abs(s1 - s0) > 0.05
    t0 = time.time()

    def emit(h, s, level, p):
        write_payload(targets, {
            "20": True, "21": "colour",
            "24": hex_hsv(h, s, max(0.0, min(1.0, level))),
        })
        delay = t0 + (ms / 1000.0) * p - time.time()
        if delay > 0:
            time.sleep(delay)

    for i in range(1, frames + 1):
        if _shutting_down.is_set():
            return
        if stop is not None and stop.is_set():
            return
        p = i / frames
        eased = 0.5 - 0.5 * math.cos(math.pi * p)
        if l0 <= 0.02:
            # allumage : directement la teinte d'arrivee
            emit(h1, s1, l0 + (l1 - l0) * eased, p)
        elif l1 <= 0.02:
            # extinction : on garde la teinte de depart, la cible est noire
            emit(h0, s0, l0 + (l1 - l0) * eased, p)
        elif not colour_changed:
            # simple variation de luminosite (ou teintes quasi identiques)
            emit(h0 + dh * eased, s0 + (s1 - s0) * eased, l0 + (l1 - l0) * eased, p)
        else:
            # fondu par le noir : pas de rose entre le rouge et le bleu
            low = max(0.02, min(0.12, min(l0, l1) * 0.18))
            if p < 0.5:
                q = p / 0.5
                e = 0.5 - 0.5 * math.cos(math.pi * q)
                emit(h0, s0, l0 + (low - l0) * e, p)
            else:
                q = (p - 0.5) / 0.5
                e = 0.5 - 0.5 * math.cos(math.pi * q)
                emit(h1, s1, low + (l1 - low) * e, p)


def fade_out(targets: list[dict], ms: int = 520) -> None:
    """Extinction douce : chaque lampe allumee baisse, les lampes deja eteintes sont ignorees."""
    for d in targets:
        _active_modes.pop(d["id"], None)
    # ne jamais rallumer une lampe deja eteinte (sinon un fondu peut la laisser allumee)
    active = [
        d for d in targets
        if not _is_failed(d["id"]) and (_states.get(d["id"]) or {}).get("20") is not False
    ]
    starts: dict[str, tuple[float, float, float]] = {}
    for d in targets:
        hex24 = (_states.get(d["id"]) or {}).get("24")
        if isinstance(hex24, str) and len(hex24) == 12:
            try:
                h = int(hex24[0:4], 16) / 360.0
                s = int(hex24[4:8], 16) / 1000.0
                lv = int(hex24[8:12], 16) / 1000.0
            except ValueError:
                h, s, lv = 0.0, 0.0, 0.5
        else:
            h, s, lv = 0.0, 0.0, 0.5
        starts[d["id"]] = (h, s, lv)

    frames = max(3, min(9, int(ms / 70)))
    t0 = time.time()
    for i in range(1, frames + 1):
        if _shutting_down.is_set():
            return
        if not active:
            break
        p = i / frames
        eased = 0.5 - 0.5 * math.cos(math.pi * p)

        def one(d, eased=eased):
            if _is_failed(d["id"]):
                return
            h, s, lv = starts[d["id"]]
            payload = {"20": True, "21": "colour", "24": hex_hsv(h, s, max(0.0, lv * (1 - eased)))}
            try:
                response = device_for(d).set_multiple_values(payload)
                if isinstance(response, dict) and response.get("Err"):
                    raise RuntimeError(str(response.get("Err")))
                _clear_failed(d["id"])
                _states.setdefault(d["id"], {}).update(payload)
            except Exception:
                _mark_failed(d["id"], 4.0)

        fan_out(one, active)
        delay = t0 + (ms / 1000.0) * p - time.time()
        if delay > 0:
            time.sleep(delay)

    # une ecriture d'extinction peut se perdre : on relit et on insiste
    if _shutting_down.is_set():
        return
    remaining = list(targets)
    for attempt in range(3):
        remaining = [d for d in remaining if not _is_failed(d["id"])]
        if not remaining:
            return
        write_payload(remaining, {"20": False})
        time.sleep(0.18)
        still_on = []
        for d in remaining:
            if _is_failed(d["id"]):
                continue
            try:
                if snapshot(device_for(d)).get("20"):
                    still_on.append(d)
            except Exception:
                _mark_failed(d["id"], 4.0)
        if not still_on:
            return
        log.info("extinction non prise (essai %d), on insiste", attempt + 1)
        remaining = still_on


def play(dev_cfg: dict, effect: dict) -> None:
    name = dev_cfg.get("name") or dev_cfg.get("ip") or dev_cfg["id"]
    if not dev_cfg.get("ip"):
        log.warning("%s : pas d'IP connue, ignoree", name)
        return
    dev_id = dev_cfg["id"]
    with _dev_lock:
        _in_effect.add(dev_id)
    try:
        started = time.time()
        dev = device_for(dev_cfg)
        target = effect.get("rgb", [40, 110, 255])
        peak = int(effect.get("brightness", 70)) / 100.0
        duration = int(effect.get("duration_ms", 2600))
        kind = effect.get("kind", "pulse")

        on = {"20": True, "21": "colour", "24": hex_colour(target, peak)}
        hue, sat = hsv_of(target)

        if kind == "flash":
            for _ in range(max(1, duration // 350)):
                dev.set_multiple_values(on)
                time.sleep(0.16)
                dev.set_multiple_values({"20": False})
                time.sleep(0.16)
        elif kind == "breathe":
            # respiration longue : montee, plateau, retour, sur une seule courbe
            up = max(400, int(duration * 0.45))
            down = max(400, int(duration * 0.45))
            glide([dev_cfg], (hue, sat, 0.0), (hue, sat, peak), up)
            glide([dev_cfg], (hue, sat, peak), (hue, sat, peak * 0.85),
                  max(100, duration - up - down))
            glide([dev_cfg], (hue, sat, peak * 0.85), (hue, sat, 0.0), down)
        elif kind == "breath":
            # respiration courte : attaque douce, maintien, retour doux
            attack = int(effect.get("attack_ms", 220))
            hold = int(effect.get("hold_ms", 250))
            release = int(effect.get("release_ms", 450))
            glide([dev_cfg], (hue, sat, 0.0), (hue, sat, peak), attack)
            time.sleep(hold / 1000.0)
            glide([dev_cfg], (hue, sat, peak), (hue, sat, 0.0), release)
        else:  # pulse : tout de suite au maximum, puis retour a l'etat d'avant
            dev.set_multiple_values(on)
            time.sleep(duration / 1000.0)

        # un effet est un signal : il finit toujours lampe eteinte, jamais sur la
        # couleur du signal ni sur l'etat d'avant.
        fade_out([dev_cfg], 300)
        _states.setdefault(dev_id, {}).update({"20": False})
        schedule_verify([dev_cfg])

        log.info("%s : effet '%s' en %d ms", name, kind, int((time.time() - started) * 1000))
    except Exception as exc:
        log.error("%s : echec (%s)", name, exc)
        _devices.pop(dev_id, None)
    finally:
        with _dev_lock:
            _in_effect.discard(dev_id)


def run_effect(event: str) -> None:
    if _shutting_down.is_set():
        return
    cfg = load_config()
    if _runner["name"]:
        log.info("evenement '%s' ignore (scenario en cours)", event)
        return
    cooldown = cfg.get("cooldown_ms", 1500) / 1000.0
    with lock:
        now = time.time()
        if now - last_run.get(event, 0.0) < cooldown:
            log.info("evenement '%s' ignore (cooldown)", event)
            return
        last_run[event] = now

    effect = cfg.get("effects", {}).get(event) or cfg.get("effects", {}).get("success")
    if not effect:
        log.warning("aucun effet configure pour '%s'", event)
        return

    targets = [d for d in devices(cfg) if d.get("signals") is True]
    if not targets:
        log.warning("aucune lampe avec une cle locale — renseigne devices.json")
        return

    # deux effets simultanes sur la meme lampe se battent pour la restauration
    # finale : le dernier ecrit gagne et la lampe peut rester allumee.
    if not _effect_lock.acquire(blocking=False):
        log.info("evenement '%s' ignore (effet en cours)", event)
        return
    try:
        threads = [threading.Thread(target=play, args=(d, effect), daemon=True) for d in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        _effect_lock.release()


# --------------------------------------------------------------------------- arret propre

_shutdown_reset_lock = threading.Lock()
_shutdown_reset_launched = False
_shutdown_reset_thread: threading.Thread | None = None


def reset_lights_clean(reason: str = "arret") -> int:
    """Remet toutes les lampes en blanc neutre et eteint (sans couleur memorisee).

    Appelee a l'arret du PC ou du service. Alexa repart ainsi d'un etat propre
    au lieu de rallumer les ampoules dans la derniere couleur d'un scenario.
    """
    started = time.time()
    try:
        cfg = load_config()
    except Exception as exc:
        log.warning("remise a blanc impossible : config illisible (%s)", type(exc).__name__)
        return 0
    targets = [d for d in devices(cfg) if d.get("ip")]
    if not targets:
        return 0

    # un scenario ou un effet en cours pourrait ecrire une couleur apres notre remise a blanc
    try:
        running = _runner.get("thread")
        if running and running.is_alive():
            event = _runner.get("stop")
            if event is not None:
                setattr(event, "fast", True)
                event.set()
            running.join(timeout=0.5)
    except Exception:
        pass
    if _shutting_down.is_set():
        effect_deadline = time.time() + 0.45
        while _in_effect and time.time() < effect_deadline:
            time.sleep(0.03)

    results: dict[str, bool] = {}

    def one(d: dict) -> None:
        dev = None
        try:
            # connexion dediee et parallèle : ne depend pas des verrous du service
            dev = connect(d)
            response = dev.set_multiple_values(dict(CLEAN_WHITE_PAYLOAD))
            if isinstance(response, dict) and response.get("Err"):
                raise RuntimeError(str(response.get("Err")))
            results[d["id"]] = True
        except Exception as exc:
            results[d["id"]] = False
            log.warning("%s : remise a blanc impossible (%s)", d.get("name"), type(exc).__name__)
        finally:
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass

    threads = [threading.Thread(target=one, args=(d,), daemon=True, name="cleanup-light")
               for d in targets]
    for thread in threads:
        thread.start()
    deadline = time.time() + 1.5
    for thread in threads:
        thread.join(max(0.0, deadline - time.time()))

    ok_count = 0
    for d in targets:
        if results.get(d["id"]):
            ok_count += 1
            _states.setdefault(d["id"], {}).update(CLEAN_WHITE_PAYLOAD)
            _active_modes.pop(d["id"], None)
            _verify.pop(d["id"], None)
            _clear_failed(d["id"])
    log.info("lampes remises en blanc propre (%s : %d/%d) en %d ms",
             reason, ok_count, len(targets), int((time.time() - started) * 1000))
    return ok_count


def _cleanup_for_shutdown(reason: str = "arret", wait: bool = False) -> None:
    """Lance une seule fois la remise a blanc, et attend si demande (arret systeme)."""
    global _shutdown_reset_launched, _shutdown_reset_thread
    _shutting_down.set()
    with _shutdown_reset_lock:
        if not _shutdown_reset_launched:
            _shutdown_reset_launched = True
            thread = threading.Thread(target=reset_lights_clean, args=(reason,),
                                      name="cleanup-lights", daemon=True)
            _shutdown_reset_thread = thread
            thread.start()
        thread = _shutdown_reset_thread
    if wait and thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.9)


def _start_shutdown_watcher(on_shutdown) -> threading.Thread | None:
    """Windows : petite fenetre invisible pour recevoir l'arret du PC (WM_QUERYENDSESSION).

    pythonw n'a pas de console : sans fenetre, le processus serait tue sans
    pouvoir remettre les lampes en blanc. La fenetre ne s'affiche jamais.
    """
    if sys.platform != "win32":
        return None

    def worker() -> None:
        try:
            import ctypes
            from ctypes import wintypes
        except Exception:
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            LRESULT = ctypes.c_ssize_t
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                         wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HANDLE),
                    ("hIcon", wintypes.HANDLE),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HANDLE),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HANDLE),
                ]

            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HANDLE
            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = ctypes.c_ushort
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HANDLE, ctypes.c_void_p,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                              wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = LRESULT
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                           wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = ctypes.c_int
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.restype = LRESULT
            user32.PostQuitMessage.argtypes = [ctypes.c_int]

            WM_QUERYENDSESSION = 0x0011
            WM_ENDSESSION = 0x0016
            WM_DESTROY = 0x0002

            @WNDPROC
            def wndproc(hwnd, msg, wparam, lparam):
                try:
                    if msg == WM_QUERYENDSESSION:
                        # reponse immediate : l'arret n'est pas encore confirme
                        return 1
                    if msg == WM_ENDSESSION:
                        if wparam:  # la session se termine vraiment (pas annulee)
                            on_shutdown("arret du PC", True)
                        return 0
                    if msg == WM_DESTROY:
                        user32.PostQuitMessage(0)
                        return 0
                except Exception:
                    return 1 if msg == WM_QUERYENDSESSION else 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            hinstance = kernel32.GetModuleHandleW(None)
            class_name = "RoomLightsShutdownWatch"
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = wndproc
            wc.hInstance = hinstance
            wc.lpszClassName = class_name
            atom = user32.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != 1410:  # deja enregistree
                log.warning("veille d'arret : enregistrement fenetre impossible (%s)",
                            ctypes.get_last_error())
                return
            hwnd = user32.CreateWindowExW(0, class_name, "room-lights shutdown", 0,
                                          0, 0, 0, 0, None, None, hinstance, None)
            if not hwnd:
                log.warning("veille d'arret : fenetre invisible indisponible (%s)",
                            ctypes.get_last_error())
                return
            log.info("veille d'arret Windows active (remise a blanc a l'extinction)")
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            log.warning("veille d'arret indisponible (%s)", type(exc).__name__)

    thread = threading.Thread(target=worker, name="shutdown-watch", daemon=True)
    thread.start()
    return thread


# --------------------------------------------------------------------------- scenarios

SCENARIOS_PATH = BASE / "scenarios.json"
WEB_DIR = BASE / "web"

_runner: dict = {"name": None, "stop": threading.Event(), "thread": None}


def _wait_scenario_stop(timeout: float = 12.0) -> bool:
    """Demande l'arret du scenario courant et attend qu'il rende la main.

    Le drapeau 'fast' indique au scenario de ne pas jouer sa fin (fondu + relecture)
    quand une commande manuelle ou un autre scenario prend la main : la reponse
    est ainsi quasi immediate.
    """
    thread = _runner.get("thread")
    if thread and thread.is_alive():
        event = _runner.get("stop")
        if event is not None:
            setattr(event, "fast", True)
            event.set()
        thread.join(timeout)
        if thread.is_alive():
            return False
    return True


@contextmanager
def _manual_control(timeout: float = 10.0, stop_timeout: float = 12.0):
    """Reserve les lampes pour une commande manuelle (bouton, mode, longueur).

    Arrete le scenario en cours, attend la fin d'un effet, puis empeche toute
    autre ecriture (scenario, effet, autre clic) jusqu'a la sortie du bloc.
    Evite que deux commandes ecrivent sur les memes lampes en meme temps.
    """
    if not _control_lock.acquire(timeout=timeout):
        yield False, "une commande est deja en cours, reessaie"
        return
    got_effect = False
    try:
        if not _wait_scenario_stop(stop_timeout):
            yield False, "le scenario en cours ne s'arrete pas, reessaie"
            return
        if not _effect_lock.acquire(timeout=4.0):
            yield False, "un effet est en cours, reessaie"
            return
        got_effect = True
        yield True, ""
    finally:
        if got_effect:
            _effect_lock.release()
        _control_lock.release()


def _mark_busy(targets: list[dict]) -> None:
    with _dev_lock:
        _in_effect.update(d["id"] for d in targets)


def _unmark_busy(targets: list[dict]) -> None:
    with _dev_lock:
        _in_effect.difference_update(d["id"] for d in targets)


def load_scenarios() -> list[dict]:
    try:
        data = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8-sig"))
        return data.get("scenarios", [])
    except Exception as exc:
        log.warning("scenarios illisibles : %s", exc)
        return []


def save_scenarios(items: list[dict]) -> None:
    SCENARIOS_PATH.write_text(
        json.dumps({"scenarios": items}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def find_scenario(name: str) -> dict | None:
    for item in load_scenarios():
        if item.get("name") == name:
            return item
    return None


def hex_to_rgb(value: str) -> list[int] | None:
    """DP 24 (HHHHSSSSVVVV) vers une couleur saturée, pour l'affichage."""
    try:
        hue = int(value[0:4], 16) / 360.0
        sat = int(value[4:8], 16) / 1000.0
    except (ValueError, TypeError):
        return None
    r, g, b = colorsys.hsv_to_rgb(hue, sat, 1.0)
    return [round(r * 255), round(g * 255), round(b * 255)]


def level_of(state: dict) -> int:
    value = state.get("24")
    try:
        return round(int(value[8:12], 16) / 10)
    except (ValueError, TypeError, IndexError):
        return 100


def state_view(dev_cfg: dict) -> dict:
    state = _states.get(dev_cfg["id"]) or {}
    hex24 = state.get("24")
    rgb = hex_to_rgb(hex24) if isinstance(hex24, str) and len(hex24) == 12 else None
    pixels_total = state.get("47") or state.get("53")
    pixels_active = state.get("53")
    return {
        "id": dev_cfg["id"],
        "name": dev_cfg.get("name") or dev_cfg["id"],
        "ip": dev_cfg.get("ip") or "",
        "online": bool(dev_cfg.get("ip")) and bool(state) and not _is_failed(dev_cfg["id"]),
        "on": bool(state.get("20")),
        "mode": state.get("21"),
        "rgb": rgb,
        "brightness": level_of(state),
        "pixels_total": int(pixels_total) if pixels_total is not None else None,
        "pixels_active": int(pixels_active) if pixels_active is not None else None,
        "supports_pixels": bool(pixels_total and pixels_active is not None),
        "scene_ready": bool(dev_cfg.get("scene_dp")),
        "mode_name": _active_modes.get(dev_cfg["id"]),
    }


def fan_out(fn, targets: list[dict]) -> None:
    threads = [threading.Thread(target=fn, args=(d,), daemon=True) for d in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def write_all(targets: list[dict], rgb: list[int], level: float, on: bool = True) -> None:
    payload = (
        {"20": True, "21": "colour", "24": hex_colour(rgb, level)} if on else {"20": False}
    )
    write_payload(targets, payload)


def apply_set(ids: list[str] | None, on: bool | None, rgb: list[int] | None,
              brightness: int | None) -> dict:
    with _manual_control() as (ok, error):
        if not ok:
            return {"ok": False, "error": error}
        cfg = load_config()
        targets = [d for d in devices(cfg) if d.get("ip") and (not ids or d["id"] in ids)]
        if not targets:
            return {"ok": False, "error": "aucune lampe joignable"}
        _mark_busy(targets)
        if on is not False:
            for d in targets:
                _verify.pop(d["id"], None)
        try:
            if on is False:
                # extinction immediate : une seule ecriture, le garde-fou verifie ensuite
                write_payload(targets, {"20": False})
                schedule_verify(targets)
                return {"ok": True, "applied": len(targets)}

            def one(d):
                if _is_failed(d["id"]):
                    return
                state = _states.get(d["id"]) or {}
                use_rgb = rgb or hex_to_rgb(state.get("24") or "") or [255, 255, 255]
                level = (brightness if brightness is not None else level_of(state)) / 100.0
                level = max(0.02, min(1.0, level))
                try:
                    response = device_for(d).set_multiple_values(
                        {"20": True, "21": "colour", "24": hex_colour(use_rgb, level)}
                    )
                    if isinstance(response, dict) and response.get("Err"):
                        raise RuntimeError(str(response.get("Err")))
                    _clear_failed(d["id"])
                    _states.setdefault(d["id"], {}).update(
                        {"20": True, "21": "colour", "24": hex_colour(use_rgb, level)})
                    _active_modes.pop(d["id"], None)
                    _verify.pop(d["id"], None)
                except Exception as exc:
                    log.warning("%s : ecriture impossible (%s)", d.get("name"), type(exc).__name__)
                    _mark_failed(d["id"], 4.0)

            fan_out(one, targets)
            return {"ok": True, "applied": len(targets)}
        finally:
            _unmark_busy(targets)


def load_modes() -> list[dict]:
    try:
        data = json.loads(MODES_PATH.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log.warning("modes illisibles : %s", exc)
        return []
    modes = data.get("modes", []) if isinstance(data, dict) else data
    return [m for m in modes if isinstance(m, dict) and m.get("name") and m.get("value")]


def mode_payload(dev_cfg: dict, mode: dict) -> dict | None:
    """Construit la commande selon le protocole de la bande.

    DP 51 : presets dreamlight (lit papa). DP 102 : scene animee RGBIC (bureau).
    """
    dp = str(dev_cfg.get("scene_dp") or "")
    value = {"51": mode.get("value"), "102": mode.get("dp102")}.get(dp)
    if not value:
        return None
    return {"20": True, "21": "scene", dp: value}


def apply_mode(name: str, ids: list[str] | None = None) -> dict:
    """Choisit un mode natif sur toutes les bandes compatibles (bureau + lit)."""
    mode = next((m for m in load_modes() if m.get("name") == name), None)
    if not mode:
        return {"ok": False, "error": "mode inconnu"}
    with _manual_control() as (ok, error):
        if not ok:
            return {"ok": False, "error": error}
        cfg = load_config()
        targets = [
            d for d in devices(cfg)
            if d.get("ip") and d.get("scene_dp") and (not ids or d["id"] in ids)
        ]
        if not targets:
            return {"ok": False, "error": "aucune bande compatible"}

        errors = 0
        _mark_busy(targets)
        try:
            def one(d):
                nonlocal errors
                if _is_failed(d["id"]):
                    errors += 1
                    return
                payload = mode_payload(d, mode)
                if not payload:
                    errors += 1
                    log.warning("%s : pas de scene pour ce protocole", d.get("name"))
                    return
                try:
                    response = device_for(d).set_multiple_values(payload)
                    if isinstance(response, dict) and response.get("Err"):
                        raise RuntimeError(str(response.get("Err")))
                    _clear_failed(d["id"])
                    _states.setdefault(d["id"], {}).update({"20": True, "21": "scene"})
                    _active_modes[d["id"]] = mode["name"]
                    _verify.pop(d["id"], None)
                except Exception as exc:
                    errors += 1
                    _mark_failed(d["id"], 4.0)
                    log.warning("%s : mode impossible (%s)", d.get("name"), type(exc).__name__)

            fan_out(one, targets)
        finally:
            _unmark_busy(targets)
        if errors == len(targets):
            return {"ok": False, "error": "ecriture impossible"}
        log.info("mode '%s' applique sur %d bande(s)", mode["name"], len(targets) - errors)
        return {"ok": True, "mode": mode["name"], "applied": len(targets) - errors}


def apply_tailor(dev_id: str, pixels) -> dict:
    """Regle la longueur active de la bande (DP 53, lightpixel_number_set)."""
    cfg = load_config()
    dev_cfg = next((d for d in devices(cfg) if d["id"] == dev_id), None)
    if not dev_cfg or not dev_cfg.get("ip"):
        return {"ok": False, "error": "lampe inconnue"}
    try:
        wanted = int(pixels)
    except (TypeError, ValueError):
        return {"ok": False, "error": "nombre invalide"}

    with _manual_control() as (ok, error):
        if not ok:
            return {"ok": False, "error": error}
        _mark_busy([dev_cfg])
        try:
            did = dev_cfg["id"]
            cached = _states.get(did) or {}
            total = int(cached.get("47") or cached.get("53") or 0)
            dev = device_for(dev_cfg)
            if total <= 0:
                try:
                    raw_status = dev.status()
                    before = raw_status.get("dps") if isinstance(raw_status, dict) else None
                    if not isinstance(before, dict):
                        raise ValueError("reponse invalide")
                except Exception as exc:
                    _mark_failed(did, 4.0)
                    return {"ok": False, "error": f"lampe injoignable ({type(exc).__name__})"}
                _clear_failed(did)
                fresh = {k: before.get(k) for k in ("20", "21", "24", "46", "47", "53")
                         if before.get(k) is not None}
                cached = _states.setdefault(did, {})
                cached.update(fresh)
                total = int(before.get("47") or before.get("53") or 0)
            if total <= 0:
                return {"ok": False, "error": "cette bande ne gere pas la longueur"}
            _verify.pop(did, None)
            _states.setdefault(did, {}).update({"47": total})
            wanted = max(1, min(total, wanted))

            if cached.get("20") is not True:
                raw = cached.get("24")
                if isinstance(raw, str) and len(raw) == 12:
                    try:
                        hue = int(raw[0:4], 16) / 360.0
                        sat = int(raw[4:8], 16) / 1000.0
                    except ValueError:
                        hue, sat = 0.0, 0.0
                else:
                    hue, sat = 0.0, 0.0
                # la bande ignore DP 53 quand elle est eteinte : on la rallume doucement
                payload = {"20": True, "21": "colour", "24": hex_hsv(hue, sat, 0.30)}
                try:
                    response = dev.set_multiple_values(payload)
                    if isinstance(response, dict) and response.get("Err"):
                        raise RuntimeError(str(response.get("Err")))
                    _clear_failed(did)
                    _states.setdefault(did, {}).update(payload)
                    _active_modes.pop(did, None)
                    time.sleep(0.16)
                except Exception as exc:
                    _mark_failed(did, 4.0)
                    return {"ok": False, "error": f"allumage impossible ({type(exc).__name__})"}

            accepted = False
            reached = None
            for _ in range(2):
                try:
                    response = dev.set_value("53", wanted)
                except Exception:
                    response = None
                if isinstance(response, dict) and response.get("Err"):
                    response = None
                if response is not None:
                    accepted = True
                    if isinstance(response, dict):
                        reached = (response.get("dps") or {}).get("53")
                    break
                time.sleep(0.12)
            if reached is None and accepted:
                reached = wanted
            if not accepted and reached != wanted:
                _mark_failed(did, 4.0)
                return {"ok": False, "error": "reglage refuse par la bande"}
            _clear_failed(did)
            _states.setdefault(did, {}).update({"20": True, "47": total, "53": int(reached)})
            log.info("%s : longueur active %s / %s", dev_cfg.get("name"), reached, total)
            return {"ok": True, "pixels": int(reached), "total": total, "on": True}
        finally:
            _unmark_busy([dev_cfg])


def stop_scenario() -> None:
    _runner["stop"].set()


def _play_steps(scenario: dict, targets: list[dict], stop: threading.Event) -> None:
    hue, sat, level = 0.0, 0.0, 0.0
    repeat = max(1, int(scenario.get("repeat", 1)))
    steps = scenario.get("steps") or []
    for _ in range(repeat):
        for step in steps:
            if stop.is_set():
                return
            ms = max(60, int(step.get("ms", 250)))

            if step.get("on") is False:
                if step.get("snap"):
                    write_all(targets, [255, 255, 255], 0, on=False)
                else:
                    glide(targets, (hue, sat, max(level, 0.02)), (hue, sat, 0.0),
                          min(ms, 600), stop)
                    write_all(targets, [255, 255, 255], 0, on=False)
                level = 0.0
                continue

            rgb = step.get("rgb") or [255, 255, 255]
            if step.get("random"):
                r, g, b = colorsys.hsv_to_rgb(random.random(), 1.0, 1.0)
                rgb = [round(r * 255), round(g * 255), round(b * 255)]
            target_level = max(0.0, min(1.0, float(step.get("brightness", 100)) / 100.0))
            target_hue, target_sat = hsv_of(rgb)

            if step.get("snap"):
                write_all(targets, rgb, max(0.02, target_level))
                time.sleep(ms / 1000.0)
            else:
                start_level = max(0.02, level) if level > 0.02 else 0.02
                # depuis l'extinction, on ne fait pas tourner la teinte inutilement
                start_hue, start_sat = (hue, sat) if level > 0.02 else (target_hue, target_sat)
                glide(
                    targets,
                    (start_hue, start_sat, start_level),
                    (target_hue, target_sat, max(0.02, target_level)),
                    ms,
                    stop,
                )

            hue, sat, level = target_hue, target_sat, target_level


def apply_end(scenario: dict, targets: list[dict], previous: dict) -> None:
    """Fin de scenario : eteint par defaut, ou garde / restaure selon le scenario."""
    mode = scenario.get("end") or ("restore" if scenario.get("restore") else "off")
    if mode == "keep":
        return
    if mode == "restore":
        for d in targets:
            try:
                restore(device_for(d), previous.get(d["id"]) or {})
            except Exception:
                pass
        return
    fade_out(targets)
    schedule_verify(targets)


def run_scenario(name: str) -> tuple[bool, str]:
    scenario = find_scenario(name)
    if not scenario:
        return False, "scenario inconnu"

    if not _control_lock.acquire(timeout=10.0):
        return False, "une commande est en cours, reessaie"
    effect_locked = False
    try:
        if not _wait_scenario_stop(12.0):
            return False, "le scenario precedent ne s'arrete pas, reessaie"
        if not _effect_lock.acquire(timeout=4.0):
            return False, "un effet est en cours, reessaie"
        effect_locked = True

        cfg = load_config()
        wanted = scenario.get("devices") or []
        targets = [
            d for d in devices(cfg)
            if d.get("ip") and not _is_failed(d["id"]) and (not wanted or d["id"] in wanted)
        ]
        if not targets:
            return False, "aucune lampe joignable"

        previous = {d["id"]: dict(_states.get(d["id"]) or {}) for d in targets}
        for d in targets:
            _verify.pop(d["id"], None)
        stop = threading.Event()
        _runner["stop"] = stop
        _runner["name"] = name
        _mark_busy(targets)

        def body() -> None:
            fast = False
            try:
                _play_steps(scenario, targets, stop)
            except Exception as exc:
                log.error("scenario '%s' : %s", name, exc)
            finally:
                fast = bool(getattr(stop, "fast", False))
                try:
                    if not fast:
                        apply_end(scenario, targets, previous)
                finally:
                    # pas de relecture bloquante ici : nos ecritures ont deja mis
                    # l'etat en cache et une reponse retardee pourrait ecraser
                    # l'extinction qui vient d'etre envoyee.
                    _unmark_busy(targets)
                    _runner["name"] = None
                    _runner["thread"] = None
                    _effect_lock.release()
                    log.info("scenario '%s' termine", name)

        thread = threading.Thread(target=body, daemon=True)
        _runner["thread"] = thread
        thread.start()
        effect_locked = False  # le thread du scenario libere le verrou a la fin
        log.info("scenario '%s' lance sur %d lampe(s)", name, len(targets))
        return True, name
    finally:
        if effect_locked:
            _effect_lock.release()
        _control_lock.release()


# --------------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "room-lights"

    # -- helpers ---------------------------------------------------------
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _page(self) -> None:
        try:
            html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        except OSError:
            self.send_error(404, "interface absente")
            return
        data = html.encode()
        self.send_response(200)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # -- GET -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"

        if path in ("/", "/index.html"):
            return self._page()

        if path == "/health":
            cfg = load_config()
            return self._json({
                "ok": True,
                "devices": [
                    {"name": d.get("name"), "ip": d.get("ip"), "configured": bool(d.get("key"))}
                    for d in cfg.get("devices", [])
                ],
            })

        if path == "/api/state":
            cfg = load_config()
            return self._json({
                "running": _runner["name"],
                "devices": [state_view(d) for d in devices(cfg)],
                "scenarios": [s.get("name") for s in load_scenarios()],
                "port": cfg.get("port", 8799),
            })

        if path == "/api/scenarios":
            return self._json({"scenarios": load_scenarios()})

        if path == "/api/modes":
            return self._json({"modes": [m["name"] for m in load_modes()]})

        self.send_error(404)

    # -- POST ------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"

        if path == "/event":
            payload = self._body()
            event = payload.get("event", "success")
            log.info("recu : %s", payload)
            threading.Thread(target=run_effect, args=(event,), daemon=True).start()
            return self._json({"ok": True}, 202)

        if path == "/api/set":
            payload = self._body()
            ids = payload.get("ids") or None
            rgb = payload.get("rgb")
            if rgb is not None:
                rgb = [int(max(0, min(255, c))) for c in rgb][:3]
            brightness = payload.get("brightness")
            return self._json(apply_set(ids, payload.get("on"), rgb, brightness))

        if path == "/api/run":
            name = self._body().get("name", "")
            ok, detail = run_scenario(name)
            return self._json({"ok": ok, "detail": detail}, 200 if ok else 400)

        if path == "/api/stop":
            stop_scenario()
            return self._json({"ok": True})

        if path == "/api/scenarios":
            scenario = self._body().get("scenario") or {}
            name = (scenario.get("name") or "").strip()
            if not name:
                return self._json({"ok": False, "error": "nom manquant"}, 400)
            items = load_scenarios()
            scenario["name"] = name
            scenario.pop("builtin", None)
            for i, item in enumerate(items):
                if item.get("name") == name:
                    items[i] = {**item, **scenario, "builtin": False}
                    break
            else:
                items.append({**scenario, "builtin": False})
            save_scenarios(items)
            return self._json({"ok": True, "name": name})

        if path == "/api/scenarios/delete":
            name = self._body().get("name", "")
            items = [s for s in load_scenarios() if s.get("name") != name]
            save_scenarios(items)
            return self._json({"ok": True})

        if path == "/api/mode":
            payload = self._body()
            return self._json(apply_mode(payload.get("name", ""), payload.get("ids") or None))

        if path == "/api/tailor":
            payload = self._body()
            return self._json(apply_tailor(payload.get("id", ""), payload.get("pixels")))

        self.send_error(404)

    def log_message(self, *args) -> None:  # silence le logger par defaut
        pass


# --------------------------------------------------------------------------- acces distant
# Petit serveur separe, uniquement sur 127.0.0.1 (expose par un tunnel sortant
# Cloudflare). Toutes les routes exigent un jeton long envoye en Bearer ; le
# serveur local 8799 et le plugin OpenCode ne changent pas.

def load_remote_config() -> dict | None:
    try:
        raw = json.loads(REMOTE_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning("acces distant : config illisible (%s)", type(exc).__name__)
        return None
    if not isinstance(raw, dict) or raw.get("enabled", True) is False:
        return None
    token = str(raw.get("token") or "")
    if len(token) < 32:
        log.warning("acces distant : jeton trop court, desactive")
        return None
    try:
        port = int(raw.get("port") or 8800)
    except (TypeError, ValueError):
        port = 8800
    host = str(raw.get("host") or "127.0.0.1").strip()
    if host not in ("127.0.0.1", "localhost"):
        host = "127.0.0.1"
    origin = str(raw.get("allowed_origin") or "https://louskyfly.github.io").strip().rstrip("/")
    return {"host": host, "port": port, "token": token, "allowed_origin": origin}


def remote_state() -> dict:
    cfg = load_config()
    devices_out = []
    for d in devices(cfg):
        view = state_view(d)
        view.pop("ip", None)
        devices_out.append(view)
    return {
        "running": _runner["name"],
        "devices": devices_out,
        "scenarios": [s.get("name") for s in load_scenarios()],
    }


class RemoteHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "room-lights-remote"

    def log_message(self, *args) -> None:  # aucun journal de requete (pas de jeton)
        pass

    # -- helpers ---------------------------------------------------------
    def _origin(self) -> str:
        return (self.headers.get("Origin") or "").strip().rstrip("/")

    def _origin_ok(self) -> bool:
        origin = self._origin()
        if not origin:
            return True
        allowed = str(getattr(self.server, "allowed_origin", "")).rstrip("/")
        return bool(allowed) and hmac.compare_digest(origin.lower(), allowed.lower())

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("cache-control", "no-store")
        self.send_header("x-content-type-options", "nosniff")
        origin = self._origin()
        if origin and self._origin_ok():
            self.send_header("access-control-allow-origin", origin)
            self.send_header("vary", "Origin")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            raise ValueError("longueur invalide")
        if length < 0 or length > 65536:
            raise ValueError("corps trop volumineux")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _guard(self) -> bool:
        if not self._origin_ok():
            self._json({"ok": False, "error": "origine refusee"}, 403)
            return False
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        expected = str(getattr(self.server, "token", ""))
        if not token or not expected or not hmac.compare_digest(token, expected):
            self._json({"ok": False, "error": "jeton requis"}, 401)
            return False
        return True

    # -- preflight CORS --------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._origin_ok():
            return self._json({"ok": False, "error": "origine refusee"}, 403)
        self.send_response(204)
        origin = self._origin()
        if origin:
            self.send_header("access-control-allow-origin", origin)
            self.send_header("vary", "Origin")
        self.send_header("access-control-allow-methods", "GET, POST, OPTIONS")
        self.send_header("access-control-allow-headers", "Authorization, Content-Type")
        self.send_header("access-control-max-age", "600")
        self.send_header("content-length", "0")
        self.end_headers()

    # -- GET -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            if not self._guard():
                return
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path == "/api/state":
                return self._json(remote_state())
            if path == "/api/scenarios":
                return self._json({"scenarios": load_scenarios()})
            if path == "/api/modes":
                return self._json({"modes": [m["name"] for m in load_modes()]})
            return self._json({"ok": False, "error": "route inconnue"}, 404)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("acces distant GET : %s", type(exc).__name__)
            return self._json({"ok": False, "error": "erreur interne"}, 500)

    # -- POST ------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        try:
            if not self._guard():
                return
            path = urlparse(self.path).path.rstrip("/") or "/"
            payload = self._body()
            if path == "/api/set":
                ids = payload.get("ids") or None
                rgb = payload.get("rgb")
                if rgb is not None:
                    try:
                        rgb = [int(max(0, min(255, c))) for c in rgb][:3]
                    except (TypeError, ValueError):
                        return self._json({"ok": False, "error": "couleur invalide"}, 400)
                    if len(rgb) != 3:
                        return self._json({"ok": False, "error": "couleur invalide"}, 400)
                brightness = payload.get("brightness")
                return self._json(apply_set(ids, payload.get("on"), rgb, brightness))
            if path == "/api/run":
                ok, detail = run_scenario(str(payload.get("name") or ""))
                return self._json({"ok": ok, "detail": detail}, 200 if ok else 400)
            if path == "/api/stop":
                stop_scenario()
                return self._json({"ok": True})
            if path == "/api/scenarios":
                scenario = payload.get("scenario") or {}
                if not isinstance(scenario, dict):
                    return self._json({"ok": False, "error": "scenario invalide"}, 400)
                name = (scenario.get("name") or "").strip()
                if not name:
                    return self._json({"ok": False, "error": "nom manquant"}, 400)
                items = load_scenarios()
                scenario["name"] = name
                scenario.pop("builtin", None)
                for i, item in enumerate(items):
                    if item.get("name") == name:
                        items[i] = {**item, **scenario, "builtin": False}
                        break
                else:
                    items.append({**scenario, "builtin": False})
                save_scenarios(items)
                return self._json({"ok": True, "name": name})
            if path == "/api/scenarios/delete":
                name = str(payload.get("name") or "")
                items = [s for s in load_scenarios() if s.get("name") != name]
                save_scenarios(items)
                return self._json({"ok": True})
            if path == "/api/mode":
                return self._json(apply_mode(str(payload.get("name") or ""), payload.get("ids") or None))
            if path == "/api/tailor":
                return self._json(apply_tailor(str(payload.get("id") or ""), payload.get("pixels")))
            return self._json({"ok": False, "error": "route inconnue"}, 404)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("acces distant POST : %s", type(exc).__name__)
            return self._json({"ok": False, "error": "erreur interne"}, 500)


def start_remote_server() -> ThreadingHTTPServer | None:
    cfg = load_remote_config()
    if not cfg:
        return None
    try:
        server = ThreadingHTTPServer((cfg["host"], cfg["port"]), RemoteHandler)
    except Exception as exc:
        log.warning("acces distant indisponible sur %s:%s (%s)",
                    cfg["host"], cfg["port"], type(exc).__name__)
        return None
    server.token = cfg["token"]  # type: ignore[attr-defined]
    server.allowed_origin = cfg["allowed_origin"]  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True, name="remote-api").start()
    log.info("acces distant : http://%s:%d (jeton requis, origine %s)",
             cfg["host"], cfg["port"], cfg["allowed_origin"])
    return server


# --------------------------------------------------------------------------- cli

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", nargs="?", const="success", help="joue un effet puis quitte")
    parser.add_argument("--signal", help="joue l'effet nomme (success, failed, attention, ...)")
    parser.add_argument("--run", help="lance un scenario et attend la fin")
    parser.add_argument("--list", action="store_true", help="liste les scenarios")
    parser.add_argument("--devices", action="store_true", help="liste les lampes")
    parser.add_argument("--reset-white", action="store_true",
                        help="remet les lampes en blanc neutre et eteint, puis quitte")
    args = parser.parse_args()

    if args.reset_white:
        reset_lights_clean("manuel")
        return 0

    if args.list:
        for scenario in load_scenarios():
            steps = len(scenario.get("steps") or [])
            repeat = scenario.get("repeat", 1)
            print(f"{scenario.get('icon', ' ')} {scenario['name']:24} {steps} etape(s) x{repeat}")
        return 0

    if args.devices:
        cfg = load_config()
        for d in cfg.get("devices", []):
            state = "cle ok" if d.get("key") else "SANS CLE"
            print(f"{d.get('name','?'):28} {d['ip']:15} v{d.get('version')}  {state}")
        return 0

    if args.signal:
        run_effect(args.signal)
        return 0

    if args.run:
        ok, detail = run_scenario(args.run)
        if not ok:
            print(f"echec : {detail}")
            return 1
        print(f"scenario '{detail}' lance")
        if _runner["thread"]:
            _runner["thread"].join()
        print("termine")
        return 0

    if args.test:
        run_effect(args.test)
        return 0

    cfg = load_config()
    port = cfg.get("port", 8799)
    host = cfg.get("bind", "0.0.0.0")
    ready = len(devices(cfg))
    log.info("service sur http://%s:%d  (%d lampe(s) configuree(s))", host, port, ready)
    if not ready:
        log.warning("aucune cle locale : remplis devices.json (voir README)")
    threading.Thread(target=watch_states, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    start_bridge(run_effect)  # pont Muse (Supabase), en arriere-plan
    atexit.register(lambda: _cleanup_for_shutdown("arret du service", True))
    _start_shutdown_watcher(_cleanup_for_shutdown)
    start_remote_server()
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
