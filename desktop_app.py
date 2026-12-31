"""Native Windows desktop application for Cloud Index Hub.

Features:
- Portable install-directory data & cache storage (DB, configs, logs, OpenList data, WebView2 cache)
- Automatic first-run OpenList initialization & silent embedded lifecycle
- System tray icon with right-click menu: 显示主界面 / 设置 / 退出
- Close button ('X') prompt: 最小化到托盘 vs 直接退出
- Supports `--auth-capture` subprocess dispatch when frozen with PyInstaller
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Dispatch isolated WebView2 auth-capture mode when invoked as frozen EXE subprocess
if "--auth-capture" in sys.argv:
    sys.argv = [arg for arg in sys.argv if arg != "--auth-capture"]
    from core.auth_capture import main as _auth_capture_main

    raise SystemExit(_auth_capture_main())

from core import config

APP_DIR: Path = config.APP_DIR
RESOURCE_DIR: Path = config.RESOURCE_DIR

# Force WebView2 cache & runtime data into the user's chosen installation directory
WEBVIEW_DATA_DIR: Path = APP_DIR / "data" / "desktop_webview"
WEBVIEW_DATA_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(WEBVIEW_DATA_DIR))


def _locate_openlist() -> tuple[Path, Path] | tuple[None, None]:
    candidates = [
        APP_DIR / "openlist" / "openlist.exe",
        APP_DIR.parent / "openlist" / "openlist.exe",
    ]
    for exe in candidates:
        if exe.exists():
            return exe.parent, exe
    return None, None


def _is_port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _wait_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _is_port_open(port):
            return True
        time.sleep(0.25)
    return False


def _bootstrap_install_dir(openlist_dir: Path | None, openlist_exe: Path | None) -> None:
    """Ensure writable data dirs, accounts.json, .env, and fresh OpenList admin exist in APP_DIR."""
    (APP_DIR / "data").mkdir(parents=True, exist_ok=True)
    (APP_DIR / "logs").mkdir(parents=True, exist_ok=True)

    accounts_path = APP_DIR / "accounts.json"
    if not accounts_path.exists():
        accounts_path.write_text("[]\n", encoding="utf-8")

    # Initialize embedded OpenList automatically on first launch in a fresh install directory
    if openlist_dir is not None and openlist_exe is not None:
        ol_data_db = openlist_dir / "data" / "data.db"
        ol_cfg_path = openlist_dir / "data" / "config.json"
        if not ol_data_db.exists():
            gen_pwd = secrets.token_urlsafe(12)
            env = os.environ.copy()
            env["OPENLIST_ADMIN_PASSWORD"] = gen_pwd
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                if os.name == "nt"
                else 0
            )
            try:
                subprocess.run(
                    [str(openlist_exe), "admin"],
                    cwd=str(openlist_dir),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    timeout=30,
                    check=False,
                )
            except Exception:
                pass

            if ol_cfg_path.exists():
                try:
                    cfg_data = json.loads(ol_cfg_path.read_text(encoding="utf-8"))
                    cfg_data.setdefault("scheme", {})["address"] = "127.0.0.1"
                    ol_cfg_path.write_text(
                        json.dumps(cfg_data, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass

            # Write matching gateway credentials into APP_DIR/.env automatically
            config.update_env_file(
                {
                    "ALIST_BASE_URL": "http://127.0.0.1:5244",
                    "ALIST_USERNAME": "admin",
                    "ALIST_PASSWORD": gen_pwd,
                },
                env_path=APP_DIR / ".env",
            )


def _start_embedded_openlist(
    openlist_dir: Path | None, openlist_exe: Path | None
) -> subprocess.Popen | None:
    if _is_port_open(5244):
        return None
    if openlist_dir is None or openlist_exe is None:
        return None

    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    )
    proc = subprocess.Popen(
        [str(openlist_exe), "server"],
        cwd=str(openlist_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    _wait_port(5244, timeout=15.0)
    return proc


def _start_embedded_backend():
    if _is_port_open(8000):
        return None, None, None

    # Reload .env in case first-run bootstrap just created it before importing server
    from dotenv import load_dotenv

    load_dotenv(APP_DIR / ".env", override=True)
    import uvicorn
    import server

    server.ALIST_BASE_URL = (
        os.getenv("ALIST_BASE_URL", server.ALIST_BASE_URL).strip().rstrip("/")
    )
    server.ALIST_USERNAME = os.getenv("ALIST_USERNAME", server.ALIST_USERNAME).strip()
    server.ALIST_PASSWORD = os.getenv("ALIST_PASSWORD", server.ALIST_PASSWORD).strip()
    server.ALIST_TOKEN = os.getenv("ALIST_TOKEN", server.ALIST_TOKEN).strip()
    server.ACCOUNTS_CONFIG = config.load_accounts_config(server.ACCOUNTS_FILE)

    env_manifest = os.getenv("UPDATE_MANIFEST_URL", "").strip()
    env_mirror = os.getenv("UPDATE_MIRROR_PREFIX", "").strip()
    env_auto = os.getenv("UPDATE_AUTO_CHECK", "1").strip().lower() not in ("0", "false", "no", "off")
    try:
        server._updater.configure(
            manifest_url=env_manifest or server._updater.manifest_url,
            mirror_prefix=env_mirror,
            auto_check=env_auto,
        )
    except ValueError:
        pass

    cfg = uvicorn.Config(
        server.app,
        host="127.0.0.1",
        port=8000,
        log_level="warning",
        access_log=False,
    )
    uv_server = uvicorn.Server(cfg)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()
    _wait_port(8000, timeout=15.0)
    return uv_server, thread, server


def launch_silent_installer(installer_path: Path, target_dir: Path | None = None) -> subprocess.Popen:
    """Spawn downloaded Inno Setup installer detached from current process tree."""
    install_dir = target_dir or APP_DIR
    cmd = [
        str(installer_path),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        f"/DIR={install_dir}",
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    return subprocess.Popen(
        cmd,
        cwd=str(installer_path.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def _load_tray_image():
    from PIL import Image, ImageDraw

    for candidate in (
        RESOURCE_DIR / "assets" / "app.png",
        RESOURCE_DIR / "assets" / "app.ico",
        APP_DIR / "assets" / "app.png",
        APP_DIR / "assets" / "app.ico",
    ):
        if candidate.exists():
            try:
                return Image.open(candidate).convert("RGBA")
            except Exception:
                pass

    # Fallback simple blue circle icon
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 60, 60], radius=14, fill=(37, 99, 235, 255))
    d.ellipse([18, 22, 46, 46], fill=(255, 255, 255, 255))
    return img


def _win32_fallback_close_prompt() -> str:
    """Fallback native Win32 Yes/No/Cancel dialog if web UI isn't loaded yet."""
    if os.name != "nt":
        return "quit"
    # MB_YESNOCANCEL (0x3) | MB_ICONQUESTION (0x20) | MB_SETFOREGROUND (0x10000)
    res = ctypes.windll.user32.MessageBoxW(
        0,
        "请选择关闭窗口后的操作：\n\n• 点击「是(Y)」：最小化到系统托盘\n• 点击「否(N)」：直接退出整个工具\n• 点击「取消」：返回主界面",
        "Cloud Index Hub — 关闭确认",
        0x00010023,
    )
    if res == 6:  # IDYES
        return "minimize"
    if res == 7:  # IDNO
        return "quit"
    return "cancel"


