#!/usr/bin/env python3
"""Courier entry point: local server plus a native WebKitGTK window."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import threading
import urllib.parse
import urllib.request
import warnings
import webbrowser
from pathlib import Path
from typing import Any

from .notifications import NotificationMonitor
from .server import App, _default_titlebar_colors, _load_ui_prefs


def instance_socket_path(data_dir: Path) -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime else Path.home() / ".cache"
    digest = hashlib.sha1(str(data_dir.resolve()).encode("utf-8")).hexdigest()[:12]
    return base / f"courier-{os.getuid()}-{digest}.sock"


def notify_existing(data_dir: Path) -> bool:
    path = instance_socket_path(data_dir)
    if not path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.5)
            client.connect(str(path))
            client.sendall(b"show\n")
            return True
    except OSError:
        try:
            path.unlink()
        except OSError:
            pass
        return False


class SingleInstance:
    def __init__(self, path: Path, callback):
        self.path = path
        self.callback = callback
        self.server = None
        self.thread = None
        self.stop_event = threading.Event()
        self.existing = False

    def _socket_live(self) -> bool:
        if not self.path.exists():
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                probe.connect(str(self.path))
            return True
        except OSError:
            return False

    def start(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        server = None
        for _attempt in range(2):
            if self.path.exists():
                if self._socket_live():
                    self.existing = True
                    return False
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    return False
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(self.path))
                self.path.chmod(0o600)
                server.listen(4)
                server.settimeout(0.5)
                break
            except OSError:
                server.close()
                server = None
                if self._socket_live():
                    self.existing = True
                    return False
        if server is None:
            return False
        self.server = server
        self.thread = threading.Thread(
            target=self._serve, daemon=True, name="courier-instance"
        )
        self.thread.start()
        return True

    def _serve(self) -> None:
        while not self.stop_event.is_set():
            try:
                connection, _address = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with connection:
                    data = connection.recv(64)
                if data.strip().startswith(b"show"):
                    self.callback()
            except OSError:
                continue

    def close(self) -> None:
        self.stop_event.set()
        if self.server:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        try:
            self.path.unlink()
        except OSError:
            pass


def default_data_dir() -> Path:
    override = os.environ.get("COURIER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / "courier"
    return Path.home() / ".local" / "share" / "courier"


def run_headless(app: App) -> int:
    port = app.start()
    url = f"http://127.0.0.1:{port}/?t={app.page_token}"
    print(url, flush=True)
    try:
        signal.pause()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
    return 0


MIN_WINDOW_WIDTH = 920
MIN_WINDOW_HEIGHT = 600
DEFAULT_WINDOW_WIDTH = 1380
DEFAULT_WINDOW_HEIGHT = 880
TITLEBAR_BUTTONS = ("minimize", "maximize", "close")


def parse_decoration_layout(layout: str | None) -> tuple[list[str], list[str]]:
    """Split a GTK decoration layout into left and right button lists."""
    text = str(layout or "")
    if ":" in text:
        left_text, right_text = text.split(":", 1)
    else:
        left_text, right_text = "", text

    def clean(part: str) -> list[str]:
        tokens: list[str] = []
        for token in part.split(","):
            token = token.strip().lower()
            if token in TITLEBAR_BUTTONS and token not in tokens:
                tokens.append(token)
        return tokens

    left = clean(left_text)
    right = clean(right_text)
    if not left and not right:
        right = ["minimize", "maximize", "close"]
    return left, right


def parse_window_geometry(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, dict):
        return None
    numbers: dict[str, int] = {}
    for key in ("x", "y", "width", "height"):
        raw = value.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        if not math.isfinite(raw):
            return None
        numbers[key] = int(raw)
    if not (-50000 <= numbers["x"] <= 50000):
        return None
    if not (-50000 <= numbers["y"] <= 50000):
        return None
    if not (MIN_WINDOW_WIDTH <= numbers["width"] <= 20000):
        return None
    if not (MIN_WINDOW_HEIGHT <= numbers["height"] <= 20000):
        return None
    return {
        "x": numbers["x"],
        "y": numbers["y"],
        "width": numbers["width"],
        "height": numbers["height"],
        "maximized": value.get("maximized") is True,
    }


def _clean_monitors(monitors: Any) -> list[dict[str, int]]:
    cleaned: list[dict[str, int]] = []
    if not isinstance(monitors, (list, tuple)):
        return cleaned
    for monitor in monitors:
        if not isinstance(monitor, dict):
            continue
        try:
            x = int(monitor["x"])
            y = int(monitor["y"])
            width = int(monitor["width"])
            height = int(monitor["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if width > 0 and height > 0:
            cleaned.append(
                {"x": x, "y": y, "width": width, "height": height}
            )
    return cleaned


def _intersection_area(
    first: dict[str, int], second: dict[str, int]
) -> int:
    left = max(first["x"], second["x"])
    right = min(
        first["x"] + first["width"], second["x"] + second["width"]
    )
    top = max(first["y"], second["y"])
    bottom = min(
        first["y"] + first["height"], second["y"] + second["height"]
    )
    if right <= left or bottom <= top:
        return 0
    return (right - left) * (bottom - top)


def _clamp_window_rect(
    rect: dict[str, int], workarea: dict[str, int]
) -> dict[str, int]:
    max_width = max(workarea["width"], MIN_WINDOW_WIDTH)
    max_height = max(workarea["height"], MIN_WINDOW_HEIGHT)
    width = min(rect["width"], max_width)
    height = min(rect["height"], max_height)
    width = max(width, min(MIN_WINDOW_WIDTH, max_width))
    height = max(height, min(MIN_WINDOW_HEIGHT, max_height))
    max_x = workarea["x"] + max(0, workarea["width"] - width)
    max_y = workarea["y"] + max(0, workarea["height"] - height)
    x = min(max(rect["x"], workarea["x"]), max_x)
    y = min(max(rect["y"], workarea["y"]), max_y)
    return {"x": x, "y": y, "width": width, "height": height}


def resolve_window_geometry(
    saved: dict[str, Any] | None, monitors: Any
) -> dict[str, Any]:
    workspaces = _clean_monitors(monitors)
    maximized = bool(saved and saved.get("maximized"))
    rect: dict[str, int] | None = None
    if saved and workspaces:
        best = None
        best_area = 0
        for workarea in workspaces:
            area = _intersection_area(saved, workarea)
            if area > best_area:
                best_area = area
                best = workarea
        if best is not None:
            rect = _clamp_window_rect(saved, best)
    elif saved:
        rect = {
            "x": int(saved["x"]),
            "y": int(saved["y"]),
            "width": int(saved["width"]),
            "height": int(saved["height"]),
        }
    if rect is None:
        if workspaces:
            target = max(workspaces, key=lambda workarea: workarea["x"])
            width = min(
                DEFAULT_WINDOW_WIDTH,
                max(MIN_WINDOW_WIDTH, target["width"]),
            )
            height = min(
                DEFAULT_WINDOW_HEIGHT,
                max(MIN_WINDOW_HEIGHT, target["height"]),
            )
            x = target["x"] + max(0, target["width"] - width - 24)
            y = target["y"] + max(0, min(60, target["height"] - height))
        else:
            x = 80
            y = 60
            width = DEFAULT_WINDOW_WIDTH
            height = DEFAULT_WINDOW_HEIGHT
        rect = {"x": x, "y": y, "width": width, "height": height}
    return {**rect, "maximized": maximized}


def get_monitor_workareas(window: Any) -> list[dict[str, int]]:
    workareas: list[dict[str, int]] = []
    try:
        screen = window.get_screen()
        display = screen.get_display() if screen else None
        if not display:
            return workareas
        for index in range(display.get_n_monitors()):
            monitor = display.get_monitor(index)
            area = None
            try:
                area = monitor.get_workarea()
            except Exception:
                area = None
            if (
                area is None
                or getattr(area, "width", 0) <= 0
                or getattr(area, "height", 0) <= 0
            ):
                area = monitor.get_geometry()
            if (
                area
                and getattr(area, "width", 0) > 0
                and getattr(area, "height", 0) > 0
            ):
                workareas.append(
                    {
                        "x": int(area.x),
                        "y": int(area.y),
                        "width": int(area.width),
                        "height": int(area.height),
                    }
                )
    except Exception:
        pass
    return workareas


def autostart_path() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config) if config else Path.home() / ".config"
    return base / "autostart" / "courier.desktop"


def sync_autostart(mode: str) -> None:
    if os.environ.get("COURIER_DEMO") == "1" or os.environ.get("COURIER_DATA_DIR"):
        return
    path = autostart_path()
    if mode not in ("minimized", "foreground"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        return
    root = Path(__file__).resolve().parent.parent
    executable = sys.executable
    flag = " --minimized" if mode == "minimized" else ""
    content = f"""[Desktop Entry]
