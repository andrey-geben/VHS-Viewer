# -*- coding: utf-8 -*-
"""Мониторинг, аудит и диагностика VHS-Viewer.

- collect_status(): состояние сервисов, потоков, аналитики, архива, БД, диска.
- prometheus_metrics(): экспорт метрик в формате Prometheus.
- AuditLog: журнал действий (кто, когда, что) и попыток входа без паролей.
- build_diagnostics(): zip-пакет для разработчика с README, логами и статусом.
- setup_syslog(): отправка логов в syslog (UDP/TCP).
"""
from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import socket
import sqlite3
import time
import zipfile
from datetime import datetime
from logging.handlers import SysLogHandler
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
CONFIG_PATH = ROOT / "viewer_config.yaml"
AUDIT_DB = LOG_DIR / "audit.db"

log = logging.getLogger("vhs-monitoring")


# ----------------------------------------------------------------------
# Конфигурация
# ----------------------------------------------------------------------
def load_config() -> dict:
    try:
        return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8-sig")) or {}
    except Exception:
        return {}


def observability_cfg() -> dict:
    cfg = load_config().get("observability")
    return cfg if isinstance(cfg, dict) else {}


# ----------------------------------------------------------------------
# Аудит
# ----------------------------------------------------------------------
class AuditLog:
    def __init__(self, path: Path = AUDIT_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def _init(self) -> None:
        con = self._connect()
        con.execute(
            "CREATE TABLE IF NOT EXISTS audit ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "ts REAL NOT NULL, actor TEXT DEFAULT '', role TEXT DEFAULT '',"
            "ip TEXT DEFAULT '', action TEXT NOT NULL, target TEXT DEFAULT '',"
            "status INTEGER DEFAULT 0, details TEXT DEFAULT '')"
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts)")
        con.commit()
        con.close()

    def record(self, action: str, actor: str = "", role: str = "", ip: str = "",
               target: str = "", status: int = 0, details: str = "") -> None:
        try:
            con = self._connect()
            con.execute(
                "INSERT INTO audit (ts, actor, role, ip, action, target, status, details)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), actor or "", role or "", ip or "", action,
                 target or "", int(status or 0), (details or "")[:2000]),
            )
            con.commit()
            con.close()
        except Exception:
            log.exception("audit write failed")

    def tail(self, limit: int = 200, action: str = "") -> list:
        con = self._connect()
        sql = "SELECT * FROM audit"
        params = []
        if action:
            sql += " WHERE action LIKE ?"
            params.append("%" + action + "%")
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(2000, limit)))
        items = [dict(row) for row in con.execute(sql, params)]
        con.close()
        return items

    def prune(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        con = self._connect()
        cur = con.execute("DELETE FROM audit WHERE ts < ?", (cutoff,))
        con.commit()
        removed = cur.rowcount
        con.close()
        return removed


_audit = None


def get_audit() -> AuditLog:
    global _audit
    if _audit is None:
        _audit = AuditLog()
    return _audit


# ----------------------------------------------------------------------
# Проверки состояния
# ----------------------------------------------------------------------
def _http_check(url: str, timeout: float = 3.0, headers: dict | None = None) -> dict:
    started = time.time()
    try:
        response = requests.get(url, timeout=timeout, headers=headers or {})
        latency = round((time.time() - started) * 1000, 1)
        return {"ok": response.status_code < 500, "status": response.status_code,
                "latency_ms": latency, "url": url}
    except Exception as exc:
        return {"ok": False, "status": 0, "latency_ms": None, "url": url,
                "error": str(exc)[:200]}


def collect_status() -> dict:
    """Собирает состояние всех подсистем Viewer и связанных сервисов."""
    from vhs_analytics.config import load_config as load_analytics_cfg  # noqa: WPS433

    cfg = load_config()
    checks: dict = {}
    warnings: list = []
    problems: list = []

    # Streamer (потоки/ONVIF)
    analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
    streamer_url = str(analytics.get("streamer_url") or "").rstrip("/")
    if streamer_url:
        checks["streamer"] = _http_check(streamer_url + "/api/status")
        if not checks["streamer"]["ok"]:
            problems.append("Streamer недоступен (%s)" % streamer_url)
    else:
        warnings.append("Streamer URL не задан в analytics.streamer_url")

    # Security
    security = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
    security_url = str(security.get("url") or "").rstrip("/")
    if security_url:
        checks["security"] = _http_check(security_url + "/api/integration/info")
        if not checks["security"]["ok"]:
            problems.append("Security недоступен (%s)" % security_url)
    else:
        warnings.append("Интеграция с Security не настроена (мастер /integration)")

    # MediaMTX (пути и читатели)
    mediamtx = {"ok": False}
    try:
        response = requests.get("http://127.0.0.1:9997/v3/paths/list", timeout=3)
        payload = response.json()
        items = payload.get("items") or []
        mediamtx = {
            "ok": True, "paths": len(items),
            "ready": sum(1 for item in items if item.get("ready")),
            "readers": sum(len(item.get("readers") or []) for item in items),
        }
        checks["mediamtx"] = mediamtx
        if items and mediamtx["ready"] == 0:
            problems.append("MediaMTX: ни один поток не готов")
    except Exception as exc:
        checks["mediamtx"] = {"ok": False, "error": str(exc)[:200]}
        problems.append("MediaMTX API недоступен (порт 9997)")

    # Аналитика: воркеры/детектор
    analytics_state = {"enabled": bool(analytics.get("enabled")), "workers": 0, "frames": 0}
    try:
        from vhs_analytics import bootstrap as analytics_bootstrap  # noqa: WPS433
        manager = getattr(analytics_bootstrap, "_LAST_MANAGER", None)
        if manager is not None:
            stats = manager.stats() if hasattr(manager, "stats") else {}
            analytics_state.update(stats if isinstance(stats, dict) else {})
        checks["analytics"] = analytics_state
    except Exception as exc:
        warnings.append("Аналитика: состояние недоступно (%s)" % str(exc)[:120])
        checks["analytics"] = analytics_state

    # Архив
    archive = cfg.get("archive") if isinstance(cfg.get("archive"), dict) else {}
    archive_state = {"enabled": bool(archive.get("enabled")), "mode": archive.get("mode")}
    try:
        archive_path = Path(str(archive.get("path") or (LOG_DIR / "archive")))
        if archive_path.exists():
            clips = list(archive_path.rglob("*.mp4"))
            size = sum(item.stat().st_size for item in clips)
            free = shutil.disk_usage(str(archive_path)).free
            archive_state.update({"clips": len(clips), "size_gb": round(size / 1024 ** 3, 2),
                                  "free_gb": round(free / 1024 ** 3, 1),
                                  "path": str(archive_path)})
            if free < 5 * 1024 ** 3:
                problems.append("Мало места под архив: %.1f ГБ" % (free / 1024 ** 3))
        else:
            warnings.append("Папка архива не существует: %s" % archive_path)
        checks["archive"] = archive_state
    except Exception as exc:
        warnings.append("Архив: ошибка проверки (%s)" % str(exc)[:120])

    # БД (аудит/архивный индекс)
    db_state = {}
    for name, path in (("audit", AUDIT_DB),):
        try:
            con = sqlite3.connect(str(path), timeout=3)
            integrity = con.execute("PRAGMA quick_check").fetchone()[0]
            size = path.stat().st_size
            con.close()
            db_state[name] = {"ok": integrity == "ok", "size_kb": round(size / 1024, 1)}
            if integrity != "ok":
                problems.append("БД %s: %s" % (name, integrity))
        except Exception as exc:
            db_state[name] = {"ok": False, "error": str(exc)[:120]}
            problems.append("БД %s недоступна" % name)
    checks["databases"] = db_state

    # Очереди: события JSONL и буфер архива
    try:
        jsonl = LOG_DIR / "alpr_events.jsonl"
        lines = 0
        if jsonl.exists():
            with open(jsonl, "rb") as handle:
                for _ in handle:
                    lines += 1
        rings = list((LOG_DIR / "ring").rglob("seg_*.mp4")) if (LOG_DIR / "ring").exists() else []
        checks["queues"] = {"events_jsonl": lines, "ring_segments": len(rings)}
    except Exception as exc:
        checks["queues"] = {"error": str(exc)[:120]}

    # Система
    try:
        usage = shutil.disk_usage(str(LOG_DIR))
        checks["system"] = {
            "cpu": os.cpu_count(),
            "free_gb": round(usage.free / 1024 ** 3, 1),
            "log_dir_mb": round(sum(f.stat().st_size for f in LOG_DIR.glob("*") if f.is_file()) / 1024 ** 2, 1),
        }
        if usage.free < 2 * 1024 ** 3:
            problems.append("Мало места на диске логов: %.1f ГБ" % (usage.free / 1024 ** 3))
    except Exception:
        pass

    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "host": socket.gethostname(),
        "platform": platform.platform(),
        "checks": checks,
        "problems": problems,
        "warnings": warnings,
        "ok": not problems,
    }


