"""
VHS-Viewer — компактный веб-клиент для просмотра потоков VHS-Streamer.

Возможности:
    * Несколько серверов VHS-Streamer, загрузка потоков через публичный API.
    * Ручное добавление потоков, выбор и раскладка сетки.
    * Авторизация (сессии + login), управление пользователями (admin).
    * Страница событий (/events) с фильтрами и удалением (admin).
    * Страница аналитики (/analytics) со счётчиками по камерам.
    * Per-camera настройки аналитики (enabled/plates/objects/every/imgsz).
    * Страница реле (/relay) — список HTTP-реле с per-relay whitelist.
    * Страница уведомлений (/messaging) — Telegram / MAX / webhook.
    * Страница «Железо» (/hardware) — профиль, рекомендации, auto_tune.
    * Встроенная аналитика (autostart) — без отдельного run_analytics.py.
    * Страница ботов (/bots) — управление ботами для событий аналитики.
НЕ входит в проект:
    * Домофон, звонки в квартиры, кнопки «Открыть для звонящего» —
      это отдельный сервис VHS-Intercom (соседний репозиторий).
"""

import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
from urllib.parse import urlsplit
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from threading import Timer

from dotenv import load_dotenv
load_dotenv()

import requests
import yaml

try:
    import psutil
except ImportError:  # мониторинг не должен ломать Viewer
    psutil = None
from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)

import auth as auth_mod
from __version__ import (
    APP_FOOTER,
    APP_NAME,
    __author__,
    __copyright__,
    __license__,
    __url__,
    __version__,
)


# ----------------------------------------------------------------------
# Пути
# ----------------------------------------------------------------------
def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent.resolve()
    return Path(__file__).parent.resolve()


def resource_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS).resolve()
    return Path(__file__).parent.resolve()


BASE_DIR = app_dir()
RES_DIR = resource_dir()
CONFIG_PATH = BASE_DIR / "viewer_config.yaml"
LOGS_DIR = BASE_DIR / "logs"
EVENTS_JSONL = LOGS_DIR / "alpr_events.jsonl"
RELAY_LOG = LOGS_DIR / "relay.log"
SECURITY_URL = os.environ.get("VHS_SECURITY_URL", "http://127.0.0.1:8300").rstrip("/")
MESSAGES_LOG = LOGS_DIR / "messages.log"


# ----------------------------------------------------------------------
# Логирование
# ----------------------------------------------------------------------
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

_console = logging.StreamHandler()
_console.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
_file = RotatingFileHandler(LOG_DIR / "vhs-viewer.log", maxBytes=10 * 1024 * 1024,
                            backupCount=5, encoding="utf-8")
_file.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)

logging.basicConfig(
    level=logging.INFO,
    handlers=[_console, _file],
    force=True,
)
logger = logging.getLogger("vhs-viewer")

logger.info("security events target: %s", os.environ.get("VHS_SECURITY_EVENTS_URL") or "не задан")

try:
    import monitoring as vhs_monitoring
    vhs_monitoring.setup_syslog()
except Exception:
    logger.exception("monitoring init failed")

logger.info("=" * 60)
logger.info(APP_FOOTER)
logger.info("=" * 60)
logger.info("Логи: %s", LOG_DIR / "vhs-viewer.log")


# ----------------------------------------------------------------------
# Конфиг
# ----------------------------------------------------------------------
DEFAULT_CONFIG = {
    "title": "VHS-Viewer",
    "layout": "2x2",
    "servers": [],
    "streams": [],
    "security": {
        "auth_enabled": True,
        "session_lifetime_hours": 24,
        "users": [],
    },
    "integration": {
        "ingest_key": "",
        "service_name": "viewer",
    },
    "archive": {
        "enabled": False,
        "mode": "events",
        "path": "",
        "quota_gb": 50,
        "event_types": ["plate", "person", "vehicle", "animal"],
        "clip_seconds": 15,
        "cooldown_sec": 30,
        "rtsp_port": 8554,
        "ffmpeg_path": "",
        "cameras": [],
    },
}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        if not isinstance(cfg.get("servers"), list):
            cfg["servers"] = []
        if not isinstance(cfg.get("streams"), list):
            cfg["streams"] = []
        if not isinstance(cfg.get("security"), dict):
            cfg["security"] = dict(DEFAULT_CONFIG["security"])
        if not isinstance(cfg.get("integration"), dict):
            cfg["integration"] = dict(DEFAULT_CONFIG["integration"])
        if not isinstance(cfg.get("archive"), dict):
            cfg["archive"] = dict(DEFAULT_CONFIG["archive"])
        else:
            merged_archive = dict(DEFAULT_CONFIG["archive"])
            merged_archive.update(cfg["archive"])
            cfg["archive"] = merged_archive
        for srv in cfg.get("servers", []):
            if isinstance(srv, dict):
                srv["api_key"] = str(srv.get("api_key") or "").strip()
        _ingest_key = str(cfg["integration"].get("ingest_key") or "").strip()
        if _ingest_key:
            os.environ["VHS_SECURITY_INGEST_TOKEN"] = _ingest_key
        return cfg
    except Exception as e:
        logger.error("Ошибка чтения конфига: %s", e)
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    if not url.endswith("/"):
        url += "/"
    return url


def _normalize_server_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url.rstrip("/")


def _server_key(server: dict) -> str:
    """Ключ Streamer для конкретного подключения."""
    return str((server or {}).get("api_key") or "").strip()


def _vhs_headers(key: str) -> dict:
    """Единый внутренний заголовок + совместимые алиасы."""
    key = (key or "").strip()
    if not key:
        return {}
    return {
        "X-VHS-Key": key,
        "X-VHS-Service": "viewer",
        "X-API-Token": key,
    }


def _get_streamer_streams(server: dict, timeout: float = 6.0) -> list[dict]:
    """Потоки одного Streamer: при ключе — integration API, иначе public."""
    url = _normalize_server_url((server or {}).get("url", ""))
    if not url:
        return []
    key = _server_key(server)
    headers = _vhs_headers(key)
    endpoints = ["/api/integration/streams", "/api/public/streams"] if key else ["/api/public/streams"]
    last_error = None
    for endpoint in endpoints:
        try:
            response = requests.get(url + endpoint, headers=headers, timeout=timeout)
            if response.status_code == 401 and endpoint.startswith("/api/integration"):
                last_error = "HTTP 401: неверный ключ Streamer"
                continue
            if not response.ok:
                last_error = f"HTTP {response.status_code}"
                continue
            data = response.json() or {}
            streams = data.get("streams") or []
            if isinstance(streams, list):
                return [s for s in streams if isinstance(s, dict)]
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
    raise RuntimeError(last_error or "Streamer не вернул потоки")


def _normalize_plate(text: str) -> str:
    """Верхний регистр, только буквы/цифры. Та же логика, что в relay.py."""
    return re.sub(r"[^А-ЯA-Z0-9]", "", (text or "").upper())


# ----------------------------------------------------------------------
# Flask
# ----------------------------------------------------------------------

SESSION_SECRET_FILE = BASE_DIR / "logs" / ".session_secret"


def _load_secret_key() -> str:
    """Ключ сессий: VIEWER_SECRET из окружения или случайный файл."""
    from_env = os.environ.get("VIEWER_SECRET", "").strip()
    if from_env:
        return from_env
    try:
        if SESSION_SECRET_FILE.exists():
            value = SESSION_SECRET_FILE.read_text(encoding="utf-8").strip()
            if len(value) >= 32:
                return value
        value = __import__("secrets").token_urlsafe(48)
        SESSION_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        SESSION_SECRET_FILE.write_text(value, encoding="utf-8")
        try:
            os.chmod(SESSION_SECRET_FILE, 0o600)
        except OSError:
            pass
        return value
    except OSError:
        logger.warning("Не удалось сохранить ключ сессий, использую временный")
        return __import__("secrets").token_urlsafe(48)


