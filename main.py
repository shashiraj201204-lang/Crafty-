

from __future__ import annotations

import asyncio
import atexit
import collections
import concurrent.futures
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import requests
import urllib3
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from flask import Flask, jsonify, request, send_file
from flask import cli as flask_cli
from werkzeug.serving import WSGIRequestHandler

import importlib.util

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def _load_local_module(mod_name: str, filename: str):
    target = BASE_DIR / filename
    if not target.exists():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, str(target))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# Force fresh load of local config.py (fixes Chaquopy/XIRUSrunner stale sys.modules['config'])
config = _load_local_module("xirus_auto_config", "config.py")
if config is None:
    import types as _types
    config = _types.SimpleNamespace()

_DEFAULTS = {
    "APP_NAME": "XIRUS MODZ V6 AUTO",
    "APP_VERSION": "V6-AUTO",
    "BASE_DIR": BASE_DIR,
    "DATA_DIR": BASE_DIR / "data",
    "HOST": "0.0.0.0",
    "PORT": 8080,
    "AUTO_START_ON_BOOT": True,
    "ENDPOINT_LOGS": False,
    "GUEST_GEN_LOGS": True,
    "MATCH_LOGS": True,
    "DEBUG": False,
    "TIMEZONE_LABEL": "IST",
    "TIMEZONE_OFFSET_SECONDS": 5 * 3600 + 30 * 60,
    "GUEST_GEN_ENABLED": True,
    "REGION": "IND",
    "NAME_PREFIX": "XIRUS",
    "GUEST_GEN_WORKERS": 6,
    "MAX_REMAIN_BUFFER": 10,
    "PROXY_PREFETCH_CHECK": 1500,
    "SLOT_IDS": ["SLOT #01", "SLOT #02"],
    "MAP_CODE": "70DD57F2984302D9B51FB60660C6EF96Q476",
    "MATCHES_PER_ID": 20,
    "MAX_LOGIN_RETRIES": 2,
    "MAX_CONSECUTIVE_MATCH_FAILS": 5,
    "WAIT_0E00_TIMEOUT": 45.0,
    "JOIN_TIMEOUT": 25.0,
    "IDLE_TIMEOUT": 15.0,
    "MAX_MATCH_DURATION": 45.0,
    "NEXT_MATCH_DELAY": 2.0,
    "SEND_LIKE_ON_END": True,
    "FOLLOW_TARGET_UID": 0,
    "TELEGRAM_ENABLED": False,
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_ADMIN_IDS": [],
}
for _k, _v in _DEFAULTS.items():
    if not hasattr(config, _k):
        setattr(config, _k, _v)
config.BASE_DIR = BASE_DIR
if not isinstance(getattr(config, "DATA_DIR", None), Path):
    config.DATA_DIR = BASE_DIR / "data"

# Reload local engine modules cleanly so Chaquopy never uses stale copies
for _m in ("RishuxImp", "RishuXMaJor", "udp_engine", "craftland", "gen"):
    _existing = sys.modules.get(_m)
    _existing_file = getattr(_existing, "__file__", "") or ""
    if _existing is not None and str(BASE_DIR) not in str(_existing_file):
        sys.modules.pop(_m, None)

import RishuxImp
import RishuXMaJor as R
import udp_engine as U
import craftland as C
import gen as G
from RishuxImp import TCP_HEARTBEAT_INTERVAL

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Apply protocol verbosity from config.DEBUG
R.QUIET_PROTOCOL_LOGS = not config.DEBUG

# Silence Flask/Werkzeug endpoint logs when config.ENDPOINT_LOGS is False
if not config.ENDPOINT_LOGS:
    flask_cli.show_server_banner = lambda *args, **kwargs: None
    wz_log = logging.getLogger("werkzeug")
    wz_log.disabled = True
    wz_log.setLevel(logging.CRITICAL)


class SilentRequestHandler(WSGIRequestHandler):
    """Completely suppresses HTTP endpoint access logs when ENDPOINT_LOGS=False."""

    def log_message(self, format: str, *args: Any) -> None:
        if config.ENDPOINT_LOGS:
            super().log_message(format, *args)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        if config.ENDPOINT_LOGS:
            super().log_request(code, size)


# ===========================================================================
# HELPERS: TIME, ATOMIC JSON, LIKE / FOLLOW
# ===========================================================================
LIKE_URL = "https://client.ind.freefiremobile.com/SendWorkshopLike"
LIKE_BODY_HEX = "336d055f7de035974584ef2c24ee6b9ac4dfba46ffb3add7e688b0bd09ed3436"
FOLLOW_URL = "https://client.ind.freefiremobile.com/Follow"
FF_AES_KEY = bytes([89, 103, 38, 116, 99, 37, 68, 69, 117, 104, 54, 37, 90, 99, 94, 56])
FF_AES_IV = bytes([54, 111, 121, 90, 68, 114, 50, 50, 69, 51, 121, 99, 104, 106, 77, 37])


def now_ist() -> str:
    tz = timezone(timedelta(seconds=config.TIMEZONE_OFFSET_SECONDS))
    return datetime.now(tz).strftime("%H:%M:%S")


def now_ist_full() -> str:
    tz = timezone(timedelta(seconds=config.TIMEZONE_OFFSET_SECONDS))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")


def _varint(val: int) -> bytes:
    out = bytearray()
    while val > 127:
        out.append((val & 127) | 128)
        val >>= 7
    out.append(val)
    return bytes(out)