# ----------------------------------------------------------------------
# Prometheus
# ----------------------------------------------------------------------
def prometheus_metrics() -> str:
    status = collect_status()
    checks = status.get("checks") or {}
    lines = [
        "# HELP vhs_viewer_up Viewer process is up",
        "# TYPE vhs_viewer_up gauge",
        "vhs_viewer_up 1",
        "# HELP vhs_service_up External service availability (1/0)",
        "# TYPE vhs_service_up gauge",
    ]
    for name in ("streamer", "security", "mediamtx"):
        check = checks.get(name) or {}
        lines.append('vhs_service_up{service="%s"} %d' % (name, 1 if check.get("ok") else 0))
    mediamtx = checks.get("mediamtx") or {}
    lines += [
        "# HELP vhs_streams_total Streams known to MediaMTX",
        "# TYPE vhs_streams_total gauge",
        "vhs_streams_total %d" % int(mediamtx.get("paths") or 0),
        "# HELP vhs_streams_ready Ready streams",
        "# TYPE vhs_streams_ready gauge",
        "vhs_streams_ready %d" % int(mediamtx.get("ready") or 0),
        "# HELP vhs_stream_readers Active readers",
        "# TYPE vhs_stream_readers gauge",
        "vhs_stream_readers %d" % int(mediamtx.get("readers") or 0),
    ]
    archive = checks.get("archive") or {}
    lines += [
        "# HELP vhs_archive_clips Clips in archive",
        "# TYPE vhs_archive_clips gauge",
        "vhs_archive_clips %d" % int(archive.get("clips") or 0),
        "# HELP vhs_archive_size_gb Archive size in GB",
        "# TYPE vhs_archive_size_gb gauge",
        "vhs_archive_size_gb %.2f" % float(archive.get("size_gb") or 0),
        "# HELP vhs_disk_free_gb Free disk space in GB",
        "# TYPE vhs_disk_free_gb gauge",
        "vhs_disk_free_gb %.1f" % float((checks.get("system") or {}).get("free_gb") or 0),
        "# HELP vhs_problems Detected problems",
        "# TYPE vhs_problems gauge",
        "vhs_problems %d" % len(status.get("problems") or []),
    ]
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------
# Syslog
# ----------------------------------------------------------------------
def setup_syslog() -> None:
    cfg = observability_cfg().get("syslog")
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 514)
    protocol = str(cfg.get("protocol") or "udp").lower()
    socktype = socket.SOCK_STREAM if protocol == "tcp" else socket.SOCK_DGRAM
    try:
        handler = SysLogHandler(address=(host, port), socktype=socktype)
        handler.setFormatter(logging.Formatter("vhs-viewer[%(process)d]: %(levelname)s %(message)s"))
        logging.getLogger().addHandler(handler)
        log.info("syslog включён: %s:%s/%s", host, port, protocol)
    except Exception:
        log.exception("не удалось включить syslog")