def _safe_next(target: str | None, fallback: str) -> str:
    """Разрешает редирект только на локальный путь (без open redirect)."""
    value = (target or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return fallback
    return value

app = Flask(
    __name__,
    template_folder=str(RES_DIR / "templates"),
)
app.secret_key = _load_secret_key()

app.jinja_env.globals["streamer_link"] = lambda: _streamer_link()
app.jinja_env.globals["security_link"] = lambda: _security_link()


_EXT_LINKS = {"ts": {}, "ok": {}}


def _external_online(base: str) -> bool:
    """Доступность внешнего сервиса (кэш 15 секунд)."""
    import time as _time

    now = _time.time()
    cached = _EXT_LINKS["ts"].get(base)
    if cached is not None and now - cached < 15:
        return bool(_EXT_LINKS["ok"].get(base))
    ok = False
    try:
        response = requests.get(base + "/api/integration/info", timeout=2)
        ok = response.status_code < 500
    except Exception:
        ok = False
    _EXT_LINKS["ts"][base] = now
    _EXT_LINKS["ok"][base] = ok
    return ok


def _streamer_link() -> str:
    cfg = load_config()
    analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
    base = str(analytics.get("streamer_url") or "").rstrip("/")
    return base if base and _external_online(base) else ""


def _security_link() -> str:
    cfg = load_config()
    section = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
    base = str(section.get("url") or "").rstrip("/")
    return base if base and _external_online(base) else ""



# ======================================================================
# Heartbeat в Streamer: пока Viewer жив, motion-детектор на Streamer спит
# ======================================================================
def _viewer_heartbeat_loop():
    import socket as _socket
    import time as _time

    while True:
        try:
            cfg = load_config()
            analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
            url = str(analytics.get("streamer_url") or "").rstrip("/")
            key = os.environ.get("VHS_STREAMER_KEY", "").strip()
            if url:
                response = requests.post(
                    url + "/api/integration/viewer/heartbeat",
                    json={"name": _socket.gethostname(), "role": "analytics"},
                    headers={"X-VHS-Key": key, "X-VHS-Service": "viewer"},
                    timeout=5,
                )
                if response.status_code == 401:
                    logger.warning("Viewer heartbeat: Streamer отклонил ключ")
        except Exception as exc:
            logger.debug("Viewer heartbeat failed: %s", exc)
        _time.sleep(30)

threading.Thread(target=_viewer_heartbeat_loop, name="viewer-heartbeat", daemon=True).start()
logger.info("heartbeat в Streamer запущен")


_audit = None
try:
    import monitoring as vhs_monitoring
    _audit = vhs_monitoring.get_audit()
except Exception:
    _audit = None


@app.after_request
def _audit_request(response):
    try:
        if _audit is None:
            return response
        method = request.method.upper()
        path = request.path or ""
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            user = getattr(g, "user", None) or {}
            actor = user.get("username") if isinstance(user, dict) else ""
            role = user.get("role") if isinstance(user, dict) else ""
            action = "login" if path == "/login" else (method + " " + path)
            target = ""
            details = ""
            if path == "/login":
                username = (request.form.get("username") or "").strip()
                actor = username or actor
                ok = response.status_code in (301, 302, 303)
                action = "login_ok" if ok else "login_failed"
                details = "вход " + ("успешен" if ok else "отклонён")
                if not ok:
                    logger.warning("Неудачный вход: %s (%s)", username, request.remote_addr)
            else:
                payload = request.get_json(silent=True)
                if isinstance(payload, dict):
                    target = str(payload.get("path") or payload.get("name") or payload.get("url") or "")[:300]
            _audit.record(
                action=action, actor=actor or "", role=role or "",
                ip=request.remote_addr or "", target=target,
                status=response.status_code, details=details,
            )
    except Exception:
        logger.exception("audit hook failed")
    return response



# ----------------------------------------------------------------------
# CSRF-защита
# ----------------------------------------------------------------------
CSRF_HEADER = "X-CSRF-Token"
CSRF_EXEMPT = (
    re.compile(r"^/api/relay/[^/]+/open$"),
    re.compile(r"^/api/bots/[^/]+/config$"),
    # Внутренний PTZ: Security → Viewer, авторизация по X-VHS-Key.
    re.compile(r"^/api/integration/ptz/"),
    # Архив: Security → Viewer, авторизация по X-VHS-Key.
    re.compile(r"^/api/integration/archive/"),
)


def _csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = __import__("secrets").token_urlsafe(32)
        session["_csrf"] = token
    return token


def _csrf_exempt(path: str) -> bool:
    return any(pattern.match(path) for pattern in CSRF_EXEMPT)


@app.before_request
def _csrf_protect():
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return None
    if _csrf_exempt(request.path or ""):
        return None
    expected = session.get("_csrf")
    provided = request.headers.get(CSRF_HEADER) or request.form.get("_csrf", "")
    if not expected or not provided or not hmac.compare_digest(str(expected).encode("utf-8"), str(provided).encode("utf-8")):
        if request.path.startswith("/api/") or "application/json" in request.headers.get(
            "Accept", ""
        ):
            return jsonify({"error": "csrf", "detail": "invalid csrf token"}), 403
        return "CSRF token missing or invalid", 403
    return None


@app.context_processor
def _csrf_context():
    return {"csrf_token": _csrf_token}


CSRF_SCRIPT = """<script>
(function () {
  var token = %r;
  if (!token) { return; }
  window.CSRF_TOKEN = token;
  var originalFetch = window.fetch;
  window.fetch = function (url, options) {
    options = options || {};
    var headers = new Headers(options.headers || {});
    if (!headers.has("X-CSRF-Token")) { headers.set("X-CSRF-Token", token); }
    options.headers = headers;
    return originalFetch(url, options);
  };
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("form").forEach(function (form) {
      if (form.querySelector("input[name=_csrf]")) { return; }
      var input = document.createElement("input");
      input.type = "hidden";
      input.name = "_csrf";
      input.value = token;
      form.appendChild(input);
    });
  });
})();
</script>"""


@app.after_request
def _csrf_inject(response):
    if response.mimetype == "text/html" and response.status_code < 400:
        try:
            html = response.get_data(as_text=True)
            if "</body>" in html and "window.CSRF_TOKEN" not in html:
                # Токен нужен и при входе через SSO/прямой POST: до этого
                # session["_csrf"] мог не создаваться, и WHEP получал 403 csrf.
                token = _csrf_token()
                if token:
                    html = html.replace("</body>", CSRF_SCRIPT % token + "</body>", 1)
                    response.set_data(html)
        except RuntimeError:
            pass
    return response


_startup_config = load_config()
app.config["VIEWER_CONFIG"] = _startup_config
app.config.update(
    SESSION_COOKIE_NAME="vhs_viewer_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("VIEWER_HTTPS", "") == "1",
)
auth_mod.apply_session_lifetime(app, _startup_config)
from integration_api import integration_bp
app.register_blueprint(integration_bp)


# ======================================================================
# Аутентификация
# ======================================================================


_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_WINDOW = 600
_LOGIN_LIMIT = 10


def _login_rate_limited(key: str) -> bool:
    now = time.time()
    attempts = [t for t in _LOGIN_ATTEMPTS.get(key, []) if now - t < _LOGIN_WINDOW]
    _LOGIN_ATTEMPTS[key] = attempts
    return len(attempts) >= _LOGIN_LIMIT


def _login_failed(key: str) -> None:
    _LOGIN_ATTEMPTS.setdefault(key, []).append(time.time())

@app.route("/login", methods=["GET", "POST"])
def login():
    sec = _security_cfg()
    if not sec.get("auth_enabled", True):
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        client = request.headers.get("X-Forwarded-For", request.remote_addr or "?")
        client = client.split(",")[0].strip()
        if _login_rate_limited(client):
            error = "Слишком много попыток входа. Подождите 10 минут."
            return render_template("login.html", error=error, footer=APP_FOOTER)
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        if auth_mod.do_login(u, p):
            _LOGIN_ATTEMPTS.pop(client, None)
            nxt = _safe_next(request.args.get("next"), url_for("index"))
            response = redirect(nxt)
            sec = _security_cfg()
            user = session.get("user") or {}
            return auth_mod.vhs_sso.set_cookie(
                response, (sec.get("sso_secret") or "").strip(),
                user.get("username", u), user.get("role", "admin"),
            )
        _login_failed(client)
        error = "Неверный логин или пароль"
        logger.warning("Неудачная попытка входа: %s", u)

    return render_template(
        "login.html",
        error=error,
        footer=APP_FOOTER,
    )


@app.route("/logout")
def logout():
    auth_mod.do_logout()
    response = redirect(url_for("login"))
    return auth_mod.vhs_sso.clear_cookie(response)


def _security_cfg():
    cfg = load_config()
    return cfg.get("security", {}) or {}


# ======================================================================
# Главная
# ======================================================================
def _enrich_stream_urls(cfg: dict) -> dict:
    """Подставляет WebRTC URL из всех Streamer; конфиг на диске не меняет."""
    servers = [s for s in (cfg.get("servers") or []) if isinstance(s, dict) and s.get("url")]
    if not servers:
        base = (os.environ.get("VHS_STREAMER_URL") or "").strip().rstrip("/")
        key = (os.environ.get("VHS_STREAMER_API_TOKEN") or "").strip()
        if base and key:
            servers = [{"name": "env", "url": base, "api_key": key}]

    by_origin_path = {}
    by_path = {}
    for srv in servers:
        srv_origin = urlsplit(_normalize_server_url(srv.get("url", ""))).netloc
        try:
            streams = _get_streamer_streams(srv, timeout=4)
        except Exception:
            continue
        for item in streams:
            path = str(item.get("path") or "").rstrip("/")
            url = str(item.get("webrtc_url") or "")
            if path and url:
                by_origin_path[(srv_origin, path)] = url
                # запасной путь — только если путь уникален
                if path in by_path:
                    by_path[path] = None
                else:
                    by_path[path] = url

    for stream in cfg.get("streams", []):
        current = str(stream.get("url") or "")
        if not current:
            continue
        parsed = urlsplit(current)
        path = parsed.path.rstrip("/")
        replacement = by_origin_path.get((parsed.netloc, path))
        if replacement is None:
            replacement = by_path.get(path)
        if replacement:
            stream["url"] = replacement
    return cfg


@app.route("/")
@auth_mod.login_required
def index():
    cfg = _enrich_stream_urls(load_config())
    return render_template(
        "index.html",
        cfg=cfg,
        version=__version__,
        author=__author__,
        app_footer=APP_FOOTER,
        user=g.user,
    )


def _public_ptz_caps(force: bool = False) -> dict:
    """Возможности без служебного ключа Streamer."""
    result = {}
    for cam_id, info in _ptz_capabilities(force).items():
        item = {k: v for k, v in info.items() if k != "server_key"}
        result[str(cam_id)] = item
    return result


@app.get("/api/ptz/capabilities")
@auth_mod.login_required
def api_ptz_capabilities():
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify({"cameras": _public_ptz_caps(force)})


@app.post("/api/ptz/<camera_id>/<path:action>")
@auth_mod.admin_required
def api_ptz_command(camera_id: str, action: str):
    status, body = _ptz_request(camera_id, action, request.get_json(silent=True) or {})
    return jsonify(body), status


@app.get("/api/integration/ptz/capabilities")
def integration_ptz_capabilities():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({"cameras": _public_ptz_caps()})


@app.post("/api/integration/ptz/<camera_id>/<path:action>")
def integration_ptz_command(camera_id: str, action: str):
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    status, body = _ptz_request(camera_id, action, request.get_json(silent=True) or {})
    return jsonify(body), status


@app.route("/settings")
@auth_mod.admin_required
def settings_page():
    """Настройки Viewer живут в модальном окне главной; /settings — вход."""
    return redirect(url_for("index", settings=1))


_VIEWER_NET_STATE = {"ts": 0.0, "sent": 0, "recv": 0}

# PTZ: возможности кэшируются, чтобы не дёргать ONVIF на каждый рендер.
_PTZ_CACHE = {"ts": 0.0, "data": {}}
_PTZ_TTL = 60.0


def _ptz_servers() -> list[dict]:
    cfg = load_config()
    servers = [s for s in (cfg.get("servers") or []) if isinstance(s, dict) and s.get("url")]
    if not servers:
        base = (os.environ.get("VHS_STREAMER_URL") or "").strip().rstrip("/")
        key = (os.environ.get("VHS_STREAMER_API_TOKEN") or "").strip()
        if base and key:
            servers = [{"name": "env", "url": base, "api_key": key}]
    return servers


def _ptz_capabilities(force: bool = False) -> dict:
    now = time.time()
    if not force and now - _PTZ_CACHE["ts"] < _PTZ_TTL:
        return _PTZ_CACHE["data"]
    result = {}
    for srv in _ptz_servers():
        url = _normalize_server_url(srv.get("url", ""))
        if not url:
            continue
        try:
            response = requests.get(
                url + "/api/ptz/capabilities",
                headers=_vhs_headers(_server_key(srv)),
                timeout=5,
            )
            if not response.ok:
                continue
            cameras = (response.json() or {}).get("cameras") or {}
        except (requests.RequestException, ValueError):
            continue
        for cam_id, info in cameras.items():
            if not isinstance(info, dict) or not info.get("has_ptz"):
                continue
            item = dict(info)
            item["camera_id"] = str(cam_id)
            item["server"] = srv.get("name") or url
            item["server_url"] = url
            item["server_key"] = _server_key(srv)
            result.setdefault(str(cam_id), item)
    _PTZ_CACHE["data"] = result
    # Пустой ответ не кэшируем надолго: Streamer мог быть ещё не готов.
    # Иначе после перезапуска/смены раскладки PTZ пропадает на минуту.
    _PTZ_CACHE["ts"] = now if result else now - _PTZ_TTL + 10
    return result


def _ptz_request(camera_id: str, action: str, payload: dict | None = None):
    caps = _ptz_capabilities()
    cap = caps.get(str(camera_id))
    if not cap:
        return 404, {"ok": False, "error": "PTZ для камеры недоступен"}
    action = str(action or "").strip().strip("/")
    if action not in ("move", "stop", "home", "invert", "preset/goto", "preset/set", "preset/remove", "focus", "iris", "info"):
        return 400, {"ok": False, "error": "неизвестное PTZ-действие"}
    payload = dict(payload or {})
    if action != "info":
        payload.setdefault("profile_token", cap.get("profile_token"))
    url = f"{cap['server_url']}/api/cameras/{camera_id}/ptz/{action}"
    try:
        headers = _vhs_headers(str(cap.get("server_key") or ""))
        if action == "info":
            response = requests.get(url, headers=headers, timeout=10)
        else:
            headers["Content-Type"] = "application/json"
            response = requests.post(url, headers=headers, json=payload or {}, timeout=10)
        try:
            body = response.json()
        except ValueError:
            body = {"ok": response.ok, "text": response.text[:300]}
        if action == "invert":
            _PTZ_CACHE["ts"] = 0
        return response.status_code, body
    except requests.RequestException as exc:
        return 502, {"ok": False, "error": str(exc)}


@app.get("/api/system/stats")
@auth_mod.login_required
def api_system_stats():
    """CPU/RAM/диски/сеть для мониторинга в подвале Viewer."""
    if psutil is None:
        return jsonify({"ok": False, "error": "psutil не установлен"}), 200
    try:
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        ram = {
            "percent": round(vm.percent, 1),
            "used_mb": round((vm.total - vm.available) / 1024 / 1024, 1),
            "total_mb": round(vm.total / 1024 / 1024, 1),
        }
        disks = []
        seen = set()
        for p in psutil.disk_partitions(all=False):
            if "cdrom" in (p.opts or "").lower() or p.mountpoint in seen:
                continue
            seen.add(p.mountpoint)
            try:
                u = psutil.disk_usage(p.mountpoint)
            except (PermissionError, OSError):
                continue
            label = (p.device or p.mountpoint).rstrip("\\/")
            if label.endswith(":"):
                label = label[:-1]
            disks.append({
                "label": label,
                "mount": p.mountpoint,
                "percent": round(u.percent, 1),
            })

        counters = psutil.net_io_counters()
        now = time.time()
        sent = int(counters.bytes_sent or 0)
        recv = int(counters.bytes_recv or 0)
        elapsed = now - float(_VIEWER_NET_STATE.get("ts") or 0.0)
        sent_mbps = recv_mbps = None
        if elapsed > 0.05 and _VIEWER_NET_STATE.get("ts"):
            sent_mbps = round((sent - _VIEWER_NET_STATE["sent"]) * 8 / elapsed / 1_000_000, 2)
            recv_mbps = round((recv - _VIEWER_NET_STATE["recv"]) * 8 / elapsed / 1_000_000, 2)
        _VIEWER_NET_STATE.update({"ts": now, "sent": sent, "recv": recv})

        return jsonify({
            "ok": True,
            "cpu": {"percent": round(cpu, 1)},
            "ram": ram,
            "disks": disks,
            "network": {"sent_mbps": sent_mbps, "recv_mbps": recv_mbps},
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 200


@app.route("/about")
@auth_mod.login_required
def about_page():
    return render_template(
        "about.html",
        info={
            "version": __version__,
            "author": __author__,
            "copyright": __copyright__,
            "license": __license__,
            "url": __url__,
        },
        user=g.user,
    )


# ======================================================================
# Первый запуск — мастер настройки
# ======================================================================
SETUP_FLAG = "_setup_complete"


def _is_setup_complete() -> bool:
    """True, если viewer_config.yaml существует и содержит _setup_complete: true."""
    if not CONFIG_PATH.exists():
        return False
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return bool(cfg.get(SETUP_FLAG))
    except Exception:
        return False


def _reset_logs_on_setup():
    """
    Очищает журналы событий/реле/уведомлений и снапшоты.
    vhs-viewer.log НЕ трогает — он открыт текущим процессом (WinError 32).
    """
    cleared = []
    for name in ("alpr_events.jsonl", "relay.log", "messages.log"):
        p = LOGS_DIR / name
        if p.exists():
            try:
                p.write_text("", encoding="utf-8")
                cleared.append(name)
            except Exception:
                logger.warning("setup: не удалось очистить %s", name)

    snaps_dir = LOGS_DIR / "snapshots"
    if snaps_dir.exists():
        try:
            for f in snaps_dir.glob("*.jpg"):
                try:
                    f.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    logger.info("setup: очищены журналы: %s", cleared or "нет файлов")


def _complete_setup(
    streamer_url: str,
    username: str,
    password: str,
    clear_logs: bool,
    streamer_key: str = "",
) -> None:
    """Создаёт свежий viewer_config.yaml с флагом _setup_complete."""
    # 1. Бэкап существующего конфига (если есть)
    if CONFIG_PATH.exists():
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = CONFIG_PATH.with_name(f"viewer_config.yaml.bak.{ts}")
        try:
            CONFIG_PATH.replace(backup)
            logger.info("setup: старый конфиг сохранён как %s", backup.name)
        except Exception:
            logger.exception("setup: не удалось сделать бэкап конфига")

    # 2. Свежий конфиг
    url = streamer_url.rstrip("/")
    cfg = {
        SETUP_FLAG: True,
        "title": "VHS-Viewer",
        "layout": "2x2",
        "servers": [{"name": "local", "url": url, "api_key": (streamer_key or "").strip()}],
        "streams": [],
        "integration": {
            "service_name": "viewer",
            "ingest_key": __import__("secrets").token_urlsafe(32),
        },
        "security": {
            "auth_enabled": True,
            "session_lifetime_hours": 24,
            "users": [
                {
                    "username": username,
                    "password": auth_mod.hash_password(password),
                    "role": "admin",
                },
            ],
        },
        "analytics": {
            "enabled": True,
            "autostart": True,
            "auto_tune": True,
            "streamer_url": url,
            "rtsp_base": None,
            "poll_interval": 15,
            "conf_threshold": 0.5,
            "object_model": "yolov8n.pt",
            "object_conf": 0.4,
            "object_imgsz": 640,
            "analyze_every_n": 1,
            "intra_op_num_threads": None,
            "cameras": {
                "default": {
                    "enabled": False,
                    "plates": False,
                    "objects": [],
                },
            },
        },
        "relay": {"relays": []},
        "messaging": {"channels": []},
    }

    # 3. Сохраняем
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg
    try:
        auth_mod.apply_session_lifetime(app, cfg)
    except Exception:
        pass

    # 4. Логи — опционально
    if clear_logs:
        _reset_logs_on_setup()




@app.after_request
def _security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    return response

@app.before_request
def _ensure_setup():
    """Пока setup не завершён — все запросы ведут на /setup."""
    if _is_setup_complete():
        return None

    path = request.path or ""
    allowed = ("/setup", "/static/", "/favicon.ico")
    if any(path.startswith(p) for p in allowed):
        return None

    if path.startswith("/api/"):
        return jsonify(
            {
                "error": "setup required",
                "setup_url": "/setup",
            }
        ), 503

    return redirect(url_for("setup_page"))


@app.route("/setup", methods=["GET", "POST"])
def setup_page():
    if _is_setup_complete():
        return redirect(url_for("index"))

    error = None
    warning = None

    # Предупреждение, если конфиг уже был (пришёл из проекта / старой версии)
    if CONFIG_PATH.exists() and request.method == "GET":
        warning = (
            "Найден существующий viewer_config.yaml. "
            "Он будет сохранён в бэкап как "
            "viewer_config.yaml.bak.<время> и заменён новым."
        )

    if request.method == "POST":
        streamer_url = (request.form.get("streamer_url") or "").strip()
        streamer_key = (request.form.get("streamer_key") or "").strip()
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        password2 = request.form.get("password2") or ""
        clear_logs = request.form.get("clear_logs") == "on"

        errors = []
        if not streamer_url:
            errors.append("URL Streamer обязателен")
        elif not streamer_url.startswith(("http://", "https://")):
            errors.append("URL должен начинаться с http:// или https://")

        if not username:
            errors.append("Логин администратора обязателен")
        elif len(username) < 3:
            errors.append("Логин: минимум 3 символа")

        if not password:
            errors.append("Пароль обязателен")
        elif len(password) < 10:
            errors.append("Пароль: минимум 10 символов")
        elif password != password2:
            errors.append("Пароли не совпадают")
        elif password.lower() in ("admin", "viewer", "password", "123456", "change-me"):
            errors.append("Пароль слишком простой, выберите другой")
        elif not (re.search(r"[^\W\d_]", password) and re.search(r"\d", password)):
            errors.append("Пароль: минимум 10 символов, буквы и цифры")

        if errors:
            error = "; ".join(errors)
        else:
            try:
                _complete_setup(streamer_url, username, password, clear_logs, streamer_key)
                logger.info("setup: завершён, admin=%s", username)

                # Автологин
                session["user"] = {"username": username, "role": "admin"}
                session.permanent = True

                # Запускаем аналитику динамически (при старте она пропускалась)
                try:
                    _start_embedded_analytics()
                except Exception:
                    logger.exception("setup: не удалось запустить аналитику")

                return redirect(url_for("index"))
            except Exception as e:
                logger.exception("setup: ошибка сохранения")
                error = f"Не удалось сохранить конфигурацию: {e}"

    return render_template(
        "setup.html",
        error=error,
        warning=warning,
        default_streamer="http://127.0.0.1:8100",
        default_username="admin",
        app_footer=APP_FOOTER,
        version=__version__,
    )


# ======================================================================
# Hardware: профиль железа и рекомендации
# ======================================================================
@app.route("/hardware")
@auth_mod.admin_required
def hardware_page():
    return render_template(
        "hardware.html",
        user=g.user,
        app_footer=APP_FOOTER,
        version=__version__,
    )


@app.route("/api/hardware")
@auth_mod.admin_required
def api_hardware():
    try:
        from vhs_analytics.hardware import detect_hardware

        hw = detect_hardware()
        cfg = load_config()
        an = cfg.get("analytics") or {}
        data = hw.to_dict()
        data["auto_tune"] = bool(an.get("auto_tune", True))
        data["intra_op_num_threads"] = an.get("intra_op_num_threads")
        data["analyze_every_n"] = an.get("analyze_every_n")
        data["object_imgsz"] = an.get("object_imgsz")
        data["objects_per_camera"] = an.get("objects_per_camera")
        return jsonify(data)
    except Exception as e:
        logger.exception("hardware detect failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/hardware/auto_tune", methods=["POST"])
@auth_mod.admin_required
def api_hardware_auto_tune():
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", True))

    cfg = load_config()
    an = cfg.get("analytics") or {}
    an["auto_tune"] = enabled
    cfg["analytics"] = an
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg

    logger.info("auto_tune переключён в %s (применится после перезапуска)", enabled)
    return jsonify({"ok": True, "auto_tune": enabled})


# ======================================================================
# События
# ======================================================================
@app.route("/events")
@auth_mod.login_required
def events_page():
    return render_template(
        "events.html",
        user=g.user,
        app_footer=APP_FOOTER,
        version=__version__,
    )


def _read_recent_events(
    limit: int,
    categories: list[str] | None = None,
    camera_id: str | None = None,
    search: str | None = None,
) -> list[dict]:
    """Последние N событий из JSONL с фильтрацией."""
    if not EVENTS_JSONL.exists():
        return []

    cat_set = {c.lower() for c in (categories or []) if c}
    cam = (camera_id or "").strip() or None
    needle = (search or "").strip().lower() or None

    try:
        with open(EVENTS_JSONL, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size == 0:
                return []
            chunk = min(size, 4 * 1024 * 1024)
            f.seek(size - chunk)
            data = f.read().decode("utf-8", errors="replace")
            lines = data.split("\n")
            if chunk < size and lines:
                lines = lines[1:]
            lines = [ln for ln in lines if ln.strip()]

            out: list[dict] = []
            for ln in reversed(lines):
                try:
                    e = json.loads(ln)
                except json.JSONDecodeError:
                    continue

                if cat_set:
                    cat = str(e.get("category") or "").lower()
                    if not cat:
                        cat = "plate" if e.get("plate") else "object"
                    if cat not in cat_set:
                        continue

                if cam is not None and e.get("camera_id") != cam:
                    continue

                if needle is not None:
                    plate_s = str(e.get("plate") or "").lower()
                    label_s = str(e.get("label") or "").lower()
                    label_ru_s = str(e.get("label_ru") or "").lower()
                    if needle not in plate_s and needle not in label_s and needle not in label_ru_s:
                        continue

                out.append(e)
                if len(out) >= limit:
                    break

            out.reverse()
            return out
    except Exception:
        logger.exception("не удалось прочитать alpr_events.jsonl")
        return []


def _integration_token_ok() -> bool:
    """Единый ключ Viewer для Security: X-VHS-Key (совместим с X-Ingest-Token)."""
    cfg = load_config()
    expected = str((cfg.get("integration") or {}).get("ingest_key") or "").strip()
    if not expected:
        expected = (os.environ.get("VHS_SECURITY_INGEST_TOKEN") or "").strip()
    provided = (
        request.headers.get("X-VHS-Key")
        or request.headers.get("X-Ingest-Token")
        or ""
    ).strip()
    return bool(expected) and hmac.compare_digest(str(expected).encode("utf-8"), str(provided).encode("utf-8"))


@app.get("/api/integration/state")
def integration_state():
    """Единая точка для VHS-Security: камеры, потоки и события Viewer."""
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    cameras = {}
    cfg = load_config()
    servers = [s for s in (cfg.get("servers") or []) if isinstance(s, dict) and s.get("url")]
    if not servers:
        base = (os.environ.get("VHS_STREAMER_URL") or "").strip().rstrip("/")
        key = (os.environ.get("VHS_STREAMER_API_TOKEN") or "").strip()
        if base and key:
            servers = [{"name": "env", "url": base, "api_key": key}]

    for srv in servers:
        srv_name = str(srv.get("name") or srv.get("url") or "streamer")
        try:
            streams = _get_streamer_streams(srv, timeout=6)
        except Exception as exc:
            logger.warning("integration/state: %s недоступен: %s", srv_name, exc)
            continue
        for stream in streams:
            cid = str(stream.get("camera_id") or stream.get("id") or "")
            if not cid:
                continue
            item = cameras.setdefault(cid, {
                "id": cid,
                "name": str(stream.get("camera_name") or cid),
                "source": srv_name,
                "streams": [],
            })
            item["streams"].append({
                "id": stream.get("id"), "path": stream.get("path"),
                "url": stream.get("webrtc_url", ""),
            })
    if not cameras:
        # Резерв: потоки из конфигурации Viewer.
        for stream in load_config().get("streams", []):
            url = str(stream.get("url") or "")
            path = urlsplit(url).path.rstrip("/")
            sid = path.rsplit("/", 1)[-1] if path else str(stream.get("name") or "camera")
            cameras[sid] = {
                "id": sid, "name": str(stream.get("name") or sid),
                "streams": [{"id": sid, "path": path, "url": url}],
            }
    events = _read_recent_events(limit=1000)
    stream_to_camera = {}
    for camera in cameras.values():
        for stream in camera.get("streams", []):
            if stream.get("id"):
                stream_to_camera[str(stream["id"])] = camera["id"]
    for event in events:
        stream_id = str(event.get("camera_id") or "")
        if stream_id in stream_to_camera:
            event["camera_id"] = stream_to_camera[stream_id]
            event["camera_name"] = next(
                (c["name"] for c in cameras.values() if c["id"] == stream_to_camera[stream_id]),
                event.get("camera_name") or stream_id,
            )
    return jsonify({"cameras": list(cameras.values()), "events": events})


@app.get("/api/integration/events")
def integration_events():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({"events": _read_recent_events(limit=1000)})


@app.route("/api/events")
@auth_mod.login_required
def api_events():
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 1000))

    raw_cats = request.args.getlist("category")
    categories: list[str] = []
    for item in raw_cats:
        for c in item.split(","):
            c = c.strip()
            if c:
                categories.append(c)

    camera_id = request.args.get("camera_id") or None
    search = request.args.get("search") or None

    events = _read_recent_events(
        limit=limit,
        categories=categories or None,
        camera_id=camera_id,
        search=search,
    )
    return jsonify(
        {
            "events": events,
            "count": len(events),
            "filters": {
                "categories": categories,
                "camera_id": camera_id,
                "search": search,
                "limit": limit,
            },
        }
    )


@app.route("/api/events/cameras")
@auth_mod.login_required
def api_events_cameras():
    events = _read_recent_events(limit=1000)
    seen: dict[str, str] = {}
    for e in events:
        cid = e.get("camera_id")
        if cid and cid not in seen:
            seen[cid] = e.get("camera_name") or cid
    return jsonify(
        {
            "cameras": [
                {"id": cid, "name": name}
                for cid, name in sorted(seen.items(), key=lambda x: x[1].lower())
            ],
        }
    )


# ======================================================================
# Аналитика (страница + summary)
# ======================================================================
@app.route("/analytics")
@auth_mod.login_required
def analytics_page():
    cfg = load_config()
    return render_template(
        "analytics.html",
        cfg=cfg,
        user=g.user,
        app_footer=APP_FOOTER,
        version=__version__,
    )


@app.route("/api/analytics/summary")
@auth_mod.login_required
def api_analytics_summary():
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    events = _read_recent_events(limit=1000)

    cameras: dict[str, dict] = {}
    scanned = 0

    for e in events:
        iso = str(e.get("iso") or "")
        if not iso.startswith(today_prefix):
            continue
        scanned += 1

        cid = e.get("camera_id") or "unknown"
        cat = str(e.get("category") or "").lower()
        if not cat:
            cat = "plate" if e.get("plate") else "object"

        entry = cameras.setdefault(
            cid,
            {
                "camera_id": cid,
                "camera_name": e.get("camera_name") or cid,
                "total": 0,
                "by_category": {},
                "last_event": None,
            },
        )
        entry["total"] += 1
        entry["by_category"][cat] = entry["by_category"].get(cat, 0) + 1

        prev = entry["last_event"]
        e_ts = e.get("ts") or 0
        if prev is None or e_ts >= (prev.get("ts") or 0):
            entry["last_event"] = {
                "ts": e_ts,
                "iso": iso,
                "category": cat,
                "label": e.get("label") or e.get("plate") or "?",
                "label_ru": e.get("label_ru") or "",
                "confidence": e.get("confidence"),
                "snapshot": e.get("snapshot"),
            }

    return jsonify(
        {
            "cameras": cameras,
            "date": today_prefix,
            "events_scanned": scanned,
        }
    )


# ======================================================================
# Видеоархив Viewer
# ======================================================================
def _save_archive_settings(raw: dict) -> dict:
    """Сохранить archive.* из интеграционного API Security."""
    cfg = load_config()
    current = dict(DEFAULT_CONFIG["archive"])
    current.update(cfg.get("archive") if isinstance(cfg.get("archive"), dict) else {})
    source = raw if isinstance(raw, dict) else {}
    archive = dict(current)
    archive["enabled"] = bool(source.get("enabled", archive.get("enabled", False)))
    mode = str(source.get("mode", archive.get("mode", "events")) or "events").lower()
    archive["mode"] = mode if mode in ("events", "always", "off") else "events"
    archive["path"] = str(source.get("path", archive.get("path", "")) or "").strip()
    try:
        archive["quota_gb"] = max(0.0, min(100000.0, float(source.get("quota_gb", archive.get("quota_gb", 50)))))
    except (TypeError, ValueError):
        archive["quota_gb"] = 50.0
    for field, low, high, default in (
        ("clip_seconds", 1, 3600, 15),
        ("pre_seconds", 0, 120, 5),
        ("post_seconds", 1, 300, 10),
        ("retention_days", 0, 3650, 30),
        ("cooldown_sec", 0, 86400, 30),
        ("rtsp_port", 1, 65535, 8554),
    ):
        try:
            value = int(source.get(field, archive.get(field, default)))
        except (TypeError, ValueError):
            value = default
        archive[field] = max(low, min(high, value))
    archive["ffmpeg_path"] = str(source.get("ffmpeg_path", archive.get("ffmpeg_path", "")) or "").strip()
    event_types = source.get("event_types", archive.get("event_types", []))
    archive["event_types"] = [
        str(x).lower() for x in (event_types if isinstance(event_types, list) else [])
        if str(x).lower() in ("plate", "person", "vehicle", "animal", "object")
    ]
    cameras = source.get("cameras", archive.get("cameras", []))
    archive["cameras"] = [str(x).strip() for x in (cameras if isinstance(cameras, list) else []) if str(x).strip()]
    cfg["archive"] = archive
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg
    manager = _get_archive_manager()
    if manager is not None:
        manager.reconfigure(archive, cfg.get("streams") or [])
    logger.info("archive: настройки сохранены (enabled=%s, mode=%s, path=%s)",
                archive["enabled"], archive["mode"], archive["path"])
    return archive


@app.route("/archive")
@auth_mod.login_required
def archive_page():
    return render_template(
        "archive.html",
        user=g.user,
        app_footer=APP_FOOTER,
        version=__version__,
        cfg=load_config(),
    )


@app.route("/api/archive/status")
@auth_mod.login_required
def api_archive_status():
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({
            "enabled": False, "mode": "off", "path": "",
            "quota_gb": 0, "used_bytes": 0, "used_gb": 0,
            "free_bytes": 0, "free_gb": 0, "clips": 0,
            "error": "аналитика/архив не запущены",
        })
    return jsonify(manager.stats())


@app.route("/api/archive/clips")
@auth_mod.login_required
def api_archive_clips():
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({"clips": [], "total": 0})
    try:
        limit = max(1, min(int(request.args.get("limit", 300)), 2000))
    except (TypeError, ValueError):
        limit = 300
    clips = manager.clips(limit=limit)
    camera = (request.args.get("camera") or "").strip()
    category = (request.args.get("category") or "").strip().lower()
    date = (request.args.get("date") or "").strip()
    if camera:
        clips = [c for c in clips if c.get("camera") == camera]
    if category:
        clips = [c for c in clips if c.get("category") == category]
    if date:
        clips = [c for c in clips if c.get("iso", "").startswith(date)]
    return jsonify({"clips": clips, "total": len(clips)})


@app.route("/api/archive/delete", methods=["POST"])
@auth_mod.admin_required
def api_archive_delete():
    data = request.get_json(silent=True) or {}
    relative = str(data.get("path") or "")
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({"error": "архив не запущен"}), 503
    if not relative or not manager.delete_clip(relative):
        return jsonify({"error": "файл не найден"}), 404
    return jsonify({"ok": True})


@app.route("/archive/file/<path:relative>")
@auth_mod.login_required
def archive_file(relative: str):
    manager = _get_archive_manager()
    if manager is None:
        abort(404)
    safe = manager.clip_path(relative)
    if safe is None:
        abort(404)
    return send_from_directory(str(manager.path), relative, conditional=True)


# --- Интеграция с VHS-Security ---------------------------------------
@app.get("/api/integration/archive/status")
def integration_archive_status():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({"enabled": False, "mode": "off", "path": "", "clips": 0,
                        "used_gb": 0, "free_gb": 0, "quota_gb": 0,
                        "error": "аналитика/архив не запущены"})
    return jsonify(manager.stats())


@app.get("/api/integration/archive/clips")
def integration_archive_clips():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({"clips": [], "total": 0})
    try:
        limit = max(1, min(int(request.args.get("limit", 300)), 2000))
    except (TypeError, ValueError):
        limit = 300
    clips = manager.clips(limit=limit)
    camera = (request.args.get("camera") or "").strip()
    category = (request.args.get("category") or "").strip().lower()
    date = (request.args.get("date") or "").strip()
    if camera:
        clips = [c for c in clips if c.get("camera") == camera]
    if category:
        clips = [c for c in clips if c.get("category") == category]
    if date:
        clips = [c for c in clips if c.get("iso", "").startswith(date)]
    return jsonify({"clips": clips, "total": len(clips)})


@app.get("/api/integration/archive/config")
def integration_archive_config_get():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    cfg = load_config()
    return jsonify({"archive": cfg.get("archive") or DEFAULT_CONFIG["archive"]})


@app.post("/api/integration/archive/config")
def integration_archive_config_save():
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    raw = payload.get("archive") if isinstance(payload.get("archive"), dict) else payload
    archive = _save_archive_settings(raw)
    return jsonify({"ok": True, "archive": archive})


@app.get("/api/integration/archive/file/<path:relative>")
def integration_archive_file(relative: str):
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    manager = _get_archive_manager()
    if manager is None:
        abort(404)
    safe = manager.clip_path(relative)
    if safe is None:
        abort(404)
    return send_from_directory(str(manager.path), relative, conditional=True)


# ======================================================================
# Реле: список, CRUD, whitelist, тест, лог (только admin)
# ======================================================================
def _load_root_yaml_section(section: str) -> dict:
    """Читает секцию верхнего уровня из YAML."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        r = raw.get(section)
        return r if isinstance(r, dict) else {}
    except Exception:
        logger.exception("не удалось прочитать секцию '%s'", section)
        return {}


def _relay_normalize_cfg(raw: dict) -> dict:
    """
    Приводит секцию relay к формату {"relays": [...]} — backward compat
    со старым плоским форматом (url_open + whitelist без relays[]).
    """
    if not isinstance(raw, dict):
        raw = {}

    relays_raw = raw.get("relays")
    if isinstance(relays_raw, list):
        cleaned = [r for r in relays_raw if isinstance(r, dict) and r.get("id")]
        return {"relays": cleaned}

    if raw.get("url_open") or raw.get("whitelist") or raw.get("enabled"):
        old = dict(raw)
        old["id"] = "default"
        old.setdefault("name", "Реле по умолчанию")
        old.setdefault("cameras", [])
        return {"relays": [old]}

    return {"relays": []}


def _get_relay_cfg() -> dict:
    raw = _load_root_yaml_section("relay")
    return _relay_normalize_cfg(raw)


def _save_relay_cfg(relay_cfg: dict):
    """Сохраняет relay в YAML и применяет к живому RelayManager."""
    cfg = load_config()
    cfg["relay"] = relay_cfg
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg

    mgr = globals().get("_analytics_manager")
    if mgr is None:
        logger.info("RelayManager: аналитика не запущена, изменения только в YAML")
        return

    live = getattr(mgr, "_relay", None)
    if live is not None:
        try:
            live.reload_from_cfg(relay_cfg)
            logger.info("RelayManager перезагружен из UI")
        except Exception:
            logger.exception("не удалось перезагрузить RelayManager")
        return

    try:
        from vhs_analytics.relay import RelayManager

        live = RelayManager(relay_cfg, log_dir=LOGS_DIR)
        mgr._relay = live
        logger.info("RelayManager создан лениво из UI: реле=%d", len(live.relays))
    except Exception:
        logger.exception("не удалось создать RelayManager лениво")


def _get_live_relay_manager():
    mgr = globals().get("_analytics_manager")
    return getattr(mgr, "_relay", None) if mgr else None


def _get_archive_manager():
    mgr = globals().get("_analytics_manager")
    return getattr(mgr, "_archive", None) if mgr else None


def _relay_public(r: dict) -> dict:
    """Копия реле без пароля."""
    out = dict(r)
    out.pop("password", None)
    return out


@app.route("/relay")
@auth_mod.admin_required
def relay_page():
    return redirect(url_for("analytics_page"))

@app.route("/api/relay/list")
@auth_mod.admin_required
def api_relay_list():
    rc = _get_relay_cfg()
    return jsonify(
        {
            "relays": [_relay_public(r) for r in rc.get("relays", [])],
        }
    )


@app.route("/api/relay/<relay_id>", methods=["GET"])
@auth_mod.admin_required
def api_relay_get(relay_id: str):
    rc = _get_relay_cfg()
    for r in rc["relays"]:
        if r.get("id") == relay_id:
            return jsonify(_relay_public(r))
    return jsonify({"error": "реле не найдено"}), 404


@app.route("/api/relay/<relay_id>", methods=["POST"])
@auth_mod.admin_required
def api_relay_save(relay_id: str):
    data = request.get_json(silent=True) or {}

    rid = str(relay_id or "").strip()
    if not re.match(r"^[a-zA-Z0-9_\-]{1,50}$", rid):
        return jsonify({"error": "id: только буквы, цифры, _ и - (до 50)"}), 400

    rc = _get_relay_cfg()
    existing = None
    for r in rc["relays"]:
        if r.get("id") == rid:
            existing = r
            break

    def _clamp_int(val, lo, hi, default):
        try:
            return max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            return default

    def _clamp_float(val, lo, hi, default):
        try:
            return max(lo, min(hi, float(val)))
        except (TypeError, ValueError):
            return default

    url_open = str(data.get("url_open", existing.get("url_open") if existing else "") or "").strip()
    enabled = bool(data.get("enabled", existing.get("enabled", False) if existing else False))
    if enabled and not url_open:
        return jsonify({"error": "url_open обязателен, если реле включено"}), 400

    new_entry: dict = dict(existing or {})
    new_entry["id"] = rid
    new_entry["name"] = str(data.get("name") or (existing or {}).get("name") or rid).strip()
    new_entry["enabled"] = enabled
    new_entry["url_open"] = url_open
    new_entry["url_close"] = str(
        data.get("url_close", existing.get("url_close") if existing else "") or ""
    ).strip()
    m = str(data.get("method", existing.get("method") if existing else "GET") or "GET").upper()
    new_entry["method"] = m if m in ("GET", "POST") else "GET"
    new_entry["timeout"] = _clamp_float(
        data.get("timeout", existing.get("timeout", 5.0) if existing else 5.0), 0.5, 60.0, 5.0
    )
    new_entry["open_duration_sec"] = _clamp_int(
        data.get("open_duration_sec", existing.get("open_duration_sec", 5) if existing else 5),
        1,
        3600,
        5,
    )
    new_entry["cooldown_sec"] = _clamp_int(
        data.get("cooldown_sec", existing.get("cooldown_sec", 30) if existing else 30), 0, 86400, 30
    )

    if "username" in data:
        u = str(data.get("username") or "").strip()
        if u:
            new_entry["username"] = u
        else:
            new_entry.pop("username", None)
            new_entry.pop("password", None)

    if "password" in data and data.get("password"):
        new_entry["password"] = str(data["password"])

    cams = data.get("cameras")
    if cams is not None:
        if isinstance(cams, list):
            new_entry["cameras"] = [str(c).strip() for c in cams if str(c).strip()]
        else:
            new_entry["cameras"] = []

    if "whitelist" in data and isinstance(data.get("whitelist"), list):
        new_entry["whitelist"] = [str(p).strip() for p in data["whitelist"] if str(p).strip()]
    elif "whitelist" not in new_entry:
        new_entry["whitelist"] = []

    if existing is None:
        rc["relays"].append(new_entry)
    else:
        idx = rc["relays"].index(existing)
        rc["relays"][idx] = new_entry

    _save_relay_cfg(rc)
    logger.info("relay: сохранено реле '%s' (enabled=%s)", rid, enabled)
    return jsonify({"ok": True, "relay": _relay_public(new_entry)})


@app.route("/api/relay/<relay_id>", methods=["DELETE"])
@auth_mod.admin_required
def api_relay_delete(relay_id: str):
    rc = _get_relay_cfg()
    before = len(rc["relays"])
    rc["relays"] = [r for r in rc["relays"] if r.get("id") != relay_id]
    if len(rc["relays"]) == before:
        return jsonify({"error": "реле не найдено"}), 404
    _save_relay_cfg(rc)
    logger.info("relay: удалено реле '%s'", relay_id)
    return jsonify({"ok": True})


@app.route("/api/relay/<relay_id>/test", methods=["POST"])
@auth_mod.admin_required
def api_relay_test(relay_id: str):
    live = _get_live_relay_manager()
    if live is None:
        return jsonify(
            {
                "ok": False,
                "error": (
                    "RelayManager не активен. Возможные причины: "
                    "1) analytics.autostart=false в YAML; "
                    "2) реле добавлено через UI уже после старта, "
                    "перезапустите viewer.py."
                ),
            }
        ), 200
    res = live.test_relay(relay_id)
    return jsonify(res), 200

# ======================================================================
# Bot API: открытие реле для мессенджера MAX
# Авторизация — по заголовку X-Relay-Token, без сессии (бот не умеет
# логиниться через форму). Секрет берётся из переменной окружения
# RELAY_SECRET — та же, что бот передаёт в заголовке.
# ======================================================================
@app.route("/api/relay/<relay_id>/open", methods=["POST"])
def api_relay_open_bot(relay_id: str):
    expected = os.environ.get("RELAY_SECRET", "")
    provided = request.headers.get("X-Relay-Token", "")
    if not expected or provided != expected:
        logger.warning(
            "bot: отклонён запрос открытия реле '%s' (неверный или пустой токен)",
            relay_id,
        )
        return jsonify({"error": "unauthorized"}), 401

    live = _get_live_relay_manager()
    if live is None:
        return jsonify(
            {
                "ok": False,
                "error": (
                    "RelayManager не активен. Проверьте: "
                    "1) setup завершён; "
                    "2) analytics.autostart=true; "
                    "3) реле включено (enabled=true)."
                ),
            }
        ), 503

    # RelayManager может иметь метод open(); если нет — используем test_relay.
    opener = getattr(live, "open", None) or getattr(live, "test_relay")
    try:
        res = opener(relay_id)
    except Exception as e:
        logger.exception("bot: ошибка открытия реле '%s'", relay_id)
        return jsonify({"ok": False, "error": str(e)}), 500

    logger.info("bot: открытие реле '%s' → %s", relay_id, res)
    return jsonify(res), 200
# ======================================================================

@app.route("/api/relay/<relay_id>/whitelist/add", methods=["POST"])
@auth_mod.admin_required
def api_relay_wl_add(relay_id: str):
    data = request.get_json(silent=True) or {}
    plate = str(data.get("plate") or "").strip()
    if not _normalize_plate(plate):
        return jsonify({"error": "пустой номер"}), 400

    rc = _get_relay_cfg()
    target = None
    for r in rc["relays"]:
        if r.get("id") == relay_id:
            target = r
            break
    if target is None:
        return jsonify({"error": "реле не найдено"}), 404

    wl = list(target.get("whitelist") or [])
    existing_norm = {_normalize_plate(p) for p in wl}
    if _normalize_plate(plate) in existing_norm:
        return jsonify({"ok": True, "whitelist": wl, "note": "уже в списке"})

    wl.append(plate)
    target["whitelist"] = wl
    _save_relay_cfg(rc)
    logger.info("relay[%s]: whitelist + %s", relay_id, plate)
    return jsonify({"ok": True, "whitelist": wl})


@app.route("/api/relay/<relay_id>/whitelist/remove", methods=["POST"])
@auth_mod.admin_required
def api_relay_wl_remove(relay_id: str):
    data = request.get_json(silent=True) or {}
    plate = str(data.get("plate") or "").strip()
    if not _normalize_plate(plate):
        return jsonify({"error": "пустой номер"}), 400

    rc = _get_relay_cfg()
    target = None
    for r in rc["relays"]:
        if r.get("id") == relay_id:
            target = r
            break
    if target is None:
        return jsonify({"error": "реле не найдено"}), 404

    wl = list(target.get("whitelist") or [])
    new_wl = [p for p in wl if _normalize_plate(p) != _normalize_plate(plate)]
    if len(new_wl) == len(wl):
        return jsonify({"error": "номера нет в списке"}), 404
    target["whitelist"] = new_wl
    _save_relay_cfg(rc)
    logger.info("relay[%s]: whitelist - %s", relay_id, plate)
    return jsonify({"ok": True, "whitelist": new_wl})


@app.route("/api/relay/log")
@auth_mod.admin_required
def api_relay_log():
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 1000))

    if not RELAY_LOG.exists():
        return jsonify({"lines": []})
    try:
        with open(RELAY_LOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            chunk = min(size, 512 * 1024)
            f.seek(size - chunk)
            data = f.read().decode("utf-8", errors="replace")
            lines = [ln for ln in data.split("\n") if ln.strip()]
            if chunk < size and lines:
                lines = lines[1:]
            return jsonify({"lines": lines[-limit:]})
    except Exception:
        logger.exception("не удалось прочитать relay.log")
        return jsonify({"lines": []})


# ======================================================================
# Messaging: каналы уведомлений (Telegram / MAX / webhook), только admin
# ======================================================================
def _get_messaging_cfg() -> dict:
    raw = _load_root_yaml_section("messaging")
    channels = raw.get("channels")
    if not isinstance(channels, list):
        return {"channels": []}
    cleaned = [c for c in channels if isinstance(c, dict) and c.get("id")]
    return {"channels": cleaned}


def _save_messaging_cfg(messaging_cfg: dict):
    """Сохраняет messaging в YAML и применяет к живому MessageManager."""
    cfg = load_config()
    cfg["messaging"] = messaging_cfg
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg

    mgr = globals().get("_analytics_manager")
    if mgr is None:
        logger.info("MessageManager: аналитика не запущена, изменения только в YAML")
        return

    live = getattr(mgr, "_messaging", None)
    if live is not None:
        try:
            live.reload_from_cfg(messaging_cfg)
            logger.info("MessageManager перезагружен из UI")
        except Exception:
            logger.exception("не удалось перезагрузить MessageManager")
        return

    try:
        from vhs_analytics.messaging import MessageManager

        live = MessageManager(messaging_cfg, log_dir=LOGS_DIR)
        mgr._messaging = live
        logger.info(
            "MessageManager создан лениво из UI: каналов=%d",
            len(live.channels),
        )
    except Exception:
        logger.exception("не удалось создать MessageManager лениво")


def _get_live_messaging_manager():
    mgr = globals().get("_analytics_manager")
    return getattr(mgr, "_messaging", None) if mgr else None


def _messaging_public(ch: dict) -> dict:
    """Возвращает копию канала без секретов (token, max_token)."""
    out = dict(ch)
    out.pop("token", None)
    out.pop("max_token", None)
    return out


def _messaging_channel_default() -> dict:
    return {
        "id": "",
        "name": "",
        "type": "telegram",
        "enabled": False,
        "token": "",
        "chat_id": "",
        "url": "",
        "method": "POST",
        "timeout": 10.0,
        "max_token": "",
        "max_recipient_id": "",
        "max_recipient_type": "user",
        "categories": [],
        "cameras": [],
        "min_confidence": 0.0,
        "template": "",
        "attach_snapshot": True,
        "cooldown_sec": 0,
    }


@app.route("/messaging")
@auth_mod.admin_required
def messaging_page():
    return redirect(url_for("analytics_page"))

@app.route("/api/messaging/list")
@auth_mod.admin_required
def api_messaging_list():
    mc = _get_messaging_cfg()
    return jsonify(
        {
            "channels": [_messaging_public(c) for c in mc.get("channels", [])],
        }
    )


@app.route("/api/messaging/<channel_id>", methods=["GET"])
@auth_mod.admin_required
def api_messaging_get(channel_id: str):
    mc = _get_messaging_cfg()
    for c in mc["channels"]:
        if c.get("id") == channel_id:
            return jsonify(_messaging_public(c))
    return jsonify({"error": "канал не найден"}), 404


@app.route("/api/messaging/<channel_id>", methods=["POST"])
@auth_mod.admin_required
def api_messaging_save(channel_id: str):
    data = request.get_json(silent=True) or {}

    cid = str(channel_id or "").strip()
    if not re.match(r"^[a-zA-Z0-9_\-]{1,50}$", cid):
        return jsonify({"error": "id: только латиница, цифры, _ и - (до 50)"}), 400

    mc = _get_messaging_cfg()
    existing = None
    for c in mc["channels"]:
        if c.get("id") == cid:
            existing = c
            break

    def _clamp_int(val, lo, hi, default):
        try:
            return max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            return default

    def _clamp_float(val, lo, hi, default):
        try:
            return max(lo, min(hi, float(val)))
        except (TypeError, ValueError):
            return default

    base = existing or _messaging_channel_default()
    entry: dict = dict(base)

    entry["id"] = cid
    entry["name"] = str(data.get("name") or base.get("name") or cid).strip()
    ch_type = str(data.get("type") or base.get("type") or "telegram").lower()
    if ch_type not in ("telegram", "max", "webhook"):
        ch_type = "telegram"
    entry["type"] = ch_type
    entry["enabled"] = bool(data.get("enabled", base.get("enabled", False)))

    if "token" in data and data.get("token"):
        entry["token"] = str(data["token"]).strip()
    elif "token" not in entry:
        entry["token"] = ""

    entry["chat_id"] = str(data.get("chat_id", entry.get("chat_id", "")) or "").strip()
    entry["url"] = str(data.get("url", entry.get("url", "")) or "").strip()

    m = str(data.get("method", entry.get("method", "POST")) or "POST").upper()
    entry["method"] = m if m in ("GET", "POST") else "POST"
    entry["timeout"] = _clamp_float(
        data.get("timeout", entry.get("timeout", 10.0)), 1.0, 120.0, 10.0
    )

    if "max_token" in data and data.get("max_token"):
        entry["max_token"] = str(data["max_token"]).strip()
    elif "max_token" not in entry:
        entry["max_token"] = ""

    entry["max_recipient_id"] = str(
        data.get("max_recipient_id", entry.get("max_recipient_id", "")) or ""
    ).strip()

    rt = str(
        data.get("max_recipient_type", entry.get("max_recipient_type", "user")) or "user"
    ).lower()
    entry["max_recipient_type"] = rt if rt in ("user", "chat") else "user"

    if "categories" in data and isinstance(data.get("categories"), list):
        entry["categories"] = [str(x).strip().lower() for x in data["categories"] if str(x).strip()]
    elif "categories" not in entry:
        entry["categories"] = []

    if "cameras" in data and isinstance(data.get("cameras"), list):
        entry["cameras"] = [str(x).strip() for x in data["cameras"] if str(x).strip()]
    elif "cameras" not in entry:
        entry["cameras"] = []

    entry["min_confidence"] = _clamp_float(
        data.get("min_confidence", entry.get("min_confidence", 0.0)), 0.0, 1.0, 0.0
    )

    if "template" in data:
        entry["template"] = str(data.get("template") or "")
    elif "template" not in entry:
        entry["template"] = ""

    entry["attach_snapshot"] = bool(data.get("attach_snapshot", entry.get("attach_snapshot", True)))
    entry["cooldown_sec"] = _clamp_int(
        data.get("cooldown_sec", entry.get("cooldown_sec", 0)), 0, 86400, 0
    )

    if entry["enabled"]:
        if ch_type == "telegram" and (not entry.get("token") or not entry.get("chat_id")):
            return jsonify({"error": "Telegram: для включённого канала нужны token и chat_id"}), 400
        if ch_type == "max" and (not entry.get("max_token") or not entry.get("max_recipient_id")):
            return jsonify(
                {"error": ("MAX: для включённого канала нужны max_token и max_recipient_id")}
            ), 400
        if ch_type == "webhook" and not entry.get("url"):
            return jsonify({"error": "Webhook: для включённого канала нужен url"}), 400

    if existing is None:
        mc["channels"].append(entry)
    else:
        idx = mc["channels"].index(existing)
        mc["channels"][idx] = entry

    _save_messaging_cfg(mc)
    logger.info(
        "messaging: сохранён канал '%s' (type=%s, enabled=%s)", cid, ch_type, entry["enabled"]
    )
    return jsonify({"ok": True, "channel": _messaging_public(entry)})


@app.route("/api/messaging/<channel_id>", methods=["DELETE"])
@auth_mod.admin_required
def api_messaging_delete(channel_id: str):
    mc = _get_messaging_cfg()
    before = len(mc["channels"])
    mc["channels"] = [c for c in mc["channels"] if c.get("id") != channel_id]
    if len(mc["channels"]) == before:
        return jsonify({"error": "канал не найден"}), 404
    _save_messaging_cfg(mc)
    logger.info("messaging: удалён канал '%s'", channel_id)
    return jsonify({"ok": True})


@app.route("/api/messaging/<channel_id>/test", methods=["POST"])
@auth_mod.admin_required
def api_messaging_test(channel_id: str):
    live = _get_live_messaging_manager()
    if live is None:
        return jsonify(
            {
                "ok": False,
                "error": (
                    "MessageManager не активен. Возможные причины: "
                    "1) analytics.autostart=false в YAML; "
                    "2) канал добавлен через UI уже после старта, "
                    "перезапустите viewer.py."
                ),
            }
        ), 200
    res = live.test_channel(channel_id)
    return jsonify(res), 200


@app.route("/api/messaging/log")
@auth_mod.admin_required
def api_messaging_log():
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 1000))

    if not MESSAGES_LOG.exists():
        return jsonify({"lines": []})
    try:
        with open(MESSAGES_LOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            chunk = min(size, 512 * 1024)
            f.seek(size - chunk)
            data = f.read().decode("utf-8", errors="replace")
            lines = [ln for ln in data.split("\n") if ln.strip()]
            if chunk < size and lines:
                lines = lines[1:]
            return jsonify({"lines": lines[-limit:]})
    except Exception:
        logger.exception("не удалось прочитать messages.log")
        return jsonify({"lines": []})

# ======================================================================
# Bots: управление ботами мессенджеров (входящие команды)
# ======================================================================
def _get_bots_cfg() -> dict:
    raw = _load_root_yaml_section("bots")
    if not isinstance(raw, dict):
        raw = {}
    instances = raw.get("instances")
    if not isinstance(instances, list):
        instances = []
    return {
        "enabled": bool(raw.get("enabled", True)),
        "instances": [i for i in instances if isinstance(i, dict) and i.get("id")],
    }


def _save_bots_cfg(bots_cfg: dict):
    cfg = load_config()
    cfg["bots"] = bots_cfg
    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg


def _bot_public(b: dict) -> dict:
    out = dict(b)
    out.pop("token", None)
    return out


@app.route("/bots")
@auth_mod.admin_required
def bots_page():
    return redirect(url_for("analytics_page"))

@app.route("/api/bots/list")
@auth_mod.admin_required
def api_bots_list():
    bc = _get_bots_cfg()
    return jsonify({"instances": [_bot_public(i) for i in bc["instances"]]})


@app.route("/api/bots/<bot_id>", methods=["GET"])
@auth_mod.admin_required
def api_bots_get(bot_id: str):
    bc = _get_bots_cfg()
    for i in bc["instances"]:
        if i.get("id") == bot_id:
            return jsonify(_bot_public(i))
    return jsonify({"error": "бот не найден"}), 404


@app.route("/api/bots/<bot_id>", methods=["POST"])
@auth_mod.admin_required
def api_bots_save(bot_id: str):
    data = request.get_json(silent=True) or {}
    bid = str(bot_id or "").strip()
    if not re.match(r"^[a-zA-Z0-9_\-]{1,50}$", bid):
        return jsonify({"error": "id: только латиница, цифры, _ и - (до 50)"}), 400

    bc = _get_bots_cfg()
    existing = None
    for i in bc["instances"]:
        if i.get("id") == bid:
            existing = i
            break

    entry = dict(existing or {})
    entry["id"] = bid
    entry["name"] = str(data.get("name") or entry.get("name") or bid).strip()

    bt = str(data.get("type") or entry.get("type") or "vk").lower()
    if bt not in ("vk", "max", "telegram", "whatsapp"):
        bt = "vk"
    entry["type"] = bt
    entry["enabled"] = bool(data.get("enabled", entry.get("enabled", False)))

    if "token" in data and data.get("token"):
        entry["token"] = str(data["token"]).strip()
    elif "token" not in entry:
        entry["token"] = ""

    if "allowed_user_ids" in data and isinstance(data["allowed_user_ids"], list):
        cleaned = []
        for x in data["allowed_user_ids"]:
            try:
                cleaned.append(int(x))
            except (TypeError, ValueError):
                pass
        entry["allowed_user_ids"] = cleaned
    elif "allowed_user_ids" not in entry:
        entry["allowed_user_ids"] = []

    entry["relay_id"] = str(
        data.get("relay_id") or entry.get("relay_id") or "default"
    ).strip()

    if "extra" in data and isinstance(data["extra"], dict):
        entry["extra"] = data["extra"]
    elif "extra" not in entry:
        entry["extra"] = {}

    if entry["enabled"] and not entry.get("token"):
        return jsonify({"error": "для включённого бота нужен token"}), 400

    if existing is None:
        bc["instances"].append(entry)
    else:
        idx = bc["instances"].index(existing)
        bc["instances"][idx] = entry

    _save_bots_cfg(bc)
    logger.info(
        "bots: сохранён '%s' (type=%s, enabled=%s)", bid, bt, entry["enabled"]
    )
    return jsonify({"ok": True, "bot": _bot_public(entry)})


@app.route("/api/bots/<bot_id>", methods=["DELETE"])
@auth_mod.admin_required
def api_bots_delete(bot_id: str):
    bc = _get_bots_cfg()
    before = len(bc["instances"])
    bc["instances"] = [i for i in bc["instances"] if i.get("id") != bot_id]
    if len(bc["instances"]) == before:
        return jsonify({"error": "бот не найден"}), 404
    _save_bots_cfg(bc)
    logger.info("bots: удалён '%s'", bot_id)
    return jsonify({"ok": True})


@app.route("/api/bots/<bot_id>/config")
def api_bots_config_for_bot(bot_id: str):
    """Bot-facing endpoint: возвращает полный конфиг с токеном."""
    expected = os.environ.get("BOT_CONFIG_SECRET", "")
    provided = request.headers.get("X-Bot-Token", "")
    if not expected or provided != expected:
        logger.warning(
            "bots: отклонён fetch config '%s' (bad token)", bot_id
        )
        return jsonify({"error": "unauthorized"}), 401

    bc = _get_bots_cfg()
    for i in bc["instances"]:
        if i.get("id") == bot_id:
            if not i.get("enabled"):
                return jsonify({"error": "bot disabled"}), 403
            return jsonify(
                {
                    "id": i["id"],
                    "type": i["type"],
                    "name": i.get("name", i["id"]),
                    "token": i.get("token", ""),
                    "allowed_user_ids": i.get("allowed_user_ids", []),
                    "relay_id": i.get("relay_id", "default"),
                    "extra": i.get("extra", {}),
                }
            )
    return jsonify({"error": "бот не найден"}), 404
# ======================================================================
# Управление событиями (только admin)
# ======================================================================
def _read_all_events() -> list[dict]:
    if not EVENTS_JSONL.exists():
        return []
    out: list[dict] = []
    try:
        with open(EVENTS_JSONL, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception:
        logger.exception("не удалось прочитать все события")
    return out


def _write_all_events(events: list[dict]):
    tmp_path = EVENTS_JSONL.with_suffix(".jsonl.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp_path, EVENTS_JSONL)
    except Exception:
        logger.exception("не удалось перезаписать alpr_events.jsonl")
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


@app.route("/api/events/delete", methods=["POST"])
@auth_mod.admin_required
def api_events_delete():
    data = request.get_json(silent=True) or {}
    ts = data.get("ts")
    if not isinstance(ts, (int, float)):
        return jsonify({"error": "ts обязателен"}), 400

    events = _read_all_events()
    remaining: list[dict] = []
    found = None
    for e in events:
        e_ts = e.get("ts")
        if isinstance(e_ts, (int, float)) and abs(float(e_ts) - float(ts)) < 0.001:
            found = e
        else:
            remaining.append(e)

    if found is None:
        return jsonify({"error": "событие не найдено"}), 404

    _write_all_events(remaining)

    snap = found.get("snapshot")
    if snap:
        try:
            (LOGS_DIR / snap).unlink(missing_ok=True)
        except Exception:
            logger.exception("не удалось удалить снапшот")

    logger.info(
        "admin удалил событие: %s %s %s",
        found.get("iso"),
        found.get("camera_name"),
        found.get("label"),
    )
    return jsonify({"ok": True})


@app.route("/api/events/clear", methods=["POST"])
@auth_mod.admin_required
def api_events_clear():
    data = request.get_json(silent=True) or {}
    delete_snapshots = bool(data.get("delete_snapshots", True))

    try:
        with open(EVENTS_JSONL, "w", encoding="utf-8") as f:
            f.write("")
    except Exception:
        logger.exception("не удалось очистить JSONL")
        return jsonify({"error": "не удалось очистить файл"}), 500

    removed_snaps = 0
    if delete_snapshots:
        try:
            snaps_dir = LOGS_DIR / "snapshots"
            if snaps_dir.exists():
                for f in snaps_dir.glob("*.jpg"):
                    try:
                        f.unlink()
                        removed_snaps += 1
                    except Exception:
                        pass
        except Exception:
            logger.exception("не удалось удалить снапшоты")

    logger.info("admin очистил все события (снапшотов удалено: %d)", removed_snaps)
    return jsonify({"ok": True, "snapshots_removed": removed_snaps})


@app.route("/api/integration/snapshot/<path:filename>")
def integration_snapshot(filename: str):
    """Выдача снапшота доверенному VHS-Security по токену."""
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    if not filename.startswith("snapshots/"):
        return jsonify({"error": "not found"}), 404
    return send_from_directory(LOGS_DIR, filename)


@app.route("/snapshot/<path:filename>")
@auth_mod.login_required
def snapshot_file(filename: str):
    return send_from_directory(LOGS_DIR, filename)


# ======================================================================
# API: конфиг (серверы + потоки + раскладка + analytics cameras)
# ======================================================================
@app.post("/api/whep")
@auth_mod.login_required
def api_whep():
    """Same-origin WHEP signaling proxy: браузер -> Viewer -> MediaMTX."""
    data = request.get_json(silent=True) or {}
    stream_url = str(data.get("url") or "").strip()
    sdp = str(data.get("sdp") or "")
    if not stream_url or not sdp:
        return jsonify({"ok": False, "error": "url and sdp required"}), 400
    parsed = urlsplit(stream_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return jsonify({"ok": False, "error": "invalid stream url"}), 400
    whep_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/whep"
    auth = None
    if parsed.username or parsed.password:
        auth = (parsed.username or "", parsed.password or "")
    try:
        response = requests.post(
            whep_url, data=sdp,
            headers={"Content-Type": "application/sdp"},
            auth=auth, timeout=15,
        )
    except requests.RequestException as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    if not response.ok:
        return jsonify({"ok": False, "error": f"MediaMTX HTTP {response.status_code}"}), 502
    return jsonify({"ok": True, "sdp": response.text})


@app.route("/api/config", methods=["GET"])
@auth_mod.admin_required
def api_get_config():
    return jsonify(load_config())


@app.route("/api/config", methods=["POST"])
@auth_mod.admin_required
def api_set_config():
    data = request.get_json(silent=True) or {}
    cfg = load_config()

    cfg["title"] = (data.get("title") or cfg.get("title") or "VHS-Viewer").strip()

    layout = data.get("layout") or cfg.get("layout") or "2x2"
    if layout not in ("1x1", "2x2", "3x3", "4x4", "auto"):
        layout = "2x2"
    cfg["layout"] = layout

    # --- Серверы ---
    raw_servers = data.get("servers", [])
    if not isinstance(raw_servers, list):
        raw_servers = []
    servers = []
    for s in raw_servers:
        if not isinstance(s, dict):
            continue
        url = _normalize_server_url(s.get("url", ""))
        if not url:
            continue
        name = (s.get("name") or "").strip() or url
        api_key = str(s.get("api_key") or "").strip()
        servers.append({"name": name, "url": url, "api_key": api_key})
    cfg["servers"] = servers

    # --- Внутренний ключ Viewer для Security ---
    if "integration" in data or "ingest_key" in data:
        integ = cfg.get("integration") if isinstance(cfg.get("integration"), dict) else {}
        incoming = data.get("integration") if isinstance(data.get("integration"), dict) else {}
        key = str(
            incoming.get("ingest_key", data.get("ingest_key", integ.get("ingest_key", "")))
            or ""
        ).strip()
        integ["ingest_key"] = key
        integ.setdefault("service_name", "viewer")
        cfg["integration"] = integ
        if key:
            # EventWriter отправляет события в Security и читает ключ из env.
            os.environ["VHS_SECURITY_INGEST_TOKEN"] = key

    # --- Потоки ---
    raw_streams = data.get("streams", [])
    if not isinstance(raw_streams, list):
        raw_streams = []
    streams = []
    for i, s in enumerate(raw_streams):
        if not isinstance(s, dict):
            continue
        url = _normalize_url(s.get("url", ""))
        if not url:
            continue
        name = (s.get("name") or "").strip() or f"Камера {i + 1}"
        enabled = bool(s.get("enabled", True))
        streams.append({"name": name, "url": url, "enabled": enabled})
    cfg["streams"] = streams

    # --- Analytics cameras (из UI) ---
    raw_an_cams = data.get("analytics_cameras")
    if isinstance(raw_an_cams, dict):
        an = cfg.get("analytics")
        if not isinstance(an, dict):
            an = {}
        cams = an.get("cameras")
        if not isinstance(cams, dict):
            cams = {}

        default_entry = dict(cams.get("default") or {})
        default_entry.setdefault("enabled", True)
        default_entry.setdefault("plates", True)
        default_entry.setdefault("objects", [])

        new_cams: dict = {"default": default_entry}
        for sid, sc in raw_an_cams.items():
            if not isinstance(sc, dict):
                continue
            enabled = bool(sc.get("enabled", True))
            plates = bool(sc.get("plates", False))
            objects = [str(x) for x in (sc.get("objects") or []) if isinstance(x, str)]

            sid_key = str(sid)
            old = cams.get(sid_key) or {}
            entry = {
                "enabled": enabled,
                "plates": plates,
                "objects": objects,
            }
            aen = old.get("analyze_every_n")
            if isinstance(aen, int) and aen >= 1:
                entry["analyze_every_n"] = aen
            oisz = old.get("object_imgsz")
            if isinstance(oisz, int) and oisz >= 160:
                entry["object_imgsz"] = oisz

            new_cams[sid_key] = entry

        an["cameras"] = new_cams
        cfg["analytics"] = an

    # --- Видеоархив ---
    raw_archive = data.get("archive")
    if isinstance(raw_archive, dict):
        current_archive = dict(DEFAULT_CONFIG["archive"])
        current_archive.update(cfg.get("archive") if isinstance(cfg.get("archive"), dict) else {})
        archive = dict(current_archive)
        archive["enabled"] = bool(raw_archive.get("enabled", archive.get("enabled", False)))
        mode = str(raw_archive.get("mode", archive.get("mode", "events")) or "events").lower()
        archive["mode"] = mode if mode in ("events", "always", "off") else "events"
        archive["path"] = str(raw_archive.get("path", archive.get("path", "")) or "").strip()
        try:
            quota = float(raw_archive.get("quota_gb", archive.get("quota_gb", 50)))
        except (TypeError, ValueError):
            quota = 50.0
        archive["quota_gb"] = max(0.0, min(100000.0, quota))
        try:
            clip_seconds = int(raw_archive.get("clip_seconds", archive.get("clip_seconds", 15)))
        except (TypeError, ValueError):
            clip_seconds = 15
        archive["clip_seconds"] = max(1, min(3600, clip_seconds))
        try:
            cooldown = int(raw_archive.get("cooldown_sec", archive.get("cooldown_sec", 30)))
        except (TypeError, ValueError):
            cooldown = 30
        archive["cooldown_sec"] = max(0, min(86400, cooldown))
        try:
            rtsp_port = int(raw_archive.get("rtsp_port", archive.get("rtsp_port", 8554)))
        except (TypeError, ValueError):
            rtsp_port = 8554
        archive["rtsp_port"] = max(1, min(65535, rtsp_port))
        archive["ffmpeg_path"] = str(raw_archive.get("ffmpeg_path", archive.get("ffmpeg_path", "")) or "").strip()
        event_types = raw_archive.get("event_types", archive.get("event_types", []))
        if isinstance(event_types, list):
            archive["event_types"] = [
                str(x).lower() for x in event_types
                if str(x).lower() in ("plate", "person", "vehicle", "animal", "object")
            ]
        cameras = raw_archive.get("cameras", archive.get("cameras", []))
        if isinstance(cameras, list):
            archive["cameras"] = [str(x).strip() for x in cameras if str(x).strip()]
        cfg["archive"] = archive
        archive_manager = _get_archive_manager()
        if archive_manager is not None:
            try:
                archive_manager.reconfigure(archive, cfg.get("streams") or [])
            except Exception:
                logger.exception("не удалось применить настройки архива")

    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg
    logger.info(
        "Сохранено: серверов %d, потоков %d, analytics-cameras %d",
        len(servers),
        len(streams),
        len((cfg.get("analytics") or {}).get("cameras") or {}),
    )
    return jsonify({"ok": True, "config": cfg})


# ======================================================================
# API: проверка сервера VHS-Streamer
# ======================================================================
@app.route("/api/servers/test", methods=["POST"])
@auth_mod.admin_required
def api_server_test():
    data = request.get_json(silent=True) or {}
    url = _normalize_server_url(data.get("url", ""))
    if not url:
        return jsonify({"error": "URL обязателен"}), 400
    key = str(data.get("api_key") or "").strip()

    try:
        streams = _get_streamer_streams({"url": url, "api_key": key}, timeout=5)
        info = {}
        try:
            info = requests.get(
                url + "/api/integration/info", headers=_vhs_headers(key), timeout=4
            ).json() or {}
        except (requests.RequestException, ValueError):
            pass
        return jsonify(
            {
                "ok": True,
                "server_name": info.get("app", "VHS-Streamer"),
                "version": info.get("version", ""),
                "streams_count": len(streams),
                "auth": bool(key),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 200


# ======================================================================
# API: загрузка потоков со всех серверов
# ======================================================================
@app.route("/api/servers/refresh", methods=["POST"])
@auth_mod.admin_required
def api_servers_refresh():
    cfg = load_config()
    payload = request.get_json(silent=True) or {}
    servers = payload.get("servers") if isinstance(payload.get("servers"), list) else None
    if servers is None:
        servers = cfg.get("servers", [])
    if not servers:
        return jsonify(
            {
                "ok": True,
                "streams": [],
                "errors": [],
                "message": "Список серверов пуст",
            }
        )

    all_streams = []
    errors = []

    for srv in servers:
        srv_url = _normalize_server_url(srv.get("url", ""))
        srv_name = srv.get("name", srv_url)
        if not srv_url:
            continue
        try:
            streams = _get_streamer_streams(srv, timeout=5)
        except Exception as e:
            logger.warning("Сервер %s недоступен: %s", srv_url, e)
            errors.append({"server": srv_name, "url": srv_url, "error": str(e)})
            continue

        for st in streams:
            webrtc_urls = st.get("webrtc_urls", [])
            chosen = None
            for u in webrtc_urls:
                if "локально" in (u.get("label") or "").lower():
                    chosen = u
                    break
            if not chosen and webrtc_urls:
                chosen = webrtc_urls[0]
            url = (chosen or {}).get("url") or st.get("webrtc_url", "")
            if not url:
                continue

            uid = f"{srv_url}|{st.get('path', '')}"
            name = st.get("name") or st.get("id") or "Поток"
            if len(servers) > 1:
                name = f"{srv_name} · {name}"

            all_streams.append(
                {
                    "uid": uid,
                    "server": srv_name,
                    "server_url": srv_url,
                    "name": name,
                    "camera_name": st.get("camera_name", ""),
                    "path": st.get("path", ""),
                    "url": url,
                    "all_urls": webrtc_urls,
                }
            )

    return jsonify(
        {
            "ok": True,
            "streams": all_streams,
            "errors": errors,
            "servers_count": len(servers),
        }
    )


# ======================================================================
# API: безопасность — управление пользователями
# ======================================================================
@app.route("/api/security/config", methods=["GET"])
@auth_mod.admin_required
def api_security_config_get():
    cfg = load_config()
    sec = cfg.get("security", {})
    return jsonify(
        {
            "auth_enabled": sec.get("auth_enabled", True),
            "session_lifetime_hours": sec.get("session_lifetime_hours", 24),
            "users": [
                {
                    "username": u.get("username", ""),
                    "has_password": bool(u.get("password")),
                    "role": u.get("role", "admin"),
                }
                for u in sec.get("users", [])
            ],
        }
    )


@app.route("/api/security/config", methods=["POST"])
@auth_mod.admin_required
def api_security_config_set():
    data = request.get_json(silent=True) or {}

    raw_users = data.get("users", [])
    if not isinstance(raw_users, list):
        return jsonify({"error": "users должен быть списком"}), 400

    cfg_before = load_config()
    existing_users = {
        str(u.get("username", "")): str(u.get("password", ""))
        for u in (cfg_before.get("security", {}) or {}).get("users", [])
    }
    cleaned = []
    seen = set()
    for i, u in enumerate(raw_users):
        if not isinstance(u, dict):
            return jsonify({"error": f"Пользователь #{i + 1} — не объект"}), 400

        username = str(u.get("username", "")).strip()
        password = str(u.get("password", ""))
        role = str(u.get("role", "admin")).strip()

        if not username:
            return jsonify({"error": f"У пользователя #{i + 1} пустой логин"}), 400
        if not password:
            previous = existing_users.get(username)
            if not previous:
                return jsonify(
                    {"error": f"У пользователя '{username}' пустой пароль"}
                ), 400
            password = (
                previous
                if auth_mod.is_password_hash(previous)
                else auth_mod.hash_password(previous)
            )
        elif not auth_mod.is_password_hash(password):
            password = auth_mod.hash_password(password)
        if role not in ("admin", "viewer"):
            return jsonify({"error": f"Недопустимая роль '{role}' у '{username}'"}), 400
        if username in seen:
            return jsonify({"error": f"Логин '{username}' повторяется"}), 400

        seen.add(username)
        cleaned.append(
            {
                "username": username,
                "password": password,
                "role": role,
            }
        )

    if not cleaned:
        return jsonify({"error": "Список пользователей не может быть пустым"}), 400
    if not any(u["role"] == "admin" for u in cleaned):
        return jsonify({"error": "Должен остаться хотя бы один администратор"}), 400

    auth_enabled = bool(data.get("auth_enabled", True))
    lifetime = data.get("session_lifetime_hours")
    try:
        lifetime = int(lifetime) if lifetime is not None else 24
        if lifetime < 1 or lifetime > 24 * 30:
            lifetime = 24
    except (TypeError, ValueError):
        lifetime = 24

    cfg = load_config()
    sec = cfg.setdefault("security", {})
    sec["auth_enabled"] = auth_enabled
    sec["session_lifetime_hours"] = lifetime
    sec["users"] = cleaned

    save_config(cfg)
    app.config["VIEWER_CONFIG"] = cfg

    logger.info(
        "Настройки безопасности обновлены: auth_enabled=%s, пользователей=%d",
        auth_enabled,
        len(cleaned),
    )

    current_username = getattr(g, "user", {}).get("username")
    for u in cleaned:
        if u["username"] == current_username:
            session["user"] = {"username": u["username"], "role": u["role"]}
            break

    return jsonify(
        {
            "ok": True,
            "users_count": len(cleaned),
            "auth_enabled": auth_enabled,
        }
    )


@app.route("/api/security/generate_password", methods=["POST"])
@auth_mod.admin_required
def api_security_generate_password():
    import secrets

    return jsonify({"password": secrets.token_urlsafe(12)})


# ======================================================================
# Служебные
# ======================================================================
@app.route("/api/status")
def api_status():
    """Публичный — health-check."""
    return jsonify(
        {
            "app": {
                "name": APP_NAME,
                "version": __version__,
                "author": __author__,
            },
        }
    )


@app.route("/favicon.ico")
def favicon():
    try:
        return send_from_directory(RES_DIR / "static", "favicon.ico", mimetype="image/x-icon")
    except Exception:
        return "", 404


# ----------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------
def _open_browser():
    webbrowser.open("http://127.0.0.1:8200")



# ======================================================================
# Синхронизация потоков Viewer с VHS-Streamer
# ======================================================================
_STREAM_SYNC = {"ts": 0.0, "signature": ""}


def _sync_streams_from_streamer(force: bool = False) -> tuple:
    """Подтягивает WHEP-адреса потоков из Streamer в конфиг Viewer.

    Возвращает (ok, сообщение). Сохраняет только раздел streams, остальной
    конфиг не трогает. Включённость потоков сохраняется по пути.
    """
    import time as _time
    from urllib.parse import urlsplit

    import yaml as _yaml

    cfg = load_config()
    analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
    base = str(analytics.get("streamer_url") or "").rstrip("/")
    if not base:
        return False, "Streamer URL не задан (analytics.streamer_url)"
    now = _time.time()
    if not force and _STREAM_SYNC["signature"] and now - _STREAM_SYNC["ts"] < 20:
        return True, "недавно синхронизировано"
    try:
        payload = requests.get(base + "/api/public/streams", timeout=5).json()
    except Exception as exc:
        return False, "Streamer недоступен: %s" % str(exc)[:120]

    items = payload.get("streams") or []
    host = urlsplit(base).hostname or ""
    old = cfg.get("streams") or []
    new = []
    for item in items:
        path = str(item.get("path") or "").strip()
        urls = item.get("webrtc_urls") or []
        chosen = ""
        for entry in urls:
            if str(entry.get("host") or "") == host:
                chosen = str(entry.get("url") or "")
                break
        if not chosen:
            for entry in urls:
                if str(entry.get("host") or "") not in ("127.0.0.1", "localhost"):
                    chosen = str(entry.get("url") or "")
                    break
        if not chosen and urls:
            chosen = str(urls[0].get("url") or "")
        if not chosen or not path:
            continue
        key = path.strip("/")
        name = str(item.get("name") or key)
        enabled = True
        for previous in old:
            if key in str(previous.get("url") or ""):
                if previous.get("name"):
                    name = str(previous["name"])
                break
        new.append({"name": name, "url": chosen, "enabled": enabled})

    if not new:
        return False, "Streamer не вернул ни одного потока"

    if _yaml.safe_dump(new, allow_unicode=True, sort_keys=True) == _yaml.safe_dump(
        old, allow_unicode=True, sort_keys=True
    ):
        _STREAM_SYNC.update({"ts": now, "signature": "same"})
        return True, "без изменений (%d)" % len(new)

    cfg["streams"] = new
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        _yaml.safe_dump(cfg, handle, allow_unicode=True, sort_keys=False)
    _STREAM_SYNC.update({"ts": now, "signature": "changed"})
    logger.info("Streams синхронизированы со Streamer: %d", len(new))
    return True, "обновлено потоков: %d" % len(new)


def _sync_streams_async() -> None:
    try:
        _sync_streams_from_streamer()
    except Exception:
        logger.exception("streams autosync failed")


# Менеджер встроенной аналитики (глобальный, чтобы можно было остановить)
_analytics_manager = None


def _start_embedded_analytics():
    """
    Запускает AnalyticsManager в том же процессе, что и Viewer.
    ...
    """
    global _analytics_manager

    if _analytics_manager is not None:
        return _analytics_manager

    if not _is_setup_complete():
        logger.info(
            "embedded analytics: мастер настройки не завершён — аналитика запустится после /setup"
        )
        return None

    cfg = load_config()
    an = cfg.get("analytics") or {}

    if not an.get("enabled"):
        logger.info("embedded analytics: отключена (analytics.enabled=false)")
        return None

    if not an.get("autostart", True):
        logger.info(
            "embedded analytics: autostart=false — запустите `python run_analytics.py` отдельно"
        )
        return None

    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return None

    try:
        _sync_streams_from_streamer()
    except Exception:
        logger.exception("streams sync before analytics failed")

    try:
        from vhs_analytics.bootstrap import build_manager
    except Exception:
        logger.exception("embedded analytics: не удалось импортировать vhs_analytics")
        return None

    try:
        manager = build_manager(
            config_path=str(CONFIG_PATH),
            log_dir=LOGS_DIR,
        )
    except Exception:
        logger.exception("embedded analytics: build_manager упал")
        return None

    if manager is None:
        logger.warning(
            "embedded analytics: build_manager вернул None (проверьте analytics.enabled в конфиге)"
        )
        return None

    try:
        manager.start()
    except Exception:
        logger.exception("embedded analytics: не удалось запустить manager")
        return None

    _analytics_manager = manager
    logger.info("embedded analytics: запущена")
    return manager


def _stop_embedded_analytics():
    global _analytics_manager
    if _analytics_manager is None:
        return
    try:
        from vhs_analytics.bootstrap import stop_manager

        stop_manager(_analytics_manager)
        logger.info("embedded analytics: остановлена")
    except Exception:
        logger.exception("embedded analytics: ошибка при остановке")
    _analytics_manager = None



@app.route("/api/analytics/options", methods=["GET", "POST"])
@auth_mod.admin_required
def api_analytics_options():
    """Глубина анализа: модель, пороги, частота кадров, разрешение."""
    cfg = load_config()
    analytics = cfg.get("analytics")
    if not isinstance(analytics, dict):
        analytics = {}
    if request.method == "GET":
        return jsonify({
            "object_model": analytics.get("object_model") or "yolov8n.pt",
            "object_conf": analytics.get("object_conf", 0.4),
            "plate_conf": analytics.get("plate_conf", 0.5),
            "conf_threshold": analytics.get("conf_threshold", 0.5),
            "analyze_every_n": analytics.get("analyze_every_n", 1),
            "object_imgsz": analytics.get("object_imgsz", 640),
            "objects_per_camera": bool(analytics.get("objects_per_camera", True)),
            "snapshot_style": analytics.get("snapshot_style") or "hybrid",
            "snapshot_seg_threshold": analytics.get("snapshot_seg_threshold", 0.6),
            "snapshot_seg_model": analytics.get("snapshot_seg_model") or "yolov8n-seg.pt",
        })
    data = request.get_json(silent=True) or {}
    try:
        analytics["object_model"] = str(data.get("object_model") or "yolov8n.pt").strip()[:120]
        analytics["object_conf"] = max(0.05, min(0.95, float(data.get("object_conf", 0.4))))
        analytics["plate_conf"] = max(0.05, min(0.95, float(data.get("plate_conf", 0.5))))
        analytics["conf_threshold"] = max(0.05, min(0.95, float(data.get("conf_threshold", 0.5))))
        analytics["analyze_every_n"] = max(1, min(10, int(data.get("analyze_every_n", 1))))
        analytics["object_imgsz"] = max(160, min(1280, int(data.get("object_imgsz", 640))))
        analytics["objects_per_camera"] = bool(data.get("objects_per_camera", True))
        style = str(data.get("snapshot_style") or "hybrid").lower()
        analytics["snapshot_style"] = style if style in ("hybrid", "box", "all") else "hybrid"
        analytics["snapshot_seg_threshold"] = max(0.3, min(0.95, float(data.get("snapshot_seg_threshold", 0.6))))
        analytics["snapshot_seg_model"] = str(data.get("snapshot_seg_model") or "yolov8n-seg.pt").strip()[:120]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "некорректные значения"}), 400
    cfg["analytics"] = analytics
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        yaml.safe_dump(cfg, handle, allow_unicode=True, sort_keys=False)
    return jsonify({"ok": True})



# ======================================================================
# Интеграция с Security: импорт объектов, зон и камер (только чтение)
# ======================================================================
def _security_headers(token):
    return {"X-VHS-Key": token, "X-Ingest-Token": token, "X-VHS-Service": "viewer"}



def _stream_key(stream):
    """Стабильный ключ потока: id из конфига или путь WHEP-URL."""
    sid = stream.get("id")
    if sid:
        return str(sid)
    url = str(stream.get("url") or "")
    try:
        from urllib.parse import urlparse
        parts = [part for part in urlparse(url).path.split("/") if part]
        if parts:
            return parts[0]
    except Exception:
        pass
    return ""

def _match_stream(stream_id, streams):
    """Сопоставление камеры Security (camera_ref) с потоком Streamer."""
    ref = str(stream_id or "").strip()
    for stream in streams:
        sid = _stream_key(stream)
        if sid == ref or sid.startswith(ref + "_"):
            return sid
    for stream in streams:
        url = str(stream.get("url") or "")
        if ref and ("/" + ref + "/" in url or "/" + ref + "_" in url):
            return _stream_key(stream)
    return ""


@app.route("/integration")
@auth_mod.admin_required
def integration_page():
    return render_template("integration.html")


@app.post("/api/integration/security/import")
@auth_mod.admin_required
def integration_security_import():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip().rstrip("/")
    token = str(data.get("token") or "").strip()
    if not url or not token:
        return jsonify({"ok": False, "error": "Укажите адрес и токен Security"}), 400
    try:
        response = requests.get(
            url + "/api/integration/viewer/objects",
            headers=_security_headers(token), timeout=12,
        )
        payload = response.json()
    except requests.RequestException as exc:
        return jsonify({"ok": False, "error": "Security недоступен: %s" % exc}), 502
    except ValueError:
        return jsonify({"ok": False, "error": "Security вернул не JSON"}), 502
    if not response.ok:
        return jsonify({"ok": False, "error": payload.get("error") or ("HTTP %s" % response.status_code)}), 502

    cfg = load_config()
    streams = cfg.get("streams") or []
    floors = {str(f.get("id")): f for f in payload.get("floors") or []}
    zones = {str(z.get("id")): z for z in payload.get("zones") or []}
    mapping = []
    for camera in payload.get("cameras") or []:
        ref = str(camera.get("camera_ref") or "")
        floor = floors.get(str(camera.get("floor_id"))) or {}
        zone = zones.get(str(camera.get("zone_id"))) or {}
        mapping.append({
            "security_camera_id": camera.get("id"),
            "camera_ref": ref,
            "name": camera.get("name") or ref,
            "floor_name": floor.get("name") or "",
            "zone_id": zone.get("id"),
            "zone_name": zone.get("name") or "",
            "stream_id": _match_stream(ref, streams),
        })
    return jsonify({
        "ok": True,
        "buildings": payload.get("buildings") or [],
        "floors": payload.get("floors") or [],
        "zones": payload.get("zones") or [],
        "cameras": mapping,
        "streams": [{"id": _stream_key(item), "name": item.get("name"), "url": item.get("url")} for item in streams],
    })


@app.post("/api/integration/security/save")
@auth_mod.admin_required
def integration_security_save():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip().rstrip("/")
    token = str(data.get("token") or "").strip()
    cameras = data.get("cameras") or []
    cfg = load_config()
    section = cfg.get("security")
    if not isinstance(section, dict):
        section = {}
    section["url"] = url
    section["token"] = token
    section["cameras"] = [
        {
            "security_camera_id": item.get("security_camera_id"),
            "camera_ref": item.get("camera_ref"),
            "stream_id": item.get("stream_id"),
            "name": item.get("name"),
            "zone_id": item.get("zone_id"),
            "zone_name": item.get("zone_name"),
        }
        for item in cameras if isinstance(item, dict) and item.get("stream_id")
    ]
    cfg["security"] = section
    mapping = {}
    for item in section.get("cameras") or []:
        key = str(item.get("stream_id") or "")
        if key:
            mapping[key] = {
                "camera_ref": item.get("camera_ref"),
                "security_camera_id": item.get("security_camera_id"),
                "zone_id": item.get("zone_id"),
                "zone_name": item.get("zone_name"),
            }
    map_path = Path(__file__).resolve().parent / "logs" / "security_map.json"
    map_path.parent.mkdir(parents=True, exist_ok=True)
    with open(map_path, "w", encoding="utf-8") as handle:
        json.dump(mapping, handle, ensure_ascii=False, indent=1)
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        yaml.safe_dump(cfg, handle, allow_unicode=True, sort_keys=False)
    return jsonify({"ok": True, "saved": len(section["cameras"])})


@app.post("/api/archive/config")
@auth_mod.admin_required
def api_archive_config_save():
    """Сохранение настроек архива из мастера (сессия администратора)."""
    data = request.get_json(silent=True) or {}
    archive = _save_archive_settings(data)
    return jsonify({"ok": True, "archive": archive})


@app.get("/api/integration/clip")
def integration_clip():
    """Клип архива Viewer для события Security (X-Ingest-Token)."""
    if not _integration_token_ok():
        return jsonify({"error": "unauthorized"}), 401
    manager = _get_archive_manager()
    if manager is None:
        return jsonify({"error": "archive disabled"}), 503
    stream = (request.args.get("stream") or "").strip()
    try:
        ts = float(request.args.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0.0
    try:
        window = float(request.args.get("window") or 180)
    except (TypeError, ValueError):
        window = 180.0
    if not stream:
        return jsonify({"error": "stream required"}), 400
    candidates = []
    for clip in manager.clips(limit=2000):
        if str(clip.get("camera") or "") != stream:
            continue
        clip_ts = float(clip.get("ts") or clip.get("mtime") or 0)
        delta = abs(clip_ts - ts) if ts else 0
        if ts and delta > window:
            continue
        candidates.append((int(clip.get("size") or 0), delta, clip))
    if not candidates:
        return jsonify({"error": "clip not found"}), 404
    # Предпочитаем самый крупный клип рядом с событием (pre/post длиннее коротких).
    candidates.sort(key=lambda item: (-item[0], item[1]))
    best = candidates[0][2]
    relative = str(best.get("relative") or best.get("path") or "")
    safe = manager.clip_path(relative)
    if safe is None:
        return jsonify({"error": "file missing"}), 404
    return send_file(str(safe), mimetype="video/mp4", conditional=True)


# ======================================================================
# Мониторинг, аудит, диагностика
# ======================================================================
@app.get("/metrics")
def metrics():
    import monitoring as vhs_monitoring
    cfg = vhs_monitoring.observability_cfg().get("prometheus") or {}
    token = str(cfg.get("token") or "")
    if token and request.args.get("token") != token:
        return jsonify({"error": "unauthorized"}), 401
    if not cfg.get("enabled", True) and request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify({"error": "metrics disabled"}), 403
    return app.response_class(vhs_monitoring.prometheus_metrics(), mimetype="text/plain")


@app.route("/monitoring")
@auth_mod.admin_required
def monitoring_page():
    return render_template("monitoring.html", user=g.user, app_footer=APP_FOOTER,
                           version=__version__)


@app.get("/api/monitoring/status")
@auth_mod.admin_required
def api_monitoring_status():
    import monitoring as vhs_monitoring
    return jsonify(vhs_monitoring.collect_status())


@app.get("/api/monitoring/audit")
@auth_mod.admin_required
def api_monitoring_audit():
    import monitoring as vhs_monitoring
    limit = request.args.get("limit", 200, type=int)
    return jsonify({"ok": True, "items": vhs_monitoring.get_audit().tail(limit)})


@app.get("/api/monitoring/diagnostics")
@auth_mod.admin_required
def api_monitoring_diagnostics():
    import monitoring as vhs_monitoring
    hint = (request.args.get("hint") or "").strip()
    bundle = vhs_monitoring.build_diagnostics(hint)
    vhs_monitoring.get_audit().record(action="diagnostics", actor=(g.user or {}).get("username", ""),
                                      role=(g.user or {}).get("role", ""), ip=request.remote_addr or "",
                                      target=bundle.name, status=200)
    return send_file(str(bundle), mimetype="application/zip", as_attachment=True,
                     download_name=bundle.name)


@app.post("/api/monitoring/syslog")
@auth_mod.admin_required
def api_monitoring_syslog():
    data = request.get_json(silent=True) or {}
    cfg = load_config()
    observability = cfg.get("observability")
    if not isinstance(observability, dict):
        observability = {}
    syslog = observability.get("syslog")
    if not isinstance(syslog, dict):
        syslog = {}
    syslog.update({
        "enabled": bool(data.get("enabled")),
        "host": str(data.get("host") or "127.0.0.1")[:200],
        "port": int(data.get("port") or 514),
        "protocol": "tcp" if str(data.get("protocol") or "udp").lower() == "tcp" else "udp",
    })
    observability["syslog"] = syslog
    cfg["observability"] = observability
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        yaml.safe_dump(cfg, handle, allow_unicode=True, sort_keys=False)
    return jsonify({"ok": True, "syslog": syslog,
                    "note": "Изменения применятся после перезапуска Viewer"})


@app.post("/api/integration/streams/sync")
@auth_mod.admin_required
def api_streams_sync():
    ok, message = _sync_streams_from_streamer(force=True)
    cfg = load_config()
    return jsonify({"ok": ok, "message": message, "streams": cfg.get("streams") or []})


MODEL_CATALOG = [
    {"id": "yolov8n.pt", "title": "YOLOv8n", "params": "3.2M", "speed": "очень быстро",
     "accuracy": "базовая", "note": "Jetson, слабый CPU; текущий выбор"},
    {"id": "yolo11n.pt", "title": "YOLO11n", "params": "2.6M", "speed": "очень быстро",
     "accuracy": "чуть выше v8n", "note": "новее, обычно точнее на том же железе"},
    {"id": "yolov8s.pt", "title": "YOLOv8s", "params": "11.2M", "speed": "быстро",
     "accuracy": "выше", "note": "средний CPU или лёгкий GPU"},
    {"id": "yolo11s.pt", "title": "YOLO11s", "params": "9.4M", "speed": "быстро",
     "accuracy": "выше", "note": "баланс для среднего железа"},
    {"id": "yolov8m.pt", "title": "YOLOv8m", "params": "25.9M", "speed": "средне",
     "accuracy": "хорошая", "note": "нужен GPU"},
    {"id": "yolov8l.pt", "title": "YOLOv8l", "params": "43.7M", "speed": "медленно",
     "accuracy": "высокая", "note": "GPU"},
    {"id": "yolov8x.pt", "title": "YOLOv8x", "params": "68.2M", "speed": "очень медленно",
     "accuracy": "максимальная", "note": "мощный GPU"},
]


@app.get("/api/analytics/models")
@auth_mod.admin_required
def api_analytics_models():
    """Список моделей: известные + уже скачанные локально."""
    cfg = load_config()
    analytics = cfg.get("analytics") if isinstance(cfg.get("analytics"), dict) else {}
    current = str(analytics.get("object_model") or "yolov8n.pt")
    local = {}
    for path in CONFIG_PATH.parent.glob("*.pt"):
        try:
            local[path.name] = round(path.stat().st_size / 1024 / 1024, 1)
        except OSError:
            continue
    models = []
    for item in MODEL_CATALOG:
        entry = dict(item)
        entry["downloaded"] = item["id"] in local
        entry["size_mb"] = local.get(item["id"])
        models.append(entry)
    known = {item["id"] for item in MODEL_CATALOG}
    for name, size in sorted(local.items()):
        if name not in known:
            models.append({"id": name, "title": name, "params": "—", "speed": "—",
                           "accuracy": "своя модель", "note": "локальный файл",
                           "downloaded": True, "size_mb": size})
    return jsonify({"ok": True, "current": current, "models": models})


def _restart_service_process(script_name: str) -> None:
    """Перезапуск сервиса: systemd сделает это сам, на Windows — новый процесс."""
    import os
    import subprocess
    import sys
    import time

    time.sleep(1.2)
    root = str(Path(__file__).resolve().parent)
    script = os.path.join(root, script_name)
    try:
        if os.name == "nt":
            code = ("import time, runpy; time.sleep(4.0); "
                    "runpy.run_path(%r, run_name='__main__')" % script)
            flags = 0x08000000 | 0x01000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([sys.executable, "-c", code], cwd=root,
                             creationflags=flags, close_fds=True)
        else:
            subprocess.Popen([sys.executable, script], cwd=root, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    os._exit(0)




@app.post("/api/system/restart")
@auth_mod.admin_required
def api_system_restart():
    import threading

    threading.Thread(target=_restart_service_process, args=("viewer.py",), daemon=True).start()
    return jsonify({"ok": True, "message": "Сервис перезапускается…"})



def _probe_model_isolated(path, timeout=120, memory_mb=6144):
    """Проверить .pt в отдельном процессе с лимитом памяти и времени."""
    import json
    import os
    import subprocess
    import sys

    worker = Path(__file__).resolve().parent / "model_probe.py"
    env = dict(os.environ)
    env["PYTHONNOUSERSITE"] = "1"
    env["OMP_NUM_THREADS"] = "2"
    env["MKL_NUM_THREADS"] = "2"
    cmd = [sys.executable, str(worker), str(path)]
    popen_kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": str(Path(path).parent),
        "env": env,
        "encoding": "utf-8",
        "errors": "replace",
    }
    job_handle = None
    try:
        if os.name == "nt":
            popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
            process = subprocess.Popen(cmd, **popen_kwargs)
            job_handle = _windows_job_memory_limit(process, memory_mb)
        else:
            def _limit_resources():
                import resource

                limit = int(memory_mb) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
                resource.setrlimit(resource.RLIMIT_CPU, (int(timeout), int(timeout) + 5))

            popen_kwargs["preexec_fn"] = _limit_resources
            process = subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:
        return {"ok": False, "error": "не удалось запустить проверку: %s" % str(exc)[:160]}

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.communicate(timeout=5)
        except Exception:
            pass
        return {"ok": False, "error": "проверка модели превысила лимит времени (%d с)" % timeout}
    finally:
        if job_handle:
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(job_handle)
            except Exception:
                pass

    payload = None
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                continue
    if payload is None:
        tail = ((stderr or "").strip() or (stdout or "").strip())[-240:]
        return {"ok": False, "error": "проверка модели не вернула результат: %s" % (tail or "процесс завершился")}
    if process.returncode not in (0, None) and payload.get("ok"):
        return {"ok": False, "error": "проверка завершилась с кодом %s" % process.returncode}
    return payload


def _windows_job_memory_limit(process, memory_mb):
    """Best-effort ограничение памяти процесса через Job Object (Windows)."""
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.ProcessMemoryLimit = ctypes.c_size_t(int(memory_mb) * 1024 * 1024)
    ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    if not ok:
        kernel32.CloseHandle(job)
        return None
    if not kernel32.AssignProcessToJobObject(job, int(process._handle)):
        kernel32.CloseHandle(job)
        return None
    return job

@app.post("/api/analytics/models/upload")
@auth_mod.admin_required
def api_analytics_model_upload():
    """Загрузка своей модели .pt с проверкой, что Ultralytics её принимает."""
    import os
    import tempfile

    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"ok": False, "error": "файл не выбран"}), 400
    raw_name = str(file.filename)
    name = raw_name.replace("\\", "/").split("/")[-1].strip()
    if not name.lower().endswith(".pt"):
        return jsonify({"ok": False, "error": "поддерживается только формат .pt (YOLO)"}), 400
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_. ").strip().replace(" ", "_")
    if not safe.lower().endswith(".pt") or safe in (".pt",):
        return jsonify({"ok": False, "error": "некорректное имя файла"}), 400

    data = file.read()
    if not data or len(data) < 1024:
        return jsonify({"ok": False, "error": "файл слишком мал и не похож на модель"}), 400
    if len(data) > 300 * 1024 * 1024:
        return jsonify({"ok": False, "error": "файл больше 300 МБ"}), 400
    if data[:2] != b"PK":
        return jsonify({"ok": False, "error": "это не .pt-файл YOLO (нет zip-контейнера)"}), 400

    models_dir = CONFIG_PATH.parent
    final_path = models_dir / safe
    if final_path.exists():
        return jsonify({"ok": False, "error": "модель с таким именем уже существует"}), 409

    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(suffix=".pt", dir=str(models_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        tmp_path.write_bytes(data)
        probe = _probe_model_isolated(tmp_path)
        if not probe.get("ok"):
            return jsonify({"ok": False, "error": probe.get("error") or "модель не прошла проверку"}), 400
        names = {i: "" for i in range(int(probe.get("classes") or 0))}
        task = str(probe.get("task") or "detect")
    except Exception as exc:
        return jsonify({"ok": False, "error": "модель не прошла проверку: %s" % str(exc)[:200]}), 400

    try:
        os.replace(str(tmp_path), str(final_path))
    except Exception as exc:
        return jsonify({"ok": False, "error": "не удалось сохранить модель: %s" % str(exc)[:120]}), 500
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

    logger.info("model uploaded: %s (classes=%d, task=%s)", safe, len(names), task)
    return jsonify({"ok": True, "model": safe, "classes": len(names), "task": task})

if __name__ == "__main__":
    cfg = load_config()
    sec = cfg.get("security", {})
    auth_on = sec.get("auth_enabled", True)

    logger.info("Старт сервера: http://127.0.0.1:8200")
    logger.info("Конфиг: %s", CONFIG_PATH)

    if not _is_setup_complete():
        logger.warning(
            "ПЕРВЫЙ ЗАПУСК: откройте http://127.0.0.1:8200/setup "
            "для настройки администратора и Streamer"
        )
    else:
        if auth_on:
            users_count = len(sec.get("users", []))
            logger.info("Авторизация: включена (%d пользователей)", users_count)
        else:
            logger.warning("Авторизация: ВЫКЛЮЧЕНА — доступ открыт для всех")
        _start_embedded_analytics()

    import atexit

    atexit.register(_stop_embedded_analytics)

    Timer(1.0, _open_browser).start()
    app.run(host="0.0.0.0", port=8200, debug=False, threaded=True)
