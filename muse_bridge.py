#!/usr/bin/env python3
"""Pont Muse (Supabase) : recupere les signaux et declenche les effets room-lights.

Muse n'est pas sur le reseau local : il depose ses signaux dans le projet
Supabase « lumen ». Ce module interroge en sortie HTTPS la fonction RPC
muse_light_pull toutes les 3 secondes, en arriere-plan, et rejoue les memes
effets que le plugin OpenCode (run_effect), sans dupliquer la logique des lampes.

La configuration (URL Supabase, cle anon publique, jeton local, dernier id vu)
vit uniquement dans muse_bridge.local.json (non versionne). Le jeton et la cle
ne sont jamais journalises ni affiches ; seul le pont sortant HTTPS est utilise.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import string
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "muse_bridge.local.json"

DEFAULT_SUPABASE_URL = "https://enoijmaglzqouvebunpv.supabase.co"
RPC_PATH = "/rest/v1/rpc/muse_light_pull"
POLL_INTERVAL_S = 3.0      # une interrogation toutes les 3 s
MIN_INTERVAL_S = 10.0      # au maximum un declenchement toutes les 10 s
MAX_AGE_S = 120.0          # un signal de plus de 2 minutes est ignore
RETRY_S = 15.0             # nouvel essai apres une erreur reseau
TOKEN_REFUSED_RETRY_S = 30.0
WARN_EVERY_S = 300.0       # au plus un avertissement d'erreur toutes les 5 min
REQUEST_TIMEOUT_S = 12.0

# Signaux attendus -> nom de l'effet existant (le meme que le plugin OpenCode).
SIGNAL_EVENTS = {
    "done": "success",    # prompt fini / tache terminee -> vert
    "need": "attention",  # besoin de lou -> orange
    "error": "failed",    # erreur -> rouge
}

log = logging.getLogger("room-lights.muse")


class _RpcError(Exception):
    """Erreur Supabase deja classee, sans aucun secret dans le message."""


def _new_token(size: int = 64) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(size))


def token_fingerprint(token: str) -> str:
    """Empreinte SHA-256 hexadecimale du jeton (seule valeur a transmettre)."""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_or_create_config(path: Path = CONFIG_PATH) -> dict:
    """Lit la config locale, ou la cree/migre sans jamais reutiliser l'ancien canal."""
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            raise RuntimeError("muse_bridge.local.json illisible") from None
        if not isinstance(data, dict):
            raise RuntimeError("muse_bridge.local.json invalide")
    else:
        data = {}

    changed = False
    token = data.get("token")
    if not isinstance(token, str) or len(token.strip()) < 40:
        data["token"] = _new_token()
        changed = True
    elif token != token.strip():
        data["token"] = token.strip()
        changed = True
    # L'ancien canal ntfy ne doit plus trainer dans le fichier local.
    if "channel" in data:
        data.pop("channel", None)
        changed = True

    url = data.get("supabase_url")
    if not isinstance(url, str) or not url.strip():
        data["supabase_url"] = DEFAULT_SUPABASE_URL
        changed = True
    elif url != url.strip().rstrip("/"):
        data["supabase_url"] = url.strip().rstrip("/")
        changed = True
    if not isinstance(data.get("supabase_anon_key"), str):
        data["supabase_anon_key"] = ""
        changed = True
    if not isinstance(data.get("enabled"), bool):
        data["enabled"] = True
        changed = True
    for key, default in (("poll_interval_s", POLL_INTERVAL_S),
                         ("min_interval_s", MIN_INTERVAL_S),
                         ("max_age_s", MAX_AGE_S)):
        value = data.get(key)
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = default
        if number <= 0:
            number = default
        if value != number:
            data[key] = number
            changed = True
    if "last_id" in data:
        last = data.get("last_id")
        if last is None:
            data.pop("last_id", None)
            changed = True
        else:
            try:
                number = int(last) if not isinstance(last, bool) else -1
            except (TypeError, ValueError):
                number = -1
            if number < 0:
                data.pop("last_id", None)
                changed = True
            elif number != last:
                data["last_id"] = number
                changed = True

    if changed:
        _atomic_write(path, data)
    return data


