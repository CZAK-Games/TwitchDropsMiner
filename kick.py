"""
Kick.com drops client (experimental).

Kick has no public viewer-facing drops API - the official one is meant for campaign
organizers only. This client therefore talks to *unofficial* endpoints, which are NOT hardcoded
here: they are read from ``kick_endpoints.json`` (next to the application), so they can be fixed
without touching the code whenever Kick changes something. See ``kick_endpoints.example.json``.

Authentication uses the cookies exported from a logged-in browser session
(Netscape ``cookies.txt`` or a JSON export) and saved as ``kick_cookies.txt``.

Security notes:
- Cookie values are never logged.
- Requests are only ever sent to ``https://kick.com`` and its subdomains, so a faulty endpoint
  entry can't leak the session to a third-party host.

NOTE: The field names used by the response parsers are PROVISIONAL. They match several common
naming styles (snake_case / camelCase), but must be verified against real responses.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import aiohttp

from constants import KICK_COOKIES_PATH, KICK_ENDPOINTS_PATH, JsonType


logger = logging.getLogger("TwitchDrops")

KICK_DOMAIN = "kick.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
ENDPOINT_NAMES = ("campaigns", "claim")


class KickError(Exception):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class KickNotConfigured(KickError):
    """Raised when cookies or an endpoint required for an operation are missing."""


# ---------------------------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------------------------

@dataclass
class KickReward:
    id: str
    name: str
    required_minutes: int = 0
    current_minutes: int = 0
    claimed: bool = False
    claimable: bool = False
    campaign_id: str = ""

    @property
    def progress(self) -> float:
        if self.required_minutes <= 0:
            return 1.0 if (self.claimed or self.claimable) else 0.0
        return min(self.current_minutes / self.required_minutes, 1.0)

    @property
    def can_claim(self) -> bool:
        if self.claimed:
            return False
        return self.claimable or (
            self.required_minutes > 0 and self.current_minutes >= self.required_minutes
        )


@dataclass
class KickCampaign:
    id: str
    name: str
    game: str = ""
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    rewards: list[KickReward] = field(default_factory=list)

    @property
    def expired(self) -> bool:
        return self.ends_at is not None and self.ends_at <= datetime.now(timezone.utc)

    @property
    def upcoming(self) -> bool:
        return self.starts_at is not None and self.starts_at > datetime.now(timezone.utc)

    @property
    def active(self) -> bool:
        return not self.expired and not self.upcoming


# ---------------------------------------------------------------------------------------------
# Cookies
# ---------------------------------------------------------------------------------------------

def _host_is_kick(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    return host == KICK_DOMAIN or host.endswith("." + KICK_DOMAIN)


def parse_netscape_cookies(text: str) -> dict[str, str]:
    """
    Parses a Netscape cookies.txt file, keeping only cookies that belong to kick.com.
    Returns a name -> value mapping. Lines for other domains are ignored.
    """
    cookies: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, _flag, _path, _secure, _expires, name, value = parts
        if _host_is_kick(domain.lstrip(".")):
            cookies[name] = value
    return cookies


def parse_json_cookies(text: str) -> dict[str, str]:
    """
    Parses a JSON cookies export (a list of objects with "domain", "name" and "value", as
    produced by e.g. the Cookie-Editor extension), keeping only kick.com cookies.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if isinstance(data, dict):
        data = data.get("cookies")
    if not isinstance(data, list):
        return {}
    cookies: dict[str, str] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        domain, name, value = item.get("domain"), item.get("name"), item.get("value")
        if not (isinstance(domain, str) and isinstance(name, str) and isinstance(value, str)):
            continue
        if _host_is_kick(domain.lstrip(".")):
            cookies[name] = value
    return cookies


def parse_cookies(text: str) -> dict[str, str]:
    """Detects the cookies export format (JSON or Netscape cookies.txt) and parses it."""
    if text.lstrip().startswith(("[", "{")):
        return parse_json_cookies(text)
    return parse_netscape_cookies(text)


def load_cookies(path: Path = KICK_COOKIES_PATH) -> dict[str, str]:
    if not path.exists():
        return {}
    return parse_cookies(path.read_text(encoding="utf8", errors="replace"))


