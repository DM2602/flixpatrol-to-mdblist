#!/usr/bin/env python3
"""
FlixPatrol Top 10 → MDBList Sync

Scrapes today's top 10 lists from FlixPatrol and syncs them to MDBList static lists.
Runs as a long-lived container with a built-in smart scheduler.

Inspired by https://github.com/Navino16/flixpatrol-top10-on-trakt
"""

import hashlib
import json
import logging
import os
import re
import signal
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup, Tag

from scheduler import Scheduler

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("flixpatrol-mdblist")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FLIXPATROL_BASE = "https://flixpatrol.com"
MDBLIST_API_BASE = "https://api.mdblist.com"
TMDB_API_BASE = "https://api.themoviedb.org/3"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        if value > 0:
            return value
    except ValueError:
        pass
    logger.warning(f"Invalid {name}={raw!r}; falling back to {default}")
    return default


FLARESOLVERR_URL = os.environ.get("FLARESOLVERR_URL", "").strip().rstrip("/")
FLARESOLVERR_TIMEOUT = _parse_positive_int_env("FLARESOLVERR_TIMEOUT", 60)

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/app/config"))
CONFIG_FILE = CONFIG_DIR / "default.json"


def _resolve_bundled_config_file() -> Path:
    env_path = os.environ.get("BUNDLED_CONFIG_FILE", "").strip()
    if env_path:
        return Path(env_path)
    for candidate in (
        SCRIPT_DIR / "default.json",
        SCRIPT_DIR.parent / "config" / "default.json",
    ):
        if candidate.exists():
            return candidate
    return SCRIPT_DIR / "default.json"


BUNDLED_CONFIG_FILE = _resolve_bundled_config_file()

TOP10_PLATFORMS = [
    "9now", "abema", "amazon", "amazon-channels", "amazon-prime", "amc-plus",
    "antenna-tv", "apple-tv", "bbc", "canal", "catchplay", "cda", "chili",
    "claro-video", "coupang-play", "crunchyroll", "discovery-plus", "disney",
    "francetv", "friday", "globoplay", "go3", "google", "hami-video", "hayu",
    "hbo-max", "hrti", "hulu", "hulu-nippon", "itunes", "jiocinema",
    "jiohotstar", "joyn", "lemino", "m6plus", "mgm-plus", "myvideo",
    "neon-tv", "netflix", "now", "oneplay", "osn", "paramount-plus",
    "peacock", "player", "pluto-tv", "raiplay", "rakuten-tv", "rtl-plus",
    "sbs", "shahid", "skyshowtime", "stan", "starz", "streamz", "telasa",
    "tf1", "tod", "trueid", "tubi", "tv-2-norge", "u-next", "viaplay",
    "videoland", "vidio", "viki", "viu", "vix", "voyo", "vudu", "watchit",
    "wavve", "wow", "zee5",
]

POPULAR_PLATFORMS = [
    "facebook", "imdb", "instagram", "letterboxd", "movie-db", "reddit",
    "rotten-tomatoes", "tmdb", "trakt", "twitter", "wikipedia", "youtube",
]

DEFAULT_CONFIG = {
    "FlixPatrolTop10": [
        {
            "platform": "netflix",
            "location": "world",
            "fallback": False,
            "limit": 10,
            "type": "movies",
            "name": "Netflix Top 10 Movies",
            "normalizeName": True,
        },
        {
            "platform": "netflix",
            "location": "world",
            "fallback": False,
            "limit": 10,
            "type": "shows",
            "name": "Netflix Top 10 Shows",
            "normalizeName": True,
        },
    ],
    "FlixPatrolPopular": [],
    "MDBList": {
        "apiKey": "YOUR_MDBLIST_API_KEY_HERE",
    },
    "Schedule": {
        "cron": "0 6,18 * * *",
        "runOnStart": True,
    },
    "Cache": {
        "enabled": True,
        "ttl": 86400,
    },
}

DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"


def _clean_search_query(query: str) -> str:
    """Normalize titles and strip invisible Unicode formatting characters."""
    normalized = unicodedata.normalize("NFKC", query or "")
    visible = "".join(
        character
        for character in normalized
        if unicodedata.category(character) != "Cf"
    )
    return re.sub(r"\s+", " ", visible).strip()


