#!/usr/bin/env python3
"""Native web window for the live context dashboard — GTK3 + WebKit2.

Runs under the SYSTEM python (the poetry venv has no `gi`). Imports ONLY
stdlib + gi: never import project code here, or the venv/system split breaks.
The data server (src/web/dashboard.py) runs separately in the venv; this
process just renders its page in a plain window — no tabs, no URL bar.

Usage:
    /usr/bin/python3 scripts/context_web_window.py --url http://127.0.0.1:8799
"""

from __future__ import annotations

import argparse
import json
import os
import sys

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gdk, Gtk, WebKit2
except (ImportError, ValueError) as exc:  # pragma: no cover - system deps
    sys.exit(f"GTK3/WebKit2 unavailable ({exc}). "
             "On Fedora: sudo dnf install python3-gobject webkit2gtk4.1")


# Whole-window zoom (Ctrl +, Ctrl -, Ctrl 0). Stored per window title, so the
# compact context window and a full-size detached window each keep their own size.
ZOOM_FILE = os.path.expanduser("~/.config/scalpmaster/window_zoom.json")
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.5, 2.5, 0.1


def load_zoom(title: str) -> float:
    try:
        with open(ZOOM_FILE, encoding="utf-8") as fh:
            value = float(json.load(fh).get(title, 1.0))
    except (OSError, ValueError, AttributeError):
        return 1.0
    return min(ZOOM_MAX, max(ZOOM_MIN, value))


def save_zoom(title: str, level: float) -> None:
    try:
        try:
            with open(ZOOM_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data[title] = round(level, 2)
        os.makedirs(os.path.dirname(ZOOM_FILE), exist_ok=True)
        with open(ZOOM_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Dashboard URL to render")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=860)
    parser.add_argument("--title", default="Live Context")
    args = parser.parse_args()

    window = Gtk.Window(title=args.title)
    window.set_default_size(args.width, args.height)
    window.connect("destroy", Gtk.main_quit)

    # Persistent storage so the page's localStorage (pane sizing / layout)
    # survives closing and reopening the window. The default data manager is
    # ephemeral and keeps only a cache dir.
    view = None
    try:
        data_dir = os.path.expanduser("~/.local/share/scalpmaster/webkit")
        cache_dir = os.path.expanduser("~/.cache/scalpmaster/webkit")
        os.makedirs(data_dir, exist_ok=True)
        os.makedirs(cache_dir, exist_ok=True)
        dm = WebKit2.WebsiteDataManager(base_data_directory=data_dir,
                                        base_cache_directory=cache_dir)
        ctx = WebKit2.WebContext.new_with_website_data_manager(dm)
        view = WebKit2.WebView.new_with_context(ctx)
    except Exception:
        view = WebKit2.WebView()
    settings = view.get_settings()
    settings.set_property("enable-developer-extras", False)
    settings.set_property("enable-write-console-messages-to-stdout", False)
    # Match the dashboard palette before the page paints (no white flash).
    # RGBA is a Gdk struct, not Gtk; fill fields (no positional constructor).
    bg = Gdk.RGBA()
    bg.red = bg.green = bg.blue = 0.102
    bg.alpha = 1.0
    view.set_background_color(bg)

    def on_load_failed(_view, _load_event, failing_uri, error):
        view.load_html(
            "<html><body style='background:#1a1a1a;color:#e06c75;"
            "font-family:monospace;padding:24px'>"
            f"<h3>Dashboard unreachable</h3><p>{failing_uri}</p>"
            f"<p>{error.message}</p>"
            "<p style='color:#8a8a8a'>Is the data server running? "
            "Launch via: context-web --symbol QQQ</p></body></html>",
            failing_uri)
        return True

    view.connect("load-failed", on_load_failed)

    # Ctrl +/-/0 scale the whole window. The window's own key handler runs before
    # the page, so these keys never reach the dashboard's chart or ladder.
    zoom = {"level": load_zoom(args.title)}
    view.set_zoom_level(zoom["level"])

    def apply_zoom(level: float) -> None:
        zoom["level"] = min(ZOOM_MAX, max(ZOOM_MIN, round(level, 2)))
        view.set_zoom_level(zoom["level"])
        save_zoom(args.title, zoom["level"])

    def on_key(_window, event) -> bool:
        if not event.state & Gdk.ModifierType.CONTROL_MASK:
            return False
        key = event.keyval
        if key in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            apply_zoom(zoom["level"] + ZOOM_STEP)
        elif key in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            apply_zoom(zoom["level"] - ZOOM_STEP)
        elif key in (Gdk.KEY_0, Gdk.KEY_KP_0):
            apply_zoom(1.0)
        else:
            return False
        return True

    window.connect("key-press-event", on_key)
    window.add(view)
    view.load_uri(args.url)
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