def import_cookies_file(source: Path, destination: Path = KICK_COOKIES_PATH) -> int:
    """
    Validates the exported cookies file and stores a copy next to the application.
    Returns the number of kick.com cookies found. Raises KickError if there are none.
    """
    try:
        text = Path(source).read_text(encoding="utf8", errors="replace")
    except OSError as exc:
        raise KickError(f"Cannot read the cookies file: {exc.strerror or exc}") from None
    cookies = parse_cookies(text)
    if not cookies:
        raise KickError(
            "No kick.com cookies found. Export the cookies from a browser where you're logged "
            "in to kick.com, in the Netscape cookies.txt or the JSON format."
        )
    if Path(source).resolve() != Path(destination).resolve():
        shutil.copyfile(source, destination)
    try:
        os.chmod(destination, 0o600)  # best-effort, doesn't do much on Windows
    except OSError:
        pass
    return len(cookies)


# ---------------------------------------------------------------------------------------------
# Endpoints configuration
# ---------------------------------------------------------------------------------------------

@dataclass
class KickEndpoint:
    method: str
    url: str
    json: JsonType | None = None


@dataclass
class KickEndpoints:
    endpoints: dict[str, KickEndpoint] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    # name of the cookie whose (URL-decoded) value is sent as "Authorization: Bearer ..."
    bearer_cookie: str | None = None

    def get(self, name: str) -> KickEndpoint:
        endpoint = self.endpoints.get(name)
        if endpoint is None:
            raise KickNotConfigured(
                f"The '{name}' endpoint is not configured in {KICK_ENDPOINTS_PATH.name}"
            )
        return endpoint

    @classmethod
    def load(cls, path: Path = KICK_ENDPOINTS_PATH) -> KickEndpoints:
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KickError(f"Cannot parse {path.name}: {exc}") from None
        if not isinstance(data, dict):
            raise KickError(f"{path.name} must contain a JSON object")
        result = cls(
            headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
            bearer_cookie=data.get("bearer_cookie") or None,
        )
        for name in ENDPOINT_NAMES:
            entry = data.get(name)
            if not entry:
                continue
            if not isinstance(entry, dict) or "url" not in entry:
                raise KickError(f"'{name}' in {path.name} needs at least a \"url\"")
            url = str(entry["url"])
            # validate the host (placeholders live in the path/query, never in the host)
            parts = urlsplit(url)
            if parts.scheme != "https" or not _host_is_kick(parts.hostname):
                raise KickError(
                    f"'{name}' in {path.name} must be an https://kick.com (or subdomain) URL"
                )
            result.endpoints[name] = KickEndpoint(
                method=str(entry.get("method", "GET")).upper(),
                url=url,
                json=entry.get("json"),
            )
        return result


# ---------------------------------------------------------------------------------------------
# Tolerant parsing (PROVISIONAL field names)
# ---------------------------------------------------------------------------------------------

def _fill(value: Any, placeholders: dict[str, str]) -> Any:
    """Recursively substitutes "{name}" placeholders in the string values of a JSON body."""
    if isinstance(value, str):
        for key, replacement in placeholders.items():
            value = value.replace("{" + key + "}", replacement)
        return value
    if isinstance(value, list):
        return [_fill(item, placeholders) for item in value]
    if isinstance(value, dict):
        return {key: _fill(item, placeholders) for key, item in value.items()}
    return value


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _pick(data: JsonType, *names: str, default: Any = None) -> Any:
    """Returns the first matching value, ignoring case, underscores and dashes in key names."""
    index = {_norm(k): v for k, v in data.items()}
    for name in names:
        value = index.get(_norm(name))
        if value is not None:
            return value
    return default


def _as_list(data: Any, *keys: str) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        found = _pick(data, *keys, "data", "items", "results")
        if isinstance(found, list):
            return found
        if isinstance(found, dict):
            return _as_list(found, *keys)
    return []


