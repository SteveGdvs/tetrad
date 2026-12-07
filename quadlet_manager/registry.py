from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import ssl
import time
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


VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(.*)$")


def version_key(tag: str) -> tuple[tuple[int, ...], str] | None:
    """Split a version-like tag into its numeric core and its suffix.

    ``2026.8.4`` gives ``((2026, 8, 4), "")`` and ``v1.2.3-rc1`` gives
    ``((1, 2, 3), "-rc1")``. Tags that do not start with a number, such as
    ``latest`` or ``edge``, return ``None``.
    """
    match = VERSION_RE.match((tag or "").strip())
    if not match:
        return None
    core = tuple(int(part) for part in match.group(1).split("."))
    return core, match.group(2) or ""


def _pad(core: tuple[int, ...], width: int) -> tuple[int, ...]:
    return core + (0,) * (width - len(core))


PRERELEASE_RE = re.compile(
    r"(?:^|[-_.])(?:rc|alpha|beta|dev|pre|preview|snapshot|nightly)[-_.]?\d*$", re.I
)


@dataclass(frozen=True)
class TagUpdates:
    """Newer tags for one image, split by how large a jump each one is.

    ``patch`` stays inside the current major.minor, ``minor`` moves the minor
    component, ``major`` crosses the major component. A candidate must keep the
    current suffix, so variant lines never mix. ``prerelease`` is reported but
    never offered as an update.

    ``level`` names the largest step on offer, so a unit with both ``0.10.6``
    and ``0.11.0`` reads as a minor update. ``recommended`` is the tag a
    one-click update moves to: the newest one that stays on the current major
    version, so a big jump never happens by accident.
    """

    current: str = ""
    patch: str = ""
    minor: str = ""
    major: str = ""
    newest: str = ""
    prerelease: str = ""

    @property
    def any(self) -> bool:
        return bool(self.patch or self.minor or self.major)

    @staticmethod
    def _higher(left: str, right: str) -> str:
        """The higher of two tags by version, tolerating a missing one."""
        if not left:
            return right
        if not right:
            return left
        a, b = version_key(left), version_key(right)
        if a is None or b is None:
            return left
        pad = max(len(a[0]), len(b[0]))
        return left if _pad(a[0], pad) >= _pad(b[0], pad) else right

    @property
    def level(self) -> str:
        """The largest step on offer: major, then minor, then patch."""
        for name in ("major", "minor", "patch"):
            if getattr(self, name):
                return name
        return ""

    @property
    def safe(self) -> str:
        """The newest tag that stays on the current major version."""
        return self._higher(self.patch, self.minor)

    @property
    def recommended(self) -> str:
        """The tag a one-click update moves to: the newest safe one."""
        return self.safe or self.major

    @property
    def recommended_level(self) -> str:
        """The step size of ``recommended``, so a label matches the button.

        ``level`` names the biggest step on offer, which can be larger than the
        one a click would take: postgres 17.11 has a minor ``17.12`` and a major
        ``19.0``, so ``level`` is ``major`` while the button moves to the minor.
        """
        target = self.recommended
        if not target:
            return ""
        for name in ("patch", "minor", "major"):
            if getattr(self, name) == target:
                return name
        return ""

    def as_dict(self) -> dict:
        return {
            "patch": self.patch,
            "minor": self.minor,
            "major": self.major,
            "newest": self.newest,
            "prerelease": self.prerelease,
            "level": self.level,
            "recommended": self.recommended,
            "recommended_level": self.recommended_level,
            "safe": self.safe,
        }


def _is_prerelease(suffix: str) -> bool:
    return bool(PRERELEASE_RE.search(suffix or ""))


