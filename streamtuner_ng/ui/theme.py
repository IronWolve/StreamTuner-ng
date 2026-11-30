"""The look — the exact Wavmaster palette (DECISIONS D9) applied via Qt QSS,
plus the colored health-dot icons used in the sidebar and Options.
"""

from __future__ import annotations

import functools
import os

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from ..plugins.result import DOT_COLOR, Status

# Wavmaster RGB palette (captured from wavmaster-dev/ui.py)
GREEN = (80, 230, 150)     # on / active / playing / favourited
BLUE = (90, 170, 255)      # play / now-playing
VIOLET = (185, 130, 245)   # accent
RED = (205, 50, 45)        # stop / error
AMBER = (210, 150, 60)     # warning / degraded
GREY = (120, 120, 120)     # off / disabled

def _rgb(c: tuple[int, int, int]) -> str:
    return f"rgb({c[0]},{c[1]},{c[2]})"


def _hex(c: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % (c[0], c[1], c[2])


def _mix(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _luminance(c) -> float:
    return (0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]) / 255


def _channel(v: int) -> float:
    v /= 255
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def ratio(a, b) -> float:
    """WCAG contrast ratio between two (r, g, b) colors."""
    def lum(c):
        return 0.2126 * _channel(c[0]) + 0.7152 * _channel(c[1]) + 0.0722 * _channel(c[2])
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _selection_text(on, text: str) -> str:
    """Text on the selection color: the theme's own text color when it reads (4.5:1), else black or white."""
    fg = _from_hex(text)
    if ratio(fg, on) >= 4.5:
        return text
    return max(("#000000", "#ffffff"), key=lambda k: ratio(_from_hex(k), on))


def _contrast(c) -> str:
    """'black' or 'white' — whichever has higher WCAG contrast on ``c``."""
    return "black" if ratio((0, 0, 0), c) >= ratio((255, 255, 255), c) else "white"


def _mk(bg, text, accent, on, on_text, dark):
    """Build a full palette from a terminal theme's key colors (bg/fg/green/blue), deriving the
    panel/groove/scroll shades. Lets us add Alacritty-style palettes compactly. `accent` stays the
    'on/active' (green-family) highlight so lit==on holds; `on`/`on_text` are selection/hover."""
    W, K = (255, 255, 255), (0, 0, 0)
    if dark:
        panel, panel2 = _mix(bg, W, 0.06), _mix(bg, W, 0.13)
        groove, scroll, scroll_hi = _mix(bg, K, 0.35), _mix(bg, W, 0.22), _mix(bg, W, 0.34)
    else:
        panel, panel2 = _mix(bg, W, 0.55), _mix(bg, K, 0.07)
        groove, scroll, scroll_hi = _mix(bg, K, 0.18), _mix(bg, K, 0.14), _mix(bg, K, 0.26)
    return dict(dark=dark, bg=bg, panel=panel, panel2=panel2, text=text, on=on, on_text=on_text,
                accent=accent, groove=groove, scroll=scroll, scroll_hi=scroll_hi)


# Each theme = a structural palette. `accent` is the "on/active" highlight (a green-family
# color per theme, so "lit = on" stays true everywhere); `on`/`on_text` are the selection +
# hover colors; `dark` drives is_dark(). The original Wavmaster dark/light are unchanged.
THEMES: dict[str, dict] = {
    "dark":  dict(dark=True,  bg=(28, 30, 33),  panel=(37, 40, 44),  panel2=(44, 48, 53),
                  text=(224, 226, 229), on=(40, 95, 60),  on_text="white", accent=GREEN,
                  groove=(18, 20, 23),  scroll=(70, 75, 82),  scroll_hi=(98, 104, 112)),
    "light": dict(dark=False, bg=(236, 238, 241), panel=(251, 251, 252), panel2=(225, 228, 233),
                  text=(28, 30, 33),    on=(70, 200, 130), on_text="black", accent=GREEN,
                  groove=(148, 154, 162), scroll=(178, 183, 190), scroll_hi=(150, 155, 163)),
    "dracula": dict(dark=True, bg=(40, 42, 54), panel=(52, 55, 70), panel2=(68, 71, 90),
                    text=(248, 248, 242), on=(98, 114, 164), on_text="white", accent=(80, 250, 123),
                    groove=(33, 34, 44), scroll=(68, 71, 90), scroll_hi=(98, 114, 164)),
    "nord": dict(dark=True, bg=(46, 52, 64), panel=(59, 66, 82), panel2=(67, 76, 94),
                 text=(216, 222, 233), on=(94, 129, 172), on_text="white", accent=(163, 190, 140),
                 groove=(39, 44, 53), scroll=(76, 86, 106), scroll_hi=(94, 129, 172)),
    "solarized-dark": dict(dark=True, bg=(0, 43, 54), panel=(7, 54, 66), panel2=(0, 33, 43),
                           text=(147, 161, 161), on=(38, 139, 210), on_text="white", accent=(133, 153, 0),
                           groove=(0, 25, 33), scroll=(88, 110, 117), scroll_hi=(101, 123, 131)),
    "solarized-light": dict(dark=False, bg=(238, 232, 213), panel=(253, 246, 227), panel2=(221, 214, 193),
                            text=(88, 110, 117), on=(38, 139, 210), on_text="white", accent=(133, 153, 0),
                            groove=(213, 206, 185), scroll=(204, 196, 172), scroll_hi=(184, 176, 149)),
    "gruvbox-dark": dict(dark=True, bg=(40, 40, 40), panel=(60, 56, 54), panel2=(80, 73, 69),
                         text=(235, 219, 178), on=(69, 133, 136), on_text="white", accent=(184, 187, 38),
                         groove=(29, 32, 33), scroll=(80, 73, 69), scroll_hi=(102, 92, 84)),
    # --- terminal palettes, from the Alacritty theme repo (accent = each theme's green) ---
    "xterm":          _mk(bg=(0, 0, 0),       text=(255, 255, 255), accent=(0, 205, 0),    on=(92, 92, 255),   on_text="white", dark=True),
    "ubuntu":         _mk(bg=(48, 10, 36),    text=(238, 238, 236), accent=(138, 226, 52), on=(52, 101, 164),  on_text="white", dark=True),
    "tokyo-night":    _mk(bg=(26, 27, 38),    text=(169, 177, 214), accent=(158, 206, 106), on=(122, 162, 247), on_text="black", dark=True),
    "monokai-pro":    _mk(bg=(45, 42, 46),    text=(255, 241, 243), accent=(173, 218, 120), on=(168, 169, 235), on_text="black", dark=True),
    "gruvbox-light":  _mk(bg=(251, 241, 199), text=(60, 56, 54),    accent=(152, 151, 26), on=(69, 133, 136),  on_text="white", dark=False),
    "dark-pastels":   _mk(bg=(44, 44, 44),    text=(220, 220, 204), accent=(114, 213, 163), on=(154, 184, 215), on_text="black", dark=True),
    "cyberpunk-neon": _mk(bg=(0, 11, 30),     text=(10, 189, 198),  accent=(0, 255, 0),    on=(113, 28, 145),  on_text="white", dark=True),
    # --- retro phosphor / CRT palettes, from clausqr/claude-themes (colors only; the CRT
    #     scanline/glow/flicker EFFECTS don't port — just the palettes) ---
    "amber":          _mk(bg=(10, 5, 0),      text=(255, 176, 0),   accent=(255, 176, 0),   on=(255, 176, 0),  on_text="black", dark=True),
    "green-phosphor": _mk(bg=(0, 26, 0),      text=(51, 255, 51),   accent=(51, 255, 51),   on=(51, 255, 51),  on_text="black", dark=True),
    "white-phosphor": _mk(bg=(10, 10, 10),    text=(230, 230, 230), accent=(230, 230, 230), on=(200, 200, 200), on_text="black", dark=True),
    "cga":            _mk(bg=(0, 0, 0),       text=(255, 255, 255), accent=(85, 255, 255),  on=(85, 255, 255), on_text="black", dark=True),
    "crt":            _mk(bg=(0, 26, 0),      text=(57, 255, 85),   accent=(57, 255, 85),   on=(57, 255, 85),  on_text="black", dark=True),
    # Synthwave ships a generated wallpaper (sunset + neon grid) — see ui/wallpaper.py.
    "synthwave":     {**_mk(bg=(13, 11, 30),  text=(248, 248, 255), accent=(5, 217, 232),   on=(255, 42, 109), on_text="white", dark=True),
                      "wallpaper": "synthwave"},
}

# Display labels; stable IDs preserve saved selections (insertion order = menu order).
THEME_LABELS: dict[str, str] = {
    "dark": "Dark", "light": "Light", "dracula": "Midnight Violet", "nord": "Polar Slate",
    "solarized-dark": "Solarized Dark", "solarized-light": "Solarized Light",
    "gruvbox-dark": "Gruvbox Dark", "gruvbox-light": "Gruvbox Light",
    "xterm": "xterm", "ubuntu": "Deep Plum", "tokyo-night": "Tokyo Night",
    "monokai-pro": "Warm Charcoal", "dark-pastels": "Dark Pastels", "cyberpunk-neon": "Cyberpunk Neon",
    "amber": "Amber", "green-phosphor": "Green Phosphor", "white-phosphor": "White Phosphor",
    "cga": "CGA", "crt": "CRT Green", "synthwave": "Synthwave",
}


# The Colors menu uses the same base colors as BS-Notepad. Keep existing themes
# available; palette IDs are distinct so saved user themes are preserved.
from .color_palettes import COLOR_PALETTES

COLOR_PALETTE_IDS: frozenset[str] = frozenset(p["id"] for p in COLOR_PALETTES)


def _from_hex(value):
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


for _color in COLOR_PALETTES:
    _bg, _fg, _panel = _from_hex(_color['bg']), _from_hex(_color['fg']), _from_hex(_color['panel'])
    _on = _mix(_bg, _fg, 0.22)
    if ratio(_on, _panel) < 1.35:
        for _step in (0.25, 0.30, 0.35, 0.40, 0.45):
            _cand = _mix(_panel, _fg, _step)
            if ratio(_cand, _panel) >= 1.35:
                _on = _cand
                break
        else:
            _on = _mix(_panel, _fg, 0.45)
    _palette = _mk(_bg, _fg, _from_hex(_color['accent']), _on,
                   _selection_text(_on, _color['fg']), _color['dark'])
    _palette.update(panel=_panel, panel2=_from_hex(_color['bar']),
                    groove=_from_hex(_color['rule']), scroll=_from_hex(_color['rule']),
                    scroll_hi=_from_hex(_color['dim']))
    THEMES[_color['id']] = _palette
    THEME_LABELS[_color['id']] = _color['group'] + ' · ' + _color['name']


def muted_text(mode: str) -> str:
    """Secondary text (hints under a setting): the theme's text pulled toward its background, but never
    below 4.5:1 on the window or panel color."""
    p = _theme(mode)
    for step in range(60, 101, 5):
        color = _mix(p["bg"], p["text"], step / 100)
        if min(ratio(color, p["bg"]), ratio(color, p["panel"])) >= 4.5:
            return _hex(color)
    return _hex(p["text"])


def disabled_text(mode: str) -> tuple:
    """Text of a control that is switched off: a bit over halfway from the theme's panel to its text."""
    p = _theme(mode)
    return _mix(p["panel"], p["text"], 0.6)


def _theme(mode: str) -> dict:
    return THEMES.get(mode, THEMES["dark"])


def is_dark(mode: str) -> bool:
    return _theme(mode).get("dark", True)


def theme_wallpaper(mode: str) -> str:
    """The theme's built-in wallpaper spec: 'synthwave' (a generated background), a filename, or
    '' for none. Used as the default wallpaper when the user hasn't picked their own image."""
    return str(_theme(mode).get("wallpaper", "") or "")


def app_font(config) -> tuple[str, int]:
    """The app font (family, size-in-px) from config, with platform-sensible defaults — Segoe UI on
    Windows (Qt's default there looks dated), the system default elsewhere. '' family = system default."""
    import sys
    fam = (config.get("app_font_family", "") or "").strip()
    if not fam and sys.platform.startswith("win"):
        fam = "Segoe UI"
    try:
        px = int(config.get("app_font_size", 14) or 14)
    except (TypeError, ValueError):
        px = 14
    return fam, max(8, min(28, px))


def dialog_colors(mode: str) -> tuple[str, str]:
    """(card-background css, body-text hex) for the styled dialogs, per theme."""
    p = _theme(mode)
    return _rgb(p["panel"]), _hex(p["text"])


# ---- user themes: shareable JSON files in ~/.config/streamtuner-ng/themes/ ----
# a theme JSON carries these nine [r,g,b] colors, plus on_text (str) and dark (bool).
_THEME_RGB_KEYS = ("bg", "panel", "panel2", "text", "on", "accent", "groove", "scroll", "scroll_hi")
BUILTIN_THEMES = tuple(THEMES)        # the ones we ship — users can't overwrite these


def validate_theme(d: dict) -> dict:
    """Normalize a raw theme dict (from JSON) into our color dict, or raise ValueError."""
    if not isinstance(d, dict):
        raise ValueError("theme must be a JSON object")
    out: dict = {}
    for k in _THEME_RGB_KEYS:
        v = d.get(k)
        if (not isinstance(v, (list, tuple)) or len(v) != 3
                or not all(type(x) is int and 0 <= x <= 255 for x in v)):
            raise ValueError(f"'{k}' must be [r, g, b] with three 0–255 integers")
        out[k] = tuple(v)
    import re
    color = d.get("on_text", "white")
    if not isinstance(color, str) or not re.fullmatch(r"(?:#[0-9A-Fa-f]{3}|#[0-9A-Fa-f]{6}|#[0-9A-Fa-f]{8}|[a-zA-Z]{1,32})", color) or not QColor(color).isValid():
        raise ValueError("on_text must be a single valid color")
    out["on_text"] = color
    if type(d.get("dark", True)) is not bool:
        raise ValueError("dark must be true or false")
    out["dark"] = d.get("dark", True)
    wp = d.get("wallpaper")
    if isinstance(wp, str) and wp.strip():
        from pathlib import PurePosixPath, PureWindowsPath
        wp = wp.strip()
        if PurePosixPath(wp).name != wp or PureWindowsPath(wp).name != wp or wp in (".", ".."):
            raise ValueError("Theme wallpaper must be a filename within the themes folder")
        out["wallpaper"] = wp        # optional: 'synthwave' or an image filename in the themes folder
    return out


def register_theme(tid: str, raw: dict) -> str:
    """Validate + add a theme to the live registry (overwrites a same-id user theme). Returns id."""
    if tid in BUILTIN_THEMES:
        raise ValueError("Built-in themes cannot be overwritten")
    THEMES[tid] = validate_theme(raw)
    THEME_LABELS[tid] = str(raw.get("name") or tid).strip() or tid
    return tid


def theme_export_dict(mode: str) -> dict:
    """A theme as a plain JSON-able dict (for Export / templating)."""
    p = _theme(mode)
    d: dict = {"name": THEME_LABELS.get(mode, mode), "dark": bool(p.get("dark", True)),
               "on_text": p["on_text"]}
    for k in _THEME_RGB_KEYS:
        d[k] = list(p[k])
    if p.get("wallpaper"):
        d["wallpaper"] = p["wallpaper"]
    return d


def user_theme_dir(config):
    from pathlib import Path
    d = Path(config.dir) / "themes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ensure_theme_template(folder) -> None:
    """Drop a (non-loaded) example theme so authors have a starting point; refreshed each launch."""
    import json
    try:
        sample = theme_export_dict("dracula")
        sample["name"] = "My Theme (copy me, drop the underscore)"
        target = folder / "_example.json"
        if not target.is_symlink():
            target.write_text(json.dumps(sample, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001 — a read-only themes dir must never crash startup
        pass


_MAX_THEME_BYTES = 65536


def _read_regular_theme_json(path) -> dict:
    """Read and parse a regular, non-symlink JSON theme file within the byte cap."""
    import json
    import stat as _stat
    from pathlib import Path
    target = Path(path)
    st = os.lstat(target)
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        raise ValueError("Theme is not a regular file or is a symbolic link")
    if st.st_size > _MAX_THEME_BYTES:
        raise ValueError("Theme exceeds the size limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(target), flags)
    try:
        fst = os.fstat(fd)
        if not _stat.S_ISREG(fst.st_mode) or fst.st_size > _MAX_THEME_BYTES:
            raise ValueError("Theme is too large or is not a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MAX_THEME_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_THEME_BYTES:
        raise ValueError("Theme exceeds the size limit")
    return json.loads(raw.decode("utf-8"))


def _sanitize_theme_id(stem: str) -> str:
    """Turn a source filename stem into a safe, persistent, non-colliding user theme id."""
    import re
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(stem or "")).strip("_-")
    if cleaned.lower().startswith("bs-"):
        cleaned = cleaned[3:].lstrip("_-")
    cleaned = cleaned.lstrip("_")[:64].strip("_-")
    if not cleaned:
        cleaned = "custom"
    if cleaned in BUILTIN_THEMES or cleaned in COLOR_PALETTE_IDS:
        cleaned = f"{cleaned[:57]}-custom"
    return cleaned


def import_theme_file(path, config) -> tuple[str, dict]:
    """Validate, atomically persist, and register a user theme JSON file.

    Returns ``(tid, normalized_theme)``. Raises ``ValueError`` on invalid theme data or unsafe
    input files, and ``OSError`` if persisting to the user's themes directory fails.
    """
    import json
    import tempfile
    from pathlib import Path
    src = Path(path)
    raw = _read_regular_theme_json(src)
    tid = _sanitize_theme_id(src.stem)
    normalized = validate_theme(raw)
    label = str(raw.get("name") or tid).strip() or tid
    export: dict = {"name": label, "dark": bool(normalized.get("dark", True)),
                    "on_text": normalized["on_text"]}
    for k in _THEME_RGB_KEYS:
        export[k] = list(normalized[k])
    if normalized.get("wallpaper"):
        export["wallpaper"] = normalized["wallpaper"]
    folder = user_theme_dir(config)
    dest = folder / f"{tid}.json"
    if dest.is_symlink():
        raise OSError("Refusing to overwrite a symlinked theme")
    payload = json.dumps(export, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{tid}.", suffix=".tmp", dir=str(folder))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    register_theme(tid, raw)
    return tid, THEMES[tid]


def load_user_themes(config) -> list[tuple[str, str]]:
    """Register every themes/*.json (skips _-prefixed templates). Returns [(file, error)]; a bad
    theme file is skipped, never crashes startup (the airlock principle, applied to themes)."""
    errors: list[tuple[str, str]] = []
    folder = user_theme_dir(config)
    _ensure_theme_template(folder)
    for path in sorted(folder.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            register_theme(path.stem, _read_regular_theme_json(path))
        except Exception as e:  # noqa: BLE001
            errors.append((path.name, f"{type(e).__name__}: {e}"))
    return errors


def _nomatch_colors(p: dict) -> tuple[str, str]:
    """Legible (border_css, text_css) for findPill[nomatch='true'] against panel2."""
    ground = p["panel2"]
    fg_candidates = ((255, 138, 138), (232, 128, 128), (185, 28, 28), (140, 18, 18))
    best_fg = max(fg_candidates, key=lambda c: ratio(c, ground))
    if ratio(best_fg, ground) < 4.5:
        best_fg = p["text"]
        if ratio(best_fg, ground) < 4.5:
            best_fg = (0, 0, 0) if ratio((0, 0, 0), ground) >= ratio((255, 255, 255), ground) else (255, 255, 255)
    best_border = max(((235, 95, 95), (185, 40, 40), (255, 210, 210)), key=lambda c: ratio(c, ground))
    return _rgb(best_border), _rgb(best_fg)


def stylesheet(mode: str = "dark", translucent: bool = False,
               font_family: str = "", font_px: int = 14) -> str:
    """`translucent=True` makes the panel surfaces semi-transparent so a wallpaper painted behind
    the central widget shows through. `font_family`/`font_px` set the app-wide font (menus + every
    widget); an empty family leaves the system default."""
    p = _theme(mode)

    def _surf(c, a):                          # surface color; alpha<1 only when a wallpaper is active
        return f"rgba({c[0]},{c[1]},{c[2]},{a:.2f})" if a < 1.0 else _rgb(c)
    A = 0.80 if translucent else 1.0
    bg = _rgb(p["bg"])                         # window background stays opaque (the wallpaper is the central widget)
    panel, panel2 = _surf(p["panel"], A), _surf(p["panel2"], A)
    text, on, on_text = _rgb(p["text"]), _rgb(p["on"]), p["on_text"]
    if (not isinstance(font_family, str) or len(font_family) > 256
            or any(ord(c) < 32 or c in '"\\{};' for c in font_family)):
        font_family = ""
    _fam = f'font-family: "{font_family}"; ' if font_family else ""
    font_px = int(font_px) if font_px else 14
    # The lit/active color (checked buttons, volume slider/handle) = the theme's OWN highlight (`on`),
    # so "lit" matches the theme — never a generic green. The Wavmaster dark/light keep their bright
    # green accent (that's their identity / the green=on heritage).
    _lit = p["accent"] if mode in ("dark", "light") else p["on"]
    green, green_text = _rgb(_lit), _contrast(_lit)
    groove = _rgb(p["groove"])
    dis = _rgb(disabled_text(mode))
    panel_opaque = _rgb(p["panel"])
    scroll, scroll_hi = _rgb(p["scroll"]), _rgb(p["scroll_hi"])
    nomatch_border, nomatch_fg = _nomatch_colors(p)
    return f"""
    QMainWindow, QDialog {{ background: {bg}; }}
    QWidget {{ color: {text}; {_fam}font-size: {font_px}px; }}
    QMenuBar {{ background: {panel2}; color: {text}; }}
    QMenu {{ background: {panel_opaque}; color: {text}; border: 1px solid rgb(120,120,120); padding: 4px; }}
    QMenu::item {{ padding: 5px 26px 5px 14px; border-radius: 4px; }}
    QMenuBar::item:selected, QMenu::item:selected {{ background: {on}; color: {on_text}; }}
    QMenu::separator {{ height: 1px; background: {panel2}; margin: 5px 8px; }}
    QMenu::item:disabled {{ color: {dis}; }}
    QMenu::indicator {{ width: 14px; height: 14px; margin-left: 6px; }}
    QComboBox QAbstractItemView {{ border: 1px solid rgb(120,120,120); background: {panel_opaque}; }}
    QStatusBar {{ background: {panel}; color: {text}; }}
    QLabel#paneHeader {{ background: {panel2}; color: {text}; padding: 5px 8px; font-weight: bold; }}
    QLabel#paneHeader[focused="true"] {{ border-bottom: 2px solid {green}; padding-bottom: 3px; }}
    QTableView:focus {{ border: 1px solid {green}; }}
    QToolBar {{ background: {panel2}; border: none; spacing: 6px; padding: 5px; }}
    QWidget#playerBar {{ background: {panel2}; }}
    QLabel#artBox {{ background: {panel}; border: 1px solid rgb(120,120,120); border-radius: 6px; }}

    QListWidget, QTableView, QTreeView {{
        background: {panel}; border: 1px solid {panel2};
        selection-background-color: {on}; selection-color: {on_text}; outline: 0;
    }}
    QHeaderView::section {{
        background: {panel2}; color: {text};
        padding: 4px; border: none; border-right: 1px solid {bg};
    }}
    QListWidget::item {{ padding: 6px 8px; }}
    QListWidget::item:selected {{ background: {on}; color: {on_text}; }}

    QLineEdit, QPlainTextEdit {{
        background: {panel}; color: {text}; border: 1px solid {bg};
        border-radius: 6px; padding: 5px 8px;
    }}
    QPushButton, QToolButton {{
        background: {panel2}; border: 1px solid rgba(128,128,128,0.45); border-radius: 6px;
        padding: 6px 12px; color: {text};
    }}
    QPushButton:hover, QToolButton:hover {{ background: {on}; color: {on_text}; border-color: {on}; }}
    QPushButton:checked, QToolButton:checked {{ background: {green}; color: {green_text}; }}
    QToolButton#favButton:checked {{ background: {panel2}; color: {text}; }}
    QToolButton#favButton:checked:hover {{ background: {on}; color: {on_text}; }}
    QSlider::groove:horizontal {{ height: 6px; background: {groove}; border-radius: 3px; }}
    QSlider::sub-page:horizontal {{ height: 6px; background: {green}; border-radius: 3px; }}
    QSlider::handle:horizontal {{
        width: 14px; margin: -5px 0; border-radius: 7px; background: {green};
        border: 1px solid {groove};
    }}
    QScrollBar:vertical {{ background: {bg}; width: 12px; margin: 0; border: none; }}
    QScrollBar::handle:vertical {{ background: {scroll}; min-height: 28px; border-radius: 5px; margin: 2px; }}
    QScrollBar::handle:vertical:hover {{ background: {scroll_hi}; }}
    QScrollBar:horizontal {{ background: {bg}; height: 12px; margin: 0; border: none; }}
    QScrollBar::handle:horizontal {{ background: {scroll}; min-width: 28px; border-radius: 5px; margin: 2px; }}
    QScrollBar::handle:horizontal:hover {{ background: {scroll_hi}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; background: none; border: none; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    QScrollBar::handle:vertical:pressed, QScrollBar::handle:horizontal:pressed {{ background: {on}; }}
    QAbstractScrollArea::corner {{ background: {bg}; border: none; }}
    QLabel#findPill {{ background: {panel2}; color: {text}; border: 1px solid {on}; border-radius: 12px;
        padding: 5px 14px; font-weight: 600; }}
    QLabel#findPill[nomatch="true"] {{ border-color: {nomatch_border}; color: {nomatch_fg}; }}
    QCheckBox {{ spacing: 8px; }}
    QTabBar::tab {{ background: {panel}; padding: 7px 14px; }}
    QTabBar::tab:selected {{ background: {on}; color: {on_text}; }}
    QToolTip {{ background: {panel_opaque}; color: {text}; border: 1px solid {on}; padding: 3px 6px; }}
    QWidget:disabled, QPushButton:disabled, QToolButton:disabled {{ color: {dis}; }}
    """


def palette(mode: str = "dark"):
    """A QPalette matching the theme. Widgets the stylesheet doesn't explicitly paint (e.g. a
    dialog's tab pane) fall back to this instead of the OS palette — important on Windows, where
    dark mode would otherwise bleed a dark background into our LIGHT theme (and vice-versa)."""
    from PySide6.QtGui import QPalette

    p = _theme(mode)

    def c(key: str) -> QColor:
        return QColor(*p[key])

    pal = QPalette()
    pal.setColor(QPalette.Window, c("bg"))
    pal.setColor(QPalette.WindowText, c("text"))
    pal.setColor(QPalette.Base, c("panel"))
    pal.setColor(QPalette.AlternateBase, c("panel2"))
    pal.setColor(QPalette.Text, c("text"))
    pal.setColor(QPalette.Button, c("panel2"))
    pal.setColor(QPalette.ButtonText, c("text"))
    pal.setColor(QPalette.ToolTipBase, c("panel"))
    pal.setColor(QPalette.ToolTipText, c("text"))
    pal.setColor(QPalette.Highlight, c("on"))
    pal.setColor(QPalette.HighlightedText, QColor(p["on_text"]))
    dim = c("text")
    dim.setAlpha(110)
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, dim)
    return pal


@functools.lru_cache(maxsize=32)
def status_icon(status: Status, size: int = 14) -> QIcon:
    """A filled circle in the health-status color (the sidebar/Options dot)."""
    rgb = DOT_COLOR.get(status, GREY)
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(*rgb))
    p.drawEllipse(2, 2, size - 4, size - 4)
    p.end()
    return QIcon(pm)


def clear_caches() -> None:
    """Release cached theme QIcons before QApplication teardown."""
    status_icon.cache_clear()


def channel_icon(favicon_path, size: int = 18, emoji: str = "") -> QIcon:
    """The service's favicon — or an emoji / faint neutral disc when there's no logo.
    No health dot: the sidebar stays clean; per-plugin health lives in Options → Plugins."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    fav = QPixmap(favicon_path) if (favicon_path and os.path.exists(favicon_path)) else None
    if fav is not None and not fav.isNull():
        scaled = fav.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        p.drawPixmap((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
    elif emoji:
        f = p.font()
        f.setPixelSize(max(1, round(size * 0.72)))
        p.setFont(f)
        p.drawText(QRect(0, 0, size, size), Qt.AlignCenter, emoji)
    else:                                       # no favicon yet & no emoji: faint neutral disc
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(140, 140, 140, 80))
        p.drawEllipse(2, 2, size - 4, size - 4)
    p.end()
    return QIcon(pm)


def color(rgb: tuple[int, int, int]) -> QColor:
    return QColor(*rgb)
