"""RadioBrowser — the anchor channel. Free, ~50k stations, open API, no key.

Uses the modern rotation API (`https://<srv>.api.radio-browser.info/json/`) — the
2018 `www.radio-browser.info/webservice` endpoint is dead. We send a descriptive
User-Agent (etiquette) via net.http.
"""

from __future__ import annotations

import math
import random
import re
import threading
import time
from urllib.parse import quote

from ...net import http
from ..base import Channel, make_row
from ..result import Page

# Mirrors — the project load-balances across these; we shuffle + fail over so a single
# bad/overloaded mirror (a 502 / timeout) just rolls to the next instead of erroring out.
_SERVERS = ["de1"]  # fallback; discover the current list through the provider
_MAX_MIRRORS_PER_CALL = 3
_SRV_RE = re.compile(r"[a-z0-9-]+")
_HOST_RE = re.compile(r"[a-z0-9-]+\.api\.radio-browser\.info")
_COUNTRY_CODE_RE = re.compile(r"[A-Za-z]{2}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PRETTY_RE = re.compile(r"(?<=\d)[A-Z]")


class RadioBrowser(Channel):
    id = "radiobrowser"
    title = "RadioBrowser"
    description = "Community directory, ~50k stations, open API, no key."
    homepage = "https://www.radio-browser.info/"
    priority = "core"          # on by default
    row_fields = ('genre', 'bitrate', 'format', 'listeners', 'votes', 'country', 'homepage')
    has_search = True
    # Extra table columns (PLUGINS.md "Extra columns"): radio-browser reports these per station.
    extra_columns = [("Language", "language"), ("State", "state"), ("Trend", "trend", "int"),
                     ("Country code", "country_code"), ("Region", "region"),
                     ("Checked", "checked", "date"), ("Changed", "changed", "date"),
                     ("Last click", "last_click", "date"), ("HLS", "hls"), ("Location", "location")]
    extra_columns_hidden = ("country_code", "region", "checked", "changed", "last_click", "hls", "location")

    def __init__(self, config=None):
        super().__init__(config)
        self._lock = threading.Lock()
        order = list(_SERVERS)
        random.shuffle(order)                  # spread load across mirrors, per session
        pref = config.get("radiobrowser_srv") if config else None
        self._pref = pref if isinstance(pref, str) and _SRV_RE.fullmatch(pref) else None
        if self._pref:
            order = [self._pref] + [s for s in order if s != self._pref]
        self._order = order
        self._discovered = False
        self._discovering: threading.Event | None = None
        self._good: str | None = None          # last mirror that answered -> try it first next time
        self._countries: dict[str, str] = {}

    def invalidate_cache(self) -> None:
        super().invalidate_cache()
        with self._lock:
            self._good = None
            self._countries = {}
            if len(self._order) <= 1:
                self._discovered = False

    def _ensure_discovered(self) -> None:
        while True:
            http.check_request_context()
            with self._lock:
                if self._discovered:
                    return
                waiter = self._discovering
                if waiter is None:
                    waiter = self._discovering = threading.Event()
                    leader = True
                else:
                    leader = False
            if leader:
                completed = False
                try:
                    servers = http.get_json("https://all.api.radio-browser.info/json/servers", timeout=5)
                    if isinstance(servers, list):
                        names = list(dict.fromkeys(
                            record.get("name") for record in servers
                            if isinstance(record, dict) and isinstance(record.get("name"), str)
                        ))
                        discovered = [
                            name.removesuffix(".api.radio-browser.info")
                            for name in names
                            if _HOST_RE.fullmatch(name)
                        ]
                        if discovered:
                            random.shuffle(discovered)
                            if self._pref:
                                discovered = [self._pref] + [s for s in discovered if s != self._pref]
                            with self._lock:
                                self._order = discovered
                    completed = True
                except (http.RequestCancelled, http.RequestDeadlineExceeded):
                    raise
                except Exception:
                    completed = True  # bounded fallback when discovery is unavailable
                finally:
                    with self._lock:
                        if completed:
                            self._discovered = True
                        if self._discovering is waiter:
                            self._discovering = None
                    waiter.set()
                return
            while not waiter.is_set():
                http.check_request_context()
                waiter.wait(0.05)

    def _get(self, endpoint: str, params: dict | None = None, timeout: float | None = None):
        """GET <mirror>/json/<endpoint> with failover: the last-good mirror first, then the rest,
        until one answers. Raises the last error only if EVERY mirror fails."""
        timeout = float(timeout or http.DEFAULT_TIMEOUT)
        self._ensure_discovered()
        with self._lock:
            good = self._good
            order = ([good] + [s for s in self._order if s != good]) if good else list(self._order)
        candidates = order[:_MAX_MIRRORS_PER_CALL]
        last: Exception | None = None
        policy, _key = http._current_context()
        outer_deadline = policy[0] if policy is not None else None
        for index, srv in enumerate(candidates):
            http.check_request_context()
            attempts_left = len(candidates) - index
            now = time.monotonic()
            if outer_deadline is not None:
                remaining = outer_deadline - now
                if remaining <= 0:
                    raise http.RequestDeadlineExceeded("Provider request deadline exceeded")
                share = min(timeout, max(0.05, remaining / attempts_left))
                attempt_deadline = min(outer_deadline, now + share)
            else:
                share = timeout
                attempt_deadline = now + share
            try:
                with http.request_context(attempt_deadline):
                    data = http.get_json(f"https://{srv}.api.radio-browser.info/json/{endpoint}",
                                         params, timeout=share)
                if not isinstance(data, list):
                    raise ValueError("RadioBrowser mirror returned an invalid response")
                with self._lock:
                    self._good = srv
                return data
            except http.RequestCancelled:
                raise
            except http.RequestDeadlineExceeded as exc:
                with self._lock:
                    if self._good == srv:
                        self._good = None
                http.check_request_context()
                last = exc
            except Exception as exc:  # dead/overloaded mirror -> try the next one
                with self._lock:
                    if self._good == srv:
                        self._good = None
                last = exc
        raise last if last else RuntimeError("no radio-browser mirror reachable")

    TOP = "★ Top 1000"
    ALL = "★ All Stations"
    category_pins = (TOP, ALL)   # pinned on top; the genre tags sort A–Z
    all_category = ALL           # "All Stations" = union of the sweep + every browsed tag
    listeners_category = "★ With Listeners"   # injected under All: only stations with clicks (active)
    page_size = 250           # render a small first page promptly
    page_batch_size = 1000    # keep every subsequent network/model update bounded
    # big genre lists can be multi-MB; give the fetch room (airlock guards the UI)
    _FETCH_TIMEOUT = 8.0
    # the API silently caps at 1000 if no limit is sent — ask for everything
    _ALL = 100000
    COUNTRY = "Country: "          # "Country: Germany" -> stations/bycountrycodeexact/DE
    _MIN_COUNTRY_STATIONS = 10     # skip near-empty countries so the list stays browsable

    def _country_map(self, refresh: bool = False) -> dict[str, str]:
        """Category label -> ISO 3166-1 code. Rebuilt on demand: disk-cached category names do
        not restore this map, so a cached "Country: X" must be able to resolve itself."""
        with self._lock:
            cached = self._countries if not refresh and self._countries else None
        if cached is not None:
            return dict(cached)
        found: dict[str, str] = {}
        raw = self._get("countries", {"hidebroken": "true"})
        if isinstance(raw, list):
            for c in raw:
                if not isinstance(c, dict):
                    continue
                name, code = c.get("name"), c.get("iso_3166_1")
                count = c.get("stationcount")
                if (isinstance(name, str) and name.strip() and isinstance(code, str)
                        and _COUNTRY_CODE_RE.fullmatch(code)
                        and isinstance(count, int) and not isinstance(count, bool)
                        and count >= self._MIN_COUNTRY_STATIONS):
                    found[self.COUNTRY + name.strip()[:80]] = code.upper()
        with self._lock:
            self._countries = found
        return dict(found)

    @staticmethod
    def _pretty(tag: str) -> str:
        """Title-case a tag for the category list without turning "80s" into "80S"."""
        return _PRETTY_RE.sub(lambda m: m.group(0).lower(), str(tag).title())

    def update_categories(self) -> list[str]:
        tags = self._get(
            "tags",
            {"order": "stationcount", "reverse": "true", "hidebroken": "true", "limit": 80},
        )
        # "Top" + "All" pinned first, then the tags A–Z with the countries beside them.
        names = sorted({
            self._pretty(t["name"]) for t in (tags if isinstance(tags, list) else ())
            if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"].strip()
        })
        try:
            names += sorted(self._country_map(refresh=True))
        except (http.RequestCancelled, http.RequestDeadlineExceeded):
            raise
        except Exception:
            pass       # genre browsing still works if the country list is unavailable
        return [self.TOP, self.ALL] + names

    @staticmethod
    def _language(value) -> str:
        """radio-browser sends "german,english"; show "German, English"."""
        return ", ".join(p.strip().title() for p in value.split(",") if p.strip()) if isinstance(value, str) else ""

    @staticmethod
    def _date(value) -> str:
        """"2026-11-06T18:02:59Z" -> "2026-11-06"."""
        return value[:10] if isinstance(value, str) and _DATE_RE.match(value) else ""

    @staticmethod
    def _location(s: dict) -> str:
        lat, lon = s.get("geo_lat"), s.get("geo_long")
        if (isinstance(lat, (int, float)) and not isinstance(lat, bool) and math.isfinite(lat)
                and isinstance(lon, (int, float)) and not isinstance(lon, bool) and math.isfinite(lon)):
            return f"{lat:.3f}, {lon:.3f}"
        return ""

    @staticmethod
    def _map(data) -> list[dict]:
        rows = []
        for s in data:
            if not isinstance(s, dict):
                continue
            codec = s.get("codec")
            codec = codec.lower() if isinstance(codec, str) else ""
            rows.append(make_row(
                title=s.get("name", ""),
                url=s.get("url_resolved") or s.get("url", ""),
                homepage=s.get("homepage", ""),
                favicon=s.get("favicon", ""),
                genre=s.get("tags", ""),
                country=s.get("country", ""),
                votes=s.get("votes") or 0,
                listeners=s.get("clickcount") or 0,   # normalized by the host with the other row fields
                bitrate=s.get("bitrate") or 0,
                format=f"audio/{codec}" if codec else "",
                listformat="srv",   # RadioBrowser gives direct/resolved stream URLs
                extra={"language": RadioBrowser._language(s.get("language")), "state": s.get("state"),
                       "trend": s.get("clicktrend"), "country_code": s.get("countrycode"),
                       "region": s.get("iso_3166_2"),
                       "checked": RadioBrowser._date(s.get("lastchecktime_iso8601")),
                       "changed": RadioBrowser._date(s.get("lastchangetime_iso8601")),
                       "last_click": RadioBrowser._date(s.get("clicktimestamp_iso8601")),
                       "hls": "Yes" if s.get("hls") else "", "location": RadioBrowser._location(s)},
            ))
        return rows

    def update_streams_page(self, category, offset=0, limit=None, search=None) -> Page:
        limit = limit or self._ALL
        params = {"hidebroken": "true", "order": "clickcount", "reverse": "true",
                  "limit": limit, "offset": offset}
        if search:                           # a search overrides the category — searches the whole directory
            params["name"] = search
            raw = self._get("stations/search", params, self._FETCH_TIMEOUT)
            return self._page(raw, offset, limit, self._ALL)
        if category == self.TOP:
            if offset >= 1000:
                return self._page([], offset, 0, 1000)
            params["limit"] = min(limit, 1000 - offset)
            raw = self._get("stations/topclick", params, self._FETCH_TIMEOUT)
            return self._page(raw, offset, params["limit"], 1000)
        if category == self.ALL:
            endpoint = "stations"                    # the entire directory (~57k)
        elif category.startswith(self.COUNTRY):
            code = self._country_map().get(category)
            if not code:
                raise ValueError("Unknown RadioBrowser country: " + category[:80])
            endpoint = "stations/bycountrycodeexact/" + code
        else:
            endpoint = "stations/bytag/" + quote(category.lower(), safe="")
        raw = self._get(endpoint, params, self._FETCH_TIMEOUT)
        return self._page(raw, offset, limit, self._ALL)

    def _page(self, raw, offset: int, requested: int, ceiling: int) -> Page:
        # Preserve the API row count before make_row/security sanitization. A full
        # raw page may sanitize to zero valid stations and still need continuation.
        if not isinstance(raw, list):
            raise ValueError("RadioBrowser returned an invalid station page")
        raw_count = len(raw)
        rows = self._map(raw)
        has_more = bool(raw_count and raw_count >= requested and offset + raw_count < ceiling)
        return Page(rows, has_more=has_more,
                    next_offset=offset + raw_count if has_more else None)

    def update_streams(self, category, search=None) -> list[dict]:
        page = self.update_streams_page(category, 0, self._ALL, search)
        return page.rows if isinstance(page, Page) else page
