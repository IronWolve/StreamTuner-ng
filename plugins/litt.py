"""LITT Live (formerly Dash Radio) — celebrity & DJ-curated live stations, via Dash's keyless web
API. Each station ships a free stream + logo; categorised by genre. (The premium_stream_url is the
subscriber-only HQ feed — we use the free `stream_url`.)"""

from __future__ import annotations

from ...net import http
from ..base import Channel, make_row

API = "https://web-api.dash-api.com/v1/stations"


class Litt(Channel):
    id = "litt"
    title = "LITT Live"
    description = "LITT Live (Dash Radio) — celebrity & DJ-curated live stations."
    homepage = "https://littlive.com/"
    priority = "standard"
    icon_emoji = "🔥"
    ALL = "★ All Stations"
    category_pins = (ALL,)
    all_category = ALL
    row_fields = ('genre', 'format', 'description', 'homepage')
    extra_columns = [("Curator", "curator"), ("Tags", "tags")]

    def __init__(self, config=None):
        super().__init__(config)
        self._stations: list[dict] | None = None

    def _load(self) -> list[dict]:
        def load_stations() -> list[dict]:
            d = http.get_json(API, timeout=20)
            if not isinstance(d, dict):
                raise ValueError("LITT Live returned an invalid station list")
            data_obj = d.get("data")
            if not isinstance(data_obj, dict):
                raise ValueError("LITT Live station list is missing data")
            stations = data_obj.get("stations")
            if not isinstance(stations, list):
                raise ValueError("LITT Live station list is missing stations")
            rows = []
            for s in stations:
                if not isinstance(s, dict):
                    continue
                if s.get("enabled") is False:
                    continue
                url = s.get("stream_url") or s.get("recovery_stream_url") or ""
                if not isinstance(url, str) or not url:
                    continue
                site = s.get("web_url")
                homepage = site if isinstance(site, str) and site.startswith(("http://", "https://")) else "https://littlive.com/"
                tags = s.get("tags")
                name = s.get("name") if isinstance(s.get("name"), str) else ""
                short_name = s.get("short_name") if isinstance(s.get("short_name"), str) else ""
                genre = s.get("genre") if isinstance(s.get("genre"), str) and s.get("genre") else "Other"
                desc = s.get("description") if isinstance(s.get("description"), str) else ""
                logo = (
                    s.get("medium_logo_url") if isinstance(s.get("medium_logo_url"), str) and s.get("medium_logo_url")
                    else (s.get("square_logo_url") if isinstance(s.get("square_logo_url"), str) else "")
                )
                rows.append(make_row(
                    title=name or short_name,
                    url=url,
                    homepage=homepage,
                    extra={"curator": s.get("curator_name"),
                           "tags": ", ".join(str(t) for t in tags if isinstance(t, (str, int)) and not isinstance(t, bool))
                           if isinstance(tags, list) else tags},
                    genre=genre,
                    description=desc,
                    favicon=logo,
                    format="audio/mpeg",
                    listformat="url",
                ))
            return rows

        rows = self._snapshot_get_or_load("stations", load_stations)
        self._stations = rows
        return rows

    def invalidate_cache(self) -> None:
        super().invalidate_cache()

    def update_categories(self) -> list[str]:
        genres = sorted({r["genre"] for r in self._load() if r.get("genre")})
        return [self.ALL] + genres

    def update_streams(self, category: str, search: str | None = None) -> list[dict]:
        rows = self._load()
        if category != self.ALL:
            rows = [r for r in rows if r.get("genre") == category]
        if search:
            q = search.lower()
            rows = [r for r in rows if q in r.get("title", "").lower() or q in r.get("genre", "").lower()]
        return rows