def send_like_sync(jwt: str) -> Optional[int]:
    try:
        headers = {
            "Host": "client.ind.freefiremobile.com",
            "User-Agent": "UnityPlayer/2018.4.12f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
            "Accept": "*/*",
            "Accept-Encoding": "deflate, gzip",
            "X-GA-SV": str(int(time.time())),
            "Authorization": f"Bearer {jwt}",
            "X-GA": "v1 1",
            "ReleaseVersion": "OB55",
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Unity-Version": "2018.4.12f1",
            "Content-Length": "32",
        }
        r = requests.post(LIKE_URL, headers=headers, data=bytes.fromhex(LIKE_BODY_HEX), timeout=15, verify=False)
        return r.status_code
    except Exception:
        return None


def send_follow_sync(jwt: str, target_uid: int) -> Optional[int]:
    try:
        payload = _varint(8) + _varint(int(target_uid))
        data = AES.new(FF_AES_KEY, AES.MODE_CBC, FF_AES_IV).encrypt(pad(payload, AES.block_size))
        headers = {
            "User-Agent": "UnityPlayer/2022.3.47f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
            "X-GA": "v1 1",
            "ReleaseVersion": "OB54",
            "Content-Type": "application/octet-stream",
            "X-Unity-Version": "2022.3.47f1",
            "Authorization": f"Bearer {jwt}",
        }
        r = requests.post(FOLLOW_URL, headers=headers, data=data, timeout=15, verify=False)
        return r.status_code
    except Exception:
        return None


def send_telegram_batch(batch_no: int, accounts: List[Dict[str, Any]]) -> None:
    if not config.TELEGRAM_ENABLED or not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_ADMIN_IDS:
        return
    lines = [f"<b>XIRUS MODZ V6 — Batch #{batch_no} Completed ({len(accounts)} IDs)</b>"]
    for acc in accounts:
        lines.append(
            f"• UID: <code>{acc.get('uid')}</code> | Pass: <code>{acc.get('password')}</code> "
            f"| Matches: {acc.get('matches_done', 0)}/{acc.get('matches_target', config.MATCHES_PER_ID)}"
        )
    text = "\n".join(lines)
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    for admin_id in config.TELEGRAM_ADMIN_IDS:
        try:
            requests.post(url, json={"chat_id": admin_id, "text": text, "parse_mode": "HTML"}, timeout=10)
        except Exception:
            pass


# ===========================================================================
# STRUCTURED LIVE LOGGER (Guest Gen ON, Match ON, Endpoints OFF)
# ===========================================================================
class LiveLogger:
    def __init__(self, maxlen: int = 800):
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq = 0
        self.guest_gen_logs = config.GUEST_GEN_LOGS
        self.match_logs = config.MATCH_LOGS
        self.debug_mode = config.DEBUG

    def emit(self, tag: str, message: str, *, level: str = "INFO", slot: Optional[str] = None, uid: Optional[str] = None) -> None:
        tag_up = tag.upper()
        lvl_up = level.upper()
        if lvl_up == "DEBUG" and not self.debug_mode:
            return
        if tag_up == "GUEST-GEN" and not self.guest_gen_logs:
            return
        if tag_up == "MATCH" and not self.match_logs:
            return

        ts = now_ist()
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": ts,
                "level": lvl_up,
                "tag": tag_up,
                "slot": slot,
                "uid": uid,
                "message": message,
            }
            self._entries.append(entry)

        parts = [f"[{ts} {config.TIMEZONE_LABEL}]", f"[{tag_up}]"]
        if slot:
            parts.append(f"[{slot}]")
        if uid:
            parts.append(f"[{uid}]")
        print(f"{' '.join(parts)} {message}", flush=True)

    def get_logs(self, tag: str = "ALL", limit: int = 250) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        if tag and tag.upper() != "ALL":
            t = tag.upper()
            items = [x for x in items if x["tag"] == t]
        return items[-max(1, min(limit, 800)) :]


