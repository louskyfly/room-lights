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
import colorsys
import json
import logging
import math
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "devices.json"
LOG_PATH = BASE / "room-lights.log"

lock = threading.Lock()
last_run: dict[str, float] = {}
_effect_lock = threading.Lock()  # un seul effet a la fois par lampe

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
    )
    dev.set_socketPersistent(True)
    dev.set_socketTimeout(4)
    return dev


def snapshot(dev) -> dict:
    """Etat d'avant, uniquement les datapoints qu'on va toucher."""
    try:
        dps = dev.status().get("dps", {})
    except Exception as exc:  # lampe hors ligne : pas grave, on n'aura rien a restaurer
        log.warning("snapshot impossible : %s", exc)
        return {}
    keep = {"20": dps.get("20"), "21": dps.get("21"), "22": dps.get("22"),
            "23": dps.get("23"), "24": dps.get("24")}
    return {k: v for k, v in keep.items() if v is not None}


def restore(dev, state: dict) -> None:
    if not state:
        return
    try:
        dev.set_multiple_values(state)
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


def schedule_verify(targets: list[dict], seconds: float = 25.0) -> None:
    deadline = time.time() + seconds
    for d in targets:
        _verify[d["id"]] = deadline


def watchdog(interval: float = 3.0) -> None:
    """Garde-fou : si une lampe est encore allumee apres la fin d'un effet, on l'eteint."""
    while True:
        time.sleep(interval)
        try:
            if _runner["name"] or _effect_lock.locked():
                continue
            now = time.time()
            cfg = load_config()
            for d in devices(cfg):
                deadline = _verify.get(d["id"])
                if not deadline:
                    continue
                if now > deadline:
                    _verify.pop(d["id"], None)
                    continue
                if not d.get("ip"):
                    continue
                try:
                    state = snapshot(device_for(d))
                except Exception:
                    _devices.pop(d["id"], None)
                    continue
                if state.get("20"):
                    log.info("garde-fou : %s encore allumee, extinction", d.get("name"))
                    fade_out([d], 400)
                    _states[d["id"]] = {"20": False}
                else:
                    _states[d["id"]] = state
                    _verify.pop(d["id"], None)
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
    state = snapshot(dev)
    if state:
        _states[dev_cfg["id"]] = state
    return state


def watch_states(interval: float = 25.0) -> None:
    """Suit l'etat reel des lampes pour pouvoir restaurer sans lire au dernier moment."""
    while True:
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
        try:
            device_for(d).set_multiple_values(payload)
            _states[d["id"]] = dict(payload)  # pour que l'interface suive en direct
        except Exception:
            _devices.pop(d["id"], None)

    fan_out(one, targets)


def glide(targets: list[dict], start: tuple[float, float, float],
          end: tuple[float, float, float], ms: int,
          stop: threading.Event | None = None) -> None:
    """Transition douce, cadencee sur l'horloge murale.

    Chaque ecriture Tuya prend 50-100 ms : on calcule l'image a afficher d'apres le
    temps ecoule, pas d'apres le nombre d'ecritures. Une ecriture lente decale donc
    d'une image au lieu de casser le rythme, ce qui evite l'effet saccade.
    """
    if ms <= 0:
        return
    h0, s0, l0 = start
    h1, s1, l1 = end
    dh = ((h1 - h0 + 0.5) % 1.0) - 0.5  # chemin le plus court sur la roue
    frames = max(3, min(16, round(ms / 70)))
    t0 = time.time()
    for i in range(1, frames + 1):
        if stop is not None and stop.is_set():
            return
        p = i / frames
        eased = 0.5 - 0.5 * math.cos(math.pi * p)  # depart et arrivee adoucis
        write_payload(targets, {
            "20": True, "21": "colour",
            "24": hex_hsv(h0 + dh * eased, s0 + (s1 - s0) * eased, l0 + (l1 - l0) * eased),
        })
        delay = t0 + (ms / 1000.0) * p - time.time()
        if delay > 0:
            time.sleep(delay)


