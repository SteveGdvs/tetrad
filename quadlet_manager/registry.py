from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("quadlet-manager")

USER_AGENT = "quadlet-manager/0.1"

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

DOCKER_ALIASES = {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}


class RegistryError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ImageRef:
    registry: str
    repository: str
    tag: str | None = None
    digest: str | None = None

    @property
    def api_host(self) -> str:
        return "registry-1.docker.io" if self.registry in DOCKER_ALIASES else self.registry

    @property
    def name(self) -> str:
        return f"{self.registry}/{self.repository}"

    @property
    def reference(self) -> str:
        return self.digest or self.tag or "latest"

    @property
    def pinned(self) -> bool:
        return bool(self.digest)

    def __str__(self) -> str:
        base = f"{self.name}:{self.tag}" if self.tag else self.name
        return f"{base}@{self.digest}" if self.digest else base


def parse_image_ref(value: str) -> ImageRef:
    text = (value or "").strip()
    if not text:
        raise ValueError("empty image reference")

    digest = None
    if "@" in text:
        text, digest = text.split("@", 1)
        if not digest.startswith("sha256:") or len(digest) != 71:
            raise ValueError(f"invalid digest in {value!r}")

    tag = None
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        text, tag = text[:colon], text[colon + 1 :]
        if not tag:
            raise ValueError(f"empty tag in {value!r}")

    parts = text.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        registry = parts[0]
        repository = "/".join(parts[1:])
    else:
        registry = "docker.io"
        repository = text

    if not repository:
        raise ValueError(f"missing repository in {value!r}")

    if registry in DOCKER_ALIASES:
        registry = "docker.io"
        if "/" not in repository:
            repository = f"library/{repository}"

    if not tag and not digest:
        tag = "latest"
    return ImageRef(registry=registry, repository=repository, tag=tag, digest=digest)


@dataclass
class RemoteManifest:
    digest: str
    media_type: str = ""
    body: dict | None = None

    @property
    def is_index(self) -> bool:
        return bool(self.body and isinstance(self.body.get("manifests"), list))

    def platform_digest(self, arch: str, os_name: str, variant: str = "") -> str | None:
        if not self.body:
            return None
        for entry in self.body.get("manifests") or []:
            platform = entry.get("platform") or {}
            if platform.get("os") != os_name:
                continue
            if platform.get("architecture") != arch:
                continue
            entry_variant = platform.get("variant") or ""
            if variant and entry_variant and entry_variant != variant:
                continue
            if platform.get("architecture") in ("unknown", None):
                continue
            return entry.get("digest")
        return None


def parse_challenge(header: str) -> dict[str, str]:
    """Parse a WWW-Authenticate header, e.g. Bearer realm="...",service="..."."""
    value = header.strip()
    if " " in value:
        scheme, rest = value.split(" ", 1)
        if scheme.lower() in ("bearer", "basic", "digest", "negotiate") and "=" not in scheme:
            value = rest.strip()
    out: dict[str, str] = {}
    i = 0
    n = len(value)
    while i < n:
        while i < n and value[i] in " ,":
            i += 1
        start = i
        while i < n and value[i] not in "=,":
            i += 1
        key = value[start:i].strip()
        if i < n and value[i] == "=":
            i += 1
            if i < n and value[i] == '"':
                i += 1
                start = i
                while i < n and value[i] != '"':
                    if value[i] == "\\" and i + 1 < n:
                        i += 1
                    i += 1
                val = value[start:i]
                i += 1
            else:
                start = i
                while i < n and value[i] != ",":
                    i += 1
                val = value[start:i].strip()
            if key:
                out[key.lower()] = val
        else:
            i += 1
    return out


def _normalise_auth_key(key: str) -> str:
    key = key.strip()
    if "://" in key:
        key = key.split("://", 1)[1]
    key = key.split("/", 1)[0]
    if key in DOCKER_ALIASES:
        return "docker.io"
    return key


def load_auth_file(path: Path | None) -> dict[str, tuple[str, str]]:
    if not path or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for key, entry in (data.get("auths") or {}).items():
        if not isinstance(entry, dict):
            continue
        username = entry.get("username") or ""
        password = entry.get("password") or ""
        if entry.get("auth"):
            try:
                decoded = base64.b64decode(entry["auth"]).decode("utf-8", "replace")
                username, _, password = decoded.partition(":")
            except (ValueError, TypeError):
                continue
        if username or password:
            out[_normalise_auth_key(key)] = (username, password)
    return out


