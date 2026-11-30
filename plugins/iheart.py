"""iHeartRadio — ~3,700 live US broadcast stations (the official AM/FM streams) via iHeart's
keyless web-player API. Each station carries a real logo and an HTTPS AAC stream mpv plays
directly. The big US brands (Z100, Hot 97, KIIS, Power 105.1, K-LOVE…) our internet-only
directories don't carry.

The directory is fetched once (paginated) and cached on the instance; categories are the
stations' genres, and "★ All Stations" is everything — filtered locally, no per-genre calls.
"""

from __future__ import annotations

import math

from ...net import http
from ..base import Channel, make_row

API = "https://us.api.iheart.com/api/v2/content/liveStations"
PAGE = 500
_MAX_TOTAL = 20000


class IHeart(Channel):
    id = "iheart"
    title = "iHeartRadio"
    description = "iHeartRadio — official US AM/FM broadcast stations."
    homepage = "https://www.iheart.com/"
    priority = "standard"
    has_search = False
    row_fields = ('genre', 'format', 'country', 'description', 'homepage')
    icon_emoji = "❤"
    ALL = "★ All Stations"
    category_pins = (ALL,)
    all_category = ALL
    extra_columns = [("Call letters", "call_letters"), ("Band", "band"), ("Frequency", "frequency", "float"),
                     ("City", "city"), ("State", "state"), ("Audience", "audience", "int"),
                     ("Station format", "station_format"), ("Owner", "owner"), ("Genres", "genres"),
                     ("Station site", "site")]
    extra_columns_hidden = ("audience", "station_format", "owner", "genres", "site")

    def __init__(self, config=None):
        super().__init__(config)
        self._stations: list[dict] | None = None   # whole directory, cached after first load

    def _load(self) -> list[dict]:
        def load_all() -> list[dict]:
            rows: list[dict] = []
            seen: set[str] = set()

            def page(offset: int) -> tuple[list, int]:
                for attempt in (1, 2):
                    http.check_request_context()
                    try:
                        d = http.get_json(f"{API}?limit={PAGE}&offset={offset}", timeout=20)
                        break
                    except (http.RequestCancelled, http.RequestDeadlineExceeded):
                        raise
                    except Exception:
                        if attempt == 2:
                            raise
                        http.sleep_with_context(0.25)
                if not isinstance(d, dict):
                    raise ValueError("iHeart returned an invalid station page")
                hits = d.get("hits")
                if not isinstance(hits, list) or "total" not in d:
                    raise ValueError("iHeart station page is missing required fields")
                raw_total = d.get("total")
                if raw_total is None:
                    total = 0
                elif isinstance(raw_total, bool):
                    raise ValueError("iHeart station page has an invalid total")
                else:
                    try:
                        f_total = float(raw_total)
                    except (TypeError, ValueError):
                        raise ValueError("iHeart station page has an invalid total") from None
                    if not math.isfinite(f_total) or f_total < 0:
                        raise ValueError("iHeart station page has an invalid total")
                    total = int(f_total)
                return hits, total

            def add(hits: list) -> None:
                for r in self._map(hits):
                    if r["url"] not in seen:
                        seen.add(r["url"])
                        rows.append(r)

            hits, total = page(0)
            if total > _MAX_TOTAL:
                raise ValueError("iHeart directory exceeds its supported safety limit")
            offset = len(hits)
            add(hits)
            if hits and len(hits) == PAGE and offset < total:
                # Full pages: the rest of the directory is asked for side by side instead of one page after another
                # (eight round trips in a row on a first open). The answers are put back in page order.
                offsets = list(range(PAGE, total, PAGE))
                for later in http.map_with_context(lambda o: page(o)[0], offsets, 4):
                    if not later:
                        raise ValueError("iHeart station directory ended before its reported total")
                    offset += len(later)
                    add(later)
                if offset < total:                          # a page came back short in the middle
                    raise ValueError("iHeart station directory ended before its reported total")
            else:
                while offset < total and offset < _MAX_TOTAL:  # a short first page: follow the pages as they come
                    hits, _total = page(offset)
                    if not hits:
                        raise ValueError("iHeart station directory ended before its reported total")
                    offset += len(hits)
                    add(hits)
            if total and offset < total:
                raise ValueError("iHeart directory exceeds its supported safety limit")
            return rows

        rows = self._snapshot_get_or_load("stations", load_all)
        self._stations = rows
        return rows

    @staticmethod
    def _genre(station: dict) -> str:
        genres = station.get("genres")
        if not isinstance(genres, list):
            return "Other"
        for g in genres:
            if isinstance(g, dict) and g.get("primary"):
                name = g.get("name")
                return name if isinstance(name, str) and name else "Other"
        if genres and isinstance(genres[0], dict):
            name = genres[0].get("name")
            return name if isinstance(name, str) and name else "Other"
        return "Other"

    @classmethod
    def _map(cls, hits) -> list[dict]:
        if not isinstance(hits, list):
            return []
        out = []
        for s in hits:
            if not isinstance(s, dict):
                continue
            st = s.get("streams")
            if not isinstance(st, dict):
                continue
            url = (st.get("secure_shoutcast_stream") or st.get("secure_hls_stream")
                   or st.get("shoutcast_stream") or st.get("hls_stream") or "")
            if not isinstance(url, str) or not url:
                continue
            markets = s.get("markets")
            mk = markets[0] if isinstance(markets, list) and markets and isinstance(markets[0], dict) else {}
            city = mk.get("city") if isinstance(mk.get("city"), str) else ""
            state = mk.get("stateAbbreviation") if isinstance(mk.get("stateAbbreviation"), str) else ""
            loc = ", ".join(p for p in (city, state) if p)
            band = s.get("band") if isinstance(s.get("band"), str) else ""
            call_letters = s.get("callLetters") if isinstance(s.get("callLetters"), str) else ""
            tag = f"{band} {call_letters}".strip()
            genres = s.get("genres")
            names = [
                g.get("name") for g in (genres if isinstance(genres, list) else ())
                if isinstance(g, dict) and isinstance(g.get("name"), str) and g.get("name")
            ]
            name = s.get("name") if isinstance(s.get("name"), str) else ""
            raw_id = s.get("id")
            sid = "" if raw_id is None or isinstance(raw_id, bool) else str(raw_id).strip()
            country = mk.get("country") if isinstance(mk.get("country"), str) and mk.get("country") else "US"
            logo = s.get("logo") if isinstance(s.get("logo"), str) else ""
            out.append(make_row(
                title=name or call_letters,
                url=url,
                homepage=f"https://www.iheart.com/live/{sid}/" if sid else "https://www.iheart.com/",
                genre=cls._genre(s),
                country=country,
                description=" · ".join(p for p in (loc, tag) if p),
                favicon=logo,
                format="audio/aac",
                listformat="url",
                extra={"call_letters": call_letters or None, "band": band or None, "frequency": s.get("freq") or None,
                       "city": city or None, "state": state or None, "audience": s.get("cume"),
                       "station_format": s.get("format"), "owner": s.get("provider"),
                       "genres": ", ".join(names), "site": s.get("website")},
            ))
        return out

    def invalidate_cache(self) -> None:
        super().invalidate_cache()

    def update_categories(self) -> list[str]:
        from collections import Counter
        counts = Counter(r["genre"] for r in self._load() if r.get("genre"))
        # keep only genres with enough stations to be worth a tab; the rest (iHeart's one-off
        # curated tags like "Christmas") still appear under ★ All Stations.
        genres = sorted(g for g, n in counts.items() if n >= 8)
        return [self.ALL] + genres

    def update_streams(self, category: str, search: str | None = None) -> list[dict]:
        rows = self._load()
        if category != self.ALL:
            rows = [r for r in rows if r.get("genre") == category]
        if search:
            q = search.lower()
            rows = [r for r in rows if q in r.get("title", "").lower() or q in r.get("genre", "").lower()]
        return rows