class DesktopController:
    """Bridges pywebview JS API, system tray menu, and graceful shutdown."""

    def __init__(self) -> None:
        self.window: Any = None
        self.tray_icon: Any = None
        self.force_quit: bool = False
        self._lock = threading.Lock()

    def show_main(self) -> None:
        win = self.window
        if win is None:
            return
        try:
            win.show()
        except Exception:
            pass
        try:
            win.restore()
        except Exception:
            pass

    def open_settings(self) -> None:
        self.show_main()
        win = self.window
        if win is not None:
            def _go() -> None:
                time.sleep(0.08)
                try:
                    win.evaluate_js("window.location.hash = '#settings';")
                except Exception:
                    pass

            threading.Thread(target=_go, daemon=True).start()

    def minimize_to_tray(self) -> None:
        win = self.window
        if win is not None:
            try:
                win.hide()
            except Exception:
                pass

    def quit_app(self) -> None:
        with self._lock:
            if self.force_quit:
                return
            self.force_quit = True
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        win = self.window
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def on_window_closing(self) -> bool:
        if self.force_quit:
            return True

        win = self.window
        if win is not None:
            # Never call evaluate_js synchronously inside WinForms FormClosing event;
            # dispatch asynchronously so WebView2 UI message pump never deadlocks.
            def _prompt_async() -> None:
                try:
                    shown = win.evaluate_js(
                        "Boolean(window.__hubShowClosePrompt && window.__hubShowClosePrompt())"
                    )
                    if shown:
                        return
                except Exception:
                    pass
                choice = _win32_fallback_close_prompt()
                if choice == "minimize":
                    self.minimize_to_tray()
                elif choice == "quit":
                    self.quit_app()

            threading.Thread(target=_prompt_async, daemon=True).start()
            return False

        return True


