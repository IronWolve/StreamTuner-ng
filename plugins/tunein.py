"""TuneIn — via the open OPML directory (opml.radiotime.com, the "Radio Time" API
st2 used). No key. Stations come back as Tune.ashx links that must be resolved to a
real stream URL at play time (needs_resolve), so we don't fetch 100s of URLs upfront.

Note: this is TuneIn's undocumented OPML endpoint — handy and widely used, but if it
ever changes the plugin just shows red (the airlock keeps the app fine).
"""

from __future__ import annotations

import html
import re
from urllib.parse import quote, urlsplit

from ...net import http
from ...security import valid_url
from ..base import Channel, make_row
from ..result import Page

BASE = "http://opml.radiotime.com/"
_FMT = {"mp3": "audio/mpeg", "aac": "audio/aac", "ogg": "audio/ogg"}
_OUTLINE = re.compile(r'''<outline\b(?:[^>"']|"[^"]*"|'[^']*')*>''')
_ATTR = re.compile(r'''(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)')''')


def _parse_attrs(tag: str) -> dict[str, str]:
    return {m.group(1): (m.group(2) if m.group(2) is not None else m.group(3)) for m in _ATTR.finditer(tag)}


def _on_directory_host(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() == "opml.radiotime.com"


class TuneIn(Channel):
    id = "tunein"
    title = "TuneIn"
    description = "TuneIn directory (OPML / Radio Time) — global stations & shows."
    homepage = "https://tunein.com/"
    priority = "standard"
    has_search = True
    needs_resolve = True
    row_fields = ('bitrate', 'format', 'description', 'playing')
    category_pins = ("Local Radio", "All Music", "Talk", "Sports")  # top; genres sort A–Z
    all_category = "All Music"   # = union of the genre sweep + every browsed genre
    extra_columns = [("Reliability %", "reliability", "int"), ("Formats", "formats"), ("TuneIn ID", "tunein_id")]
    extra_columns_hidden = ("formats", "tunein_id")

    def __init__(self, config=None):
        super().__init__(config)
        self.catmap: dict[str, str] = {}

    def invalidate_cache(self) -> None:
        super().invalidate_cache()

    def _load_routing(self) -> dict:
        # broad top categories (each leads to stations) + the music genres.
        # TuneIn is hierarchical, so there's no single "All" feed; "Local Radio"
        # is the closest to a non-genre "everything near you" view.
        catmap = {
            "Local Radio": BASE + "Browse.ashx?c=local",
            "Talk": BASE + "Browse.ashx?c=talk",
            "Sports": BASE + "Browse.ashx?c=sports",
        }
        names = ["Local Radio", "All Music", "Talk", "Sports"]   # "All Music" is synthetic
        seen_names = set(names)
        xml = http.get_text(BASE + "Browse.ashx?c=music")
        for tag in _OUTLINE.findall(xml):
            a = _parse_attrs(tag)
            if a.get("type") != "link":
                continue
            text = html.unescape(a.get("text", "")).strip()
            url = html.unescape(a.get("URL", "")).strip()
            if text and url and _on_directory_host(url) and text not in seen_names and text not in catmap:
                seen_names.add(text)
                catmap[text] = url
                names.append(text)
        return {"catmap": catmap, "names": names}

    def _ensure_catmap(self) -> dict[str, str]:
        _generation, cached, current = self._snapshot_read("routing")
        if current and isinstance(cached, dict):
            return dict(cached["catmap"])
        self.update_categories()
        _generation, cached, current = self._snapshot_read("routing")
        if current and isinstance(cached, dict):
            return dict(cached["catmap"])
        return dict(self.catmap)

    def update_categories(self) -> list[str]:
        cached = self._snapshot_get_or_load("routing", self._load_routing)
        self.catmap = dict(cached["catmap"])
        return list(cached["names"])

    _SUBGENRE = re.compile(r'[?&]id=g\d')   # Browse.ashx?id=g62 = a sub-genre station list

    def _crawl(self, url, seen, pages, rows, budget, errors, subgenres=True) -> None:
        """Collect live stations from a Browse page, then follow 'More Stations'
        pagination (key=nextStations) and one level of sub-genres. `budget` is a
        1-element list capping total HTTP fetches so a click stays bounded; `pages`
        guards against re-fetching the same URL (loops)."""
        if budget[0] <= 0 or not url or url in pages or not _on_directory_host(url):
            return
        http.check_request_context()
        pages.add(url)
        budget[0] -= 1
        try:
            xml = http.get_text(url)
        except (http.RequestCancelled, http.RequestDeadlineExceeded):
            raise
        except Exception:  # one bad page contributes an explicit partial-result error
            errors.append("TuneIn directory page failed")
            return
        links: list[dict[str, str]] = []
        for tag in _OUTLINE.findall(xml):
            a = _parse_attrs(tag)
            kind = a.get("type")
            if kind == "audio":
                u = html.unescape(a.get("URL", "")).strip()
                if "Tune.ashx" not in u or u in seen:   # audio + Tune.ashx = a real station (not a show)
                    continue
                seen.add(u)
                fmt = (a.get("formats", "").split(",") or [""])[0]
                rows.append(make_row(
                    title=html.unescape(a.get("text", "")),
                    url=u,
                    description=html.unescape(a.get("subtext", "")),   # subtext = slogan/show, not a song
                    playing=html.unescape(a.get("playing", "")),
                    bitrate=a.get("bitrate") or 0,  # the host safely normalizes optional numeric fields
                    format=_FMT.get(fmt, "audio/mpeg"),
                    favicon=html.unescape(a.get("image", "")),
                    listformat="tunein",
                    extra={"reliability": a.get("reliability"), "formats": a.get("formats", ""),
                           "tunein_id": a.get("guide_id", "")},
                ))
            elif kind == "link":
                links.append(a)
        # 1) pagination — follow the station-list "More Stations" (NOT "More Shows")
        for a in links:
            if a.get("key") == "nextStations":
                nxt = html.unescape(a.get("URL", "")).strip()
                if nxt and _on_directory_host(nxt):
                    self._crawl(nxt, seen, pages, rows, budget, errors, subgenres)
                break
        # 2) sub-genres — one level deep, station lists only (skip show pivots, filter=p)
        if subgenres:
            for a in links:
                if budget[0] <= 0:
                    break
                u = html.unescape(a.get("URL", "")).strip()
                if u and _on_directory_host(u) and "Browse.ashx" in u and self._SUBGENRE.search(u) and "filter=p" not in u:
                    self._crawl(u, seen, pages, rows, budget, errors, subgenres=False)

    def _stations(self, url: str, budget: int = 12, subgenres: bool = True) -> Page:
        seen: set[str] = set()
        pages: set[str] = set()
        rows: list[dict] = []
        errors: list[str] = []
        self._crawl(url, seen, pages, rows, [budget], errors, subgenres)
        return Page(rows, has_more=False, complete=not errors, errors=tuple(errors))

    def update_streams(self, category: str, search: str | None = None) -> list[dict] | Page:
        if search:
            return self._stations(BASE + "Search.ashx?query=" + quote(search), budget=4, subgenres=False)
        catmap = self._ensure_catmap()
        if category == "All Music":
            return self._all_music(catmap)
        url = catmap.get(category) or (BASE + "Browse.ashx?c=music")
        return self._stations(url)

    def _all_music(self, catmap: dict[str, str] | None = None) -> Page:
        """Aggregate the music genres (each crawled with a small budget) CONCURRENTLY,
        deduped by URL — the UI caches the result after the first load."""
        source_map = self.catmap if catmap is None else catmap
        skip = {"Local Radio", "Talk", "Sports", "All Music"}
        genres = [u for n, u in source_map.items() if n not in skip]
        seen: set[str] = set()
        rows: list[dict] = []
        errors: list[str] = []
        results = http.map_with_context(
            lambda u: self._stations(u, budget=5, subgenres=True), genres, max_workers=8)
        for result in results:
            errors.extend(result.errors)
            for r in result.rows:
                if r["url"] and r["url"] not in seen:
                    seen.add(r["url"])
                    rows.append(r)
        return Page(rows, has_more=False, complete=not errors, errors=tuple(errors))

    _ALL_MUSIC_PAGE_GENRES = 4

    def _all_music_page(self, offset: int, cancel_event=None, catmap: dict[str, str] | None = None) -> Page:
        """Fetch a small genre chunk so the first rows need not wait for all genres."""
        source_map = self.catmap if catmap is None else catmap
        skip = {"Local Radio", "Talk", "Sports", "All Music"}
        genres = [u for n, u in source_map.items() if n not in skip]
        start = max(0, offset)
        stop = min(len(genres), start + self._ALL_MUSIC_PAGE_GENRES)
        batch = genres[start:stop]
        rows: list[dict] = []
        seen: set[str] = set()
        errors: list[str] = []
        results = http.map_with_context(
            lambda u: self._stations(u, budget=5, subgenres=True),
            batch, max_workers=self._ALL_MUSIC_PAGE_GENRES)
        for result in results:
            errors.extend(result.errors)
            for row in result.rows:
                if row.get("url") and row["url"] not in seen:
                    seen.add(row["url"])
                    rows.append(row)
        has_more = stop < len(genres)
        return Page(rows, has_more=has_more, next_offset=stop if has_more else None,
                    complete=not errors, errors=tuple(errors))

    def update_streams_page(self, category: str, offset: int = 0,
                            limit: int | None = None, search: str | None = None) -> Page | list[dict]:
        if search:
            return self._stations(BASE + "Search.ashx?query=" + quote(search), budget=4, subgenres=False)
        catmap = self._ensure_catmap()
        if category == "All Music":
            return self._all_music_page(offset, catmap=catmap)
        if offset:
            return Page([], has_more=False)
        url = catmap.get(category) or (BASE + "Browse.ashx?c=music")
        return self._stations(url)

    def resolve_url(self, row: dict) -> dict:
        """Tune.ashx returns a text list of stream URLs; take the first valid http(s) one."""
        url = row.get("url", "")
        if not isinstance(url, str) or "Tune.ashx" not in url or not _on_directory_host(url):
            return row
        text = http.get_text(url, max_bytes=64 << 10)
        for line in text.splitlines():
            line = line.strip()
            if line.startswith(("http://", "https://")) and valid_url(line, web=True):
                resolved = dict(row)
                resolved["url"] = line
                return resolved
        return row
