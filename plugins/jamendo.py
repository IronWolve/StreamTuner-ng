"""Jamendo — Creative-Commons music radios via the public Jamendo API.

Jamendo hosts free, artist-friendly (CC-licensed) music and exposes a JSON API with a
long-standing public client id (no signup). The `radios/` endpoint lists ~15 genre radios;
each radio's continuous stream URL comes from `radios/stream/?id=<id>`. mpv plays them directly.
"""

from __future__ import annotations

from ...net import http
from ..base import Channel, make_row

CID = "49daa4f5"                          # Jamendo's public client id (keyless, long-standing)
API = "https://api.jamendo.com/v3.0"


class Jamendo(Channel):
    id = "jamendo"
    title = "Jamendo"
    description = "Creative-Commons music radios — free, artist-friendly."
    homepage = "https://www.jamendo.com/"
    priority = "standard"
    icon_emoji = "🎵"
    row_fields = ('format',)
    extra_columns = [("Radio ID", "radio_id", "int"), ("Type", "kind")]
    extra_columns_hidden = ("radio_id", "kind")

    def update_categories(self) -> list[str]:
        return ["Radios"]

    def update_streams(self, category: str, search: str | None = None) -> list[dict]:
        data = http.get_json(f"{API}/radios/",
                             {"client_id": CID, "format": "json", "limit": "200"}, timeout=20)
        if not isinstance(data, dict):
            raise ValueError("Jamendo returned an invalid radio list")
        head = data.get("headers")
        if isinstance(head, dict) and str(head.get("status", "success")).lower() not in ("success", "ok"):
            # Jamendo answers HTTP 200 with a failure header (bad or blocked client id, rate limit): say so
            raise ValueError("Jamendo refused the request: " + str(head.get("error_message") or head.get("code") or "failed")[:120])
        raw_radios = data.get("results")
        radios = [rd for rd in raw_radios if isinstance(rd, dict)] if isinstance(raw_radios, list) else []

        def stream_of(rd):
            http.check_request_context()
            try:
                s = http.get_json(f"{API}/radios/stream/",
                                  {"client_id": CID, "id": rd.get("id"), "format": "json"}, timeout=12)
                if not isinstance(s, dict):
                    return {}
                results = s.get("results")
                first = results[0] if isinstance(results, list) and results else None
                return first if isinstance(first, dict) else {}
            except (http.RequestCancelled, http.RequestDeadlineExceeded):
                raise
            except Exception:  # noqa: BLE001 — a missing stream just drops that radio
                return {}

        streams = http.map_with_context(stream_of, radios, max_workers=8)

        rows = []
        for rd, res in zip(radios, streams):
            if not isinstance(res, dict):
                continue
            url = res.get("stream") if isinstance(res.get("stream"), str) else ""
            disp = rd.get("dispname") if isinstance(rd.get("dispname"), str) else ""
            rname = rd.get("name") if isinstance(rd.get("name"), str) else ""
            name = disp or rname
            if not url or not name:
                continue
            if search and search.lower() not in name.lower():
                continue
            img = (
                rd.get("image") if isinstance(rd.get("image"), str) and rd.get("image")
                else (res.get("image") if isinstance(res.get("image"), str) else "")
            )
            rows.append(make_row(
                title=name,
                url=url,                              # streaming.jamendo.com/Jam<Name> — direct mp3
                extra={"radio_id": rd.get("id"), "kind": rd.get("type")},
                favicon=img,
                format="audio/mpeg",
                listformat="url",
            ))
        if radios and not rows and not search:
            raise ValueError("Jamendo listed radios but none of their streams could be looked up")
        rows.sort(key=lambda r: r["title"].lower())
        return rows