# ----------------------------------------------------------------------
# Диагностический пакет
# ----------------------------------------------------------------------
def _redact(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(token in lowered for token in ("password", "token", "secret", "key")):
                out[key] = "***"
            else:
                out[key] = _redact(item)
        return out
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _readme(status: dict, hint: str) -> str:
    problems = status.get("problems") or []
    warnings = status.get("warnings") or []
    checks = status.get("checks") or {}
    lines = [
        "# Диагностический пакет VHS-Viewer",
        "",
        "Сформирован: " + status.get("checked_at", ""),
        "Хост: " + status.get("host", ""),
        "",
        "## Ситуация",
        hint or "Описание не указано (добавьте шаги воспроизведения).",
        "",
        "## Состояние подсистем",
    ]
    for name, check in checks.items():
        lines.append("- %s: %s" % (name, json.dumps(check, ensure_ascii=False)[:300]))
    lines += ["", "## Проблемы"]
    if problems:
        lines += ["- " + item for item in problems]
    else:
        lines.append("- не обнаружено")
    lines += ["", "## Предупреждения"]
    lines += ["- " + item for item in warnings] if warnings else ["- нет"]
    lines += [
        "",
        "## Путь решения (автоматические рекомендации)",
        "- Streamer недоступен → проверить сервис на ARM и порт 8100, затем analytics.streamer_url.",
        "- Security недоступен → проверить порт 8300 и ingest-токен в мастере интеграции.",
        "- MediaMTX недоступен → проверить процесс MediaMTX и порт 9997.",
        "- Мало места → увеличить квоту/срок хранения архива или почистить диск.",
        "- Ошибки БД → проверить права на logs/ и целостность audit.db.",
        "",
        "## Что внутри пакета",
        "- status.json — снимок состояния подсистем;",
        "- config.redacted.yaml — конфигурация без секретов;",
        "- logs/*.log* — текущие и ротированные логи;",
        "- audit-tail.json — последние действия пользователей;",
        "- env.txt — версии Python/ОС;",
        "- README.md — этот файл.",
    ]
    return "\n".join(lines)


def build_diagnostics(hint: str = "") -> Path:
    """Создаёт zip с логами, статусом и рекомендациями; возвращает путь."""
    status = collect_status()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bundle = LOG_DIR / "diagnostics" / ("vhs-diagnostics-%s.zip" % stamp)
    bundle.parent.mkdir(parents=True, exist_ok=True)
    audit = get_audit().tail(limit=200)
    cfg = _redact(load_config())
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", _readme(status, hint))
        archive.writestr("status.json", json.dumps(status, ensure_ascii=False, indent=2))
        archive.writestr("config.redacted.yaml", yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
        archive.writestr("audit-tail.json", json.dumps(audit, ensure_ascii=False, indent=2))
        archive.writestr("env.txt", "python=%s\nplatform=%s\nhost=%s\n" % (
            platform.python_version(), platform.platform(), socket.gethostname()))
        for item in sorted(LOG_DIR.glob("*.log*")):
            try:
                if item.stat().st_size <= 20 * 1024 * 1024:
                    archive.write(item, arcname="logs/" + item.name)
            except Exception:
                continue
    return bundle