def _as_int(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# File cache
# ---------------------------------------------------------------------------

class FileCache:
    def __init__(self, cache_dir: Path, ttl: int = 86400, enabled: bool = True):
        self.cache_dir = cache_dir
        self.ttl = ttl
        self.enabled = enabled
        if enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.cache_dir / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def get(self, key: str):
        if not self.enabled:
            return None
        p = self._path(key)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if time.time() - data.get("ts", 0) > self.ttl:
                p.unlink(missing_ok=True)
                return None
            return data.get("v")
        except Exception:
            return None

    def set(self, key: str, value):
        if not self.enabled:
            return
        self._path(key).write_text(
            json.dumps({"ts": time.time(), "v": value}),
            encoding="utf-8",
        )

    def clear(self):
        if self.cache_dir.exists():
            for f in self.cache_dir.glob("*.json"):
                f.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# FlixPatrol scraper
# ---------------------------------------------------------------------------
#
# The FlixPatrol top-10 page has this HTML structure:
#
#   <h3>TOP 10 Movies</h3>
#   <table>
#     <tr>
#       <td>1.</td> <td>–</td>
#       <td><a href="/title/apex-2026/">Apex</a></td>
#       <td>4 d</td>
#     </tr>
#     ...
#   </table>
#
#   <h3>TOP 10 TV Shows</h3>
#   <table> ... </table>
#
#   <h3>TOP 10 Kids Movies</h3>
#   <table> ... </table>
#
#   <h3>TOP 10 Kids TV Shows</h3>
#   <table> ... </table>
#
#   <h3>TOP 10 Overall (from Amazon Channels)</h3>
#   <table> ... </table>
#
# Strategy: find each h2/h3 heading, determine its section type, then parse
# the first <table> that follows it before the next heading.


class FlareSolverrError(RuntimeError):
    """Raised when FlareSolverr cannot return a usable target page."""


def _is_cloudflare_challenge(html: str, headers: Optional[dict] = None) -> bool:
    """Detect common Cloudflare interstitials before they reach the parser."""
    normalized_headers = {
        str(key).lower(): str(value).lower()
        for key, value in (headers or {}).items()
    }
    if normalized_headers.get("cf-mitigated") == "challenge":
        return True

    body = (html or "").lower()
    if any(marker in body for marker in (
        "<title>just a moment",
        "<title>checking your browser",
        "<title>attention required! | cloudflare",
    )):
        return True

    # Only match an empty <title></title> inside <head> (avoid <svg><title></title>).
    return bool(re.search(r"<head\b[^>]*>.*?<title>\s*</title>.*?</head>", body, re.S))


def _is_missing_session_error(message: str) -> bool:
    lower = (message or "").lower()
    return "session" in lower and any(
        token in lower for token in ("doesn't exist", "does not exist", "not found", "expired")
    )


class FlareSolverrClient:
    """Small client for the FlareSolverr-compatible HTTP API."""

    def __init__(self, base_url: str, max_timeout: int = 60):
        self.base_url = base_url.rstrip("/")
        self.endpoint = f"{self.base_url}/v1"
        self.max_timeout_ms = max_timeout * 1000
        self.http = requests.Session()
        self.session_id = f"flixpatrol-mdblist-{uuid.uuid4().hex}"
        self.started = False
        self._unavailable = False

    def _command(self, payload: dict) -> dict:
        response = self.http.post(
            self.endpoint,
            json=payload,
            timeout=(10, (self.max_timeout_ms / 1000) + 10),
        )
        # Parse JSON before raise_for_status so FlareSolverr HTTP 500 error
        # messages (e.g. "Challenge not solved") are preserved in logs.
        data = None
        try:
            data = response.json()
        except ValueError:
            pass

        if isinstance(data, dict):
            if data.get("status") != "ok":
                message = data.get("message") or data.get("status") or "unknown error"
                status_info = (
                    f" (HTTP {response.status_code})"
                    if response.status_code >= 400 else ""
                )
                raise FlareSolverrError(f"FlareSolverr error{status_info}: {message}")
            response.raise_for_status()
            return data

        response.raise_for_status()
        raise FlareSolverrError("FlareSolverr returned invalid JSON")

    def start(self):
        if self.started:
            return
        if self._unavailable:
            raise FlareSolverrError(
                f"FlareSolverr at {self.base_url} is unavailable for this sync cycle"
            )
        logger.info(f"Starting FlareSolverr session via {self.base_url}")
        for attempt in range(1, 6):
            try:
                self._command({
                    "cmd": "sessions.create",
                    "session": self.session_id,
                })
                self.started = True
                return
            except (requests.RequestException, FlareSolverrError) as exc:
                if attempt == 5:
                    self._unavailable = True
                    raise
                delay = min(2 ** attempt, 10)
                logger.warning(
                    f"FlareSolverr not ready ({exc}); retrying in {delay}s"
                )
                time.sleep(delay)

    def _request_page(self, url: str) -> dict:
        return self._command({
            "cmd": "request.get",
            "url": url,
            "session": self.session_id,
            "session_ttl_minutes": 10,
            "maxTimeout": self.max_timeout_ms,
        })

    def fetch(self, url: str) -> str:
        self.start()
        logger.debug(f"FlareSolverr GET {url}")
        try:
            data = self._request_page(url)
        except FlareSolverrError as exc:
            if not _is_missing_session_error(str(exc)):
                raise
            logger.warning(
                "FlareSolverr session expired or disappeared; creating a new session"
            )
            self.started = False
            self.session_id = f"flixpatrol-mdblist-{uuid.uuid4().hex}"
            self.start()
            data = self._request_page(url)

        solution = data.get("solution") or {}
        html = solution.get("response")
        status = _as_int(solution.get("status")) or 0

        if status >= 400:
            raise FlareSolverrError(
                f"FlareSolverr upstream returned HTTP {status} for {url}"
            )
        if not isinstance(html, str) or not html.strip():
            raise FlareSolverrError(
                f"FlareSolverr returned an empty response for {url}"
            )
        if _is_cloudflare_challenge(html, solution.get("headers")):
            raise FlareSolverrError(
                f"Cloudflare challenge was not solved for {url}"
            )
        return html

    def close(self):
        if not self.started:
            self.http.close()
            return
        try:
            self._command({"cmd": "sessions.destroy", "session": self.session_id})
            logger.debug("FlareSolverr session closed")
        except (requests.RequestException, FlareSolverrError) as exc:
            logger.warning(f"Could not close FlareSolverr session: {exc}")
        finally:
            self.started = False
            self.http.close()


class FlixPatrolScraper:
    def __init__(self, cache: FileCache):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.cache = cache
        self.solver = (
            FlareSolverrClient(FLARESOLVERR_URL, FLARESOLVERR_TIMEOUT)
            if FLARESOLVERR_URL else None
        )

    def close(self):
        if self.solver:
            self.solver.close()
        self.session.close()

    def _get(self, url: str) -> Optional[BeautifulSoup]:
        logger.debug(f"GET {url}")
        try:
            if self.solver:
                html = self.solver.fetch(url)
            else:
                r = self.session.get(url, timeout=30)
                if _is_cloudflare_challenge(r.text, r.headers):
                    raise FlareSolverrError(
                        "Cloudflare challenge detected; configure FLARESOLVERR_URL"
                    )
                r.raise_for_status()
                html = r.text
            return BeautifulSoup(html, "html.parser")
        except (requests.RequestException, FlareSolverrError) as e:
            logger.error(f"HTTP error for {url}: {e}")
            return None

    # --- top 10 ---

    def get_top10(self, platform: str, location: str, media_type: str = "both",
                  limit: int = 10, fallback=False, kids: bool = False) -> list[dict]:
        """
        Fetch a top-10 list. media_type is "movies", "shows", "both", or
        "overall". Overall lists can contain both movies and shows.
        Returns list of dicts: {title, url, type, rank}
        """
        url = f"{FLIXPATROL_BASE}/top10/{platform}/{location}"

        # Cache only validated ranking HTML, never an error/challenge page.
        cache_key = f"fp:page:{platform}:{location}"
        cached_html = self.cache.get(cache_key)
        fetched = False
        if cached_html is not None:
            soup = BeautifulSoup(cached_html, "html.parser")
        else:
            soup = self._get(url)
            fetched = soup is not None

        if not soup and fallback and fallback != location:
            logger.info(f"No page for {platform}/{location}, fallback → {fallback}")
            url = f"{FLIXPATROL_BASE}/top10/{platform}/{fallback}"
            soup = self._get(url)
            fetched = False

        if not soup:
            return []

        sections = self._parse_sections(soup)
        if fetched and sections:
            self.cache.set(cache_key, str(soup))
        results = []

        for mtype in _split_types(media_type):
            section_key = (mtype, kids)
            items = sections.get(section_key, [])[:limit]
            item_type = {
                "movies": "movie",
                "shows": "show",
                "overall": "overall",
            }[mtype]
            for item in items:
                item["type"] = item_type
            results.extend(items)

        return results

    def _parse_sections(self, soup: BeautifulSoup) -> dict:
        """
        Parse the page into sections keyed by (type, kids).
        Returns: {("movies", False): [...], ("shows", False): [...],
                  ("overall", False): [...], ...}
        """
        sections = {}
        headings = soup.find_all(["h2", "h3"])

        for heading in headings:
            ht = heading.get_text(strip=True).lower()

            section_key = self._classify_heading(ht)
            if not section_key:
                continue

            table = self._find_next_table(heading)
            if not table:
                continue

            items = self._parse_table(table)
            if items:
                sections[section_key] = items
                logger.debug(f"  Section '{ht}' → {len(items)} items")

        return sections

    @staticmethod
    def _classify_heading(text: str) -> Optional[tuple]:
        """
        Classify a heading like "TOP 10 Movies", "TOP 10 Kids TV Shows",
        or "TOP 10 Overall (from Amazon Channels)" into a (type, kids) tuple.
        """
        text = text.strip().lower()

        # Must contain "top" to be a ranking heading
        if "top" not in text:
            return None

        is_kids = "kids" in text

        # Check TV shows before movies
        if "tv show" in text or "tv-show" in text or "shows" in text:
            return ("shows", is_kids)
        if "movie" in text:
            return ("movies", is_kids)
        if "overall" in text:
            return ("overall", is_kids)

        return None

    @staticmethod
    def _find_next_table(element: Tag) -> Optional[Tag]:
        """Find the first <table> after the heading without crossing into the next heading."""
        # Walk direct siblings first
        sib = element.find_next_sibling()
        while sib:
            if isinstance(sib, Tag):
                if sib.name == "table":
                    return sib
                if sib.name in ("h2", "h3"):
                    return None
                tbl = sib.find("table")
                if tbl:
                    return tbl
            sib = sib.find_next_sibling()

        # Fallback for headings wrapped in a container div: stop at the next heading
        nxt = element.find_next(["table", "h2", "h3"])
        if nxt and nxt.name == "table":
            return nxt
        return None

    @staticmethod
    def _parse_table(table: Tag) -> list[dict]:
        """Extract title entries from a FlixPatrol ranking table."""
        items = []
        for row in table.find_all("tr"):
            link = row.find("a", href=re.compile(r"/title/"))
            if not link:
                continue
            title = link.get_text(strip=True)
            href = link.get("href", "")
            if not title or not href:
                continue

            full_url = (FLIXPATROL_BASE + href) if href.startswith("/") else href

            rank = len(items) + 1
            cells = row.find_all("td")
            if cells:
                rank_text = cells[0].get_text(strip=True).rstrip(".")
                if rank_text.isdigit():
                    rank = int(rank_text)

            items.append({
                "title": title,
                "url": full_url,
                "rank": rank,
            })
        return items

    # --- popular ---

    def get_popular(self, platform: str, media_type: str = "both",
                    limit: int = 100) -> list[dict]:
        results = []
        popular_types = [t for t in _split_types(media_type) if t in ("movies", "shows")]
        if not popular_types:
            popular_types = ["movies", "shows"]

        for mtype in popular_types:
            slug = {"movie-db": "movie-database",
                    "tmdb": "the-movie-database"}.get(platform, platform)
            url = f"{FLIXPATROL_BASE}/popular/{mtype}/{slug}"

            cache_key = f"fp:pop:{platform}:{mtype}"
            cached = self.cache.get(cache_key)
            if cached is not None:
                results.extend(cached[:limit])
                continue

            soup = self._get(url)
            if not soup:
                continue

            items = []
            seen_urls = set()
            for link in soup.find_all("a", href=re.compile(r"/title/")):
                title = link.get_text(strip=True)
                href = link.get("href", "")
                if not title or not href:
                    continue
                full_url = (FLIXPATROL_BASE + href) if href.startswith("/") else href
                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)
                items.append({
                    "title": title,
                    "url": full_url,
                    "type": "movie" if mtype == "movies" else "show",
                    "rank": len(items) + 1,
                })
            if items:
                self.cache.set(cache_key, items)
            results.extend(items[:limit])

        return results

    # --- FlixPatrol title page → year + IMDB ID ---

    def get_title_info(self, title_url: str) -> dict:
        """
        Fetch a FlixPatrol title page and extract:
          - year (int or None)
          - media_type_hint ("movie" or "show" or None)
          - imdb_id (str or None) — if FlixPatrol links to IMDB
        """
        cache_key = f"fp:title:{title_url}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        info = {"year": None, "imdb_id": None, "media_type_hint": None}
        soup = self._get(title_url)
        if not soup:
            return info

        # --- Strategy 1: JSON-LD schema (most reliable) ---
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                ld = json.loads(script.string or "")
                if isinstance(ld, dict):
                    dc = ld.get("dateCreated", "")
                    if dc:
                        m = re.match(r"(\d{4})", str(dc))
                        if m:
                            info["year"] = int(m.group(1))
                    schema_type = str(ld.get("@type", "")).lower()
                    if schema_type == "movie":
                        info["media_type_hint"] = "movie"
                    elif schema_type in ("tvseries", "tvshow", "series"):
                        info["media_type_hint"] = "show"
            except (json.JSONDecodeError, TypeError):
                pass

        # --- Strategy 2: Date from page metadata (e.g. "04/24/2026") ---
        if not info["year"]:
            page_text = soup.get_text()
            for m in re.finditer(r"\b(\d{2}/\d{2}/(\d{4}))\b", page_text):
                y = int(m.group(2))
                if 1900 <= y <= 2035:
                    info["year"] = y
                    break

        # --- Strategy 3: Bare year in span ---
        if not info["year"]:
            for span in soup.find_all("span"):
                text = span.get_text(strip=True)
                m = re.match(r"^(\d{4})$", text)
                if m:
                    y = int(m.group(1))
                    if 1900 <= y <= 2035:
                        info["year"] = y
                        break

        # --- Strategy 4: Year from URL slug (e.g. /title/apex-2026/) ---
        if not info["year"]:
            m = re.search(r"/title/.*-(\d{4})/?$", title_url)
            if m:
                y = int(m.group(1))
                if 1900 <= y <= 2035:
                    info["year"] = y

        # --- IMDB link (if present) ---
        for a in soup.find_all("a", href=True):
            m = re.search(r"imdb\.com/title/(tt\d+)", a["href"])
            if m:
                info["imdb_id"] = m.group(1)
                break

        logger.debug(f"  Title info for {title_url}: {info}")
        self.cache.set(cache_key, info)
        return info