def fade_out(targets: list[dict], ms: int = 520) -> None:
    """Extinction douce : chaque lampe part de sa propre couleur et baisse ensemble."""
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
        p = i / frames
        eased = 0.5 - 0.5 * math.cos(math.pi * p)

        def one(d, eased=eased):
            h, s, lv = starts[d["id"]]
            payload = {"20": True, "21": "colour", "24": hex_hsv(h, s, max(0.0, lv * (1 - eased)))}
            try:
                device_for(d).set_multiple_values(payload)
                _states[d["id"]] = dict(payload)
            except Exception:
                _devices.pop(d["id"], None)

        fan_out(one, targets)
        delay = t0 + (ms / 1000.0) * p - time.time()
        if delay > 0:
            time.sleep(delay)

    write_payload(targets, {"20": False})

    # une ecriture d'extinction peut se perdre : on relit et on insiste
    time.sleep(0.12)
    for d in targets:
        try:
            if snapshot(device_for(d)).get("20"):
                log.info("%s : extinction non prise, nouvelle tentative", d.get("name"))
                device_for(d).set_multiple_values({"20": False})
        except Exception:
            _devices.pop(d["id"], None)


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
        before = _states.get(dev_id) or snapshot(dev)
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
            glide([dev_cfg], (hue, sat, 0.02), (hue, sat, peak), up)
            glide([dev_cfg], (hue, sat, peak), (hue, sat, peak * 0.85),
                  max(100, duration - up - down))
            glide([dev_cfg], (hue, sat, peak * 0.85), (hue, sat, 0.02), down)
        elif kind == "breath":
            # respiration courte : attaque douce, maintien, retour doux
            attack = int(effect.get("attack_ms", 220))
            hold = int(effect.get("hold_ms", 250))
            release = int(effect.get("release_ms", 450))
            glide([dev_cfg], (hue, sat, 0.02), (hue, sat, peak), attack)
            time.sleep(hold / 1000.0)
            glide([dev_cfg], (hue, sat, peak), (hue, sat, 0.02), release)
        else:  # pulse : tout de suite au maximum, puis retour a l'etat d'avant
            dev.set_multiple_values(on)
            time.sleep(duration / 1000.0)

        restore(dev, before)
        _states[dev_id] = before

        # etat d'avant inconnu (premiere fois, lampe muette) : on eteint plutot que
        # de laisser la couleur de l'effet allumee
        if not before:
            dev.set_multiple_values({"20": False})
            _states[dev_id] = {"20": False}

        # si la lampe etait eteinte avant, on verifie qu'elle l'est bien redevenue
        if before.get("20") is False:
            after = snapshot(dev)
            if after.get("20"):
                log.warning("%s : extinction ratee, seconde tentative", name)
                time.sleep(0.15)
                restore(dev, before)
            schedule_verify([dev_cfg])

        log.info("%s : effet '%s' en %d ms", name, kind, int((time.time() - started) * 1000))
    except Exception as exc:
        log.error("%s : echec (%s)", name, exc)
        _devices.pop(dev_id, None)
    finally:
        with _dev_lock:
            _in_effect.discard(dev_id)


def run_effect(event: str) -> None:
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

    targets = devices(cfg)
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


# --------------------------------------------------------------------------- scenarios

SCENARIOS_PATH = BASE / "scenarios.json"
WEB_DIR = BASE / "web"

_runner: dict = {"name": None, "stop": threading.Event(), "thread": None}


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
    return {
        "id": dev_cfg["id"],
        "name": dev_cfg.get("name") or dev_cfg["id"],
        "ip": dev_cfg.get("ip") or "",
        "online": bool(dev_cfg.get("ip")) and bool(state),
        "on": bool(state.get("20")),
        "mode": state.get("21"),
        "rgb": rgb,
        "brightness": level_of(state),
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
    cfg = load_config()
    targets = [d for d in devices(cfg) if d.get("ip") and (not ids or d["id"] in ids)]
    if not targets:
        return {"ok": False, "error": "aucune lampe joignable"}

    if on is False:
        fade_out(targets, 380)
        schedule_verify(targets)
        return {"ok": True, "applied": len(targets)}

    def one(d):
        state = _states.get(d["id"]) or {}
        use_rgb = rgb or hex_to_rgb(state.get("24") or "") or [255, 255, 255]
        level = (brightness if brightness is not None else level_of(state)) / 100.0
        level = max(0.02, min(1.0, level))
        try:
            device_for(d).set_multiple_values(
                {"20": True, "21": "colour", "24": hex_colour(use_rgb, level)}
            )
            _states[d["id"]] = {"20": True, "21": "colour",
                                "24": hex_colour(use_rgb, level)}
        except Exception as exc:
            log.warning("%s : ecriture impossible (%s)", d.get("name"), exc)
            _devices.pop(d["id"], None)

    fan_out(one, targets)
    return {"ok": True, "applied": len(targets)}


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

    if _runner["thread"] and _runner["thread"].is_alive():
        stop_scenario()
        _runner["thread"].join(2)

    cfg = load_config()
    wanted = scenario.get("devices") or []
    targets = [
        d for d in devices(cfg)
        if d.get("ip") and (not wanted or d["id"] in wanted)
    ]
    if not targets:
        return False, "aucune lampe joignable"

    previous = {d["id"]: dict(_states.get(d["id"]) or {}) for d in targets}
    stop = threading.Event()
    _runner["stop"] = stop
    _runner["name"] = name

    # laisse finir un effet en cours avant de prendre la main
    if not _effect_lock.acquire(timeout=5):
        _runner["name"] = None
        return False, "effet en cours, reessaie dans un instant"

    with _dev_lock:
        _in_effect.update(d["id"] for d in targets)

    def body() -> None:
        try:
            _play_steps(scenario, targets, stop)
        except Exception as exc:
            log.error("scenario '%s' : %s", name, exc)
        finally:
            try:
                apply_end(scenario, targets, previous)
            finally:
                with _dev_lock:
                    _in_effect.difference_update(d["id"] for d in targets)
                for d in targets:
                    try:
                        refresh_state(d)
                    except Exception:
                        pass
                _runner["name"] = None
                _effect_lock.release()
                log.info("scenario '%s' termine", name)

    thread = threading.Thread(target=body, daemon=True)
    _runner["thread"] = thread
    thread.start()
    log.info("scenario '%s' lance sur %d lampe(s)", name, len(targets))
    return True, name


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

        self.send_error(404)

    def log_message(self, *args) -> None:  # silence le logger par defaut
        pass


# --------------------------------------------------------------------------- cli

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", nargs="?", const="success", help="joue un effet puis quitte")
    parser.add_argument("--signal", help="joue l'effet nomme (success, failed, attention, ...)")
    parser.add_argument("--run", help="lance un scenario et attend la fin")
    parser.add_argument("--list", action="store_true", help="liste les scenarios")
    parser.add_argument("--devices", action="store_true", help="liste les lampes")
    args = parser.parse_args()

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
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