def auth_file_candidates(config) -> list[Path]:
    """Auth files podman would use for the account described by `config`."""
    paths: list[Path] = []
    env_file = config.env.get("REGISTRY_AUTH_FILE") or os.environ.get("REGISTRY_AUTH_FILE")
    if env_file:
        paths.append(Path(env_file))
    uid = config.uid if config.uid is not None else getattr(os, "getuid", lambda: 0)()
    if config.scope == "user":
        runtime = config.runtime_dir
        if runtime is None:
            runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}")
        paths.append(runtime / "containers/auth.json")
    else:
        paths.append(Path(f"/run/containers/{uid}/auth.json"))
    home = config.home or Path.home()
    paths.append(home / ".config/containers/auth.json")
    paths.append(Path("/etc/containers/auth.json"))
    return paths


class RegistryClient:
    def __init__(self, auth: dict[str, tuple[str, str]] | None = None,
                 insecure: set[str] | None = None, timeout: int = 20) -> None:
        self.auth = auth or {}
        self.insecure = insecure or set()
        self.timeout = timeout
        self._tokens: dict[tuple[str, str], str] = {}
        self._ssl_default = ssl.create_default_context()
        self._ssl_insecure = ssl.create_default_context()
        self._ssl_insecure.check_hostname = False
        self._ssl_insecure.verify_mode = ssl.CERT_NONE

    # -- http ---------------------------------------------------------------

    def _open(self, method: str, url: str, headers: dict[str, str],
              insecure: bool = False):
        request = urllib.request.Request(url, headers=headers, method=method)
        context = self._ssl_insecure if insecure else self._ssl_default
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))
        try:
            with opener.open(request, timeout=self.timeout) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()
        except urllib.error.URLError as exc:
            raise RegistryError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {exc.reason}")
        except ssl.SSLError as exc:
            raise RegistryError(f"TLS error: {exc}")

    def _base_url(self, ref: ImageRef) -> tuple[str, bool]:
        insecure = ref.registry in self.insecure or ref.api_host in self.insecure
        scheme = "https"
        if insecure:
            scheme = "https"
        return f"{scheme}://{ref.api_host}", insecure

    def _credentials(self, registry: str) -> tuple[str, str] | None:
        if registry in self.auth:
            return self.auth[registry]
        if registry in DOCKER_ALIASES:
            for alias in ("docker.io", "registry-1.docker.io", "index.docker.io"):
                if alias in self.auth:
                    return self.auth[alias]
        return None

    def _token(self, challenge: str, ref: ImageRef) -> str | None:
        params = parse_challenge(challenge)
        realm = params.get("realm")
        if not realm:
            return None
        scope = params.get("scope") or f"repository:{ref.repository}:pull"
        query = {"scope": scope}
        if params.get("service"):
            query["service"] = params["service"]
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        creds = self._credentials(ref.registry)
        if creds:
            raw = f"{creds[0]}:{creds[1]}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        status, _, body = self._open("GET", url, headers, insecure=ref.registry in self.insecure)
        if status != 200:
            raise RegistryError(f"authentication failed for {ref.registry} (HTTP {status})", status)
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            raise RegistryError(f"invalid token response from {ref.registry}")
        token = data.get("token") or data.get("access_token")
        if not token:
            raise RegistryError(f"no token returned by {ref.registry}")
        return token

    # -- api ----------------------------------------------------------------

    def manifest(self, ref: ImageRef) -> RemoteManifest:
        base, insecure = self._base_url(ref)
        path = f"/v2/{ref.repository}/manifests/{ref.reference}"
        headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT}
        cache_key = (ref.api_host, ref.repository)

        for attempt in range(2):
            status, resp_headers, body = self._open("GET", base + path, headers, insecure=insecure)
            if status == 401 and attempt == 0:
                challenge = resp_headers.get("WWW-Authenticate", "")
                token = self._tokens.get(cache_key)
                if not token:
                    token = self._token(challenge, ref)
                    if token:
                        self._tokens[cache_key] = token
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    continue
            break

        if status == 404:
            raise RegistryError(f"{ref} not found in {ref.registry}", 404)
        if status == 429:
            raise RegistryError(f"{ref.registry} rate limit reached, try later", 429)
        if status == 401:
            raise RegistryError(f"not authorised to read {ref} (HTTP 401)", 401)
        if status != 200:
            raise RegistryError(f"{ref.registry} returned HTTP {status}", status)

        media_type = resp_headers.get("Content-Type", "").split(";")[0].strip()
        digest = (resp_headers.get("Docker-Content-Digest") or "").strip()
        if not digest:
            digest = "sha256:" + hashlib.sha256(body).hexdigest()

        parsed = None
        if media_type.endswith("json") or not media_type:
            try:
                candidate = json.loads(body)
                if isinstance(candidate, dict):
                    parsed = candidate
            except json.JSONDecodeError:
                parsed = None
        return RemoteManifest(digest=digest, media_type=media_type, body=parsed)