def _split_types(media_type: str) -> list[str]:
    if media_type == "movies":
        return ["movies"]
    if media_type == "shows":
        return ["shows"]
    if media_type == "overall":
        return ["overall"]
    return ["movies", "shows"]


# ---------------------------------------------------------------------------
# MDBList API client
# ---------------------------------------------------------------------------

class MDBListClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.session = requests.Session()

    def close(self):
        self.session.close()

    def _req(self, method: str, path: str, params: dict = None, **kwargs):
        req_params = dict(params or {})
        req_params["apikey"] = self.api_key
        url = f"{MDBLIST_API_BASE}{path}"
        json_body = kwargs.get("json")
        if json_body and logger.isEnabledFor(logging.DEBUG):
            logger.debug(f"MDBLIST {method} {path} body={json.dumps(json_body)[:500]}")
        else:
            logger.debug(f"MDBLIST {method} {path}")
        try:
            r = self.session.request(method, url, params=req_params, timeout=30, **kwargs)
            r.raise_for_status()
            if r.text.strip():
                data = r.json()
                logger.debug(f"MDBLIST response: {str(data)[:300]}")
                return data
            return None
        except requests.RequestException as e:
            response = getattr(e, "response", None)
            if response is not None:
                logger.error(
                    f"MDBList API error ({method} {path}): "
                    f"HTTP {response.status_code}"
                )
                body = (response.text or "")[:500]
                if self.api_key:
                    body = body.replace(self.api_key, "[REDACTED]")
                if body:
                    logger.error(f"  Response body: {body}")
            else:
                logger.error(
                    f"MDBList API error ({method} {path}): "
                    f"{type(e).__name__}"
                )
            return None

    def get_limits(self) -> Optional[dict]:
        return self._req("GET", "/user")

    def get_my_lists(self) -> list[dict]:
        r = self._req("GET", "/lists/user")
        return r if isinstance(r, list) else []

    def create_list(self, name: str) -> Optional[dict]:
        # API docs: POST /lists/user/add
        return self._req("POST", "/lists/user/add", json={"name": name})

    def get_list_items(self, list_id: int) -> Optional[dict]:
        return self._req("GET", f"/lists/{list_id}/items")

    def add_items(self, list_id: int, movies: list = None, shows: list = None):
        """
        Add items to a static list via JSON body.
        API docs: POST /lists/{listid}/items/add
        Items use keys: tmdb, imdb (NOT tmdb_id, imdb_id)
        """
        payload = {}
        if movies:
            payload["movies"] = movies
        if shows:
            payload["shows"] = shows
        return self._req("POST", f"/lists/{list_id}/items/add", json=payload)

    def remove_items(self, list_id: int, movies: list = None, shows: list = None):
        """
        Remove items from a static list via JSON body.
        API docs: POST /lists/{listid}/items/remove
        """
        payload = {}
        if movies:
            payload["movies"] = movies
        if shows:
            payload["shows"] = shows
        return self._req("POST", f"/lists/{list_id}/items/remove", json=payload)

    def search(self, query: str, media_type: str = "any",
               year: Optional[int] = None) -> list[dict]:
        """
        Search for media on MDBList.
        API docs: GET /search/{media_type}?query=...&year=...
        """
        type_slug = {"movie": "movie", "show": "show"}.get(media_type, "any")
        cleaned = _clean_search_query(query)
        if not cleaned:
            return []
        params = {"query": cleaned}
        if year:
            params["year"] = year
        r = self._req("GET", f"/search/{type_slug}", params=params)
        results = []
        if isinstance(r, dict) and "search" in r:
            results = r["search"]
        elif isinstance(r, list):
            results = r
        # Sort by score descending — most well-known first
        results.sort(key=lambda x: x.get("score", 0), reverse=True)
        return results