def classify_tags(current: str, tags: list[str]) -> TagUpdates:
    """Sort a repository's tags into patch, minor and major candidates.

    ``2026.8.4`` against ``2026.8.7`` is a patch; ``0.9.5-omnibus`` against
    ``0.10.0-omnibus`` is a minor; ``17.11-alpine`` against ``19.0-alpine`` is a
    major. A candidate must keep the current suffix, so ``3.41.4-rc2`` is never
    offered to ``3.41.3`` and ``-alpine`` never mixes with ``-omnibus``. A
    rolling major tag (``17``) only looks at the same number of components, so
    ``17`` -> ``18`` is a major while ``17`` -> ``17.2`` is ignored: that would
    pin a rolling tag to one patch release.
    """
    key = version_key(current)
    if key is None:
        return TagUpdates(current=current)
    core, suffix = key
    width = len(core)
    best: dict[str, str] = {"patch": "", "minor": "", "major": ""}
    best_core: dict[str, tuple[int, ...] | None] = {"patch": None, "minor": None, "major": None}
    newest, newest_core = "", None
    prerelease, prerelease_core = "", None

    for tag in tags:
        candidate = version_key(tag)
        if candidate is None or tag == current:
            continue
        cand_core, cand_suffix = candidate
        if not cand_suffix.startswith(suffix):
            continue
        remainder = cand_suffix[len(suffix):]
        pad = max(width, len(cand_core))
        mine, theirs = _pad(core, pad), _pad(cand_core, pad)
        if theirs <= mine:
            continue
        if _is_prerelease(remainder):
            # Only mention a prerelease inside the line the image runs now:
            # 3.41.4-rc2 belongs to 3.41.3, 12.0-rc1 does not belong to 10.10.3.
            if len(cand_core) >= 2 and cand_core[:2] == core[:2]:
                if prerelease_core is None or theirs > prerelease_core:
                    prerelease, prerelease_core = tag, theirs
            continue
        if remainder:
            continue  # a different variant of the same image
        # A tag with more components is a precise version of the same line only
        # when it extends the current core (1.27 -> 1.27.5). A tag with fewer
        # components is an alias or a build id (grafana's 9799770991), so it is
        # ignored rather than read as a version jump.
        if width < 2:
            if len(cand_core) != width:
                continue
            level = "major" if cand_core[0] > core[0] else ""
        elif len(cand_core) == width:
            if cand_core[0] > core[0]:
                level = "major"
            elif cand_core[0] == core[0] and cand_core[1] > core[1]:
                level = "minor"
            elif cand_core[0] == core[0] and cand_core[1] == core[1]:
                level = "patch"
            else:
                level = ""
        elif len(cand_core) > width and cand_core[:width] == core:
            level = "patch"
        else:
            continue
        if newest_core is None or theirs > newest_core:
            newest, newest_core = tag, theirs
        if level:
            previous = best_core[level]
            if previous is None or theirs > previous:
                best[level], best_core[level] = tag, theirs

    return TagUpdates(current=current, newest=newest, prerelease=prerelease, **best)


def newer_tag(current: str, tags: list[str]) -> tuple[str, str]:
    """Deprecated pair form: ``(recommended, newest)``.

    Kept for callers that only need one tag; ``classify_tags`` reports the
    patch, minor and major candidates separately.
    """
    found = classify_tags(current, tags)
    return found.recommended, found.newest


def with_tag(image: str, tag: str) -> str:
    """Return ``image`` with its tag replaced, keeping the original spelling.

    A digest is dropped: the point of the change is to move to the tag, and a
    pinned digest would keep the old image.
    """
    text = (image or "").strip().split("@", 1)[0]
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        text = text[:colon]
    return f"{text}:{tag}" if tag else text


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
        self._tag_cache: dict[str, tuple[float, list[str]]] = {}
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
                # A cached token expires after a few minutes, so always ask for
                # a fresh one here instead of reusing the stored value.
                challenge = resp_headers.get("WWW-Authenticate", "")
                self._tokens.pop(cache_key, None)
                token = self._token(challenge, ref)
                if token:
                    self._tokens[cache_key] = token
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

    def tags(self, ref: ImageRef, limit: int = 2000, ttl: float = 300.0) -> list[str]:
        """List the tags published for a repository.

        Registries page long tag lists with a Link header, so this follows the
        chain up to ``limit`` names. The result is cached per repository for
        ``ttl`` seconds: one pod usually runs several containers from the same
        image, and a check would otherwise ask for the same list once per
        container.
        """
        key = f"{ref.api_host}/{ref.repository}"
        now = time.monotonic()
        cached = self._tag_cache.get(key)
        if cached and now - cached[0] < ttl:
            return list(cached[1])

        base, insecure = self._base_url(ref)
        url = f"{base}/v2/{ref.repository}/tags/list?n=200"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        token = self._tokens.get((ref.api_host, ref.repository))
        if token:
            headers["Authorization"] = f"Bearer {token}"

        collected: list[str] = []
        seen: set[str] = set()
        pages = 0
        refreshed = False
        while url and len(collected) < limit and pages < 25:
            pages += 1
            status, resp_headers, body = self._open("GET", url, headers, insecure=insecure)
            if status == 401 and not refreshed:
                # Retry once with a brand new token: the cached one may have
                # expired since the check started.
                refreshed = True
                self._tokens.pop((ref.api_host, ref.repository), None)
                token = self._token(resp_headers.get("WWW-Authenticate", ""), ref)
                if not token:
                    raise RegistryError(f"not authorised to list tags for {ref.name}", 401)
                self._tokens[(ref.api_host, ref.repository)] = token
                headers["Authorization"] = f"Bearer {token}"
                continue
            if status == 404:
                raise RegistryError(f"{ref.name} not found in {ref.registry}", 404)
            if status == 429:
                raise RegistryError(f"{ref.registry} rate limit reached, try later", 429)
            if status == 401:
                raise RegistryError(f"not authorised to list tags for {ref.name} (HTTP 401)", 401)
            if status != 200:
                raise RegistryError(f"{ref.registry} returned HTTP {status} for the tag list", status)
            try:
                payload = json.loads(body or b"{}")
            except json.JSONDecodeError:
                raise RegistryError(f"invalid tag list from {ref.registry}")
            for name in payload.get("tags") or []:
                if isinstance(name, str) and name not in seen:
                    seen.add(name)
                    collected.append(name)
            link = resp_headers.get("Link", "") or ""
            match = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = urllib.parse.urljoin(base + "/", match.group(1)) if match else ""

        self._tag_cache[key] = (now, collected)
        return list(collected)
