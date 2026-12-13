from __future__ import annotations

import hmac
import json
import logging
import re
import socket
import threading
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, quadlets
from .config import Config
from .manager import Manager
from .service import ServiceError

log = logging.getLogger("tetrad")

MAX_BODY = 2 * 1024 * 1024
UNIT_ROUTE = re.compile(r"^/api/unit/([^/]+)(?:/(action|restore|logs|backups))?$")
# A group is a pod or a standalone container with its storage. The old
# /api/pod/ path still works, so an older UI keeps working after an upgrade.
GROUP_ROUTE = re.compile(r"^/api/(?:group|pod)/([^/]+)$")
WEB_DIR = Path(__file__).parent / "web"

CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)

LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tetrad</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:#0c1117;
         font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; color:#d6dee8; }
  form { width:320px; padding:28px; border:1px solid #232c38; border-radius:14px; background:#121922; }
  h1 { font-size:16px; margin:0 0 4px; font-weight:600; }
  p { margin:0 0 18px; color:#8b98a9; font-size:13px; }
  input { width:100%; box-sizing:border-box; padding:9px 11px; border-radius:8px;
          border:1px solid #2b3542; background:#0c1219; color:#e6edf5; font:inherit; }
  button { width:100%; margin-top:12px; padding:9px; border:0; border-radius:8px; cursor:pointer;
           background:#2f81f7; color:#fff; font:inherit; font-weight:600; }
  .err { color:#f85149; font-size:12px; margin-top:10px; min-height:16px; }
</style></head><body>
<form method="post" action="/api/login">
  <h1>Tetrad</h1>
  <p>Enter the access token for this instance.</p>
  <input type="password" name="token" autocomplete="current-password" autofocus placeholder="Token">
  <button type="submit">Sign in</button>
  <div class="err">{{ERROR}}</div>
</form></body></html>"""


def login_page(error: str = "") -> bytes:
    return LOGIN_PAGE.replace("{{ERROR}}", error).encode("utf-8")


def _hostname(value: str) -> str:
    """Hostname part of a Host header or an Origin URL, lower-cased."""
    value = (value or "").strip()
    if not value:
        return ""
    if "//" not in value:
        value = "//" + value
    try:
        return (urllib.parse.urlsplit(value).hostname or "").lower()
    except ValueError:
        return ""


def origin_allowed(origin: str | None, host: str, forwarded: str = "",
                   extra: list[str] | None = None, allow_null: bool = False) -> bool:
    """True when a write comes from the page the app itself served.

    Browsers send ``Origin`` on POST/PUT/DELETE, and it disagrees with ``Host``
    as soon as a proxy is involved: the browser drops a default port, or the
    proxy rewrites the header to the loopback address it forwards to. Comparing
    only the hostname accepts those cases while still refusing a request
    started by another site, which is the whole point of the check.
    ``X-Forwarded-Host`` and an explicit allow-list cover a proxy that replaces
    ``Host`` completely.

    ``Origin: null`` is what a browser sends when it hides the address: a
    sandboxed frame, a page opened from a file, or a privacy extension that
    strips it. ``allow_null`` accepts it for an installation that has a token,
    because the session cookie is ``SameSite=Strict`` and another site cannot
    make the browser send it, so the token is the gate either way.
    """
    if not origin:
        return True
    if origin.strip().lower() == "null":
        return allow_null
    try:
        parsed = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    source = parsed.hostname.lower()
    candidates = {_hostname(host), _hostname(forwarded.split(",")[0] if forwarded else "")}
    for item in extra or []:
        candidates.add(_hostname(item))
    candidates.discard("")
    return source in candidates


class Handler(BaseHTTPRequestHandler):
    server_version = f"tetrad/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- plumbing -----------------------------------------------------------

    @property
    def app(self) -> "App":
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    def handle_one_request(self) -> None:
        """Read and answer one request.

        A browser that closes a tab, or an SSH tunnel that drops, leaves a reset
        socket behind. ``socketserver`` prints a full traceback for that, which
        fills the journal with noise that looks like a failure; closing the
        connection quietly is the correct answer instead.
        """
        try:
            super().handle_one_request()
        except ConnectionError:
            self.close_connection = True

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8",
              extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, body, extra_headers=extra_headers)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status)

    def _read_json(self) -> dict:
        raw = self._body()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ServiceError("invalid JSON body")
        if not isinstance(data, dict):
            raise ServiceError("JSON body must be an object")
        return data

    def _body(self) -> bytes:
        """Body of the current request. `_guard` reads it up front so that
        keep-alive connections stay in sync even when a handler ignores it."""
        return getattr(self, "_cached_body", None) or b""

    def _drain(self) -> bool:
        self._cached_body = b""
        length_header = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_header)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            self.close_connection = True
            self._error("request body too large", 413)
            return False
        if length > 0:
            self._cached_body = self.rfile.read(length)
        return True

    def _cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        try:
            jar = SimpleCookie(raw)
        except Exception:
            return ""
        morsel = jar.get(name)
        return morsel.value if morsel else ""

    def _authorised(self) -> bool:
        token = self.app.config.token
        if not token:
            return True
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer ") and hmac.compare_digest(header[7:].strip(), token):
            return True
        supplied = urllib.parse.unquote(self._cookie("tetrad_token"))
        return hmac.compare_digest(supplied, token)

    def _check_origin(self) -> bool:
        return origin_allowed(
            self.headers.get("Origin"),
            self.headers.get("Host") or "",
            self.headers.get("X-Forwarded-Host") or "",
            self.app.config.allow_origins,
            allow_null=bool(self.app.config.token),
        )

    def _guard(self) -> bool:
        self._cached_body = b""
        if self.command in ("POST", "PUT", "DELETE", "PATCH"):
            if not self._check_origin():
                origin = self.headers.get("Origin")
                log.warning(
                    "refused cross-origin %s: Origin %r, Host %r, X-Forwarded-Host %r",
                    self.path, origin, self.headers.get("Host"),
                    self.headers.get("X-Forwarded-Host"),
                )
                if (origin or "").strip().lower() == "null":
                    hint = ("the browser hid the address it came from; that is accepted "
                            "only when a token is configured")
                else:
                    hint = "behind a proxy, pass the public name with --allow-origin"
                self._error(
                    "cross-origin request refused: Origin %s, Host %s (%s)."
                    % (origin, self.headers.get("Host"), hint),
                    403,
                )
                return False
            if not self._drain():
                return False
        if urllib.parse.urlsplit(self.path).path == "/api/login":
            return True
        if not self._authorised():
            if self.path.startswith("/api/"):
                self._error("unauthorised", 401)
            else:
                self._send(200, login_page(), "text/html; charset=utf-8")
            return False
        return True

    # -- routes -------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._guard():
            return
        try:
            path = urllib.parse.urlsplit(self.path).path
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if path in ("/", "/index.html"):
                self._serve_index()
                return
            if path == "/login":
                self._send(200, login_page(), "text/html; charset=utf-8")
                return
            if path == "/api/state":
                self._json(self.app.manager.state_payload())
                return
            if path == "/api/template":
                key = (query.get("template") or ["container"])[0]
                name = (query.get("name") or ["example"])[0]
                body = quadlets.TEMPLATES.get(key)
                if body is None:
                    self._error(f"unknown template {key}", 404)
                    return
                self._json({"text": body.format(name=name)})
                return
            match = UNIT_ROUTE.match(path)
            if match:
                name, sub = match.group(1), match.group(2)
                name = urllib.parse.unquote(name)
                if sub == "logs":
                    lines = int((query.get("lines") or ["200"])[0])
                    self._json(self.app.manager.logs(name, lines))
                elif sub == "backups":
                    self._json(self.app.manager.backups(name))
                else:
                    self._json(self.app.manager.unit_detail(name))
                return
            match = GROUP_ROUTE.match(path)
            if match:
                name = urllib.parse.unquote(match.group(1))
                self._json(self.app.manager.group_files(name))
                return
            self._error("not found", 404)
        except ServiceError as exc:
            self._error(str(exc), exc.status)
        except ConnectionError:
            # The client is gone; writing an error page would fail too, and
            # handle_one_request closes the connection quietly.
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("GET %s failed", self.path)
            self._error(f"internal error: {exc}", 500)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        if not self._guard():
            return
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/login":
                self._login()
                return
            if path == "/api/check":
                self._json(self.app.manager.check_updates_async())
                return
            if path == "/api/validate":
                data = self._read_json()
                self._json(self.app.manager.validate(
                    str(data.get("context") or "system"),
                    str(data.get("name") or "unit.container"),
                    str(data.get("content") or ""),
                ))
                return
            if path == "/api/units":
                data = self._read_json()
                result = self.app.manager.create_unit(
                    str(data.get("context") or "system"),
                    str(data.get("name") or ""), str(data.get("kind") or "container"),
                    str(data.get("content") or ""),
                )
                self._json(result, 200 if result.get("ok") else 400)
                return
            if path in ("/api/pods", "/api/pods/preview"):
                data = self._read_json()
                context = str(data.get("context") or "system")
                folder = str(data.get("folder") or "")
                name = str(data.get("name") or "")
                publish = [str(port) for port in (data.get("publish") or [])]
                members = [m for m in (data.get("members") or []) if isinstance(m, dict)]
                volumes = [str(vol) for vol in (data.get("volumes") or [])]
                if path.endswith("/preview"):
                    self._json(self.app.manager.preview_pod(context, folder, name,
                                                            publish, members, volumes))
                    return
                edited = data.get("files")
                result = self.app.manager.create_pod(
                    context, folder, name, publish, members, volumes,
                    {str(k): str(v) for k, v in edited.items()} if isinstance(edited, dict) else None,
                )
                self._json(result, 200 if result.get("ok") else 400)
                return
            match = UNIT_ROUTE.match(path)
            if match:
                name, sub = urllib.parse.unquote(match.group(1)), match.group(2)
                data = self._read_json()
                if sub == "action":
                    self._json(self.app.manager.unit_action(name, str(data.get("action") or "")))
                elif sub == "restore":
                    self._json(self.app.manager.restore_backup(name, str(data.get("stamp") or "")))
                else:
                    self._error("not found", 404)
                return
            self._error("not found", 404)
        except ServiceError as exc:
            self._error(str(exc), exc.status)
        except ConnectionError:
            # The client is gone; writing an error page would fail too, and
            # handle_one_request closes the connection quietly.
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("POST %s failed", self.path)
            self._error(f"internal error: {exc}", 500)

    def do_PUT(self) -> None:
        if not self._guard():
            return
        try:
            path = urllib.parse.urlsplit(self.path).path
            match = GROUP_ROUTE.match(path)
            if match:
                name = urllib.parse.unquote(match.group(1))
                data = self._read_json()
                files = data.get("files")
                if not isinstance(files, dict) or not files:
                    raise ServiceError("files must be a non-empty object")
                clean = {str(fid): str(content) for fid, content in files.items()}
                result = self.app.manager.save_group(
                    name, clean, bool(data.get("restart", True))
                )
                self._json(result, 200 if result.get("ok") else 400)
                return
            match = UNIT_ROUTE.match(path)
            if not match:
                self._error("not found", 404)
                return
            name = urllib.parse.unquote(match.group(1))
            data = self._read_json()
            result = self.app.manager.save_unit(
                name, str(data.get("content") or ""), bool(data.get("restart"))
            )
            self._json(result, 200 if result.get("ok") else 400)
        except ServiceError as exc:
            self._error(str(exc), exc.status)
        except ConnectionError:
            # The client is gone; writing an error page would fail too, and
            # handle_one_request closes the connection quietly.
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("PUT %s failed", self.path)
            self._error(f"internal error: {exc}", 500)

    def do_DELETE(self) -> None:
        if not self._guard():
            return
        try:
            path = urllib.parse.urlsplit(self.path).path
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            match = UNIT_ROUTE.match(path)
            if not match:
                self._error("not found", 404)
                return
            name = urllib.parse.unquote(match.group(1))
            stop = (query.get("stop") or ["1"])[0] not in ("0", "false", "no")
            self._json(self.app.manager.delete_unit(name, stop=stop))
        except ServiceError as exc:
            self._error(str(exc), exc.status)
        except ConnectionError:
            # The client is gone; writing an error page would fail too, and
            # handle_one_request closes the connection quietly.
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("DELETE %s failed", self.path)
            self._error(f"internal error: {exc}", 500)

    # -- handlers -----------------------------------------------------------

    def _login(self) -> None:
        raw = self._body().decode("utf-8", "replace")
        fields = urllib.parse.parse_qs(raw)
        supplied = (fields.get("token") or [""])[0]
        if not self.app.config.token or not hmac.compare_digest(supplied, self.app.config.token):
            self._send(200, login_page("Wrong token."), "text/html; charset=utf-8")
            return
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        secure = "; Secure" if proto == "https" else ""
        cookie = (f"tetrad_token={urllib.parse.quote(self.app.config.token, safe='')}; "
                  f"Path=/; HttpOnly; SameSite=Strict; Max-Age=604800{secure}")
        self._send(303, b"", "text/plain; charset=utf-8", {"Location": "/", "Set-Cookie": cookie})

    def _serve_index(self) -> None:
        path = WEB_DIR / "index.html"
        try:
            body = path.read_bytes()
        except OSError:
            self._error("web assets missing", 500)
            return
        self._send(200, body, "text/html; charset=utf-8")


def server_class(host: str) -> type[ThreadingHTTPServer]:
    """An HTTP server bound to the address family the host needs.

    ``ThreadingHTTPServer`` is IPv4-only, so ``TETRAD_LISTEN=[::1]:8765`` would
    otherwise fail at bind time with ``getaddrinfo failed`` even though the
    parser accepts the value.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return type("TetradHTTPServer", (ThreadingHTTPServer,), {"address_family": family})


class App:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.manager = Manager(config)
        self.httpd: ThreadingHTTPServer | None = None

    def serve(self) -> None:
        host = self.config.host
        shown = f"[{host}]" if ":" in host else host
        try:
            httpd = server_class(host)((host, self.config.port), Handler)
        except OSError as exc:
            # A busy port or an address this host does not own is a startup
            # error, not a crash: say which address failed.
            raise RuntimeError(f"cannot listen on {shown}:{self.config.port}: {exc}") from exc
        httpd.daemon_threads = True
        httpd.app = self  # type: ignore[attr-defined]
        self.httpd = httpd

        if self.config.check_ttl > 0:
            age = self.manager.cache_age()
            if age is None or age > self.config.check_ttl:
                threading.Thread(
                    target=self.manager.check_updates_async, kwargs={"force": False}, daemon=True
                ).start()

        print(f"Tetrad listening on http://{shown}:{self.config.port}")
        print(f"  scope: {self.config.scope}   units: {', '.join(str(p) for p in self.config.quadlet_dirs)}")
        if self.config.token:
            print("  token authentication enabled")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