# ---------------------------------------------------------------------------
# TMDB API client (fallback search)
# ---------------------------------------------------------------------------

class TMDBClient:
    """Minimal TMDB API client for title search (fallback when MDBList search fails)."""

    def __init__(self, api_key: str = ""):
        self.api_key = api_key
        self.session = requests.Session()

    def close(self):
        self.session.close()

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def search(self, query: str, media_type: str = "movie",
               year: Optional[int] = None) -> list[dict]:
        if not self.api_key:
            return []

        cleaned = _clean_search_query(query)
        if not cleaned:
            return []

        endpoint = "/search/movie" if media_type == "movie" else "/search/tv"
        params = {"api_key": self.api_key, "query": cleaned, "language": "en-US"}
        if year:
            key = "year" if media_type == "movie" else "first_air_date_year"
            params[key] = year

        try:
            url = f"{TMDB_API_BASE}{endpoint}"
            logger.debug(f"TMDB search: {endpoint} query={cleaned} year={year}")
            r = self.session.get(url, params=params, timeout=15)
            r.raise_for_status()
            data = r.json()
            results = data.get("results", [])
            logger.debug(f"TMDB returned {len(results)} results for '{cleaned}'")
            out = []
            for item in results:
                title = item.get("title") or item.get("name", "")
                yr = None
                rd = item.get("release_date") or item.get("first_air_date", "")
                if isinstance(rd, str) and len(rd) >= 4 and rd[:4].isdigit():
                    yr = int(rd[:4])
                out.append({
                    "title": title,
                    "year": yr,
                    "type": media_type,
                    "tmdb_id": item.get("id"),
                    "ids": {"tmdb": item.get("id")},
                    "popularity": item.get("popularity", 0),
                    "vote_count": item.get("vote_count", 0),
                })
            # Sort by popularity descending — most well-known first
            out.sort(key=lambda x: x.get("popularity", 0), reverse=True)
            return out
        except requests.RequestException as e:
            response = getattr(e, "response", None)
            if response is not None:
                logger.error(
                    f"TMDB search error for '{cleaned}': HTTP {response.status_code}"
                )
            else:
                logger.error(
                    f"TMDB search error for '{cleaned}': {type(e).__name__}"
                )
            return []


