"""Сопряжение VHS-Viewer с VHS-Streamer и VHS-Security."""

from __future__ import annotations

import os
from pathlib import Path

import requests
from flask import Blueprint, jsonify, render_template

import auth as auth_mod
from __version__ import __version__

integration_bp = Blueprint("integrations", __name__)

def _viewer_cfg() -> dict:
    """Конфиг Viewer: актуальные адреса Streamer/Security и ключи."""
    try:
        import yaml

        cfg = yaml.safe_load((Path(__file__).resolve().parent / "viewer_config.yaml")
                             .read_text(encoding="utf-8-sig")) or {}
    except Exception:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _partner_targets() -> list:
    cfg = _viewer_cfg()
    analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
    security = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
    streamer_url = str(analytics.get("streamer_url") or os.environ.get("VHS_STREAMER_URL", "")).rstrip("/")
    security_url = str(security.get("url") or os.environ.get("VHS_SECURITY_URL", "")).rstrip("/")
    security_key = str(security.get("token") or os.environ.get("VHS_SECURITY_INGEST_TOKEN", ""))
    streamer_key = str(os.environ.get("VHS_STREAMER_KEY", ""))
    return [
        ("Streamer", "Камеры, RTSP и архив", streamer_url, streamer_key),
        ("Security", "Карта объекта и тревоги", security_url, security_key),
    ]


def _probe(url: str, key: str = "") -> tuple[bool, str]:
    """Сервис считается живым при любом HTTP-ответе, кроме 5xx/сетевой ошибки.

    401/403 означают, что сервис работает, но требует ключ — это не «недоступен».
    """
    if not url:
        return False, "URL не задан"
    headers = {"X-VHS-Key": key, "X-Ingest-Token": key} if key else {}
    try:
        response = requests.get(url.rstrip("/") + "/api/integration/info",
                                headers=headers, timeout=3)
    except requests.RequestException as exc:
        return False, "нет связи: %s" % str(exc)[:80]
    if response.status_code >= 500:
        return False, "HTTP %s" % response.status_code
    if response.status_code in (401, 403):
        return True, "онлайн, требует ключ"
    return True, "онлайн"


@integration_bp.get("/api/integration/info")
def info():
    return jsonify({
        "app": "VHS-Viewer",
        "version": __version__,
        "role": "analytics",
        "auth": {"header": "X-VHS-Key", "aliases": ["X-Ingest-Token"]},
        "capabilities": ["alpr", "objects", "events", "messaging", "multi_streamer"],
        "endpoints": {
            "state": "/api/integration/state",
            "events": "/api/integration/events",
            "info": "/api/integration/info",
        },
    })


@integration_bp.get("/api/integration/partners")
@auth_mod.login_required
def partners():
    result = []
    for name, purpose, url, key in _partner_targets():
        ok, detail = _probe(url, key)
        result.append({"name": name, "purpose": purpose, "url": url,
                       "online": ok, "detail": detail})
    return jsonify({"app": "VHS-Viewer", "partners": result})


@integration_bp.get("/system")
@auth_mod.login_required
def system_page():
    statuses = []
    for name, purpose, url, key in _partner_targets():
        online, detail = _probe(url, key)
        statuses.append((name, purpose, url, online, detail))
    return render_template("system.html", partners=statuses)
