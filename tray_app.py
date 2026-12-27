"""Windows System Tray launcher for LAN Multi-Room Audio Sync v2.

Designed to run cleanly under `pythonw.exe` (no black console window):
- Safely rotates & redirects stdout/stderr to `logs/tray.log` when None.
- Enforces single-instance via a Win32 named mutex.
- Embeds Uvicorn in a daemon thread with accurate `server.started` port ownership verification.
- Provides Windows Startup shortcut toggle, Copy LAN Link, View Log, Restart, and Exit.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "tray.log"
MAX_LOG_BYTES = 1_048_576  # 1 MB rotation limit

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def rotate_log_if_needed(log_path: Path = LOG_FILE, max_bytes: int = MAX_LOG_BYTES) -> bool:
    """Rotate `tray.log` -> `tray.log.old` if larger than `max_bytes`."""
    try:
        if log_path.exists() and log_path.stat().st_size > max_bytes:
            old_path = log_path.with_suffix(".log.old")
            os.replace(str(log_path), str(old_path))
            return True
    except Exception:
        pass
    return False


# Under pythonw.exe, sys.stdout and sys.stderr are None, which breaks uvicorn logging!
if sys.stdout is None or sys.stderr is None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    rotate_log_if_needed()
    _log_fh = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_fh
    if sys.stderr is None:
        sys.stderr = _log_fh

import pystray
import uvicorn
from PIL import Image, ImageDraw

APP_TITLE = "LAN Multi-Room Audio Sync"
MUTEX_NAME = r"Local\LAN_Audio_Sync_Tray_v2"
STARTUP_SHORTCUT_NAME = "LAN Multi-Room Audio Sync.lnk"


def _log(msg: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[{stamp}] {msg}", flush=True)
    except Exception:
        pass


def get_startup_shortcut_path() -> Path:
    appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_SHORTCUT_NAME


def is_autostart_enabled() -> bool:
    return get_startup_shortcut_path().exists()


def set_autostart(enabled: bool) -> bool:
    """Create or remove the Startup shortcut targeting `.venv\\Scripts\\pythonw.exe`."""
    shortcut_path = get_startup_shortcut_path()
    if not enabled:
        try:
            if shortcut_path.exists():
                shortcut_path.unlink()
            _log("Autostart disabled (shortcut removed).")
            return True
        except Exception as exc:
            _log(f"Failed to remove autostart shortcut: {exc}")
            return False

    pythonw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
    target = str(pythonw if pythonw.exists() else Path(sys.executable))
    args = f'"{BASE_DIR / "tray_app.py"}" --no-open'
    workdir = str(BASE_DIR)

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{str(shortcut_path).replace(chr(39), chr(39)*2)}'); "
        f"$sc.TargetPath = '{target.replace(chr(39), chr(39)*2)}'; "
        f"$sc.Arguments = '{args.replace(chr(39), chr(39)*2)}'; "
        f"$sc.WorkingDirectory = '{workdir.replace(chr(39), chr(39)*2)}'; "
        "$sc.WindowStyle = 7; "
        f"$sc.Description = '{APP_TITLE}'; "
        "$sc.Save()"
    )
    try:
        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        if proc.returncode != 0:
            _log(f"Autostart shortcut creation failed: {proc.stderr}")
            return False
        _log(f"Autostart enabled: {shortcut_path}")
        return True
    except Exception as exc:
        _log(f"Failed to create autostart shortcut: {exc}")
        return False


def _copy_to_clipboard(text: str) -> bool:
    if not text:
        return False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["clip.exe"],
            input=text.encode("utf-16-le"),
            timeout=3,
            creationflags=flags,
        )
        return proc.returncode == 0
    except Exception as exc:
        _log(f"Clipboard copy failed: {exc}")
        return False


def create_tray_icon_image(running: bool = True, size: int = 64) -> Image.Image:
    """Draw a crisp 64x64 speaker tray icon using Pillow."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    bg_color = (14, 165, 233, 255) if running else (100, 116, 139, 255)
    fg_color = (7, 19, 36, 255)

    draw.rounded_rectangle([2, 2, size - 2, size - 2], radius=14, fill=bg_color)
    draw.rounded_rectangle([13, 24, 26, 40], radius=3, fill=fg_color)
    draw.polygon([(22, 24), (37, 13), (37, 51), (22, 40)], fill=fg_color)
    if running:
        draw.arc([31, 21, 47, 43], start=-52, end=52, fill=fg_color, width=4)
        draw.arc([28, 13, 55, 51], start=-52, end=52, fill=fg_color, width=4)
    else:
        draw.line([(43, 24), (55, 40)], fill=(239, 68, 68, 255), width=4)
        draw.line([(55, 24), (43, 40)], fill=(239, 68, 68, 255), width=4)
    return img