# ---------------------------------------------------------------------------
# Title matcher
# ---------------------------------------------------------------------------

class TitleMatcher:
    """
    Resolves FlixPatrol titles to IMDB/TMDB IDs.

    Strategy (in order):
      1. Use IMDB ID directly from regular FlixPatrol title pages
      2. Search MDBList by title and year (or type `any` for Overall charts)
      3. Search TMDB by title+year (requires TMDB_API_KEY env var)
      4. For Overall charts only: if MDBList and TMDB both miss, fall back to
         the FlixPatrol IMDB ID (using FlixPatrol's media_type_hint if available)
    """

    def __init__(self, mdblist: MDBListClient, cache: FileCache,
                 tmdb: Optional[TMDBClient] = None):
        self.mdb = mdblist
        self.tmdb = tmdb
        self.cache = cache

    def find(self, title: str, title_info: dict, media_type: str) -> Optional[dict]:
        year = _as_int(title_info.get("year"))
        fp_imdb = title_info.get("imdb_id")

        # --- Strategy 1: IMDB ID from FlixPatrol page ---
        if fp_imdb and media_type != "overall":
            return {"imdb_id": fp_imdb, "title": title, "year": year,
                    "_src": "FlixPatrol"}

        # --- Check cache ---
        cache_key = f"match:v5:{title}:{year}:{media_type}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached if cached != "_MISS_" else None

        mtype = ("any" if media_type == "overall" else
                 "movie" if media_type == "movie" else "show")
        best = None

        # --- Strategy 2: MDBList search (has IMDB IDs) ---
        if year:
            results = self.mdb.search(title, mtype, year)
            best = self._pick(results, title, year)
        if not best:
            results = self.mdb.search(title, mtype)
            best = self._pick(results, title, year)
        if best:
            best["_src"] = "MDBList"

        # --- Strategy 3: TMDB search (fallback) ---
        if not best and self.tmdb and self.tmdb.available:
            tmdb_types = (("movie", "show") if media_type == "overall"
                          else (mtype,))
            for candidate_type in tmdb_types:
                if year:
                    results = self.tmdb.search(title, candidate_type, year)
                    best = self._pick(results, title, year)
                if not best:
                    results = self.tmdb.search(title, candidate_type)
                    best = self._pick(results, title, year)
                if best:
                    best["_media_type"] = candidate_type
                    best["_src"] = "TMDB"
                    break

        # --- Strategy 4: Overall fallback to FlixPatrol IMDB ID ---
        if not best and media_type == "overall" and fp_imdb:
            best = {
                "imdb_id": fp_imdb,
                "title": title,
                "year": year,
                "_src": "FlixPatrol",
            }
            hint = title_info.get("media_type_hint")
            if hint in ("movie", "show"):
                best["_media_type"] = hint

        if best:
            self.cache.set(cache_key, best)
        else:
            self.cache.set(cache_key, "_MISS_")
        return best

    def _pick(self, results: list, title: str, year: Optional[int]) -> Optional[dict]:
        """
        Pick the best match from search results.
        Strict matching: only returns items where title matches.
        Year is used to disambiguate, not as a hard filter.
        """
        if not results:
            return None

        tl = self._norm(title)

        # Pass 1: exact title + exact year match (strongest)
        if year:
            for item in results:
                it = self._norm(item.get("title", ""))
                iy = _as_int(item.get("year") or item.get("release_year"))
                if it == tl and iy and iy == year:
                    r = self._extract_ids(item)
                    if r:
                        return r

        # Pass 2: exact title + year ±1 (for release date differences)
        if year:
            for item in results:
                it = self._norm(item.get("title", ""))
                iy = _as_int(item.get("year") or item.get("release_year"))
                if it == tl and iy and abs(iy - year) == 1:
                    r = self._extract_ids(item)
                    if r:
                        return r

        # Pass 3: exact title, no year info available on either side
        for item in results:
            it = self._norm(item.get("title", ""))
            iy = _as_int(item.get("year") or item.get("release_year"))
            if it == tl and (year is None or iy is None):
                r = self._extract_ids(item)
                if r:
                    return r

        # NO Pass 4: never blindly take the first result if title doesn't match.
        return None

    @staticmethod
    def _extract_ids(item: dict) -> Optional[dict]:
        """Extract IDs from a search result. Returns None if no usable ID found."""
        ids = item.get("ids", {})
        imdb = (ids.get("imdbid") or ids.get("imdb")
                or item.get("imdb_id") or item.get("imdb"))
        tmdb = (ids.get("tmdbid") or ids.get("tmdb")
                or item.get("tmdb_id") or item.get("id"))

        # CRITICAL: only return if we have at least one usable ID
        if not imdb and not tmdb:
            return None

        r = {
            "title": item.get("title", ""),
            "year": _as_int(item.get("year") or item.get("release_year")),
        }
        raw_type = str(
            item.get("mediatype") or item.get("media_type") or
            item.get("type") or ""
        ).lower()
        if raw_type in ("movie", "film"):
            r["_media_type"] = "movie"
        elif raw_type in ("show", "tv", "tvshow", "tvseries", "series"):
            r["_media_type"] = "show"
        if imdb:
            r["imdb_id"] = str(imdb)
        if tmdb:
            r["tmdb_id"] = int(tmdb) if isinstance(tmdb, (int, float)) else tmdb
        return r

    @staticmethod
    def _norm(s: str) -> str:
        s = _clean_search_query(s).lower()
        s = re.sub(r"[^\w\s]", "", s)
        return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------------------
