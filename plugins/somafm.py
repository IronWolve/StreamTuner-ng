"""SomaFM — curated, commercial-free. st2 hardcoded the list; we use the live
`channels.json` feed (even st2 2.2.2 still hardcodes it, so this is an upgrade)."""

from __future__ import annotations

import time

from ...net import http
from ..base import Channel, make_row

FEED = "https://somafm.com/channels.json"
_QUALITY_RANK = {"highest": 3, "high": 2, "low": 1}
_FMT_MIME = {"mp3": "audio/mpeg", "aac": "audio/aac", "aacp": "audio/aac"}
_FMT_LABEL = {"mp3": "MP3", "aac": "AAC", "aacp": "AAC+"}


class SomaFM(Channel):
    id = "somafm"
    title = "SomaFM"
    description = "Listener-supported, commercial-free, underground/independent radio."
    homepage = "https://somafm.com/"
    priority = "standard"      # on by default
    row_fields = ('genre', 'format', 'listeners', 'description', 'playing', 'homepage')
    category_pins = ("All",)   # "All" on top; genres sort A–Z
    extra_columns = [("DJ", "dj"), ("Updated", "updated", "date"), ("Streams", "streams")]
    extra_columns_hidden = ("updated", "streams")
    all_category = "All"

    def __init__(self, config=None):
        super().__init__(config)
        self._channels: list[dict] = []

    def _fetch(self) -> list[dict]:
        def load_channels() -> list[dict]:
            data = http.get_json(FEED)
            if not isinstance(data, dict):
                raise ValueError("SomaFM returned an invalid channel list")
            channels = data.get("channels")
            if not isinstance(channels, list):
                raise ValueError("SomaFM channel list is missing channels")
            return [c for c in channels if isinstance(c, dict)]

        channels = self._snapshot_get_or_load("channels", load_channels)
        self._channels = channels
        return channels

    @staticmethod
    def _best_playlist(ch: dict) -> tuple[str, str]:
        """Pick the highest-quality playlist; return (url, mime)."""
        raw_pls = ch.get("playlists")
        pls = [p for p in raw_pls if isinstance(p, dict)] if isinstance(raw_pls, list) else []
        # highest quality first; prefer mp3 for broad player support on ties
        pls.sort(
            key=lambda p: (
                _QUALITY_RANK.get(p.get("quality") if isinstance(p.get("quality"), str) else "", 0),
                1 if p.get("format") == "mp3" else 0,
            ),
            reverse=True,
        )
        if not pls:
            return "", ""
        top = pls[0]
        url = top.get("url")
        fmt = top.get("format")
        return (url if isinstance(url, str) else ""), _FMT_MIME.get(fmt if isinstance(fmt, str) else "", "audio/mpeg")

    def invalidate_cache(self) -> None:
        super().invalidate_cache()

    def update_categories(self) -> list[str]:
        chans = self._fetch()
        genres = sorted({
            c["genre"].split("|")[0] for c in chans
            if isinstance(c, dict) and isinstance(c.get("genre"), str) and c["genre"]
        })
        return ["All"] + genres

    def update_streams(self, category: str, search: str | None = None) -> list[dict]:
        chans = self._fetch()
        rows = []
        q = search.lower() if search else None
        for c in chans:
            if not isinstance(c, dict):
                continue
            genre = c.get("genre") if isinstance(c.get("genre"), str) else ""
            if category not in ("All", "", None) and not genre.startswith(category):
                continue
            title = c.get("title") if isinstance(c.get("title"), str) else ""
            desc = c.get("description") if isinstance(c.get("description"), str) else ""
            if q and q not in (title + desc).lower():
                continue
            url, mime = self._best_playlist(c)
            raw_pls = c.get("playlists")
            formats = list(dict.fromkeys(
                _FMT_LABEL.get(p.get("format"), "") for p in (raw_pls if isinstance(raw_pls, list) else ())
                if isinstance(p, dict)
            ))
            raw_updated = c.get("updated")
            try:
                if isinstance(raw_updated, bool):
                    raise TypeError
                updated = time.strftime("%Y-%m-%d", time.gmtime(int(raw_updated)))
            except (TypeError, ValueError, OverflowError, OSError):
                updated = ""
            cid = c.get("id") if isinstance(c.get("id"), str) else ""
            image = c.get("image") if isinstance(c.get("image"), str) else ""
            playing = c.get("lastPlaying") if isinstance(c.get("lastPlaying"), str) else ""
            rows.append(make_row(
                title=title,
                url=url,
                homepage=f"https://somafm.com/{cid}/" if cid else "https://somafm.com/",
                favicon=image,
                genre=genre,
                description=desc,   # SomaFM tagline, not a song
                playing=playing,
                listeners=c.get("listeners") or 0,  # normalized safely at the host boundary
                format=mime,
                listformat="pls",
                extra={"dj": c.get("dj"), "updated": updated, "streams": ", ".join(f for f in formats if f)},
            ))
        return rows