Type=Application
Version=1.0
Name=Courier
Comment=Local Gmail client
Exec="{executable}" -m app.main{flag}
Path={root}
Icon={root / 'app' / 'web' / 'icon.svg'}
Terminal=false
Categories=Network;Email;
StartupWMClass=Courier
X-GNOME-Autostart-enabled=true
"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
            path.chmod(0o644)
    except OSError:
        pass


def run_gui(
    app: App,
    minimized: bool = False,
    restart_args: list[str] | None = None,
) -> int:
    warnings.filterwarnings(
        "ignore", category=DeprecationWarning, message=".*Gtk\\.StatusIcon.*"
    )
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, Gdk, GLib, WebKit2, Gio
        try:
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
        except Exception:
            GdkX11 = None
    except Exception as exc:  # pragma: no cover - environment failure
        print(
            "Courier needs GTK 3 and WebKitGTK 4.1 introspection files.\n"
            "On Debian or LMDE: sudo apt install python3-gi gir1.2-webkit2-4.1 libwebkit2gtk-4.1-0\n"
            f"Details: {exc}",
            file=sys.stderr,
        )
        return 1

    GLib.set_prgname("courier")
    GLib.set_application_name("Courier")
    try:
        Gdk.set_program_class("Courier")
    except Exception:
        pass

    instance_requests = {"show": False, "handler": None}

    def request_instance_show() -> None:
        instance_requests["show"] = True

        def deliver() -> bool:
            handler = instance_requests.get("handler")
            if handler and instance_requests.get("show"):
                instance_requests["show"] = False
                handler()
            return False

        GLib.idle_add(deliver)

    instance = None
    try:
        instance = SingleInstance(
            instance_socket_path(app.data_dir), request_instance_show
        )
        if not instance.start():
            if instance.existing:
                notify_existing(app.data_dir)
                return 0
            app.log("single-instance socket unavailable")
            instance = None
    except Exception as exc:
        app.log(f"single-instance socket failed: {exc!r}")
        instance = None

    port = app.start()
    url = f"http://127.0.0.1:{port}/?t={app.page_token}"
    dev = os.environ.get("COURIER_DEV") == "1"

    window = Gtk.Window()
    window.set_title("Courier")
    window.set_default_size(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
    window.set_size_request(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
    window.set_role("courier")
    icon = Path(__file__).resolve().parent / "web" / "icon.svg"
    if icon.exists():
        try:
            window.set_icon_from_file(str(icon))
        except Exception:
            pass
    try:
        saved_window_geometry = parse_window_geometry(
            app.store.get_setting("window_geometry")
        )
    except Exception:
        saved_window_geometry = None
    initial_window_geometry = resolve_window_geometry(
        saved_window_geometry, get_monitor_workareas(window)
    )
    window.set_default_size(
        initial_window_geometry["width"], initial_window_geometry["height"]
    )
    try:
        window.move(
            initial_window_geometry["x"], initial_window_geometry["y"]
        )
    except Exception:
        pass
    try:
        window.set_accept_focus(True)
        window.set_focus_on_map(True)
    except Exception:
        pass

    webview = WebKit2.WebView()
    try:
        settings = webview.get_settings()
        settings.set_enable_developer_extras(dev)
        settings.set_javascript_can_open_windows_automatically(True)
        settings.set_enable_html5_local_storage(True)
        settings.set_enable_media_stream(False)
        settings.set_enable_mediasource(False)
        try:
            settings.set_javascript_can_access_clipboard(True)
        except Exception:
            pass
        try:
            settings.set_enable_webgl(False)
            settings.set_enable_webaudio(False)
            settings.set_enable_page_cache(False)
            settings.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
            if os.environ.get("COURIER_GPU") != "1":
                settings.set_hardware_acceleration_policy(
                    WebKit2.HardwareAccelerationPolicy.NEVER
                )
        except Exception:
            pass
        if dev:
            settings.set_enable_write_console_messages_to_stdout(True)
    except Exception:
        pass

    try:
        webview.set_background_color(Gdk.RGBA(0.91, 0.92, 0.93, 1.0))
    except Exception:
        pass

    def open_external(uri: str) -> None:
        if not uri:
            return
        if uri.startswith(app.base_url):
            return
        if uri.startswith(("http://", "https://", "mailto:")):
            try:
                Gtk.show_uri_on_window(window, uri, Gdk.CURRENT_TIME)
                return
            except Exception:
                pass
            webbrowser.open(uri)

    def show_shell_error(message: str) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=window,
            flags=Gtk.DialogFlags.MODAL,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    def launch_attachment(path: Path, filename: str) -> None:
        try:
            uri = Gio.File.new_for_path(str(path)).get_uri()
            if Gio.AppInfo.launch_default_for_uri(uri, None):
                return
        except Exception:
            pass
        try:
            dialog = Gtk.AppChooserDialog.new(
                window,
                Gtk.DialogFlags.MODAL,
                Gio.File.new_for_path(str(path)),
            )
            dialog.set_title(f"Open {filename}")
            response = dialog.run()
            if response in (Gtk.ResponseType.OK, Gtk.ResponseType.ACCEPT):
                app_info = dialog.get_app_info()
                if app_info:
                    try:
                        app_info.launch(
                            [Gio.File.new_for_path(str(path))], None
                        )
                    except Exception as exc:
                        show_shell_error(
                            f"Could not open the attachment.\n{exc}"
                        )
            dialog.destroy()
        except Exception as exc:
            show_shell_error(f"Could not open the attachment.\n{exc}")

    def resolve_attachment(
        url: str, filename: str = ""
    ) -> tuple[str | None, str | None]:
        try:
            parsed = urllib.parse.urlparse(url)
            base = urllib.parse.urlparse(app.base_url)
            if not parsed.scheme and not parsed.netloc:
                url = f"{app.base_url.rstrip('/')}/{url.lstrip('/')}"
                parsed = urllib.parse.urlparse(url)
            if (
                parsed.scheme != "http"
                or parsed.netloc != base.netloc
                or parsed.path != "/api/attachment"
            ):
                return None, None
            token = (urllib.parse.parse_qs(parsed.query).get("t") or [""])[0]
            if not secrets.compare_digest(token, app.page_token):
                return None, None
            safe = Path(filename or "attachment").name
            safe = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", safe)
            safe = safe.strip()[:180]
            if not safe or safe in (".", ".."):
                safe = "attachment"
            return url, safe
        except Exception:
            return None, None

    def open_attachment(url: str, filename: str = "") -> bool:
        url, safe = resolve_attachment(url, filename)
        if not url or not safe:
            return False

        def worker() -> None:
            target = None
            try:
                folder = app.data_dir / "attachments"
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    folder.chmod(0o700)
                except OSError:
                    pass
                target = folder / safe
                if target.exists():
                    target = folder / (
                        f"{Path(safe).stem}-{secrets.token_hex(3)}"
                        f"{Path(safe).suffix}"
                    )
                with urllib.request.urlopen(url, timeout=90) as response:
                    with open(target, "wb") as handle:
                        shutil.copyfileobj(response, handle)
                try:
                    target.chmod(0o600)
                except OSError:
                    pass
            except Exception as exc:
                app.log(f"attachment open failed: {exc!r}")

                def report() -> bool:
                    show_shell_error("Could not download the attachment.")
                    return False

                GLib.idle_add(report)
                return

            def launch() -> bool:
                launch_attachment(target, safe)
                return False

            GLib.idle_add(launch)

        threading.Thread(
            target=worker, daemon=True, name="courier-attachment"
        ).start()
        return True

    def download_attachment(url: str, filename: str = "") -> bool:
        url, safe = resolve_attachment(url, filename)
        if not url or not safe:
            return False

        def worker() -> None:
            try:
                with urllib.request.urlopen(url, timeout=90) as response:
                    data = response.read()
            except Exception as exc:
                app.log(f"attachment download failed: {exc!r}")

                def report() -> bool:
                    show_shell_error("Could not download the attachment.")
                    return False

                GLib.idle_add(report)
                return

            def save() -> bool:
                dialog = None
                try:
                    dialog = Gtk.FileChooserDialog(
                        title="Save attachment",
                        transient_for=window,
                        action=Gtk.FileChooserAction.SAVE,
                    )
                    dialog.add_buttons(
                        "Cancel",
                        Gtk.ResponseType.CANCEL,
                        "Save",
                        Gtk.ResponseType.ACCEPT,
                    )
                    dialog.set_current_name(safe)
                    dialog.set_do_overwrite_confirmation(True)
                    downloads = GLib.get_user_special_dir(
                        GLib.UserDirectory.DIRECTORY_DOWNLOAD
                    )
                    if downloads and Path(downloads).is_dir():
                        dialog.set_current_folder(downloads)
                    response = dialog.run()
                    if response == Gtk.ResponseType.ACCEPT:
                        path = dialog.get_filename()
                        if path:
                            Path(path).write_bytes(data)
                except Exception as exc:
                    show_shell_error(
                        f"Could not save the attachment.\n{exc}"
                    )
                finally:
                    if dialog is not None:
                        dialog.destroy()
                return False

            GLib.idle_add(save)

        threading.Thread(
            target=worker, daemon=True, name="courier-download"
        ).start()
        return True

    def choose_attachments() -> list[str]:
        result: dict[str, Any] = {}
        done = threading.Event()

        def show() -> bool:
            dialog = None
            try:
                dialog = Gtk.FileChooserDialog(
                    title="Attach files",
                    transient_for=window,
                    action=Gtk.FileChooserAction.OPEN,
                )
                dialog.add_buttons(
                    "Cancel",
                    Gtk.ResponseType.CANCEL,
                    "Attach",
                    Gtk.ResponseType.ACCEPT,
                )
                dialog.set_select_multiple(True)
                downloads = GLib.get_user_special_dir(
                    GLib.UserDirectory.DIRECTORY_DOWNLOAD
                )
                if downloads and Path(downloads).is_dir():
                    dialog.set_current_folder(downloads)
                response = dialog.run()
                result["files"] = (
                    dialog.get_filenames()
                    if response == Gtk.ResponseType.ACCEPT
                    else []
                )
            except Exception as exc:
                app.log(f"attach chooser failed: {exc!r}")
                result["files"] = []
            finally:
                if dialog is not None:
                    dialog.destroy()
                done.set()
            return False

        GLib.idle_add(show)
        done.wait(timeout=300)
        return result.get("files", [])

    def choose_oauth_json() -> str:
        result: dict[str, str] = {}
        done = threading.Event()

        def show() -> bool:
            dialog = None
            try:
                dialog = Gtk.FileChooserDialog(
                    title="Import Google OAuth client",
                    transient_for=window,
                    action=Gtk.FileChooserAction.OPEN,
                )
                dialog.add_buttons(
                    "Cancel",
                    Gtk.ResponseType.CANCEL,
                    "Import",
                    Gtk.ResponseType.ACCEPT,
                )
                json_filter = Gtk.FileFilter()
                json_filter.set_name("OAuth client JSON")
                json_filter.add_pattern("*.json")
                dialog.add_filter(json_filter)
                downloads = GLib.get_user_special_dir(
                    GLib.UserDirectory.DIRECTORY_DOWNLOAD
                )
                if downloads and Path(downloads).is_dir():
                    dialog.set_current_folder(downloads)
                response = dialog.run()
                result["path"] = ""
                if response == Gtk.ResponseType.ACCEPT:
                    result["path"] = dialog.get_filename() or ""
            except Exception as exc:
                app.log(f"OAuth JSON chooser failed: {exc!r}")
                result["path"] = ""
            finally:
                if dialog is not None:
                    dialog.destroy()
                done.set()
            return False

        GLib.idle_add(show)
        done.wait(timeout=300)
        return result.get("path", "")

    def choose_inline_image() -> str:
        result: dict[str, str] = {}
        done = threading.Event()

        def show() -> bool:
            dialog = None
            try:
                dialog = Gtk.FileChooserDialog(
                    title="Insert image",
                    transient_for=window,
                    action=Gtk.FileChooserAction.OPEN,
                )
                dialog.add_buttons(
                    "Cancel",
                    Gtk.ResponseType.CANCEL,
                    "Insert",
                    Gtk.ResponseType.ACCEPT,
                )
                image_filter = Gtk.FileFilter()
                image_filter.set_name("Images")
                try:
                    image_filter.add_pixbuf_formats()
                except Exception:
                    pass
                for pattern in (
                    "*.png",
                    "*.jpg",
                    "*.jpeg",
                    "*.gif",
                    "*.webp",
                    "*.bmp",
                    "*.svg",
                ):
                    image_filter.add_pattern(pattern)
                dialog.add_filter(image_filter)
                pictures = GLib.get_user_special_dir(
                    GLib.UserDirectory.DIRECTORY_PICTURES
                )
                downloads = GLib.get_user_special_dir(
                    GLib.UserDirectory.DIRECTORY_DOWNLOAD
                )
                start = downloads or pictures
                if start and Path(start).is_dir():
                    dialog.set_current_folder(start)
                response = dialog.run()
                result["path"] = ""
                if response == Gtk.ResponseType.ACCEPT:
                    result["path"] = dialog.get_filename() or ""
            except Exception as exc:
                app.log(f"inline image chooser failed: {exc!r}")
                result["path"] = ""
            finally:
                if dialog is not None:
                    dialog.destroy()
                done.set()
            return False

        GLib.idle_add(show)
        done.wait(timeout=300)
        return result.get("path", "")

    def open_attachment_file(path: Path, filename: str) -> bool:
        GLib.idle_add(lambda: launch_attachment(path, filename) or False)
        return True

    app.open_attachment = open_attachment
    app.open_attachment_file = open_attachment_file
    app.download_attachment = download_attachment
    app.choose_attachments = choose_attachments
    app.choose_oauth_json = choose_oauth_json
    app.choose_inline_image = choose_inline_image

    def on_file_chooser(_webview, request):
        dialog = None
        try:
            dialog = Gtk.FileChooserDialog(
                title="Choose file",
                transient_for=window,
                action=Gtk.FileChooserAction.OPEN,
            )
            dialog.add_buttons(
                "Cancel",
                Gtk.ResponseType.CANCEL,
                "Open",
                Gtk.ResponseType.ACCEPT,
            )
            try:
                dialog.set_select_multiple(bool(request.get_select_multiple()))
            except Exception:
                pass
            try:
                mime_types = [
                    value
                    for value in (request.get_mime_types() or [])
                    if value and value != "*/*"
                ]
                if mime_types:
                    file_filter = request.get_mime_types_filter()
                    if file_filter:
                        dialog.set_filter(file_filter)
            except Exception:
                pass
            downloads = GLib.get_user_special_dir(
                GLib.UserDirectory.DIRECTORY_DOWNLOAD
            )
            if downloads and Path(downloads).is_dir():
                dialog.set_current_folder(downloads)
            response = dialog.run()
            if response == Gtk.ResponseType.ACCEPT:
                files = [
                    Gio.File.new_for_path(filename)
                    for filename in dialog.get_filenames()
                ]
                request.select_files(files)
            else:
                request.cancel()
        except Exception:
            try:
                request.cancel()
            except Exception:
                pass
        finally:
            if dialog is not None:
                dialog.destroy()
        return True

    def on_create(_webview, action):
        try:
            request = action.get_request()
            uri = request.get_uri() if request else ""
        except Exception:
            uri = ""
        open_external(uri)
        return None

    def on_decide_policy(_webview, decision, decision_type):
        try:
            if decision_type in (
                WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
                WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
            ):
                uri = decision.get_navigation_action().get_request().get_uri()
                if uri and not uri.startswith(app.base_url) and not uri.startswith("about:"):
                    open_external(uri)
                    decision.ignore()
                    return True
        except Exception:
            pass
        return False

    def on_download_started(_webview, download):
        suggested = download.get_suggested_filename() or "attachment"
        dialog = Gtk.FileChooserDialog(
            title="Save attachment",
            transient_for=window,
            action=Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save", Gtk.ResponseType.ACCEPT)
        dialog.set_current_name(suggested)
        dialog.set_do_overwrite_confirmation(True)
        try:
            downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
            if downloads:
                dialog.set_current_folder(downloads)
        except Exception:
            pass
        response = dialog.run()
        path = dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT or not path:
            download.cancel()
            return
        download.set_destination(path)

    def on_load_failed(_webview, _event, uri, error):
        print(f"Courier failed to load {uri}: {error.message}", file=sys.stderr)
        if "DMABUF" in (error.message or "") or "EGL" in (error.message or ""):
            print(
                "Try launching with WEBKIT_DISABLE_DMABUF_RENDERER=1 ./run.sh",
                file=sys.stderr,
            )
        return False

    overlay = Gtk.Overlay()
    overlay.add(webview)
    titlebar_css = Gtk.CssProvider()
    try:
        titlebar_css.load_from_data(
            b"""
            #courier-titlebar-left, #courier-titlebar-right {
              background: transparent;
              background-image: none;
              border: none;
              box-shadow: none;
              min-height: 58px;
              padding: 0;
            }
            #courier-titlebar-left button.titlebutton,
            #courier-titlebar-right button.titlebutton {
              margin-left: -1px;
              margin-right: -1px;
            }
            #courier-titlebar-left button.titlebutton:hover,
            #courier-titlebar-right button.titlebutton:hover,
            #courier-titlebar-left button.titlebutton:active,
            #courier-titlebar-right button.titlebutton:active,
            #courier-titlebar-left button.titlebutton:checked,
            #courier-titlebar-right button.titlebutton:checked,
            #courier-titlebar-left button.titlebutton:focus,
            #courier-titlebar-right button.titlebutton:focus {
              background-color: transparent;
              -gtk-icon-effect: none;
            }
            """
        )
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            titlebar_css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
    except Exception as exc:
        app.log(f"native titlebar style failed: {exc!r}")

    titlebar_bg_css = Gtk.CssProvider()
    try:
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            titlebar_bg_css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        )
    except Exception as exc:
        app.log(f"native titlebar background style failed: {exc!r}")

    csd_titlebar = Gtk.Box()
    csd_titlebar.set_size_request(-1, 0)
    csd_titlebar.set_no_show_all(True)
    titlebar_state: dict[str, Any] = {
        "left": None,
        "right": None,
        "colors": {},
    }

    def titlebar_fade_color(value: str) -> str:
        match = re.match(r"^rgba?\(([^)]+)\)$", value.strip(), re.I)
        if match:
            parts = [part.strip() for part in match.group(1).split(",")]
            if len(parts) >= 3:
                return f"rgba({parts[0]}, {parts[1]}, {parts[2]}, 0)"
        return "rgba(255, 255, 255, 0)"

    def titlebar_color_css(colors: dict[str, Any]) -> str:
        rules: list[str] = []
        for side, selector in (
            ("left", "#courier-titlebar-left"),
            ("right", "#courier-titlebar-right"),
        ):
            spec = colors.get(side)
            if not isinstance(spec, dict):
                continue
            base = str(spec.get("base") or "transparent")
            gradient = str(spec.get("gradient") or "none")
            hi = str(spec.get("hi") or base)
            highlight = str(spec.get("highlight") or "rgba(0, 0, 0, 0)")
            border = str(spec.get("border") or "rgba(0, 0, 0, 0)")
            fade = titlebar_fade_color(hi)
            if gradient == "topbar":
                image = (
                    "linear-gradient(to bottom, "
                    f"{hi}, {fade} 65%)"
                )
            elif gradient == "sidebar":
                image = (
                    "linear-gradient(to bottom, "
                    f"{hi} 0px, {fade} 180px)"
                )
            else:
                image = "none"
            rules.append(
                f"""
                {selector} {{
                  background-color: {base};
                  background-image: {image};
                  box-shadow: inset 0 1px 0 {highlight},
                    inset 0 -1px 0 {border};
                  border: none;
                }}
                """
            )
        return "\n".join(rules)

    def apply_titlebar_colors(colors: dict[str, Any] | None = None) -> dict[str, Any]:
        current = titlebar_state.get("colors")
        if not isinstance(current, dict):
            current = {}
            titlebar_state["colors"] = current
        if isinstance(colors, dict):
            for side in ("left", "right"):
                spec = colors.get(side)
                if isinstance(spec, dict):
                    current[side] = dict(spec)
        css = titlebar_color_css(current)
        try:
            titlebar_bg_css.load_from_data(css.encode("utf-8"))
        except Exception as exc:
            app.log(f"native titlebar colors style failed: {exc!r}")
        return {key: dict(value) for key, value in current.items() if isinstance(value, dict)}

    def destroy_titlebar_bars() -> None:
        for key in ("left", "right"):
            bar = titlebar_state.get(key)
            if bar is not None:
                try:
                    overlay.remove(bar)
                except Exception:
                    pass
                try:
                    bar.destroy()
                except Exception:
                    pass
                titlebar_state[key] = None

    def read_decoration_layout() -> str:
        try:
            settings = Gtk.Settings.get_default()
            if settings is not None:
                return str(
                    settings.get_property("gtk-decoration-layout") or ""
                )
        except Exception:
            pass
        return ""

    def make_titlebar_bar(
        name: str, tokens: list[str], align: Gtk.Align
    ):
        if not tokens:
            return None
        bar = Gtk.HeaderBar()
        bar.set_name(name)
        bar.set_show_close_button(True)
        bar.set_has_subtitle(False)
        title = Gtk.Label()
        title.set_text("")
        bar.set_custom_title(title)
        if align == Gtk.Align.START:
            bar.set_decoration_layout(",".join(tokens) + ":")
        else:
            bar.set_decoration_layout(":" + ",".join(tokens))
        bar.set_halign(align)
        bar.set_valign(Gtk.Align.START)
        if align == Gtk.Align.START:
            bar.set_margin_start(4)
        else:
            bar.set_margin_end(4)
        overlay.add_overlay(bar)
        try:
            bar.show_all()
        except Exception:
            pass
        return bar

    def titlebar_bar_width(bar) -> int:
        if bar is None:
            return 0
        try:
            minimum, natural = bar.get_preferred_width()
            width = max(int(minimum or 0), int(natural or 0))
            if width > 0:
                # The bar has no horizontal padding; keep the same web-side
                # inset it reserved when its outer 4px padding was part of it.
                return width + 8
        except Exception:
            pass
        try:
            alloc = bar.get_allocation()
            if alloc.width > 0:
                return int(alloc.width)
        except Exception:
            pass
        return 0

    def apply_native_titlebar(enabled: bool) -> dict[str, Any]:
        destroy_titlebar_bars()
        if not enabled:
            try:
                window.set_titlebar(None)
            except Exception:
                pass
            try:
                window.set_decorated(True)
            except Exception:
                pass
            info = {
                "available": True,
                "active": False,
                "left": [],
                "right": [],
                "left_inset": 0,
                "right_inset": 0,
            }
            app.window_chrome = info
            return dict(info)
        left_tokens, right_tokens = parse_decoration_layout(
            read_decoration_layout()
        )
        try:
            window.set_decorated(True)
            window.set_titlebar(csd_titlebar)
        except Exception as exc:
            app.log(f"native titlebar setup failed: {exc!r}")
        left_bar = make_titlebar_bar(
            "courier-titlebar-left", left_tokens, Gtk.Align.START
        )
        right_bar = make_titlebar_bar(
            "courier-titlebar-right", right_tokens, Gtk.Align.END
        )
        titlebar_state["left"] = left_bar
        titlebar_state["right"] = right_bar
        if not isinstance(titlebar_state.get("colors"), dict) or not titlebar_state["colors"]:
            try:
                prefs = _load_ui_prefs(app.store)
                titlebar_state["colors"] = _default_titlebar_colors(
                    str(prefs.get("theme") or "fog")
                )
            except Exception:
                pass
        apply_titlebar_colors()
        info = {
            "available": True,
            "active": True,
            "left": list(left_tokens),
            "right": list(right_tokens),
            "left_inset": titlebar_bar_width(left_bar),
            "right_inset": titlebar_bar_width(right_bar),
        }
        app.window_chrome = info
        return dict(info)

    webview.connect("run-file-chooser", on_file_chooser)
    webview.connect("create", on_create)
    webview.connect("decide-policy", on_decide_policy)
    try:
        webview.get_context().connect("download-started", on_download_started)
    except Exception as exc:
        print(f"Could not attach download handler: {exc}", file=sys.stderr)
    webview.connect("load-failed", on_load_failed)
    window.add(overlay)
    try:
        initial_prefs = _load_ui_prefs(app.store)
        titlebar_state["colors"] = _default_titlebar_colors(
            str(initial_prefs.get("theme") or "fog")
        )
        apply_titlebar_colors()
        apply_native_titlebar(bool(initial_prefs.get("nativeTitleBar")))
    except Exception as exc:
        app.log(f"native titlebar init failed: {exc!r}")
    webview.load_uri(url)

    quitting = False
    restart_requested = False
    tray_icon = None
    tray_menu = None
    tray_available = False
    window_geometry = {
        "rect": {
            "x": initial_window_geometry["x"],
            "y": initial_window_geometry["y"],
            "width": initial_window_geometry["width"],
            "height": initial_window_geometry["height"],
        },
        "maximized": bool(initial_window_geometry.get("maximized")),
        "saved": "",
        "save_timer": None,
        "placement_timer": None,
        "pending_restore": True,
        "present_timer": None,
    }
    try:
        window_geometry["saved"] = app.store.get_setting("window_geometry") or ""
    except Exception:
        pass

    def activation_timestamp() -> int:
        try:
            gdk_window = window.get_window()
            if gdk_window is not None and GdkX11 is not None:
                timestamp = int(GdkX11.x11_get_server_time(gdk_window))
                if timestamp:
                    return timestamp
        except Exception:
            pass
        try:
            timestamp = int(Gtk.get_current_event_time())
            if timestamp:
                return timestamp
        except Exception:
            pass
        try:
            return int(Gdk.CURRENT_TIME)
        except Exception:
            return 0

    def begin_window_move(
        screen_x: Any = None,
        screen_y: Any = None,
        client_x: Any = None,
        client_y: Any = None,
    ) -> bool:
        def run() -> bool:
            try:
                x = screen_x
                y = screen_y
                if not (
                    isinstance(x, (int, float))
                    and isinstance(y, (int, float))
                    and math.isfinite(x)
                    and math.isfinite(y)
                    and -100000 < x < 100000
                    and -100000 < y < 100000
                ):
                    pos_x, pos_y = window.get_position()
                    x = pos_x + (
                        float(client_x)
                        if isinstance(client_x, (int, float))
                        else 0
                    )
                    y = pos_y + (
                        float(client_y)
                        if isinstance(client_y, (int, float))
                        else 0
                    )
                window.begin_move_drag(
                    1, int(x), int(y), activation_timestamp()
                )
            except Exception as exc:
                app.log(f"window move failed: {exc!r}")
            return False

        GLib.idle_add(run)
        return True

    def handle_window_action(action: str) -> bool:
        def run() -> bool:
            try:
                if action == "toggle_maximize":
                    if window.is_maximized():
                        window.unmaximize()
                    else:
                        window.maximize()
                elif action == "maximize":
                    window.maximize()
                elif action == "minimize":
                    window.iconify()
                elif action == "close":
                    window.close()
            except Exception as exc:
                app.log(f"window action {action} failed: {exc!r}")
            return False

        GLib.idle_add(run)
        return True

    def apply_window_chrome_threadsafe(enabled: bool) -> dict[str, Any]:
        result: dict[str, Any] = {}
        done = threading.Event()

        def run() -> bool:
            try:
                result["chrome"] = apply_native_titlebar(bool(enabled))
            except Exception as exc:
                app.log(f"native titlebar update failed: {exc!r}")
                result["chrome"] = app.window_chrome_info()
            finally:
                done.set()
            return False

        GLib.idle_add(run)
        if not done.wait(timeout=5):
            app.log("native titlebar update timed out")
        return result.get("chrome") or app.window_chrome_info()

    app.begin_window_move = begin_window_move
    app.window_action = handle_window_action
    app.apply_window_chrome = apply_window_chrome_threadsafe

    def apply_titlebar_colors_threadsafe(colors: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        done = threading.Event()

        def run() -> bool:
            try:
                result["colors"] = apply_titlebar_colors(colors)
            except Exception as exc:
                app.log(f"native titlebar colors update failed: {exc!r}")
            finally:
                done.set()
            return False

        GLib.idle_add(run)
        if not done.wait(timeout=5):
            app.log("native titlebar colors update timed out")
        return result.get("colors") or dict(titlebar_state.get("colors") or {})

    app.apply_titlebar_colors = apply_titlebar_colors_threadsafe

    def get_window_debug_info() -> dict[str, Any]:
        result: dict[str, Any] = {}
        done = threading.Event()

        def run() -> bool:
            try:
                screen = Gdk.Screen.get_default()
                gtk_settings = Gtk.Settings.get_default()
                try:
                    gtk_theme = str(
                        gtk_settings.get_property("gtk-theme-name") or ""
                    ) if gtk_settings is not None else ""
                except Exception:
                    gtk_theme = ""
                width, height = window.get_size()
                pos_x, pos_y = window.get_position()
                visual = window.get_visual()
                bars: dict[str, Any] = {}
                for key in ("left", "right"):
                    bar = titlebar_state.get(key)
                    if bar is None:
                        bars[key] = None
                        continue
                    try:
                        alloc = bar.get_allocation()
                        bars[key] = {
                            "allocation": [
                                int(alloc.x),
                                int(alloc.y),
                                int(alloc.width),
                                int(alloc.height),
                            ],
                            "inset": titlebar_bar_width(bar),
                        }
                    except Exception:
                        bars[key] = None
                result.update(
                    {
                        "gtk_theme": gtk_theme,
                        "decoration_layout": read_decoration_layout(),
                        "scale_factor": int(window.get_scale_factor() or 1),
                        "visual_depth": int(visual.get_depth()) if visual else 0,
                        "composited": bool(screen.is_composited())
                        if screen is not None
                        else False,
                        "window_visible": bool(window.get_visible()),
                        "window_maximized": bool(window.is_maximized()),
                        "window_decorated": bool(window.get_decorated()),
                        "window_size": [int(width), int(height)],
                        "window_position": [int(pos_x), int(pos_y)],
                        "bars": bars,
                    }
                )
            except Exception as exc:
                result["error"] = repr(exc)
            finally:
                done.set()
            return False

        GLib.idle_add(run)
        if not done.wait(timeout=5):
            return {"error": "GTK debug query timed out"}
        return result

    app.get_window_debug = get_window_debug_info

    def capture_window_geometry() -> None:
        if window_geometry.get("pending_restore"):
            return
        try:
            gdk_window = window.get_window()
            if gdk_window is None:
                return
            state = gdk_window.get_state()
            if state & Gdk.WindowState.WITHDRAWN:
                return
            maximized = bool(window.is_maximized()) or bool(
                state & Gdk.WindowState.MAXIMIZED
            )
            window_geometry["maximized"] = maximized
            if maximized or (state & Gdk.WindowState.FULLSCREEN):
                return
            x, y = window.get_position()
            width, height = window.get_size()
            if width < MIN_WINDOW_WIDTH or height < MIN_WINDOW_HEIGHT:
                return
            window_geometry["rect"] = {
                "x": int(x),
                "y": int(y),
                "width": int(width),
                "height": int(height),
            }
        except Exception:
            pass

    def save_window_geometry_now() -> None:
        timer = window_geometry.get("save_timer")
        if timer:
            try:
                GLib.source_remove(timer)
            except Exception:
                pass
            window_geometry["save_timer"] = None
        capture_window_geometry()
        rect = window_geometry["rect"]
        payload = json.dumps(
            {
                "x": int(rect["x"]),
                "y": int(rect["y"]),
                "width": int(rect["width"]),
                "height": int(rect["height"]),
                "maximized": bool(window_geometry["maximized"]),
            },
            separators=(",", ":"),
        )
        if payload == window_geometry.get("saved"):
            return
        try:
            app.store.set_setting("window_geometry", payload)
            window_geometry["saved"] = payload
        except Exception as exc:
            app.log(f"could not save window geometry: {exc!r}")

    def flush_window_geometry() -> bool:
        window_geometry["save_timer"] = None
        save_window_geometry_now()
        return False

    def schedule_window_geometry_save() -> None:
        timer = window_geometry.get("save_timer")
        if timer:
            try:
                GLib.source_remove(timer)
            except Exception:
                pass
        window_geometry["save_timer"] = GLib.timeout_add(
            260, flush_window_geometry
        )

    def on_window_configure(_widget, _event) -> bool:
        schedule_window_geometry_save()
        return False

    def on_window_geometry_state(_widget, event) -> bool:
        if window_geometry.get("pending_restore"):
            return False
        try:
            maximized = bool(
                event.new_window_state & Gdk.WindowState.MAXIMIZED
            )
            if maximized != window_geometry["maximized"]:
                window_geometry["maximized"] = maximized
                schedule_window_geometry_save()
        except Exception:
            pass
        return False

    def apply_window_geometry() -> bool:
        window_geometry["placement_timer"] = None
        if quitting:
            return False
        target_rect = dict(window_geometry["rect"])
        target_position = (target_rect["x"], target_rect["y"])
        target_size = (target_rect["width"], target_rect["height"])
        target_maximized = bool(window_geometry["maximized"])
        try:
            if target_maximized:
                if not window.is_maximized():
                    window.move(*target_position)
                    window.resize(*target_size)
                    window.maximize()
            else:
                if window.is_maximized():
                    window.unmaximize()
                window.move(*target_position)
                window.resize(*target_size)
        except Exception:
            pass
        window_geometry["pending_restore"] = False
        schedule_window_geometry_save()
        return False

    def present_window_retry() -> bool:
        window_geometry["present_timer"] = None
        if quitting or not window.get_visible():
            return False
        try:
            window.deiconify()
            timestamp = activation_timestamp()
            window.present_with_time(timestamp)
            gdk_window = window.get_window()
            if gdk_window is not None:
                gdk_window.raise_()
                gdk_window.focus(timestamp)
        except Exception:
            pass
        return False

    def schedule_present_retry() -> None:
        timer = window_geometry.get("present_timer")
        if timer:
            try:
                GLib.source_remove(timer)
            except Exception:
                pass
        window_geometry["present_timer"] = GLib.timeout_add(
            90, present_window_retry
        )

    def reveal_window() -> None:
        was_hidden = not window.get_visible()
        needs_restore = (
            bool(window_geometry.get("pending_restore")) or was_hidden
        )
        if needs_restore:
            window_geometry["pending_restore"] = True
            target_rect = window_geometry["rect"]
            try:
                if not window_geometry["maximized"]:
                    window.move(target_rect["x"], target_rect["y"])
                    window.resize(
                        target_rect["width"], target_rect["height"]
                    )
            except Exception:
                pass
        window.show_all()
        try:
            window.deiconify()
            timestamp = activation_timestamp()
            window.present_with_time(timestamp)
            gdk_window = window.get_window()
            if gdk_window is not None:
                gdk_window.raise_()
                gdk_window.focus(timestamp)
        except Exception:
            try:
                window.present()
            except Exception:
                pass
        if needs_restore and not window_geometry.get("placement_timer"):
            window_geometry["placement_timer"] = GLib.timeout_add(
                80, apply_window_geometry
            )
        schedule_present_retry()

    window.connect("configure-event", on_window_configure)
    window.connect("window-state-event", on_window_geometry_state)

    monitor = NotificationMonitor(
        app,
        icon,
        on_open=lambda account_id, thread_id: GLib.idle_add(
            open_notification_thread, account_id, thread_id
        ),
        on_update=lambda _version: open_update_settings(),
    )
    monitor.start()
    app.notify_update = monitor.notify_update
    unread_baseline = 0
    if app.store.accounts() and os.environ.get("COURIER_DEMO") != "1":
        try:
            app.sync.trigger()
        except Exception:
            pass

    def unread_total() -> int:
        try:
            return sum(
                int(account.get("inbox_unread") or 0)
                for account in app.state().get("accounts", [])
            )
        except Exception:
            return 0

    unread_baseline = unread_total()

    def mark_opened() -> None:
        nonlocal unread_baseline
        unread_baseline = unread_total()

    def run_js(script: str) -> None:
        try:
            webview.run_javascript(script, None, None, None)
        except Exception:
            pass

    def send_window_active(active: bool) -> None:
        run_js(
            "window.courierSetWindowActive && window.courierSetWindowActive("
            + ("true" if active else "false")
            + ")"
        )

    def window_active() -> bool:
        try:
            gdk_window = window.get_window()
            if gdk_window is None:
                return False
            window_state = gdk_window.get_state()
            if window_state & (
                Gdk.WindowState.WITHDRAWN | Gdk.WindowState.ICONIFIED
            ):
                return False
        except Exception:
            pass
        try:
            return bool(window.get_visible() and window.is_active())
        except Exception:
            return False

    def on_window_focus(_window, _event) -> bool:
        send_window_active(True)
        return False

    def on_window_blur(_window, _event) -> bool:
        send_window_active(False)
        return False

    def on_window_state(_window, event) -> bool:
        minimized = bool(
            event.new_window_state
            & (Gdk.WindowState.WITHDRAWN | Gdk.WindowState.ICONIFIED)
        )
        send_window_active(not minimized and window.is_active())
        return False

    def on_window_hide(_window) -> None:
        send_window_active(False)

    def on_window_show(_window) -> None:
        send_window_active(window_active())

    def on_load_changed(_webview, event) -> None:
        if event == WebKit2.LoadEvent.FINISHED:
            send_window_active(window_active())

    window.connect("focus-in-event", on_window_focus)
    window.connect("focus-out-event", on_window_blur)
    window.connect("window-state-event", on_window_state)
    window.connect("hide", on_window_hide)
    window.connect("show", on_window_show)
    webview.connect("load-changed", on_load_changed)

    def show_window(account_id: str | None = None) -> None:
        try:
            reveal_window()
        except Exception:
            return
        mark_opened()
        if os.environ.get("COURIER_DEMO") != "1":
            try:
                app.sync.trigger()
            except Exception:
                pass
        run_js("window.courierRefresh && window.courierRefresh()")
        if account_id:
            def apply_account() -> bool:
                run_js(
                    "window.courierOpenAccount && window.courierOpenAccount("
                    + json.dumps(account_id)
                    + ")"
                )
                return False
            GLib.timeout_add(180, apply_account)

    def open_update_settings() -> None:
        show_window()

        def apply_updates() -> bool:
            run_js(
                "window.courierOpenUpdates && window.courierOpenUpdates()"
            )
            return False

        GLib.timeout_add(320, apply_updates)

    def open_notification_thread(account_id: str, thread_id: str) -> None:
        show_window()
        if not account_id or not thread_id:
            return

        def apply_thread() -> bool:
            run_js(
                "window.courierOpenThread && window.courierOpenThread("
                + json.dumps(account_id)
                + ", "
                + json.dumps(thread_id)
                + ")"
            )
            return False

        # show_window refreshes state first; let the render settle so the list
        # and account context exist before the thread fetch starts.
        GLib.timeout_add(320, apply_thread)

    instance_requests["handler"] = show_window
    if instance_requests.get("show"):
        instance_requests["show"] = False

        def deliver_pending_show() -> bool:
            show_window()
            return False

        GLib.idle_add(deliver_pending_show)

    def account_menu_label(account: dict) -> str:
        name = account.get("username") or account.get("email") or "Account"
        unread = int(account.get("inbox_unread") or 0)
        return f"{name} ({unread})" if unread else name

    def build_tray_menu():
        menu = Gtk.Menu()
        accounts: list[dict] = []
        try:
            accounts = app.state().get("accounts", [])
        except Exception:
            pass
        new_count = max(0, unread_total() - unread_baseline)
        new_item = Gtk.MenuItem(
            label=(
                f"{new_count} new email{'s' if new_count != 1 else ''} since last opened"
            )
        )
        new_item.set_sensitive(False)
        menu.append(new_item)
        menu.append(Gtk.SeparatorMenuItem())
        if not accounts:
            empty = Gtk.MenuItem(label="No accounts connected")
            empty.set_sensitive(False)
            menu.append(empty)
        for account in accounts:
            item = Gtk.MenuItem(label=account_menu_label(account))
            item.connect(
                "activate",
                lambda _item, account_id=account.get("id"): show_window(account_id),
            )
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="Quit Courier")
        quit_item.connect("activate", lambda _item: quit_app())
        menu.append(quit_item)
        menu.show_all()
        return menu

    def popup_tray(_icon, button, activate_time) -> None:
        nonlocal tray_menu
        tray_menu = build_tray_menu()
        tray_menu.popup(None, None, None, None, button, activate_time)

    def quit_app() -> None:
        nonlocal quitting
        if quitting:
            return
        quitting = True
        save_window_geometry_now()
        try:
            sync_autostart(_load_ui_prefs(app.store).get("loginStartup", "off"))
        except Exception:
            pass
        if tray_icon:
            try:
                tray_icon.set_visible(False)
            except Exception:
                pass
        if instance:
            try:
                instance.close()
            except Exception:
                pass
        monitor.stop()
        try:
            app.stop()
        finally:
            Gtk.main_quit()

    def request_restart() -> None:
        def apply_restart() -> bool:
            nonlocal restart_requested
            if quitting or restart_requested:
                return False
            restart_requested = True
            quit_app()
            return False

        # Let the restart request finish writing its response before the server
        # and window shut down.
        GLib.timeout_add(300, apply_restart)

    app.restart_courier = request_restart

    try:
        tray_icon = Gtk.StatusIcon()
        loaded = False
        if icon.exists():
            try:
                loaded = tray_icon.set_from_file(str(icon))
            except Exception:
                loaded = False
        if not loaded:
            tray_icon.set_from_icon_name("courier")
        tray_icon.set_tooltip_text("Courier")
        tray_icon.connect("activate", lambda _icon: show_window())
        tray_icon.connect("popup-menu", popup_tray)
        tray_icon.set_visible(True)
        tray_available = True
        app.log("tray icon ready")

        def report_tray() -> bool:
            try:
                app.log(f"tray embedded={tray_icon.is_embedded()}")
            except Exception:
                pass
            return False

        GLib.timeout_add(1800, report_tray)
    except Exception as exc:
        app.log(f"tray unavailable: {exc!r}")
        tray_icon = None
        tray_available = False

    last_autostart = _load_ui_prefs(app.store).get("loginStartup", "off")
    sync_autostart(last_autostart)

    def check_autostart() -> bool:
        nonlocal last_autostart
        mode = _load_ui_prefs(app.store).get("loginStartup", "off")
        if mode != last_autostart:
            last_autostart = mode
            sync_autostart(mode)
        return True

    GLib.timeout_add(2000, check_autostart)

    def on_delete(_widget, _event):
        save_window_geometry_now()
        try:
            behavior = _load_ui_prefs(app.store).get("closeBehavior", "tray")
        except Exception:
            behavior = "tray"
        if behavior == "tray" and tray_available:
            window_geometry["pending_restore"] = True
            window.hide()
            return True
        quit_app()
        return True

    def on_window_state(_widget, event):
        try:
            minimized_state = bool(event.new_window_state & Gdk.WindowState.ICONIFIED)
        except Exception:
            return False
        if minimized_state:
            try:
                behavior = _load_ui_prefs(app.store).get(
                    "minimizeBehavior", "default"
                )
            except Exception:
                behavior = "default"
            if behavior == "tray" and tray_available:
                def hide_to_tray() -> bool:
                    save_window_geometry_now()
                    window_geometry["pending_restore"] = True
                    window.hide()
                    return False

                GLib.idle_add(hide_to_tray)
                return True
        return False

    window.connect("delete-event", on_delete)
    window.connect("window-state-event", on_window_state)
    window.connect("focus-in-event", lambda *_args: mark_opened())

    if dev:
        def on_key(_widget, event):
            try:
                if (
                    event.state & Gdk.ModifierType.CONTROL_MASK
                    and event.state & Gdk.ModifierType.SHIFT_MASK
                    and event.keyval in (Gdk.KEY_I, Gdk.KEY_i)
                ):
                    inspector = webview.get_inspector()
                    inspector.show()
                    return True
            except Exception:
                pass
            return False

        window.connect("key-press-event", on_key)

    def on_destroy(_widget):
        quit_app()

    window.connect("destroy", on_destroy)
    if minimized and tray_available:
        window.hide()
    else:
        try:
            reveal_window()
        except Exception:
            pass
        mark_opened()

    Gtk.main()
    if restart_requested:
        app.log("restarting Courier after update")
        try:
            os.execv(
                sys.executable,
                [sys.executable, "-m", "app.main", *(restart_args or [])],
            )
        except Exception as exc:
            app.log(f"restart failed: {exc!r}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Courier, a local Gmail client")
    parser.add_argument("--serve", action="store_true", help="run the local server only")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="override the runtime data directory",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="start with only the tray icon visible",
    )
    args = parser.parse_args()
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else default_data_dir()
    if not args.serve and notify_existing(data_dir):
        return 0
    app = App(data_dir, log=lambda line: print(line, file=sys.stderr))
    try:
        if args.serve:
            return run_headless(app)
        return run_gui(
            app,
            minimized=args.minimized,
            restart_args=sys.argv[1:],
        )
    except Exception as exc:
        app.log(f"fatal: {exc!r}")
        print(f"Courier could not start: {exc}", file=sys.stderr)
        try:
            app.stop()
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