def _http_error_kind(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read(64 * 1024).decode("utf-8", "replace").lower()
    except Exception:
        body = ""
    if "jeton invalide" in body or "invalid token" in body:
        return "jeton refuse"
    if exc.code in (401, 403):
        return "acces refuse"
    if exc.code == 404:
        return "fonction muse_light_pull introuvable"
    return f"HTTP {exc.code}"


def _post_rpc(cfg: dict, since_id: int, timeout: float = REQUEST_TIMEOUT_S):
    """POST rpc/muse_light_pull ; ne laisse jamais fuiter jeton ou cle dans une erreur."""
    url = str(cfg.get("supabase_url") or DEFAULT_SUPABASE_URL).rstrip("/") + RPC_PATH
    key = str(cfg.get("supabase_anon_key") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not key:
        raise _RpcError("cle anon absente")
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "x-muse-light-token": token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body = json.dumps({"p_since_id": int(since_id)}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise _RpcError(_http_error_kind(exc)) from None
    except Exception as exc:  # reseau, DNS, timeout...
        raise _RpcError(f"reseau indisponible ({type(exc).__name__})") from None
    if not raw.strip():
        return []
    try:
        return json.loads(raw)
    except ValueError:
        raise _RpcError("reponse Supabase illisible") from None


def _rows_from_payload(payload) -> list[dict]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("events", "signals", "rows", "items", "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
            if isinstance(value, dict) and any(k in value for k in ("id", "signal_id", "event_id")):
                return [value]
        if any(k in payload for k in ("id", "signal_id", "event_id")):
            return [payload]
        message = str(payload.get("message") or payload.get("error") or "").lower()
        if "jeton invalide" in message or "invalid token" in message:
            raise _RpcError("jeton refuse")
        if payload.get("code") or payload.get("message") or payload.get("error"):
            raise _RpcError("reponse Supabase en erreur")
        return []
    raise _RpcError("reponse Supabase invalide")


def _row_id(row: dict) -> int | None:
    for key in ("id", "signal_id", "event_id", "row_id", "seq"):
        value = row.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            try:
                return int(float(value))
            except (TypeError, ValueError):
                continue
    return None


def _row_signal(row: dict) -> str | None:
    value = None
    for key in ("signal", "event", "kind", "type", "status", "message", "text",
                "body", "payload", "result", "value"):
        if key in row and row.get(key) is not None:
            value = row[key]
            break
    if isinstance(value, dict):
        for key in ("signal", "event", "kind", "type", "status", "message", "text"):
            if value.get(key) is not None:
                value = value[key]
                break
    if isinstance(value, str):
        text = value.strip().lower()
        if text in SIGNAL_EVENTS:
            return text
    return None


def _parse_timestamp(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000.0 if number > 1e11 else number
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        return number / 1000.0 if number > 1e11 else number
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    if len(iso) >= 3 and iso[-3] in "+-" and iso[-2:].isdigit():
        iso += ":00"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _row_timestamp(row: dict) -> float | None:
    for key in ("created_at", "inserted_at", "sent_at", "timestamp", "at", "ts", "time", "date"):
        if key in row and row.get(key) is not None:
            parsed = _parse_timestamp(row.get(key))
            if parsed is not None:
                return parsed
    return None


def _handle_rows(rows: list[dict], trigger, state: dict, now: float | None = None) -> None:
    """Memoire le premier etat sans rien declencher, puis traite les nouveaux signaux."""
    now = time.time() if now is None else now
    last_id = state.get("last_id")
    initialized = last_id is not None
    max_seen = last_id
    entries: list[tuple[int, dict]] = []
    for row in rows:
        rid = _row_id(row)
        if rid is None:
            continue
        if max_seen is None or rid > max_seen:
            max_seen = rid
        if initialized and (last_id is None or rid > last_id):
            entries.append((rid, row))
    entries.sort(key=lambda item: item[0])

    if not initialized:
        state["last_id"] = max_seen if max_seen is not None else 0
        state["dirty"] = True
        log.info("pont Muse : depart a l'id %s (anciens signaux ignores)", state["last_id"])
        return

    last_processed = last_id
    for rid, row in entries:
        if last_processed is not None and rid <= last_processed:
            continue
        last_processed = rid
        state["last_id"] = rid
        state["dirty"] = True
        signal = _row_signal(row)
        if signal is None:
            log.debug("pont Muse : signal #%s ignore (inconnu)", rid)
            continue
        event = SIGNAL_EVENTS[signal]
        sent_at = _row_timestamp(row)
        if sent_at is None:
            sent_at = now
        if now - sent_at > float(state.get("max_age_s", MAX_AGE_S)):
            log.info("pont Muse : signal #%s '%s' ignore (trop ancien)", rid, signal)
            continue
        with state["lock"]:
            if now - state.get("last", float("-inf")) < float(state.get("min_interval_s", MIN_INTERVAL_S)):
                log.info("pont Muse : signal #%s '%s' ignore (anti-spam)", rid, signal)
                continue
            state["last"] = now
        log.info("pont Muse : signal #%s '%s' recu -> effet '%s'", rid, signal, event)
        try:
            trigger(event)
        except Exception as exc:  # noqa: BLE001 — le pont doit continuer
            log.warning("pont Muse : declenchement impossible (%s)", type(exc).__name__)


def _save_last_id(path: Path, cfg: dict, state: dict) -> None:
    if not state.get("dirty"):
        return
    cfg["last_id"] = state.get("last_id")
    try:
        _atomic_write(path, cfg)
    except OSError as exc:
        log.warning("pont Muse : sauvegarde du dernier id impossible (%s)", type(exc).__name__)
        return
    state["dirty"] = False


def _poll_once(cfg: dict, trigger, state: dict, path: Path = CONFIG_PATH,
               now: float | None = None) -> None:
    since = state.get("last_id")
    since_arg = 0 if since is None else int(since)
    payload = _post_rpc(cfg, since_arg)
    rows = _rows_from_payload(payload)
    _handle_rows(rows, trigger, state, now=now)
    _save_last_id(path, cfg, state)


def _error_kind(exc: Exception) -> str:
    if isinstance(exc, _RpcError):
        return str(exc) or "erreur Supabase"
    if isinstance(exc, RuntimeError):
        return str(exc) or "reponse Supabase illisible"
    return type(exc).__name__


def poll_forever(cfg: dict, trigger, state: dict, path: Path = CONFIG_PATH,
                 stop: threading.Event | None = None) -> None:
    """Interroge Supabase en boucle ; les erreurs sont absorbees et reessayees."""
    poll_s = max(0.5, float(cfg.get("poll_interval_s", POLL_INTERVAL_S)))
    failing = False
    last_warn_at = 0.0
    last_warn_kind = ""
    while stop is None or not stop.is_set():
        started = time.monotonic()
        try:
            _poll_once(cfg, trigger, state, path)
        except Exception as exc:  # noqa: BLE001 — jamais de crash du serveur
            kind = _error_kind(exc)
            mono = time.monotonic()
            if not failing or kind != last_warn_kind or mono - last_warn_at >= WARN_EVERY_S:
                retry = TOKEN_REFUSED_RETRY_S if kind == "jeton refuse" else RETRY_S
                log.warning("pont Muse : Supabase indisponible (%s), nouvel essai dans %.0f s",
                            kind, retry)
                last_warn_at = mono
                last_warn_kind = kind
            failing = True
            delay = TOKEN_REFUSED_RETRY_S if kind == "jeton refuse" else RETRY_S
        else:
            if failing:
                log.info("pont Muse : connexion Supabase retablie")
                failing = False
                last_warn_kind = ""
                last_warn_at = 0.0
            delay = max(0.0, poll_s - (time.monotonic() - started))
        if stop is not None:
            if stop.wait(delay):
                return
        else:
            time.sleep(delay)


def start_bridge(trigger, path: Path = CONFIG_PATH,
                 stop: threading.Event | None = None) -> threading.Thread | None:
    """Charge la config locale et lance l'interrogation Supabase en arriere-plan."""
    try:
        cfg = load_or_create_config(path)
    except Exception as exc:
        log.error("pont Muse : configuration locale illisible (%s), pont desactive",
                  type(exc).__name__)
        return None
    if cfg.get("enabled", True) is False:
        log.info("pont Muse : desactive dans la configuration locale")
        return None

    last = cfg.get("last_id")
    last_id = int(last) if isinstance(last, int) and not isinstance(last, bool) else None
    state = {
        "last": float("-inf"),
        "last_id": last_id,
        "dirty": False,
        "lock": threading.Lock(),
        "min_interval_s": cfg.get("min_interval_s", MIN_INTERVAL_S),
        "max_age_s": cfg.get("max_age_s", MAX_AGE_S),
    }
    thread = threading.Thread(
        target=poll_forever,
        args=(cfg, trigger, state, path, stop),
        name="muse-bridge",
        daemon=True,
    )
    thread.start()
    log.info("pont Muse : demarre (Supabase, toutes les %.1f s)",
             float(cfg.get("poll_interval_s", POLL_INTERVAL_S)))
    return thread