class ThreadedUvicornServer(uvicorn.Server):
    """Uvicorn server safe to run in a background thread (no signal handlers)."""

    def install_signal_handlers(self) -> None:
        return


class ServerController:
    """Manages lifecycle of the embedded FastAPI/Uvicorn server thread."""

    def __init__(self, host: str = "0.0.0.0", port: int = 8000) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._server: ThreadedUvicornServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def dashboard_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def start(self, wait_timeout: float = 10.0) -> bool:
        with self._lock:
            if self.is_running:
                return True
            os.environ["LAN_AUDIO_PORT"] = str(self.port)
            if "server" in sys.modules:
                sys.modules["server"].SERVER_PORT = self.port
            config = uvicorn.Config(
                "server:app",
                host=self.host,
                port=self.port,
                reload=False,
                ws_per_message_deflate=False,
                ws_ping_interval=15.0,
                ws_ping_timeout=15.0,
                access_log=False,
                log_config=None,
            )
            server = ThreadedUvicornServer(config)
            thread = threading.Thread(target=server.run, name="LANAudioServerThread", daemon=True)
            self._server = server
            self._thread = thread
            thread.start()

        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            if not self.is_running:
                _log(
                    f"[LOI] Khong khoi dong duoc server tren cong {self.port} "
                    f"(co the dang bi ung dung khac hoac ban v1 cu giu cong {self.port})."
                )
                return False
            # Verify OUR embedded server instance actually bound the port!
            if bool(getattr(server, "started", False)) and self.check_http_ready():
                _log(f"Server started at {self.dashboard_url} (server.started=True)")
                return True
            time.sleep(0.2)
        _log(f"Server startup timed out waiting for port {self.port}.")
        return False

    def stop(self, timeout: float = 6.0) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            _log("Server stopped cleanly.")

    def restart(self) -> bool:
        _log("Restarting server...")
        self.stop()
        time.sleep(0.35)
        return self.start()

    def fetch_status(self) -> dict | None:
        try:
            with urllib.request.urlopen(f"{self.dashboard_url}/api/status", timeout=1.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
        return None

    def check_http_ready(self) -> bool:
        return self.fetch_status() is not None


def _acquire_single_instance_mutex():
    if sys.platform != "win32":
        return object()
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def _build_menu(controller: ServerController, icon_ref: dict[str, pystray.Icon | None]) -> pystray.Menu:
    def on_open(icon, item):
        webbrowser.open(controller.dashboard_url)

    def on_copy_link(icon, item):
        st = controller.fetch_status()
        url = (st or {}).get("client_url") or f"http://127.0.0.1:{controller.port}/client"
        if _copy_to_clipboard(url):
            _log(f"Copied client link to clipboard: {url}")
            try:
                icon.notify(f"Đã sao chép: {url}", APP_TITLE)
            except Exception:
                pass

    def on_toggle_autostart(icon, item):
        set_autostart(not is_autostart_enabled())
        try:
            icon.update_menu()
        except Exception:
            pass

    def on_restart(icon, item):
        def _do():
            try:
                icon.icon = create_tray_icon_image(running=False)
                icon.title = f"{APP_TITLE} (Đang khởi động lại...)"
            except Exception:
                pass
            ok = controller.restart()
            try:
                icon.icon = create_tray_icon_image(running=ok)
                icon.title = f"{APP_TITLE} ({'Đang chạy' if ok else 'Lỗi cổng ' + str(controller.port)})"
            except Exception:
                pass

        threading.Thread(target=_do, daemon=True).start()

    def on_view_log(icon, item):
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if not LOG_FILE.exists():
            LOG_FILE.write_text("", encoding="utf-8")
        try:
            os.startfile(str(LOG_FILE))
        except Exception as exc:
            _log(f"Failed to open log file: {exc}")

    def on_exit(icon, item):
        _log("Exit clicked from tray menu.")
        controller.stop()
        icon.stop()

    return pystray.Menu(
        pystray.MenuItem("Mở Dashboard", on_open, default=True),
        pystray.MenuItem("Sao chép Link Kết Nối (LAN)", on_copy_link),
        pystray.MenuItem(
            "Khởi động cùng Windows",
            on_toggle_autostart,
            checked=lambda item: is_autostart_enabled(),
        ),
        pystray.MenuItem("Khởi động lại Server", on_restart),
        pystray.MenuItem("Xem Log (tray.log)", on_view_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Thoát", on_exit),
    )


def _tooltip_updater_loop(
    controller: ServerController,
    icon_ref: dict[str, pystray.Icon | None],
    stop_ev: threading.Event,
) -> None:
    while not stop_ev.wait(5.0):
        icon = icon_ref.get("icon")
        if icon is None:
            continue
        st = controller.fetch_status()
        if st is None:
            title = f"{APP_TITLE} (Chưa sẵn sàng)"
        else:
            count = len(st.get("clients") or [])
            url = st.get("client_url") or controller.dashboard_url
            title = f"LAN Audio Sync · {url} · {count} loa"
        try:
            icon.title = title[:127]  # Win32 NOTIFYICONDATA tip limit
        except Exception:
            pass


def run_self_test(port: int = 8000) -> int:
    _log(f"=== tray_app.py --self-test START (port={port}) ===")
    img_on = create_tray_icon_image(running=True)
    img_off = create_tray_icon_image(running=False)
    assert img_on.size == (64, 64) and img_off.size == (64, 64)
    _log("[OK] Tray icon images generated (64x64)")

    controller = ServerController(port=port)
    menu = _build_menu(controller, {"icon": None})
    labels = [item.text for item in menu.items if getattr(item, "text", None)]
    for expected in (
        "Mở Dashboard",
        "Sao chép Link Kết Nối (LAN)",
        "Khởi động lại Server",
        "Xem Log (tray.log)",
        "Thoát",
    ):
        assert expected in labels, f"Missing tray menu item: {expected}"
    _log(f"[OK] Tray menu constructed: {labels}")

    ok1 = controller.start(wait_timeout=12.0)
    assert ok1 and controller.check_http_ready(), "Server failed initial start!"
    _log("[OK] ServerController.start() -> server.started=True & HTTP 200")

    ok2 = controller.restart()
    assert ok2 and controller.check_http_ready(), "Server failed restart!"
    _log("[OK] ServerController.restart() -> server.started=True & HTTP 200")

    controller.stop()
    time.sleep(0.3)
    assert not controller.is_running, "Server thread still alive after stop!"
    _log("[OK] ServerController.stop() clean shutdown")
    _log("=== tray_app.py --self-test PASSED ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="LAN Multi-Room Audio Sync Tray App")
    parser.add_argument("--no-open", action="store_true", help="Không tự mở trình duyệt khi khởi động")
    parser.add_argument("--self-test", action="store_true", help="Chạy tự kiểm thử rồi thoát")
    parser.add_argument("--port", type=int, default=8000, help="Cổng server (mặc định 8000)")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test(port=args.port)

    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        _log("Tray app already running; opening Dashboard.")
        if not args.no_open:
            webbrowser.open(f"http://127.0.0.1:{args.port}")
        return 0

    controller = ServerController(port=args.port)
    started = controller.start(wait_timeout=12.0)
    if started and not args.no_open:
        webbrowser.open(controller.dashboard_url)

    icon_ref: dict[str, pystray.Icon | None] = {"icon": None}
    stop_tip = threading.Event()
    icon = pystray.Icon(
        "LANAudioSync",
        create_tray_icon_image(running=started),
        f"{APP_TITLE} ({'Đang chạy' if started else 'Lỗi cổng ' + str(args.port)})",
        menu=_build_menu(controller, icon_ref),
    )
    icon_ref["icon"] = icon
    threading.Thread(
        target=_tooltip_updater_loop,
        args=(controller, icon_ref, stop_tip),
        daemon=True,
    ).start()
    def _on_tray_setup(ic: pystray.Icon) -> None:
        ic.visible = True
        if not started:
            try:
                ic.notify(
                    f"Không mở được cổng {args.port} (có thể đang bị ứng dụng khác chiếm). Nhấp chuột phải -> Xem Log.",
                    APP_TITLE,
                )
            except Exception:
                pass

    try:
        icon.run(setup=_on_tray_setup)
    finally:
        stop_tip.set()
        controller.stop()
        if sys.platform == "win32" and mutex:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
