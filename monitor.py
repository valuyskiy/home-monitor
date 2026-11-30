#!/usr/bin/env python3
"""Home Monitor 0.2.0: isolated, standard-library-only monitor."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from html import escape
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "0.2.0"
DEFAULT_STATE = Path(__file__).resolve().with_name("state.json")
COUNTERS = ("home_fail", "home_ok", "ha_fail", "ha_ok")


@dataclass(frozen=True)
class Config:
    home_ip: str
    ha_url: str
    telegram_token: str
    telegram_chat_id: str
    ha_token: str
    check_interval: int = 30
    ping_timeout: int = 2
    ha_timeout: int = 10
    telegram_timeout: int = 10
    daily_report_enabled: bool = True
    daily_report_time: str = "10:00"
    timezone: str = "Europe/Moscow"
    state_file: Path = DEFAULT_STATE
    log_file: Path | None = None
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 5


def parse_env(path: Path) -> dict[str, str]:
    """Read simple KEY=VALUE configuration; process environment wins later."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_config(env_path: Path | None = None, environ: dict[str, str] | None = None) -> Config:
    env_path = env_path or Path(__file__).resolve().with_name(".env")
    values = parse_env(env_path) if env_path.exists() else {}
    values.update(os.environ if environ is None else environ)

    def required(key: str) -> str:
        value = values.get(key, "").strip()
        if not value or value.startswith("REPLACE_WITH_"):
            raise ValueError(f"Missing or placeholder configuration: {key}")
        return value

    def integer(key: str, default: int) -> int:
        raw = values.get(key, str(default)).strip()
        try:
            result = int(raw)
        except ValueError as exc:
            raise ValueError(f"{key} must be an integer") from exc
        if result < 1:
            raise ValueError(f"{key} must be greater than zero")
        return result

    def package_path(key: str, default: Path) -> Path:
        path = Path(values.get(key, str(default)))
        if not path.is_absolute():
            path = Path(__file__).resolve().parent / path
        return path

    home_ip = required("HOME_IP")
    if not re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", home_ip) or any(int(n) > 255 for n in home_ip.split(".")):
        raise ValueError("HOME_IP must be a valid IPv4 address")
    ha_url = required("HA_URL")
    if not ha_url.startswith(("http://", "https://")):
        raise ValueError("HA_URL must use http:// or https://")
    report_time = values.get("DAILY_REPORT_TIME", "10:00")
    try:
        datetime.strptime(report_time, "%H:%M")
    except ValueError as exc:
        raise ValueError("DAILY_REPORT_TIME must use HH:MM") from exc
    enabled = values.get("DAILY_REPORT_ENABLED", "true").lower()
    if enabled not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError("DAILY_REPORT_ENABLED must be true or false")
    timezone = values.get("TIMEZONE", "Europe/Moscow")
    ZoneInfo(timezone)
    return Config(home_ip, ha_url, required("TELEGRAM_TOKEN"), required("TELEGRAM_CHAT_ID"),
                  required("HA_TOKEN"), integer("CHECK_INTERVAL", 30), integer("PING_TIMEOUT", 2),
                  integer("HA_TIMEOUT", 10), integer("TELEGRAM_TIMEOUT", 10),
                  enabled in {"true", "1", "yes"}, report_time, timezone,
                  package_path("STATE_FILE", DEFAULT_STATE),
                  package_path("LOG_FILE", Path(__file__).resolve().with_name("monitor.log")),
                  integer("LOG_MAX_BYTES", 5 * 1024 * 1024), integer("LOG_BACKUP_COUNT", 5))


def configure_logging(cfg: Config) -> None:
    """Write diagnostic records to stdout and size-rotated UTF-8 log files."""
    log_path = cfg.log_file or Path(__file__).resolve().with_name("monitor.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    rotating = RotatingFileHandler(log_path, maxBytes=cfg.log_max_bytes,
                                   backupCount=cfg.log_backup_count, encoding="utf-8")
    rotating.setFormatter(formatter)
    root.addHandler(console)
    root.addHandler(rotating)


def timestamp(timezone: str = "Europe/Moscow", now: datetime | None = None) -> str:
    return (now or datetime.now(ZoneInfo(timezone))).strftime("%d.%m.%Y %H:%M:%S %Z")


def initial_state() -> dict:
    return {"schema_version": 2, "initialized": False, "home": None, "ha": None,
            "counters": {name: 0 for name in COUNTERS},
            "pending_notifications": [], "daily_report_date": None}