# ===========================================================================
# ATOMIC ACCOUNT STORE (total.json, remain.json, done.json, failed.json)
# ===========================================================================
class AccountStore:
    def __init__(self, data_dir: Path, logger: LiveLogger):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logger
        self._lock = threading.RLock()

        self.paths = {
            "total": self.data_dir / "total.json",
            "remain": self.data_dir / "remain.json",
            "done": self.data_dir / "done.json",
            "failed": self.data_dir / "failed.json",
        }
        self._total: List[Dict[str, Any]] = []
        self._remain: List[Dict[str, Any]] = []
        self._done: List[Dict[str, Any]] = []
        self._failed: List[Dict[str, Any]] = []
        self._active_uids: set[str] = set()
        self._seen_uids: set[str] = set()
        self._load_all()

    def _atomic_write(self, path: Path, payload: Any) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _normalize_acc(raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        uid = str(raw.get("uid") or raw.get("login_uid") or "").strip()
        pw = str(raw.get("password") or "").strip()
        if not uid or not pw:
            return None
        return {
            "uid": uid,
            "password": pw,
            "game_uid": str(raw.get("game_uid") or ""),
            "nickname": str(raw.get("nickname") or ""),
            "server": str(raw.get("server") or config.REGION),
            "activated": bool(raw.get("activated", False)),
            "created_at": str(raw.get("created_at") or now_ist_full()),
            "matches_done": int(raw.get("matches_done", 0)),
        }

    def _read_list(self, path: Path) -> List[Dict[str, Any]]:
        if not path.exists():
            self._atomic_write(path, [])
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                out = []
                for item in data:
                    norm = self._normalize_acc(item)
                    if norm:
                        out.append(norm)
                return out
        except Exception:
            pass
        self._atomic_write(path, [])
        return []

    def _load_all(self) -> None:
        with self._lock:
            self._total = self._read_list(self.paths["total"])
            self._remain = self._read_list(self.paths["remain"])
            self._done = self._read_list(self.paths["done"])
            self._failed = self._read_list(self.paths["failed"])

            done_or_fail = {a["uid"] for a in self._done} | {a["uid"] for a in self._failed}
            self._remain = [a for a in self._remain if a["uid"] not in done_or_fail]
            self._seen_uids = {a["uid"] for a in self._total} | {a["uid"] for a in self._remain} | done_or_fail
            self._persist_locked()

    def _persist_locked(self) -> None:
        self._atomic_write(self.paths["total"], self._total)
        self._atomic_write(self.paths["remain"], self._remain)
        self._atomic_write(self.paths["done"], self._done)
        self._atomic_write(self.paths["failed"], self._failed)

    def add_generated_account(self, acc: Dict[str, Any]) -> bool:
        norm = self._normalize_acc(acc)
        if not norm:
            return False
        with self._lock:
            if norm["uid"] in self._seen_uids:
                return False
            self._seen_uids.add(norm["uid"])
            self._total.append(norm)
            self._remain.append(norm)
            self._persist_locked()
            return True

    def available_remain_count(self) -> int:
        with self._lock:
            return sum(1 for a in self._remain if a["uid"] not in self._active_uids)

    def claim_batch(self, count: int = 2) -> List[Dict[str, Any]]:
        """Atomically claim `count` available IDs only when at least `count` are ready."""
        with self._lock:
            eligible = [a for a in self._remain if a["uid"] not in self._active_uids]
            if len(eligible) < count:
                return []
            picked = eligible[:count]
            for a in picked:
                self._active_uids.add(a["uid"])
            return [dict(a) for a in picked]

    def release_uncompleted(self, uid: str) -> None:
        with self._lock:
            self._active_uids.discard(uid)

    def mark_done(self, acc: Dict[str, Any], matches_done: int, target: int) -> None:
        uid = acc["uid"]
        with self._lock:
            self._active_uids.discard(uid)
            self._remain = [a for a in self._remain if a["uid"] != uid]
            rec = dict(acc)
            rec["matches_done"] = matches_done
            rec["matches_target"] = target
            rec["completed_at"] = now_ist_full()
            self._done = [a for a in self._done if a["uid"] != uid]
            self._done.append(rec)
            self._persist_locked()

    def mark_failed(self, acc: Dict[str, Any], reason: str, matches_done: int = 0) -> None:
        uid = acc["uid"]
        with self._lock:
            self._active_uids.discard(uid)
            self._remain = [a for a in self._remain if a["uid"] != uid]
            rec = dict(acc)
            rec["matches_done"] = matches_done
            rec["failed_reason"] = reason
            rec["failed_at"] = now_ist_full()
            self._failed = [a for a in self._failed if a["uid"] != uid]
            self._failed.append(rec)
            self._persist_locked()

    def counts(self) -> Dict[str, int]:
        with self._lock:
            return {
                "total": len(self._total),
                "remain": len(self._remain),
                "available": sum(1 for a in self._remain if a["uid"] not in self._active_uids),
                "active": len(self._active_uids),
                "done": len(self._done),
                "failed": len(self._failed),
            }


# ===========================================================================
# AUTO GUEST GENERATOR (uses gen.py directly, logs cleanly)
# ===========================================================================
class AutoGuestGenerator:
    def __init__(self, store: AccountStore, logger: LiveLogger):
        self.store = store
        self.logger = logger
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self.generated_session = 0
        self.attempts = 0
        self.region = config.REGION
        self.prefix = config.NAME_PREFIX
        self.max_buffer = config.MAX_REMAIN_BUFFER
        self.workers = config.GUEST_GEN_WORKERS
        self._lock = threading.RLock()

    def is_running(self) -> bool:
        return self._running and not self._stop_event.is_set()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._pause_event.clear()
                return
            self._stop_event.clear()
            self._pause_event.clear()
            G._STOP_GLOBAL.clear()
            self._running = True
            self._thread = threading.Thread(target=self._manager_loop, name="XirusGuestGen", daemon=True)
            self._thread.start()

    def pause(self) -> None:
        self._pause_event.set()
        self.logger.emit("GUEST-GEN", "Guest generator paused.")

    def resume(self) -> None:
        self._pause_event.clear()
        self.logger.emit("GUEST-GEN", "Guest generator resumed.")

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        G._STOP_GLOBAL.set()

    def _create_single_guest(self, worker_no: int) -> Optional[Dict[str, Any]]:
        t0 = time.monotonic()
        with self._lock:
            self.attempts += 1
            attempt_id = self.attempts

        self.logger.emit("GUEST-GEN", f"Worker #{worker_no} registering new {self.region} guest (attempt #{attempt_id})...")
        try:
            sync_ts, sync_time_str = G.get_server_time()
            deadline = time.monotonic() + 45.0
            uid, password, prox, purl = G.guest_register(preferred_proxy=None, deadline_ts=deadline)
            if not uid or not password:
                self.logger.emit("GUEST-GEN", f"Worker #{worker_no} guest:register failed/timed out, retrying...", level="WARNING")
                return None

            token_data = G.guest_token(uid, password, prox)
            if not token_data:
                self.logger.emit("GUEST-GEN", f"Worker #{worker_no} token:grant failed for UID={uid}", level="WARNING", uid=uid)
                return None

            open_id = token_data["open_id"]
            access_token = token_data["access_token"]
            desired_name = G.generate_stylish_name(self.prefix)
            game_uid, final_name = G.major_register(open_id, access_token, desired_name, sync_ts, prox)
            if not game_uid:
                self.logger.emit("GUEST-GEN", f"Worker #{worker_no} MajorRegister failed for UID={uid}", level="WARNING", uid=uid)
                return None

            G.choose_newbie_choice(access_token, sync_ts, prox)

            jwt_tok = ""
            real_reg = self.region
            activated = False
            for act_try in range(2):
                login_payload = G.build_login_payload(access_token, open_id, sync_time_str, self.region)
                login_res = G.major_login(login_payload, sync_ts, prox if act_try == 1 else None)
                if login_res and login_res.get("jwt_token"):
                    jwt_tok = login_res["jwt_token"]
                    srv_url = login_res.get("server_url", "")
                    real_reg = login_res.get("region") or self.region
                    G.ping_heartbeat(jwt_tok, sync_ts, prox if act_try == 1 else None)
                    activated = G.activate_get_login_data(login_payload, srv_url, jwt_tok, sync_ts, prox if act_try == 1 else None)
                    if activated or jwt_tok:
                        break

            acc = {
                "uid": str(uid),
                "password": str(password),
                "game_uid": str(game_uid),
                "nickname": str(final_name),
                "server": str(real_reg),
                "activated": bool(activated),
                "created_at": now_ist_full(),
                "matches_done": 0,
            }
            if self.store.add_generated_account(acc):
                dt = time.monotonic() - t0
                with self._lock:
                    self.generated_session += 1
                cnt = self.store.counts()
                via = purl or "DIRECT"
                self.logger.emit(
                    "GUEST-GEN",
                    f"+1 ID CREATED ({dt:.1f}s via {via}) | Nick={final_name} | GameUID={game_uid} "
                    f"| Activated={activated} | Queue Ready={cnt['available']} | Total={cnt['total']}",
                    uid=str(uid),
                )
                return acc
        except Exception as exc:
            self.logger.emit("GUEST-GEN", f"Worker #{worker_no} error: {exc}", level="WARNING")
        return None

    def _manager_loop(self) -> None:
        self.logger.emit(
            "GUEST-GEN",
            f"Auto Guest Generator started | Region={self.region} | Prefix={self.prefix} | "
            f"Workers={self.workers} | Target Queue Buffer={self.max_buffer}",
        )
        try:
            self.logger.emit("GUEST-GEN", "Scanning & ranking live proxies for guest registration...")
            live_proxies = G._scrape_and_rank_proxies(max_raw_check=config.PROXY_PREFETCH_CHECK)
            G._start_background_harvester()
            self.logger.emit("GUEST-GEN", f"Proxy engine ready: {live_proxies} live proxies in pool.")
        except Exception as exc:
            self.logger.emit("GUEST-GEN", f"Proxy prefetch warning (will continue direct/retry): {exc}", level="WARNING")

        buffer_full_logged = False
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as pool:
            inflight: Dict[concurrent.futures.Future, int] = {}
            next_worker = 1
            while not self._stop_event.is_set():
                # Collect completed futures
                done_futs = [f for f in list(inflight.keys()) if f.done()]
                for f in done_futs:
                    inflight.pop(f, None)
                    try:
                        f.result()
                    except Exception:
                        pass

                if self._pause_event.is_set():
                    time.sleep(0.5)
                    continue

                avail = self.store.available_remain_count()
                if avail >= self.max_buffer:
                    if not buffer_full_logged:
                        self.logger.emit(
                            "GUEST-GEN",
                            f"Queue buffer full ({avail}/{self.max_buffer} IDs ready). Standing by until slots consume IDs.",
                        )
                        buffer_full_logged = True
                    time.sleep(1.0)
                    continue

                buffer_full_logged = False
                needed = max(1, self.max_buffer - avail)
                target_workers = min(self.workers, needed)
                while len(inflight) < target_workers and not self._stop_event.is_set():
                    w_id = next_worker
                    next_worker = (next_worker % self.workers) + 1
                    fut = pool.submit(self._create_single_guest, w_id)
                    inflight[fut] = w_id

                time.sleep(0.35)

    def status(self) -> Dict[str, Any]:
        return {
            "running": self.is_running(),
            "paused": self._pause_event.is_set(),
            "region": self.region,
            "prefix": self.prefix,
            "generated_session": self.generated_session,
            "attempts": self.attempts,
            "proxy_pool": len(G._WORKING_POOL) + len(G._FAST_POOL),
            "buffer_target": self.max_buffer,
        }


# ===========================================================================
# TWO-SLOT CRAFTLAND BATCH RUNNER (2 IDs -> Complete Both -> Next 2 IDs)
# ===========================================================================
class TwoSlotBatchRunner:
    def __init__(self, store: AccountStore, logger: LiveLogger):
        self.store = store
        self.logger = logger
        self._lock = threading.RLock()
        self._state = "STOPPED"  # STOPPED | RUNNING | PAUSED
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_evt: Optional[asyncio.Event] = None

        self.map_code = config.MAP_CODE
        self.matches_per_id = config.MATCHES_PER_ID
        self.batch_number = 0
        self.total_matches_started = 0
        self.total_matches_joined = 0
        self.total_matches_completed = 0
        self.started_at = time.monotonic()

        self._slots: Dict[str, Dict[str, Any]] = {
            sid: self._empty_slot(sid) for sid in config.SLOT_IDS
        }

    @staticmethod
    def _empty_slot(slot_id: str) -> Dict[str, Any]:
        return {
            "slot_id": slot_id,
            "status": "IDLE",
            "uid": None,
            "nickname": None,
            "stage": "Waiting for batch",
            "current_match": 0,
            "target_matches": config.MATCHES_PER_ID,
            "joined_count": 0,
            "completed_count": 0,
            "last_event": "Standby",
            "last_error": None,
            "updated_at": now_ist(),
        }

    def _update_slot(self, slot_id: str, **fields: Any) -> None:
        with self._lock:
            self._slots[slot_id].update(fields)
            self._slots[slot_id]["updated_at"] = now_ist()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def start(self) -> None:
        with self._lock:
            if self._state in ("RUNNING", "PAUSED"):
                self._state = "RUNNING"
                return
            self._state = "RUNNING"

        ready = threading.Event()

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_evt = asyncio.Event()
            with self._lock:
                self._loop = loop
                self._stop_evt = stop_evt
            ready.set()
            try:
                loop.run_until_complete(self._batch_coordinator(stop_evt))
            except Exception as exc:
                self.logger.emit("SYSTEM", f"Batch runner error: {exc}", level="ERROR")
            finally:
                try:
                    pending = asyncio.all_tasks(loop)
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:
                    pass
                loop.close()

        t = threading.Thread(target=_thread_main, name="XirusBatchRunner", daemon=True)
        with self._lock:
            self._thread = t
        t.start()
        ready.wait(timeout=3.0)

    def pause(self) -> None:
        with self._lock:
            if self._state == "RUNNING":
                self._state = "PAUSED"
        self.logger.emit("SYSTEM", "Batch scheduler PAUSED (current active matches will finish cleanly).")

    def resume(self) -> None:
        with self._lock:
            if self._state == "PAUSED":
                self._state = "RUNNING"
        self.logger.emit("SYSTEM", "Batch scheduler RESUMED.")

    def stop(self) -> None:
        with self._lock:
            if self._state == "STOPPED":
                return
            self._state = "STOPPED"
            loop = self._loop
            stop_evt = self._stop_evt
            thread = self._thread
        if loop and stop_evt and loop.is_running():
            loop.call_soon_threadsafe(stop_evt.set)
        if thread and thread.is_alive():
            thread.join(timeout=8.0)
        for sid in config.SLOT_IDS:
            self._slots[sid] = self._empty_slot(sid)
        self.logger.emit("SYSTEM", "Batch scheduler STOPPED cleanly.")

    # ------------------------------------------------------------------
    # LOGIN + SINGLE CRAFTLAND MATCH EXECUTION (with full step logs)
    # ------------------------------------------------------------------
    async def _login_account(self, slot_id: str, uid: str, password: str) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        self._update_slot(slot_id, status="LOGIN", stage="OAuth -> MajorLogin -> GetLoginData", last_event="Logging in...")
        self.logger.emit("MATCH", "LOGIN START -> OAuth + MajorLogin + GetLoginData", slot=slot_id, uid=uid)

        def _do_login() -> Dict[str, Any]:
            oid, at = R.oauth(uid, password)
            jwt, sk, siv, acc_id, kts = R.major_login(oid, at, "4")
            gld = R.get_login_data(jwt, oid, "4")
            return {
                "uid": uid,
                "jwt": jwt,
                "sk": sk,
                "siv": siv,
                "acc_id": acc_id,
                "kts": kts,
                "gld": gld,
            }

        ctx = await loop.run_in_executor(None, _do_login)
        nick = ctx["gld"].get("nickname") or "-"
        online = ctx["gld"].get("online") or "-"
        region = ctx["gld"].get("region") or "-"
        self._update_slot(slot_id, nickname=nick, status="LOGGED_IN", stage="Login OK", last_event=f"Online {online}")
        self.logger.emit(
            "MATCH",
            f"LOGIN OK | acc_id={ctx['acc_id']} | nick={nick} | region={region} | online={online}",
            slot=slot_id,
            uid=uid,
        )
        return ctx

    async def _play_single_match(
        self,
        slot_id: str,
        ctx: Dict[str, Any],
        match_no: int,
        target_matches: int,
        stop_evt: asyncio.Event,
    ) -> Dict[str, Any]:
        uid = ctx["uid"]
        map_code = self.map_code
        m_tag = f"MATCH #{match_no}/{target_matches}"

        self._update_slot(
            slot_id,
            status="MATCH_START",
            current_match=match_no,
            stage=f"{m_tag} Sending 0e14",
            last_event=f"{m_tag} starting...",
        )
        self.logger.emit("MATCH", f"{m_tag} START | Sending 0e14 match-start (map={map_code[:10]}...)", slot=slot_id, uid=uid)
        with self._lock:
            self.total_matches_started += 1

        ms_plain = C.match_start_plain(ctx["acc_id"], map_code)
        writer, fr = await R.tcp_open_and_auth(
            ctx["gld"]["online"],
            ctx["sk"],
            ctx["siv"],
            ctx["jwt"],
            ctx["acc_id"],
            ctx["kts"],
            ctx["gld"]["region"],
            ms_plain,
            start_opcode="0e14",
        )
        if not writer:
            self.logger.emit("MATCH", f"{m_tag} FAILED | Online TCP auth failed", level="WARNING", slot=slot_id, uid=uid)
            return {"ok": False, "reason": "TCP_AUTH_FAILED"}

        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(
            R.tcp_heartbeat_loop(writer, ctx["sk"], ctx["siv"], stop_hb, TCP_HEARTBEAT_INTERVAL)
        )

        found = None
        room_mid = 0
        try:
            t0 = time.time()
            while not found and (time.time() - t0) < config.WAIT_0E00_TIMEOUT and not stop_evt.is_set():
                fm = await fr.next_frame(timeout=1.5)
                if not fm:
                    continue
                op, payload = fm
                hex_op = op.hex()
                if hex_op in ("0b00", "0c00", "1e00"):
                    self.logger.emit("MATCH", f"{m_tag} Server disconnected ({hex_op})", level="WARNING", slot=slot_id, uid=uid)
                    break
                info_pkt = C.find_udp_info(payload, map_code)
                if info_pkt:
                    found = info_pkt
                    room_mid = C.room_match_id(payload) or found.get("match_id", 0)
                    break
        finally:
            stop_hb.set()
            if hb_task and not hb_task.done():
                try:
                    await asyncio.wait_for(hb_task, timeout=2.0)
                except Exception:
                    hb_task.cancel()
            try:
                writer.close()
            except Exception:
                pass

        if not found:
            self.logger.emit("MATCH", f"{m_tag} FAILED | No 0e00 UDP info within {config.WAIT_0E00_TIMEOUT:.0f}s", level="WARNING", slot=slot_id, uid=uid)
            return {"ok": False, "reason": "NO_0E00_UDP_INFO"}

        host, port = U.parse_addr(found["server"])
        port = port or 10018
        match_id = room_mid or found.get("match_id") or 0
        if not match_id:
            self.logger.emit("MATCH", f"{m_tag} FAILED | Missing Craftland match_id", level="WARNING", slot=slot_id, uid=uid)
            return {"ok": False, "reason": "MISSING_MATCH_ID"}

        self.logger.emit(
            "MATCH",
            f"{m_tag} UDP READY | server={host}:{port} | match_id={match_id} | mask={found['mask']}",
            slot=slot_id,
            uid=uid,
        )
        self._update_slot(slot_id, status="JOINING", stage=f"{m_tag} UDP Handshake", last_event=f"UDP {host}:{port}")

        extra448 = {"device_fingerprint": map_code}
        if ctx["gld"].get("nickname"):
            extra448["player_name"] = ctx["gld"]["nickname"]

        def _on_join(cmd_code: int) -> None:
            with self._lock:
                self.total_matches_joined += 1
            self._update_slot(
                slot_id,
                status="IN_MATCH",
                stage=f"{m_tag} Playing (CMD {cmd_code})",
                joined_count=self._slots[slot_id]["joined_count"] + 1,
                last_event=f"{m_tag} JOINED (CMD {cmd_code})",
            )
            self.logger.emit("MATCH", f"{m_tag} JOINED | Confirmed via CMD {cmd_code} — Match running!", slot=slot_id, uid=uid)

        udp_res = await U.udp_session(
            host=host,
            port=port,
            key_hex=found["udp_key"],
            token="",
            player_id=int(ctx["acc_id"]),
            match_id=int(match_id),
            mask=found["mask"],
            extra448=extra448,
            variant53=True,
            stop_event=stop_evt,
            idle_timeout=config.IDLE_TIMEOUT,
            join_timeout=config.JOIN_TIMEOUT,
            max_duration=config.MAX_MATCH_DURATION,
            on_join=_on_join,
        )

        like_str = ""
        if udp_res.get("cmd103") and config.SEND_LIKE_ON_END:
            loop = asyncio.get_running_loop()
            code = await loop.run_in_executor(None, send_like_sync, ctx["jwt"])
            like_str = f" | LIKE=HTTP {code}"

        reason = udp_res.get("end_reason", "ENDED")
        dur = udp_res.get("duration", 0.0)
        joined = bool(udp_res.get("joined", False))

        if joined or udp_res.get("cmd103"):
            with self._lock:
                self.total_matches_completed += 1
            self._update_slot(
                slot_id,
                status="MATCH_END",
                stage=f"{m_tag} Ended ({reason})",
                completed_count=self._slots[slot_id]["completed_count"] + 1,
                last_event=f"{m_tag} END ({reason}, {dur:.1f}s)",
            )
            self.logger.emit(
                "MATCH",
                f"{m_tag} END | Reason={reason} | Duration={dur:.1f}s{like_str}",
                slot=slot_id,
                uid=uid,
            )
            return {"ok": True, "reason": reason, "duration": dur}

        self.logger.emit(
            "MATCH",
            f"{m_tag} NOT JOINED | Reason={reason} | Duration={dur:.1f}s",
            level="WARNING",
            slot=slot_id,
            uid=uid,
        )
        return {"ok": False, "reason": reason, "duration": dur}

    async def _run_slot_account(
        self,
        slot_id: str,
        acc: Dict[str, Any],
        batch_no: int,
        stop_evt: asyncio.Event,
    ) -> Dict[str, Any]:
        uid = acc["uid"]
        pw = acc["password"]
        target = self.matches_per_id
        self._update_slot(
            slot_id,
            status="INITIALIZING",
            uid=uid,
            nickname=acc.get("nickname") or "-",
            stage=f"Batch #{batch_no} starting",
            current_match=0,
            target_matches=target,
            joined_count=0,
            completed_count=0,
            last_error=None,
            last_event=f"Assigned Batch #{batch_no}",
        )

        # Login with retries
        ctx = None
        last_err = ""
        for attempt in range(1, config.MAX_LOGIN_RETRIES + 1):
            if stop_evt.is_set():
                self.store.release_uncompleted(uid)
                return {"uid": uid, "status": "stopped", "matches_done": 0}
            try:
                ctx = await self._login_account(slot_id, uid, pw)
                break
            except Exception as exc:
                last_err = str(exc)
                self._update_slot(slot_id, last_error=last_err)
                self.logger.emit(
                    "MATCH",
                    f"LOGIN FAILED (try {attempt}/{config.MAX_LOGIN_RETRIES}): {last_err}",
                    level="ERROR",
                    slot=slot_id,
                    uid=uid,
                )
                if attempt < config.MAX_LOGIN_RETRIES:
                    await asyncio.sleep(2.0)

        if not ctx:
            self.store.mark_failed(acc, f"Login failed: {last_err}", matches_done=0)
            self._update_slot(slot_id, status="FAILED", stage="Login failed -> moved to failed.json", last_error=last_err)
            return {"uid": uid, "status": "failed", "matches_done": 0, "account": acc}

        completed_matches = 0
        consecutive_fails = 0

        while completed_matches < target and not stop_evt.is_set():
            while self.state == "PAUSED" and not stop_evt.is_set():
                await asyncio.sleep(0.5)
            if stop_evt.is_set():
                break

            next_match_no = completed_matches + 1
            try:
                res = await self._play_single_match(slot_id, ctx, next_match_no, target, stop_evt)
                if res.get("ok"):
                    completed_matches += 1
                    consecutive_fails = 0
                    if completed_matches < target and not stop_evt.is_set():
                        self.logger.emit(
                            "MATCH",
                            f"NEXT MATCH -> Starting MATCH #{completed_matches + 1}/{target} in {config.NEXT_MATCH_DELAY:.1f}s...",
                            slot=slot_id,
                            uid=uid,
                        )
                        await asyncio.sleep(config.NEXT_MATCH_DELAY)
                else:
                    consecutive_fails += 1
                    self._update_slot(slot_id, last_error=res.get("reason"))
                    if consecutive_fails >= config.MAX_CONSECUTIVE_MATCH_FAILS:
                        reason = f"{consecutive_fails} consecutive match failures ({res.get('reason')})"
                        self.logger.emit("MATCH", f"Aborting ID: {reason}", level="ERROR", slot=slot_id, uid=uid)
                        self.store.mark_failed(acc, reason, matches_done=completed_matches)
                        self._update_slot(slot_id, status="FAILED", stage="Moved to failed.json", last_error=reason)
                        return {"uid": uid, "status": "failed", "matches_done": completed_matches, "account": acc}
                    self.logger.emit(
                        "MATCH",
                        f"Retrying MATCH #{next_match_no}/{target} in 2.0s (fail {consecutive_fails}/{config.MAX_CONSECUTIVE_MATCH_FAILS})...",
                        level="WARNING",
                        slot=slot_id,
                        uid=uid,
                    )
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                self.store.release_uncompleted(uid)
                raise
            except Exception as exc:
                consecutive_fails += 1
                self._update_slot(slot_id, last_error=str(exc))
                self.logger.emit("MATCH", f"Match error: {exc}", level="ERROR", slot=slot_id, uid=uid)
                if consecutive_fails >= config.MAX_CONSECUTIVE_MATCH_FAILS:
                    self.store.mark_failed(acc, f"Exception: {exc}", matches_done=completed_matches)
                    return {"uid": uid, "status": "failed", "matches_done": completed_matches, "account": acc}
                await asyncio.sleep(2.0)

        if stop_evt.is_set() and completed_matches < target:
            self.store.release_uncompleted(uid)
            self._update_slot(slot_id, status="IDLE", stage="Stopped cleanly")
            return {"uid": uid, "status": "stopped", "matches_done": completed_matches, "account": acc}

        # Optional follow after all 20 matches
        if config.FOLLOW_TARGET_UID:
            loop = asyncio.get_running_loop()
            f_code = await loop.run_in_executor(None, send_follow_sync, ctx["jwt"], int(config.FOLLOW_TARGET_UID))
            self.logger.emit("MATCH", f"FOLLOW target={config.FOLLOW_TARGET_UID} -> HTTP {f_code}", slot=slot_id, uid=uid)

        self.store.mark_done(acc, matches_done=completed_matches, target=target)
        self._update_slot(
            slot_id,
            status="COMPLETED",
            stage=f"DONE {completed_matches}/{target} (waiting for batch partner)",
            last_event=f"Completed {completed_matches}/{target} -> done.json",
        )
        self.logger.emit(
            "MATCH",
            f"ID COMPLETED {completed_matches}/{target} MATCHES -> Saved to data/done.json",
            slot=slot_id,
            uid=uid,
        )
        return {"uid": uid, "status": "done", "matches_done": completed_matches, "account": acc}

    async def _batch_coordinator(self, stop_evt: asyncio.Event) -> None:
        self.logger.emit(
            "SYSTEM",
            f"2-Slot Auto Batch Runner active | Map={self.map_code} | Matches/ID={self.matches_per_id}",
        )
        waiting_logged = -1
        while not stop_evt.is_set():
            if self.state == "PAUSED":
                await asyncio.sleep(0.5)
                continue

            batch = self.store.claim_batch(count=len(config.SLOT_IDS))
            if not batch:
                avail = self.store.available_remain_count()
                if avail != waiting_logged:
                    self.logger.emit(
                        "SYSTEM",
                        f"Waiting for 2 ready IDs to start next batch (ready: {avail}/2)...",
                    )
                    waiting_logged = avail
                await asyncio.sleep(1.0)
                continue

            waiting_logged = -1
            self.batch_number += 1
            b_no = self.batch_number
            uids_str = ", ".join(a["uid"] for a in batch)
            self.logger.emit(
                "SYSTEM",
                f"=== BATCH #{b_no} STARTED | Launching 2 IDs in parallel: [{uids_str}] ===",
            )

            tasks = [
                asyncio.create_task(self._run_slot_account(sid, acc, b_no, stop_evt))
                for sid, acc in zip(config.SLOT_IDS, batch)
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            if stop_evt.is_set():
                break

            done_accounts = []
            for r in results:
                if isinstance(r, dict) and r.get("status") == "done":
                    a = dict(r["account"])
                    a["matches_done"] = r["matches_done"]
                    a["matches_target"] = self.matches_per_id
                    done_accounts.append(a)

            self.logger.emit(
                "SYSTEM",
                f"=== BATCH #{b_no} COMPLETE | Done={len(done_accounts)}/2 -> Moving to NEXT 2 IDs ===",
            )
            if done_accounts:
                threading.Thread(target=send_telegram_batch, args=(b_no, done_accounts), daemon=True).start()

            for sid in config.SLOT_IDS:
                self._slots[sid] = self._empty_slot(sid)
            await asyncio.sleep(1.0)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "map_code": self.map_code,
                "matches_per_id": self.matches_per_id,
                "batch_number": self.batch_number,
                "total_matches_started": self.total_matches_started,
                "total_matches_joined": self.total_matches_joined,
                "total_matches_completed": self.total_matches_completed,
                "uptime_seconds": round(time.monotonic() - self.started_at, 1),
                "slots": [dict(self._slots[sid]) for sid in config.SLOT_IDS],
            }


# ===========================================================================
# FLASK APP (ZERO ENDPOINT SPAM, ZERO POLL DISK WRITES)
# ===========================================================================
def create_app(auto_start: Optional[bool] = None) -> Flask:
    app = Flask(__name__)
    logger = LiveLogger()
    store = AccountStore(config.DATA_DIR, logger)
    guest_gen = AutoGuestGenerator(store, logger)
    runner = TwoSlotBatchRunner(store, logger)

    app.extensions["xirus_auto"] = {
        "logger": logger,
        "store": store,
        "guest_gen": guest_gen,
        "runner": runner,
    }

    should_auto = config.AUTO_START_ON_BOOT if auto_start is None else auto_start
    if should_auto:
        if config.GUEST_GEN_ENABLED:
            guest_gen.start()
        runner.start()

    @app.route("/")
    def index():
        return send_file(config.BASE_DIR / "index.html", mimetype="text/html")

    @app.route("/api/state", methods=["GET"])
    def api_state():
        # Read-only memory snapshot — zero disk writes during polling!
        return jsonify({
            "ok": True,
            "app": config.APP_NAME,
            "version": config.APP_VERSION,
            "counts": store.counts(),
            "guest_gen": guest_gen.status(),
            "runner": runner.snapshot(),
            "log_flags": {
                "endpoint_logs": config.ENDPOINT_LOGS,
                "guest_gen_logs": logger.guest_gen_logs,
                "match_logs": logger.match_logs,
                "debug": logger.debug_mode,
            },
        })

    @app.route("/api/logs", methods=["GET"])
    def api_logs():
        tag = request.args.get("tag", "ALL")
        limit = int(request.args.get("limit", 250))
        return jsonify({"ok": True, "logs": logger.get_logs(tag=tag, limit=limit)})

    @app.route("/api/control", methods=["POST"])
    def api_control():
        data = request.get_json(silent=True) or {}
        action = str(data.get("action", "")).lower()
        if action == "start":
            if config.GUEST_GEN_ENABLED and not guest_gen.is_running():
                guest_gen.start()
            runner.start()
            return jsonify({"ok": True, "message": "Auto Runner & Guest Gen started"})
        if action == "pause":
            runner.pause()
            return jsonify({"ok": True, "message": "Batch runner paused"})
        if action == "resume":
            runner.resume()
            return jsonify({"ok": True, "message": "Batch runner resumed"})
        if action == "stop":
            guest_gen.stop()
            runner.stop()
            return jsonify({"ok": True, "message": "Stopped Guest Gen & Batch Runner"})
        if action == "toggle_guest_gen":
            if guest_gen.status()["paused"]:
                guest_gen.resume()
                return jsonify({"ok": True, "message": "Guest Gen resumed"})
            guest_gen.pause()
            return jsonify({"ok": True, "message": "Guest Gen paused"})
        if action == "update_config":
            if "map_code" in data and data["map_code"]:
                mc = re.sub(r"(?i)^#?FREEFIRE", "", str(data["map_code"]).strip()).split("/")[0].strip()
                if len(mc) != 36:
                    return jsonify({"ok": False, "error": "Map code must be 36 chars"}), 400
                runner.map_code = mc
                logger.emit("SYSTEM", f"Map code updated -> {mc}")
            if "matches_per_id" in data:
                m = max(1, min(100, int(data["matches_per_id"])))
                runner.matches_per_id = m
                logger.emit("SYSTEM", f"Matches per ID updated -> {m}")
            if "guest_gen_logs" in data:
                logger.guest_gen_logs = bool(data["guest_gen_logs"])
            if "match_logs" in data:
                logger.match_logs = bool(data["match_logs"])
            if "debug" in data:
                logger.debug_mode = bool(data["debug"])
                R.QUIET_PROTOCOL_LOGS = not logger.debug_mode
            return jsonify({"ok": True, "message": "Settings updated"})
        return jsonify({"ok": False, "error": "Unknown action"}), 400

    @app.route("/api/download/<kind>", methods=["GET"])
    def api_download(kind: str):
        if kind not in store.paths:
            return jsonify({"ok": False, "error": "Invalid file"}), 404
        return send_file(store.paths[kind], as_attachment=True, download_name=f"{kind}.json")

    def _shutdown() -> None:
        guest_gen.stop()
        runner.stop()

    app.extensions["xirus_auto"]["shutdown"] = _shutdown
    return app


def main() -> None:
    print("=" * 64, flush=True)
    print(f"  {config.APP_NAME} ({config.APP_VERSION})", flush=True)
    print(f"  Dashboard     : http://127.0.0.1:{config.PORT}", flush=True)
    print(f"  Endpoint Logs : {'ON' if config.ENDPOINT_LOGS else 'OFF (Silent)'}", flush=True)
    print(f"  GuestGen Logs : {'ON' if config.GUEST_GEN_LOGS else 'OFF'} | Match Logs : {'ON' if config.MATCH_LOGS else 'OFF'}", flush=True)
    print(f"  Auto-Start    : Guest Gen + 2-Slot Batch ({config.MATCHES_PER_ID} matches/ID)", flush=True)
    print("=" * 64, flush=True)

    app = create_app(auto_start=config.AUTO_START_ON_BOOT)
    shutdown_fn = app.extensions["xirus_auto"]["shutdown"]
    atexit.register(shutdown_fn)

    def _sig_handler(signum, _frame):
        print(f"\n[SYSTEM] Signal {signum} received — stopping cleanly...", flush=True)
        shutdown_fn()
        sys.exit(0)

    try:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _sig_handler)
            signal.signal(signal.SIGTERM, _sig_handler)
    except Exception:
        pass

    app.run(
        host=config.HOST,
        port=config.PORT,
        debug=False,
        threaded=True,
        use_reloader=False,
        request_handler=SilentRequestHandler,
    )


if __name__ == "__main__":
    main()
