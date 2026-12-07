"""Workspace auth for the shared bridge. No tenant list to sync; two ways in:

1. HMAC token ``<workspace>.<sig>``, ``sig = base64url_nopad(HMAC-SHA256(signing_key,
   "hermes-bridge-v1|" + workspace))``. The bridge recomputes it (constant-time compare).
2. A workspace's TeamShift usage token (``Bearer ts_usg_...`` plus ``X-TeamShift-Workspace``),
   checked against the auth service. Only successes are cached, for 10 minutes.
3. The trusted front-door forwarder (enckequity/teamshift#8996): ``Bearer <forwarder key>`` (constant-time compare with the
   ``forwarder_key`` credential) plus ``X-TeamShift-Instance: gw-<12 hex>``, which the front door sets after verifying the
   workspace's own proof. The gw id is both the workspace and the allowance key. No forwarder key file: this path is off.

Per-workspace overrides (``HERMES_PHONE_BRIDGE_OVERRIDES``, a JSON object or a path to one):
``{"<workspace>": {"daily_cap": 10, "timezone": "America/New_York", "disabled": true}}``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

CONTEXT = "hermes-bridge-v1|"
GHOST_CONTEXT = "ghost-bridge-v1|"  # the ghost-call bridge uses the same scheme
WORKSPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
USAGE_TOKEN_RE = re.compile(r"^ts_usg_[0-9a-f]{64}$")
USAGE_WORKSPACE_RE = re.compile(r"^t-[0-9a-f]{10}$")
USAGE_PREFIX = "ts_usg_"
WORKSPACE_HEADER = "x-teamshift-workspace"
INSTANCE_HEADER = "x-teamshift-instance"  # set only by the trusted front-door forwarder
FORWARDER_KEY_MIN = 32  # a shorter forwarder key is treated as absent (the path stays off)
CACHE_TTL_S = 600.0
DENY_TTL_S = 60.0  # a refused usage token is not re-checked for a minute
AUTH_GETS_PER_MIN = 120  # global budget of auth-service lookups
KNOWN_GOOD_S = 86400.0  # a key that verified within this long re-verifies outside the budget
KNOWN_GOOD_MAX = 10000
DEFAULT_DAILY_CAP = 10
DEFAULT_TZ = "America/New_York"


@dataclass(frozen=True)
class Workspace:
    name: str
    daily_cap: int = DEFAULT_DAILY_CAP
    tz: str = DEFAULT_TZ
    gateway: str = ""  # front-door instance (gw-...) from the auth service's reply: the key of the shared call allowance
    caller: str = ""  # the workspace's own verified caller ID from the same reply (enckequity/teamshift#2908); "" = the shared line


class Window:
    """Fixed one-minute counters per key: ``hit`` is False once ``limit`` is used up."""

    def __init__(self, limit: int, clock: Callable[[], float], period: float = 60.0) -> None:
        self.limit, self.clock, self.period = limit, clock, period
        self._seen: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        now = self.clock()
        start = now - now % self.period
        with self._lock:
            w, n = self._seen.get(key, (start, 0))
            n = n if w == start else 0
            if n >= self.limit:
                return False
            if len(self._seen) > 10000:  # bound memory: keep only this window's keys
                self._seen = {k: v for k, v in self._seen.items() if v[0] == start}
            self._seen[key] = (start, n + 1)
            return True


def _sig(key: str, workspace: str, context: str) -> str:
    mac = hmac.new(key.encode(), (context + workspace).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def mint(key: str, workspace: str, context: str = CONTEXT) -> str:
    if not key or not WORKSPACE_RE.match(workspace):
        raise ValueError("need a signing key and a workspace matching " + WORKSPACE_RE.pattern)
    return f"{workspace}.{_sig(key, workspace, context)}"


def verify_hmac(key: str, token: str, context: str = CONTEXT) -> str | None:
    """Workspace name for a valid token, else None (malformed, wrong key, swapped name)."""
    if not key or not token or len(token) > 200 or token.count(".") != 1:
        return None
    workspace, sig = token.split(".")
    if not WORKSPACE_RE.match(workspace):
        return None
    return workspace if hmac.compare_digest(sig, _sig(key, workspace, context)) else None


def load_overrides(raw: str) -> dict[str, dict]:
    """Raises ValueError on a bad config: the caller then refuses new calls (fail closed)."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw if raw.startswith("{") else Path(raw).read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"overrides unreadable ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise ValueError("overrides must be a JSON object")
    for name, spec in data.items():
        if not WORKSPACE_RE.match(str(name)) or not isinstance(spec, dict):
            raise ValueError("override keys must be workspace names with object values")
        if "timezone" in spec:
            ZoneInfo(str(spec["timezone"]))  # raises on an unknown zone (a ValueError subclass)
        if "daily_cap" in spec and (not isinstance(spec["daily_cap"], int)
                                    or spec["daily_cap"] < 0):
            raise ValueError("daily_cap must be a non-negative integer")
    return data


def default_http_get(url: str, headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
    """``(status, body)`` of a GET; ``(0, "")`` when there was no HTTP answer (timeout, connection error). The body is
    read only for a 200 and capped at 64 KB."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            body = resp.read(65536).decode("utf-8", "replace") if int(resp.status) == 200 else ""
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, ""


GATEWAY_RE = re.compile(r"^gw-[a-f0-9]{12}$")


def gateway_of(body: str) -> str:
    """The ``front_door_instance`` of the auth service's usage reply, or "" when absent or malformed."""
    try:
        value = json.loads(body).get("front_door_instance")
    except (ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) and GATEWAY_RE.match(value) else ""


CALLER_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")


def caller_of(body: str) -> str:
    """The ``caller_number`` of the auth service's usage reply (sent only once the workspace verified it), or "" when absent or
    malformed."""
    try:
        value = json.loads(body).get("caller_number")
    except (ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) and CALLER_RE.match(value) else ""


class Authenticator:
    def __init__(self, *, signing_key: str, auth_url: str, overrides: dict[str, dict],
                 clock: Callable[[], float], timeout_s: float = 5.0,
                 http_get: Callable[[str, dict[str, str], float], int | tuple[int, str]] | None = None,
                 forwarder_key: str = "") -> None:
        self.signing_key = signing_key
        forwarder_key = (forwarder_key or "").strip()
        if forwarder_key and len(forwarder_key) < FORWARDER_KEY_MIN:
            log.error("forwarder_key shorter than %d characters: forwarded auth stays off", FORWARDER_KEY_MIN)
            forwarder_key = ""
        self.forwarder_key = forwarder_key
        self.auth_url = auth_url.strip()
        self.overrides = overrides
        self.clock = clock
        self.timeout_s = timeout_s
        self.http_get = http_get or default_http_get
        self._cache: dict[str, float] = {}  # sha256(name, token) -> expiry, successes
        self._gateway: dict[str, str] = {}  # same key -> the verified gw id ("" when the reply carried none)
        self._caller: dict[str, str] = {}  # same key -> the workspace's verified caller ID ("" when the reply carried none)
        self._denied: dict[str, float] = {}  # same key -> expiry, 401s
        self.budget = Window(AUTH_GETS_PER_MIN, clock)
        # key -> last verified; oldest first. Junk can spend the budget, never lock these out.
        self._known: OrderedDict[str, float] = OrderedDict()
        self._known_lock = threading.Lock()

    def forwarded(self, authorization: str) -> bool:
        """True when the bearer is the trusted forwarder's key (constant-time; always False with no key configured)."""
        if not self.forwarder_key or not authorization.lower().startswith("bearer "):
            return False
        return hmac.compare_digest(authorization[7:].strip().encode(), self.forwarder_key.encode())

    def check(self, authorization: str, workspace_header: str,
              instance_header: str = "") -> tuple[Workspace | None, str]:
        """``(workspace, "")`` or ``(None, code)`` with code ``unauthorized``,
        ``workspace_disabled``, ``auth_unavailable`` or ``rate_limited``. Blocking (may call
        the auth service)."""
        if not authorization.lower().startswith("bearer "):
            return None, "unauthorized"
        token = authorization[7:].strip()
        gateway = caller = ""
        if self.forwarded(authorization):
            # The front door verified this workspace's proof; its gw id is the workspace and the allowance key. Calls use the
            # shared line (no verified caller ID on this path).
            instance = instance_header.strip()
            if not GATEWAY_RE.match(instance):
                return None, "unauthorized"
            name = gateway = instance
            code = ""
        elif token.startswith(USAGE_PREFIX):
            name, code = self._usage(token, workspace_header.strip())
            if name is not None:
                gateway = self._gateway.get(self._key(name, token), "")
                caller = self._caller.get(self._key(name, token), "")
        else:
            name = verify_hmac(self.signing_key, token)
            if name is not None and GATEWAY_RE.match(name):
                name = None  # a gw id is a workspace only on the forwarder path, never through a minted token
            code = "" if name else "unauthorized"
        if name is None:
            return None, code
        spec = self.overrides.get(name, {})
        if spec.get("disabled") is True:
            return None, "workspace_disabled"
        return Workspace(name, int(spec.get("daily_cap", DEFAULT_DAILY_CAP)),
                         str(spec.get("timezone") or DEFAULT_TZ), gateway, caller), ""

    @staticmethod
    def _key(name: str, token: str) -> str:
        return hashlib.sha256(f"{name}\0{token}".encode()).hexdigest()

    def trusted(self, authorization: str, workspace_header: str) -> bool:
        """True when this usage token is cached or verified within 24 h: such a request skips
        the per-IP count and the global lookup budget."""
        key = self._key(workspace_header.strip(), authorization.partition(" ")[2].strip())
        now = self.clock()
        return self._cache.get(key, 0) > now or self._is_known(key, now)

    def _is_known(self, key: str, now: float) -> bool:
        with self._known_lock:
            return self._known.get(key, -KNOWN_GOOD_S) > now - KNOWN_GOOD_S

    def _remember(self, key: str, now: float) -> None:
        with self._known_lock:
            self._known.pop(key, None)
            self._known[key] = now
            while len(self._known) > KNOWN_GOOD_MAX:
                self._known.popitem(last=False)

    def _usage(self, token: str, name: str) -> tuple[str | None, str]:
        if not self.auth_url or not USAGE_TOKEN_RE.match(token) or not USAGE_WORKSPACE_RE.match(
                name):
            return None, "unauthorized"
        key = self._key(name, token)
        now = self.clock()
        if self._cache.get(key, 0) > now:
            return name, ""
        if self._denied.get(key, 0) > now:
            return None, "unauthorized"
        if not self._is_known(key, now) and not self.budget.hit("auth"):
            return None, "rate_limited"
        answer = self.http_get(self.auth_url, {"Authorization": f"Bearer {token}",
                                               "x-teamshift-workspace": name,
                                               "Accept": "application/json"}, self.timeout_s)
        status, body = answer if isinstance(answer, tuple) else (answer, "")
        if status == 200:
            if len(self._cache) > 10000:  # bound memory: drop expired entries
                self._cache = {k: v for k, v in self._cache.items() if v > now}
                self._gateway = {k: g for k, g in self._gateway.items() if k in self._cache}
                self._caller = {k: c for k, c in self._caller.items() if k in self._cache}
            self._cache[key] = now + CACHE_TTL_S
            self._gateway[key] = gateway_of(body)
            self._caller[key] = caller_of(body)
            self._remember(key, now)
            return name, ""
        if status in (401, 404):  # 404: the account service has no usage record for this workspace
            with self._known_lock:
                self._known.pop(key, None)
            if len(self._denied) > 10000:
                self._denied = {k: v for k, v in self._denied.items() if v > now}
            self._denied[key] = now + DENY_TTL_S
            return None, "unauthorized"
        log.warning("workspace auth service unavailable (status %s)", status or "none")
        return None, "auth_unavailable"  # fail closed, never cached