# Sync helpers
# ---------------------------------------------------------------------------

def slugify(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


def make_top10_name(cfg: dict) -> str:
    parts = [cfg.get("platform", ""), "top 10"]
    t = cfg.get("type", "both")
    if t in ("movies", "shows", "overall"):
        parts.append(t)
    parts.append(cfg.get("location", "world"))
    if cfg.get("kids"):
        parts.append("kids")
    return " ".join(parts).title().replace("-", " ")


def make_popular_name(cfg: dict) -> str:
    parts = ["popular", cfg.get("platform", "")]
    t = cfg.get("type", "both")
    if t == "movies":
        parts.append("movies")
    elif t == "shows":
        parts.append("shows")
    return " ".join(parts).title().replace("-", " ")


def find_or_create_list(mdb: MDBListClient, name: str, slug: str,
                        user_lists: Optional[list[dict]] = None) -> Optional[int]:
    lists = user_lists if user_lists is not None else mdb.get_my_lists()
    for lst in lists:
        if lst.get("slug") == slug or lst.get("name", "").lower() == name.lower():
            logger.info(f"  List exists: '{lst.get('name')}' (id={lst['id']})")
            return lst["id"]
    if DRY_RUN:
        logger.info(f"  [DRY RUN] Would create list '{name}'")
        return None
    logger.info(f"  Creating list '{name}' ...")
    result = mdb.create_list(name)
    if result and "id" in result:
        logger.info(f"  Created (id={result['id']})")
        if user_lists is not None:
            user_lists.append({"id": result["id"], "name": name, "slug": slug})
        return result["id"]
    time.sleep(1)
    refreshed = mdb.get_my_lists()
    if user_lists is not None:
        user_lists[:] = refreshed
    for lst in refreshed:
        if lst.get("name", "").lower() == name.lower():
            return lst["id"]
    logger.error(f"  Failed to create list '{name}'")
    return None


def _existing_removal_entry(item: dict) -> Optional[dict]:
    """Build an MDBList removal entry from an existing list item (IMDB or TMDB)."""
    if item.get("imdb_id"):
        return {"imdb": str(item["imdb_id"])}
    tmdb = item.get("tmdb_id") or item.get("id")
    if tmdb:
        return {"tmdb": int(tmdb) if isinstance(tmdb, (int, float)) else tmdb}
    return None


def _item_identity(entry: dict) -> tuple:
    """Comparable identity key for checking whether a list is already up to date."""
    if entry.get("imdb"):
        return ("imdb", str(entry["imdb"]))
    if entry.get("tmdb"):
        return ("tmdb", str(entry["tmdb"]))
    return ("unknown", "")


def sync_items(mdb: MDBListClient, list_id: int, items: list[dict], name: str):
    if not items:
        logger.warning(f"  No matched items for '{name}'")
        return

    if DRY_RUN:
        logger.info(f"  [DRY RUN] Would sync {len(items)} items to '{name}'")
        return

    # Build add payload with correct API key names: "tmdb" and "imdb"
    movies_add = []
    shows_add = []
    for item in items:
        entry = {}
        if item.get("imdb_id"):
            entry["imdb"] = item["imdb_id"]
        if item.get("tmdb_id"):
            entry["tmdb"] = item["tmdb_id"]
        if not entry:
            continue
        if item.get("type") == "movie":
            movies_add.append(entry)
        else:
            shows_add.append(entry)

    # Check existing items; skip write if already identical, otherwise clear & re-add
    existing = mdb.get_list_items(list_id)
    if existing:
        rm_movies = [
            e for e in (_existing_removal_entry(m) for m in existing.get("movies", []))
            if e
        ]
        rm_shows = [
            e for e in (_existing_removal_entry(s) for s in existing.get("shows", []))
            if e
        ]

        if (
            [_item_identity(e) for e in rm_movies] == [_item_identity(e) for e in movies_add]
            and [_item_identity(e) for e in rm_shows] == [_item_identity(e) for e in shows_add]
        ):
            logger.info(
                f"  '{name}' already up to date "
                f"({len(movies_add)}M + {len(shows_add)}S) – skipping write"
            )
            return

        if rm_movies or rm_shows:
            mdb.remove_items(list_id, rm_movies or None, rm_shows or None)
            total_rm = len(rm_movies) + len(rm_shows)
            logger.info(f"  Removed {total_rm} old items from '{name}'")

    # Add new items in a single batch
    r = mdb.add_items(list_id, movies_add or None, shows_add or None)
    if r and "added" in r:
        a = r["added"]
        logger.info(
            f"  Synced '{name}': "
            f"{a.get('movies', 0)} movies + {a.get('shows', 0)} shows added"
        )
    else:
        logger.info(f"  Submitted {len(movies_add)}M + {len(shows_add)}S to '{name}'")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        if BUNDLED_CONFIG_FILE.exists():
            logger.info(f"Installing bundled config to {CONFIG_FILE}")
            bundled_config = json.loads(BUNDLED_CONFIG_FILE.read_text(encoding="utf-8"))
            CONFIG_FILE.write_text(
                json.dumps(bundled_config, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            logger.info(f"Writing default config to {CONFIG_FILE}")
            CONFIG_FILE.write_text(
                json.dumps(DEFAULT_CONFIG, indent=2) + "\n",
                encoding="utf-8",
            )
        logger.info("Edit config/default.json and restart the container.")
        sys.exit(0)

    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))

    env_key = os.environ.get("MDBLIST_API_KEY")
    if env_key:
        cfg.setdefault("MDBList", {})["apiKey"] = env_key
    env_cron = os.environ.get("SCHEDULE")
    if env_cron:
        cfg.setdefault("Schedule", {})["cron"] = env_cron

    return cfg


def validate_config(cfg: dict):
    key = cfg.get("MDBList", {}).get("apiKey", "")
    if not key or key == "YOUR_MDBLIST_API_KEY_HERE":
        logger.error(
            "MDBList API key not set! "
            "Set it in config/default.json or via MDBLIST_API_KEY env var. "
            "Get yours at https://mdblist.com/preferences/"
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# Sync job
# ---------------------------------------------------------------------------

def run_sync(cfg: dict):
    start = time.time()
    logger.info("=" * 55)
    logger.info("Starting sync cycle")
    logger.info("=" * 55)

    if DRY_RUN:
        logger.info("*** DRY RUN – no writes to MDBList ***")

    cache_cfg = cfg.get("Cache", {})
    cache = FileCache(
        CONFIG_DIR / ".cache",
        ttl=cache_cfg.get("ttl", 86400),
        enabled=cache_cfg.get("enabled", True),
    )

    mdb = MDBListClient(cfg["MDBList"]["apiKey"])
    scraper = FlixPatrolScraper(cache)
    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    tmdb = TMDBClient(tmdb_key) if tmdb_key else None
    try:
        if tmdb and tmdb.available:
            logger.info("TMDB fallback search: enabled")
        else:
            logger.info("TMDB fallback search: disabled (set TMDB_API_KEY to enable)")

        matcher = TitleMatcher(mdb, cache, tmdb)

        limits = mdb.get_limits()
        if limits:
            logger.info(
                f"MDBList API: {limits.get('api_requests_count', 0)}/"
                f"{limits.get('api_requests', 1000)} requests used"
            )

        user_lists = mdb.get_my_lists()

        # --- Top 10 ---
        for t10 in cfg.get("FlixPatrolTop10", []):
            name = t10.get("name") or make_top10_name(t10)
            slug = slugify(name) if t10.get("normalizeName", True) else name
            kids = t10.get("kids", False)
            logger.info(f"\n▶ Top10: {name}")
            logger.info(
                f"  {t10.get('platform')}/{t10.get('location')} "
                f"type={t10.get('type', 'both')} limit={t10.get('limit', 10)}"
                f"{' kids=true' if kids else ''}"
            )

            fp = scraper.get_top10(
                t10["platform"], t10.get("location", "world"),
                t10.get("type", "both"), t10.get("limit", 10),
                t10.get("fallback", False), kids,
            )
            if not fp:
                logger.warning("  No items from FlixPatrol")
                continue
            logger.info(f"  FlixPatrol returned {len(fp)} items")

            matched = _match_all(fp, scraper, matcher)
            if not matched:
                logger.warning("  No items matched")
                continue

            lid = find_or_create_list(mdb, name, slug, user_lists=user_lists)
            if lid is not None:
                sync_items(mdb, lid, matched, name)
            elif DRY_RUN:
                sync_items(mdb, 0, matched, name)

        # --- Popular ---
        for pop in cfg.get("FlixPatrolPopular", []):
            name = pop.get("name") or make_popular_name(pop)
            slug = slugify(name) if pop.get("normalizeName", True) else name
            logger.info(f"\n▶ Popular: {name}")

            fp = scraper.get_popular(
                pop["platform"], pop.get("type", "both"), pop.get("limit", 100),
            )
            if not fp:
                logger.warning("  No items from FlixPatrol")
                continue
            logger.info(f"  FlixPatrol returned {len(fp)} items")

            matched = _match_all(fp, scraper, matcher)
            if not matched:
                continue

            lid = find_or_create_list(mdb, name, slug, user_lists=user_lists)
            if lid is not None:
                sync_items(mdb, lid, matched, name)
            elif DRY_RUN:
                sync_items(mdb, 0, matched, name)

    finally:
        scraper.close()
        mdb.close()
        if tmdb:
            tmdb.close()

    elapsed = time.time() - start
    logger.info(f"\n{'=' * 55}")
    logger.info(f"Sync complete in {elapsed:.1f}s")
    logger.info(f"{'=' * 55}")


def _match_all(fp_items: list, scraper: FlixPatrolScraper,
               matcher: TitleMatcher) -> list[dict]:
    matched = []
    for item in fp_items:
        title_info = scraper.get_title_info(item["url"]) if item.get("url") else {}
        configured_type = item.get("type", "movie")
        fp_year = title_info.get("year")

        ids = matcher.find(item["title"], title_info, configured_type)
        if ids and (ids.get("imdb_id") or ids.get("tmdb_id")):
            detected_type = ids.pop("_media_type", None)
            media_type = configured_type
            if configured_type == "overall":
                media_type = detected_type
                if media_type not in ("movie", "show"):
                    media_type = "show"
                    logger.warning(
                        f"  No media type detected for '{item['title']}'; "
                        "assuming TV show"
                    )
            ids["type"] = media_type
            matched.append(ids)
            id_str = ids.get("imdb_id") or f"tmdb:{ids.get('tmdb_id')}"
            src = ids.pop("_src", "unknown")
            matched_year = ids.get("year", "?")
            logger.info(
                f"  ✓ {item['title']} ({fp_year or '?'}) "
                f"→ {id_str} ({matched_year}) via {src}"
            )
        else:
            logger.warning(f"  ✗ {item['title']} ({fp_year or '?'}) – not found")
        time.sleep(0.3)
    return matched


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _get_cron_expr(cfg: dict) -> str:
    sched_cfg = cfg.get("Schedule", {})
    return os.environ.get("SCHEDULE") or sched_cfg.get("cron", "0 6,18 * * *")


def main():
    logger.info("╔═══════════════════════════════════════════════════════╗")
    logger.info("║       FlixPatrol → MDBList Sync  v1.1.0             ║")
    logger.info("╚═══════════════════════════════════════════════════════╝")

    cfg = load_config()
    validate_config(cfg)

    sched_cfg = cfg.get("Schedule", {})
    cron_expr = _get_cron_expr(cfg)
    run_on_start = sched_cfg.get("runOnStart", True)

    if os.environ.get("RUN_ONCE", "false").lower() == "true":
        logger.info("RUN_ONCE mode – executing once and exiting")
        run_sync(cfg)
        return

    scheduler = Scheduler(cron_expr)
    logger.info(f"Schedule: {cron_expr}")
    logger.info(f"Next run: {scheduler.next_run_str()}")

    stop = False

    def _signal(sig, frame):
        nonlocal stop
        logger.info("Shutdown signal received – stopping after current cycle")
        stop = True

    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)

    if run_on_start:
        logger.info("runOnStart=true → running initial sync now")
        try:
            run_sync(cfg)
        except Exception:
            logger.exception("Initial sync cycle failed")
        cfg = load_config()
        validate_config(cfg)

    while not stop:
        sleep_sec = scheduler.seconds_until_next()
        logger.info(f"Sleeping {_fmt_dur(sleep_sec)} until {scheduler.next_run_str()}")

        deadline = time.time() + sleep_sec
        while time.time() < deadline and not stop:
            time.sleep(min(30, deadline - time.time()))

        if stop:
            break

        try:
            cfg = load_config()
            validate_config(cfg)
            new_cron = _get_cron_expr(cfg)
            if new_cron != cron_expr:
                scheduler = Scheduler(new_cron)
                cron_expr = new_cron
                logger.info(f"Schedule updated: {cron_expr}")
            run_sync(cfg)
        except Exception:
            logger.exception("Scheduled sync cycle failed")
        scheduler.advance()

    logger.info("Exiting cleanly. Goodbye!")


def _fmt_dur(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if sec or not parts:
        parts.append(f"{sec}s")
    return " ".join(parts)


if __name__ == "__main__":
    main()