def normalize_state(value: object) -> dict:
    """Validate/migrate old state without trusting JSON types or values."""
    if not isinstance(value, dict):
        raise ValueError("state root must be an object")
    state = initial_state()
    # v0.1 keys were ping, ha, daily_report_date; preserve recognized values.
    for key in ("home", "ha"):
        candidate = value.get(key)
        if key == "home":
            if candidate is None:
                candidate = value.get("home_channel")
            if candidate is None and "ping" in value:
                ping, old_ha = value.get("ping"), value.get("ha")
                # v0.1 had independent probes; two failures do not prove the
                # channel outage, so preserve the unknown status in that case.
                candidate = (None if ping is False and old_ha is False
                             else bool(ping) or bool(old_ha))
        if isinstance(candidate, bool) or candidate is None:
            state[key] = candidate
    date = value.get("daily_report_date")
    if date is None or (isinstance(date, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", date)):
        state["daily_report_date"] = date
    counters = value.get("counters", {})
    if isinstance(counters, dict):
        for name in COUNTERS:
            n = counters.get(name, 0)
            if isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 10**9:
                state["counters"][name] = n
    pending = value.get("pending_notifications", [])
    if isinstance(pending, list):
        state["pending_notifications"] = [s[:4000] for s in pending if isinstance(s, str)][:100]
    state["initialized"] = bool(value.get("initialized", state["home"] is not None or state["ha"] is not None))
    return state


def load_state(path: Path) -> dict:
    if not path.exists():
        return initial_state()
    try:
        return normalize_state(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        # Preserve corrupt input for inspection and start safely with unknown state.
        backup = path.with_name(path.name + ".corrupt")
        if not backup.exists():
            path.replace(backup)
        return initial_state()


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(normalize_state(state), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def check_ping(cfg: Config) -> bool:
    try:
        result = subprocess.run(["ping", "-n", "-c", "3", "-W", str(cfg.ping_timeout), cfg.home_ip],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=cfg.ping_timeout * 3 + 2, check=False)
        ok = result.returncode == 0
        logging.info("ICMP check target=%s result=%s returncode=%s", cfg.home_ip, "OK" if ok else "FAIL", result.returncode)
        return ok
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.exception("ICMP check error target=%s: %s", cfg.home_ip, exc)
        return False


def check_ha(cfg: Config) -> tuple[bool, str | None]:
    req = urllib.request.Request(cfg.ha_url, headers={"Authorization": f"Bearer {cfg.ha_token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=cfg.ha_timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
            version = data.get("version") if isinstance(data, dict) else None
            ok = response.status == 200 and isinstance(version, str) and bool(version)
            logging.info("Home Assistant check status=%s result=%s", response.status, "OK" if ok else "FAIL")
            return ok, version if isinstance(version, str) else None
    except urllib.error.HTTPError as exc:
        logging.warning("Home Assistant returned HTTP status=%s reason=%s", exc.code, exc.reason)
        return False, None
    except urllib.error.URLError as exc:
        # Timeouts, DNS failures, refused connections and routing errors are
        # expected outcomes for a reachability monitor; avoid a traceback for
        # each poll while retaining the underlying reason in the log.
        logging.warning("Home Assistant unavailable: %s", exc.reason)
        return False, None
    except (TimeoutError, OSError) as exc:
        logging.warning("Home Assistant connection failed: %s", exc)
        return False, None
    except (UnicodeError, ValueError) as exc:
        logging.error("Home Assistant returned invalid response: %s", exc)
        return False, None
    except Exception:
        logging.exception("Unexpected Home Assistant check error")
        return False, None


def send_telegram(cfg: Config, message: str) -> bool:
    url = f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage"
    payload = json.dumps({"chat_id": cfg.telegram_chat_id, "text": message, "parse_mode": "HTML"}).encode()
    request = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        logging.info("Telegram send started chat_id=%s chars=%d", cfg.telegram_chat_id, len(message))
        with urllib.request.urlopen(request, timeout=cfg.telegram_timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
            ok = response.status == 200 and isinstance(result, dict) and result.get("ok") is True
            if ok:
                logging.info("Telegram send accepted status=%s", response.status)
            else:
                description = result.get("description", "no description") if isinstance(result, dict) else "invalid response"
                logging.error("Telegram rejected message status=%s description=%s", response.status, description)
            return ok
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")[:1000]
        except OSError:
            body = "<response body unavailable>"
        logging.error("Telegram HTTP error status=%s body=%s", exc.code, body)
        return False
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        logging.exception("Telegram delivery failed: %s", exc)
        return False


def _enqueue(state: dict, message: str) -> None:
    if message not in state["pending_notifications"]:
        state["pending_notifications"].append(message)


def process_results(state: dict, ping_ok: bool, ha_ok: bool, ha_version: str | None = None,
                    timezone: str = "Europe/Moscow", now: datetime | None = None) -> list[str]:
    """Apply confirmation thresholds and return newly confirmed messages."""
    messages: list[str] = []
    c = state["counters"]
    # Home access failure only when both independent probes fail; either recovers it.
    home_bad = not ping_ok and not ha_ok
    pairs = (("home", home_bad, "Домашний интернет-канал", 4, 2),
             ("ha", not ha_ok and ping_ok, "Home Assistant", 3, 2))
    if state["home"] is None and state["ha"] is None and not state["initialized"]:
        state["home"], state["ha"] = not home_bad, ha_ok
        state["initialized"] = True
        messages.append(f"🟢 <b>Мониторинг запущен</b>\nДомашний канал: {'доступен' if not home_bad else 'недоступен'}\nHome Assistant: {'работает' if ha_ok else 'недоступен'}")
        return messages
    for name, failing, label, fail_limit, recovery_limit in pairs:
        current = state[name]
        result = not failing
        fail_key, ok_key = f"{name}_fail", f"{name}_ok"
        if result:
            c[fail_key] = 0
            c[ok_key] += 1
        else:
            c[ok_key] = 0
            c[fail_key] += 1
        if current is None:
            # Establish a baseline after a migration with unknown status.
            # Keep the appropriate counter so a confirmed outage can still
            # be declared once its threshold is reached.
            if result or c[fail_key] < fail_limit:
                state[name] = result
                continue
        threshold = recovery_limit if result else fail_limit
        if current != result and c[ok_key if result else fail_key] >= threshold:
            state[name] = result
            event_time = timestamp(timezone, now)
            messages.append(f"{'🟢 <b>Восстановлено' if result else '🔴 <b>Недоступен'}: {label}</b>\n🕒 Время события: {event_time}")
            logging.log(logging.INFO if result else logging.ERROR,
                        "Event confirmed component=%s status=%s at=%s", name,
                        "recovered" if result else "unavailable", event_time)
    if ha_ok and ha_version:
        # Version is intentionally escaped wherever it is included in HTML messages.
        pass
    return messages


def tick(cfg: Config, state: dict, ping_ok: bool, ha_ok: bool, ha_version: str | None,
         sender=send_telegram, now: datetime | None = None) -> dict:
    """Apply one cycle, persist counters and FIFO notification queue."""
    messages = process_results(state, ping_ok, ha_ok, ha_version, cfg.timezone, now)
    for message in messages:
        _enqueue(state, message)
    # Send only oldest item; keep it until an affirmative Telegram response.
    now = now or datetime.now(ZoneInfo(cfg.timezone))
    if cfg.daily_report_enabled and now.strftime("%H:%M") >= cfg.daily_report_time and state["daily_report_date"] != now.date().isoformat():
        report = ("📊 <b>Ежедневный отчёт мониторинга</b>\n"
                  f"Домашний канал: {'доступен' if state['home'] else 'недоступен'}\n"
                  f"Home Assistant: {'работает' if ha_ok else 'недоступен'}\n"
                  + (f"Версия HA: {escape(ha_version)}\n" if ha_version else ""))
        _enqueue(state, report)
    # Persist the state transition and full queue before attempting delivery.
    save_state(cfg.state_file, state)
    if state["pending_notifications"]:
        oldest = state["pending_notifications"][0]
        logging.info("Notification queue pending count=%d", len(state["pending_notifications"]))
        if sender(cfg, oldest):
            state["pending_notifications"].pop(0)
            logging.info("Notification delivered; queue remaining=%d", len(state["pending_notifications"]))
            if oldest.startswith("📊 <b>Ежедневный отчёт мониторинга</b>"):
                state["daily_report_date"] = now.date().isoformat()
        else:
            logging.warning("Notification delivery failed; retained at queue head")
    save_state(cfg.state_file, state)
    return state


def run(cfg: Config) -> None:
    configure_logging(cfg)
    logging.info("Home Monitor v%s started", VERSION)
    logging.info("Monitoring IP=%s HA=%s interval=%ss", cfg.home_ip, cfg.ha_url, cfg.check_interval)
    logging.info("Logs written to console and %s (max=%s bytes, backups=%s)",
                 cfg.log_file, cfg.log_max_bytes, cfg.log_backup_count)
    state = load_state(cfg.state_file)
    while True:
        started = time.monotonic()
        ping_ok = check_ping(cfg)
        ha_ok, version = check_ha(cfg)
        logging.info("Cycle result ping=%s ha=%s version=%s", ping_ok, ha_ok, version or "n/a")
        tick(cfg, state, ping_ok, ha_ok, version)
        time.sleep(max(0, cfg.check_interval - (time.monotonic() - started)))


if __name__ == "__main__":
    try:
        run(load_config())
    except KeyboardInterrupt:
        logging.info("Home Monitor stopped by operator")
    except Exception:
        logging.exception("Fatal Home Monitor error")
        raise