def _start_system_tray(controller: DesktopController):
    try:
        import pystray
    except ImportError:
        return None

    menu = pystray.Menu(
        pystray.MenuItem(
            "显示主界面",
            lambda _icon, _item: threading.Thread(
                target=controller.show_main, daemon=True
            ).start(),
            default=True,
        ),
        pystray.MenuItem(
            "设置",
            lambda _icon, _item: threading.Thread(
                target=controller.open_settings, daemon=True
            ).start(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "退出",
            lambda _icon, _item: threading.Thread(
                target=controller.quit_app, daemon=True
            ).start(),
        ),
    )
    icon = pystray.Icon(
        "CloudIndexHub",
        _load_tray_image(),
        "Cloud Index Hub — 多网盘资产索引中心",
        menu,
    )
    controller.tray_icon = icon
    t = threading.Thread(target=icon.run, daemon=True, name="system-tray")
    t.start()
    return icon


def main() -> int:
    try:
        import webview
    except ImportError:
        print("pywebview is not installed. Run: pip install pywebview", file=sys.stderr)
        return 1

    # Single-instance check via Win32 named mutex
    mutex_handle = None
    if os.name == "nt":
        mutex_handle = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Local\\CloudIndexHubDesktopMutex"
        )
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            ctypes.windll.user32.MessageBoxW(
                0,
                "Cloud Index Hub 已经在运行中。\n请在电脑右下角系统托盘图标上右键点击「显示主界面」。",
                "Cloud Index Hub",
                0x00000040,
            )
            return 0

    openlist_dir, openlist_exe = _locate_openlist()
    _bootstrap_install_dir(openlist_dir, openlist_exe)

    openlist_proc = _start_embedded_openlist(openlist_dir, openlist_exe)
    uv_server, _uv_thread, server_mod = _start_embedded_backend()

    controller = DesktopController()

    if server_mod is not None:
        def _handle_apply_update(installer_path: Path) -> None:
            def _run() -> None:
                try:
                    launch_silent_installer(installer_path, target_dir=APP_DIR)
                except Exception:
                    return
                controller.quit_app()

            threading.Thread(target=_run, daemon=True, name="apply-update").start()

        server_mod.register_apply_update_handler(_handle_apply_update)

    class _JsApi:
        def minimize_to_tray(self) -> bool:
            # Resolve JS Promise first, then hide window asynchronously to avoid WebView2 deadlock
            threading.Timer(0.05, controller.minimize_to_tray).start()
            return True

        def quit_app(self) -> bool:
            threading.Timer(0.05, controller.quit_app).start()
            return True

    window = webview.create_window(
        title="Cloud Index Hub — 多网盘资产索引中心",
        url="http://127.0.0.1:8000",
        width=1360,
        height=860,
        min_size=(1024, 660),
        resizable=True,
        js_api=_JsApi(),
    )
    controller.window = window
    window.events.closing += controller.on_window_closing

    tray = _start_system_tray(controller)

    icon_path = RESOURCE_DIR / "assets" / "app.ico"
    start_kwargs: dict[str, Any] = {
        "gui": "edgechromium",
        "private_mode": False,
        "storage_path": str(WEBVIEW_DATA_DIR),
    }
    if icon_path.exists():
        start_kwargs["icon"] = str(icon_path)

    try:
        webview.start(**start_kwargs)
    finally:
        controller.force_quit = True
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        if uv_server is not None:
            uv_server.should_exit = True
        if openlist_proc is not None and openlist_proc.poll() is None:
            try:
                openlist_proc.terminate()
                openlist_proc.wait(timeout=5)
            except Exception:
                try:
                    openlist_proc.kill()
                except Exception:
                    pass
        if mutex_handle is not None and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