def _as_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _as_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 1e11:  # milliseconds
            stamp /= 1000
        return datetime.fromtimestamp(stamp, timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _name_of(value: Any) -> str:
    if isinstance(value, dict):
        return str(_pick(value, "name", "title", "slug", default=""))
    return "" if value is None else str(value)


def parse_reward(data: JsonType, campaign_id: str = "") -> KickReward:
    claimed_value = _pick(data, "claimed", "is_claimed", "claimed_at")
    return KickReward(
        id=str(_pick(data, "id", "reward_id", "uuid", default="")),
        name=_name_of(_pick(data, "name", "title", "reward", default="")) or "?",
        required_minutes=_as_int(
            _pick(data, "required_minutes", "required_units", "watch_minutes", "minutes",
                  "required_watch_time")
        ),
        current_minutes=_as_int(
            _pick(data, "current_minutes", "progress_minutes", "watched_minutes",
                  "minutes_watched", "current_units")
        ),
        claimed=bool(claimed_value),
        claimable=bool(_pick(data, "claimable", "can_claim", "is_claimable", default=False)),
        campaign_id=campaign_id,
    )


def parse_campaigns(payload: Any) -> list[KickCampaign]:
    campaigns: list[KickCampaign] = []
    for item in _as_list(payload, "campaigns"):
        if not isinstance(item, dict):
            continue
        campaign_id = str(_pick(item, "id", "campaign_id", "uuid", default=""))
        rewards = [
            parse_reward(reward, campaign_id)
            for reward in _as_list(
                _pick(item, "rewards", "drops", "benefits", default=[]), "rewards"
            )
            if isinstance(reward, dict)
        ]
        campaigns.append(KickCampaign(
            id=campaign_id,
            name=_name_of(_pick(item, "name", "title", default="")) or "?",
            game=_name_of(_pick(item, "game", "category", default="")),
            starts_at=_as_datetime(_pick(item, "starts_at", "start_at", "start_time", "start")),
            ends_at=_as_datetime(_pick(item, "ends_at", "end_at", "end_time", "end")),
            rewards=rewards,
        ))
    return campaigns


# ---------------------------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------------------------

class KickClient:
    def __init__(self, proxy: str | None = None):
        self._proxy: str | None = proxy or None
        self.cookies: dict[str, str] = {}
        self.endpoints = KickEndpoints()
        self.reload()

    def reload(self) -> None:
        """Re-reads the cookies and the endpoints from disk."""
        self.cookies = load_cookies()
        self.endpoints = KickEndpoints.load()

    @property
    def has_cookies(self) -> bool:
        return bool(self.cookies)

    @property
    def has_endpoint_config(self) -> bool:
        return "campaigns" in self.endpoints.endpoints

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://{KICK_DOMAIN}/",
            "Origin": f"https://{KICK_DOMAIN}",
        }
        headers.update(self.endpoints.headers)
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        bearer = self.endpoints.bearer_cookie
        if bearer and bearer in self.cookies:
            headers["Authorization"] = f"Bearer {unquote(self.cookies[bearer])}"
        return headers

    async def _request(self, endpoint: KickEndpoint, **placeholders: str) -> Any:
        if not self.has_cookies:
            raise KickNotConfigured("No Kick cookies imported yet")
        # fill in the placeholders (they only ever appear after the host, which is validated)
        url = endpoint.url
        for key, value in placeholders.items():
            url = url.replace("{" + key + "}", quote(value, safe=""))
        if not _host_is_kick(urlsplit(url).hostname):  # paranoia: the placeholder can't change it
            raise KickError("Refusing to send the request to a non-Kick host")
        body = _fill(endpoint.json, placeholders)
        try:
            async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
                async with session.request(
                    endpoint.method,
                    url,
                    headers=self._headers(),
                    json=body,
                    proxy=self._proxy,
                    allow_redirects=False,  # never follow a redirect off to another host
                ) as response:
                    status = response.status
                    text = await response.text()
        except aiohttp.ClientError as exc:
            raise KickError(f"Connection error: {exc}") from None
        if status in (301, 302, 303, 307, 308):
            raise KickError("Unexpected redirect - the session may have expired", status=status)
        if status in (401, 419):
            raise KickError("Not logged in - import fresh cookies", status=status)
        if status == 403:
            raise KickError(
                "Access denied (403). The cookies may have expired, or the request was "
                "blocked by Kick's bot protection",
                status=status,
            )
        if status >= 400:
            raise KickError(f"Kick responded with HTTP {status}", status=status)
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise KickError("Kick returned a non-JSON response", status=status) from None

    async def fetch_campaigns(self) -> list[KickCampaign]:
        payload = await self._request(self.endpoints.get("campaigns"))
        campaigns = parse_campaigns(payload)
        if payload and not campaigns:
            keys = list(payload) if isinstance(payload, dict) else type(payload).__name__
            logger.warning(f"Kick: no campaigns could be parsed (top-level: {keys})")
        return campaigns

    async def claim(self, reward: KickReward) -> bool:
        payload = await self._request(
            self.endpoints.get("claim"),
            reward_id=reward.id,
            campaign_id=reward.campaign_id,
        )
        if isinstance(payload, dict):
            success = _pick(payload, "success", "ok", "claimed")
            if success is not None:
                return bool(success)
        return True  # a 2xx response without an explicit failure flag
