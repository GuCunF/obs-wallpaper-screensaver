# -*- coding: utf-8 -*-
"""OBS 壁纸屏保 v0.3.1

在 Wallpaper Engine 的独立无边框窗口里播放壁纸，窗口标题固定，
供 OBS 的“窗口采集”稳定捕获；通过 OBS WebSocket 查询源是否在活动，
仅用来显示状态。只要 OBS 在运行，就让壁纸窗口保持打开（不管源有没有
在用它），这样第一次配置时 OBS 的窗口下拉列表里一定能选到它。
另有两种启动方式：手动 --run 和联动 --linked。两者看到 OBS 退出后都先
收起壁纸窗口，再保留 10 分钟（每秒检查一次），期间 OBS 回来就继续；
满 10 分钟仍未回来才自动收尾结束。手动方式若启动时 OBS 还没开，会一直
等到它出现（或手动退出）。守护运行期间在系统右下角
通知区域显示托盘图标，左键或右键点它即可选择退出（不会关闭 OBS）。
用同目录的 obs_link.py 或打包版 EXE 一键关联。
仅使用 Python 标准库；v0.3.0 起也可直接运行 PyInstaller 打出的独立 EXE。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional

APP_NAME = "OBS壁纸屏保"
APP_VERSION = "0.3.1"


def _app_base_dir() -> Path:
    """程序数据所在目录：源码运行看脚本位置，独立 EXE 看 EXE 所在目录。

    PyInstaller 单文件版运行时会把内部模块解压到临时目录（__file__ 指向那里）。
    config.json、日志和壁纸回执必须始终放在 EXE 旁边，而不是每次启动都变的临时目录。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _app_base_dir()
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "logs"
GUARDIAN_MUTEX_NAME = r"Local\OBSWallpaperScreensaver_Guardian"
SWITCH_STATUS_NAME = "wallpaper_switch_status.json"
PICKER_WAIT_SECONDS = 45.0
# 两种守护模式通用：OBS 真正运行过之后又关闭，壁纸窗口先收起；守护和托盘图标再保留
# 10 分钟。这期间改为每秒检查一次 OBS 进程，OBS 回来就继续守护并重新开窗；
# 连续关闭满 10 分钟仍未回来，守护就自动退出，托盘图标一起收起。
LINKED_STOP_GRACE_SECONDS = 600.0
LINKED_ABSENT_POLL_SECONDS = 1.0

DEFAULT_CONFIG = {
    "config_version": 1,
    "wallpaper": "",
    # 每换一次壁纸就加 1。后台守护轮询这个数字，发现变了就即时换窗，OBS 不用改设置。
    "wallpaper_generation": 0,
    "width": 1920,
    "height": 1080,
    # 注意：经实测，Wallpaper Engine 的命令行传中文标题会变成乱码（窗口标题变成 U+FFFD），
    # 所以壁纸窗口标题固定用纯英文；OBS 里的“源名称”仍然可以叫“屏保”。
    "window_title": "OBSWallpaper-Screensaver",
    "obs_source_name": "屏保",
    "poll_interval": 0.5,
    "obs_host": "127.0.0.1",
    "obs_port": 0,
    "obs_password": "",
    "we_path": "",
    "obs_path": "",
}

WE_PROCESS_NAMES = ("wallpaper64.exe", "wallpaper32.exe")
OBS_PROCESS_NAMES = ("obs64.exe", "obs32.exe")

log = logging.getLogger("obs_wp")


class ConfigError(Exception):
    pass


class WallpaperError(Exception):
    pass


# ---------------------------------------------------------------------------
# 输出与日志
# ---------------------------------------------------------------------------

def say(*args: Any) -> None:
    # pythonw.exe 下没有控制台，sys.stdout 可能为 None；这时安静跳过，不影响文件日志。
    if sys.stdout is None:
        return
    try:
        print(*args, flush=True)
    except (OSError, ValueError):
        pass


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    try:
        handler = RotatingFileHandler(
            LOG_DIR / "运行日志.log", maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        log.addHandler(handler)
    except OSError:
        log.addHandler(logging.NullHandler())
    log.propagate = False


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def default_config() -> dict[str, Any]:
    return dict(DEFAULT_CONFIG)


def parse_resolution(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{3,5})\s*[xX×*]\s*(\d{3,5})\s*", str(text))
    if not m:
        raise ValueError("分辨率格式应是 宽x高，例如 1920x1080")
    width, height = int(m.group(1)), int(m.group(2))
    if not (320 <= width <= 7680 and 180 <= height <= 4320):
        raise ValueError("分辨率超出支持范围（宽 320–7680，高 180–4320）")
    return width, height


def is_valid_window_title(text: str) -> bool:
    """壁纸窗口标题只允许可打印 ASCII（不含冒号）。

    原因有两个：
    1. 实测 Wallpaper Engine 的命令行收到中文标题会变成乱码，程序就找不到窗口；
    2. OBS 窗口采集内部用冒号分隔“窗口标题:窗口类名:程序名”，标题里有冒号会认错。
    """
    if not (1 <= len(text) <= 80):
        return False
    if any(not (0x20 <= ord(ch) <= 0x7E) or ch == ":" for ch in text):
        return False
    return text == text.strip()


def normalize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = default_config()
    for key in out:
        if key in cfg:
            out[key] = cfg[key]
    out["wallpaper"] = str(out.get("wallpaper") or "").strip()
    try:
        generation = int(out.get("wallpaper_generation", 0) or 0)
    except (ValueError, TypeError):
        generation = 0
    out["wallpaper_generation"] = max(0, generation)
    try:
        width, height = parse_resolution(f"{out['width']}x{out['height']}")
    except (ValueError, TypeError):
        width, height = 1920, 1080
    out["width"], out["height"] = width, height
    for key, fallback in (("obs_source_name", "屏保"), ("obs_host", "127.0.0.1")):
        value = str(out.get(key) or "").strip()
        out[key] = value or fallback
    title = str(out.get("window_title") or "").strip()
    if not is_valid_window_title(title):
        title = DEFAULT_CONFIG["window_title"]
    out["window_title"] = title
    try:
        out["poll_interval"] = min(5.0, max(0.2, float(out.get("poll_interval", 0.5))))
    except (ValueError, TypeError):
        out["poll_interval"] = 0.5
    try:
        port = int(out.get("obs_port", 0) or 0)
    except (ValueError, TypeError):
        port = 0
    out["obs_port"] = port if 0 <= port <= 65535 else 0
    out["obs_password"] = str(out.get("obs_password") or "")
    out["we_path"] = str(out.get("we_path") or "").strip()
    out["obs_path"] = str(out.get("obs_path") or "").strip()
    return out


def load_config(path: Optional[Path] = None) -> dict[str, Any]:
    path = Path(path) if path else CONFIG_PATH
    if not path.exists():
        cfg = default_config()
        save_config(cfg, path)
        return cfg
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(
            f"配置文件读不出来：{path}\n原因：{exc}\n可以把这个 config.json 改名或删除，再重新运行程序让程序生成新的。"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件格式不对（应该是一个 JSON 对象）：{path}")
    return normalize_config(data)


def save_config(cfg: dict[str, Any], path: Optional[Path] = None) -> None:
    path = Path(path) if path else CONFIG_PATH
    cfg = normalize_config(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def switch_status_path(config_path: Optional[Path] = None) -> Path:
    path = Path(config_path) if config_path else CONFIG_PATH
    return path.parent / SWITCH_STATUS_NAME


def write_switch_status(
    generation: int, status: str, wallpaper: str, message: str, config_path: Optional[Path] = None
) -> None:
    """给“换壁纸”小窗口留一张回执，让它在切换完成或回退后如实告诉用户结果。"""
    path = switch_status_path(config_path)
    payload = {
        "generation": int(generation),
        "status": str(status),
        "wallpaper": str(wallpaper or ""),
        "message": str(message or ""),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("写换壁纸回执失败：%s", exc)


def read_switch_status(config_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    path = switch_status_path(config_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def same_wallpaper_path(a: str, b: str) -> bool:
    a, b = str(a or "").strip(), str(b or "").strip()
    if not a or not b:
        return False
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except (OSError, ValueError):
        return a.casefold() == b.casefold()


def request_wallpaper_change(
    cfg: dict[str, Any], wallpaper: str, config_path: Optional[Path] = None
) -> int:
    """保存新壁纸并递增“换壁纸代数”。正在运行的守护看到代数变化就会即时切换。"""
    normalized = normalize_config(cfg)
    normalized["wallpaper"] = str(wallpaper or "").strip()
    normalized["wallpaper_generation"] = int(normalized["wallpaper_generation"]) + 1
    save_config(normalized, config_path)
    cfg.clear()
    cfg.update(normalized)
    return int(cfg["wallpaper_generation"])


# ---------------------------------------------------------------------------
# Win32 基础封装
# ---------------------------------------------------------------------------
IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:  # 方便在非 Windows 上做纯逻辑测试
    user32 = None
    kernel32 = None

_EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM) if IS_WINDOWS else object
WNDENUMPROC = _EnumWindowsProc


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


if IS_WINDOWS:
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wt.BOOL
    kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    kernel32.GetLogicalDrives.argtypes = []
    kernel32.GetLogicalDrives.restype = wt.DWORD
    kernel32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wt.UINT

    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
    ]
    user32.SetWindowPos.restype = wt.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL


def enable_dpi_awareness() -> None:
    """让本程序看到的窗口坐标和尺寸都是真实物理像素，避免系统缩放 150% 时改错大小。"""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_guardian_mutex(name: str = GUARDIAN_MUTEX_NAME) -> Optional[int]:
    """同一 Windows 登录会话里只允许一个守护在跑。

    返回句柄（整数）；如果已经有一个实例持有同名互斥量则返回 None。
    非 Windows 环境或 API 不可用时返回 0（不加锁，继续运行）。
    """
    if not IS_WINDOWS:
        return 0
    try:
        create = kernel32.CreateMutexW
        create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        create.restype = ctypes.c_void_p
        handle = create(None, 0, name)
        if not handle:
            return 0
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            close = kernel32.CloseHandle
            close.argtypes = [ctypes.c_void_p]
            close.restype = ctypes.c_int
            close(handle)
            return None
        return int(handle)
    except Exception:
        return 0


def release_guardian_mutex(handle: int) -> None:
    if not IS_WINDOWS or not handle:
        return
    try:
        close = kernel32.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        close.restype = ctypes.c_int
        close(ctypes.c_void_p(handle))
    except Exception:
        pass


def guardian_is_running(name: str = GUARDIAN_MUTEX_NAME) -> bool:
    """只查看“有没有守护在跑”，不抢占也不创建互斥量。"""
    if not IS_WINDOWS:
        return False
    try:
        open_mutex = kernel32.OpenMutexW
        open_mutex.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        open_mutex.restype = ctypes.c_void_p
        handle = open_mutex(0x00100000, 0, name)  # SYNCHRONIZE
        if not handle:
            return False
        close = kernel32.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        close.restype = ctypes.c_int
        close(handle)
        return True
    except Exception:
        return False


@dataclass
class ProcInfo:
    pid: int
    name: str
    parent: int


def get_process_snapshot() -> list[ProcInfo]:
    if not IS_WINDOWS:
        return []
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    rows: list[ProcInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            rows.append(ProcInfo(int(entry.th32ProcessID), entry.szExeFile.lower(), int(entry.th32ParentProcessID)))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return rows


def process_exe_path(pid: int) -> Optional[Path]:
    if not IS_WINDOWS:
        return None
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(2048)
        size = wt.DWORD(len(buf))
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        return Path(buf.value) if ok else None
    finally:
        kernel32.CloseHandle(handle)


def get_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


@dataclass
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    cls: str
    rect: tuple[int, int, int, int]
    visible: bool
    iconic: bool
    style: int
    exstyle: int

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]


def enum_top_windows(pids: Optional[set[int]] = None) -> list[WindowInfo]:
    if not IS_WINDOWS:
        return []
    rows: list[WindowInfo] = []

    @WNDENUMPROC
    def callback(hwnd: int, lparam: int) -> bool:
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pids is not None and int(pid.value) not in pids:
            return True
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        rows.append(WindowInfo(
            hwnd=int(hwnd),
            pid=int(pid.value),
            title=get_window_text(hwnd),
            cls=get_window_class(hwnd),
            rect=(rect.left, rect.top, rect.right, rect.bottom),
            visible=bool(user32.IsWindowVisible(hwnd)),
            iconic=bool(user32.IsIconic(hwnd)),
            style=int(user32.GetWindowLongPtrW(hwnd, -16)) & 0xFFFFFFFF,
            exstyle=int(user32.GetWindowLongPtrW(hwnd, -20)) & 0xFFFFFFFF,
        ))
        return True

    user32.EnumWindows(callback, 0)
    return rows


def get_client_size(hwnd: int) -> tuple[int, int]:
    rect = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return 0, 0
    return int(rect.right - rect.left), int(rect.bottom - rect.top)


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """返回整个虚拟桌面（所有显示器）的 left, top, width, height（物理像素）。"""
    if not IS_WINDOWS:
        return 0, 0, 1920, 1080
    left = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    top = user32.GetSystemMetrics(77)    # SM_YVIRTUALSCREEN
    width = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    height = user32.GetSystemMetrics(79) # SM_CYVIRTUALSCREEN
    if width <= 0 or height <= 0:
        left, top = 0, 0
        width, height = user32.GetSystemMetrics(0) or 1920, user32.GetSystemMetrics(1) or 1080
    return int(left), int(top), int(width), int(height)


# ---------------------------------------------------------------------------
# 查找软件、壁纸、OBS 配置
# ---------------------------------------------------------------------------

def _existing_drive_roots() -> list[str]:
    if not IS_WINDOWS:
        return []
    mask = kernel32.GetLogicalDrives()
    roots: list[str] = []
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(ord('A') + i)}:\\"
        # 只看本地固定盘，避免为了找 Steam 去碰已断开的网络盘/云盘挂载（比如 Z:）
        if kernel32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
            roots.append(root)
    return roots


def _read_vdf_paths(path: Path) -> list[Path]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    result: list[Path] = []
    for match in re.finditer(r'"path"\s+"([^"]+)"', text, flags=re.IGNORECASE):
        raw = match.group(1).replace("\\\\", "\\")
        try:
            result.append(Path(raw))
        except (OSError, ValueError):
            pass
    return result


def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            value, _ = winreg.QueryValueEx(key, "SteamPath")
            if value:
                roots.append(Path(str(value).replace("/", "\\")))
    except Exception:
        pass
    for drive in _existing_drive_roots():
        for rel in (
            r"Program Files (x86)\Steam",
            r"Program Files\Steam",
            r"Steam",
            r"SteamLibrary",
            r"Games\SteamLibrary",
        ):
            roots.append(Path(drive) / rel)
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root).rstrip("\\/").lower()
        if key not in seen and root.exists():
            seen.add(key)
            unique.append(root)
    return unique


def _is_we_dir(path: Path) -> bool:
    return (path / "wallpaper64.exe").is_file() or (path / "wallpaper32.exe").is_file()


def _we_info_from_dir(directory: Path) -> Optional[dict[str, Any]]:
    directory = directory.resolve()
    if not _is_we_dir(directory):
        return None
    exe = directory / "wallpaper64.exe"
    if not exe.is_file():
        exe = directory / "wallpaper32.exe"
    return {"dir": str(directory), "control_exe": str(exe)}


def discover_we(explicit: str = "") -> Optional[dict[str, Any]]:
    candidates: list[Path] = []

    def add(candidate: Path) -> None:
        candidates.append(candidate)

    if explicit:
        p = Path(explicit.strip('"'))
        add(p.parent if p.is_file() else p)
    # 1) 已经在运行的 Wallpaper Engine：直接取进程所在目录
    for proc in get_process_snapshot():
        if proc.name in WE_PROCESS_NAMES:
            exe = process_exe_path(proc.pid)
            if exe:
                add(exe.parent)
    # 2) 常见 Steam 库位置
    steam_roots = _steam_roots()
    for root in steam_roots:
        add(root / "steamapps" / "common" / "wallpaper_engine")
        libs = _read_vdf_paths(root / "steamapps" / "libraryfolders.vdf")
        for lib in libs:
            add(lib / "steamapps" / "common" / "wallpaper_engine")
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        info = _we_info_from_dir(candidate)
        if info:
            return info
    return None


def discover_obs(explicit: str = "") -> Optional[str]:
    candidates: list[Path] = []

    def add_exe(path: Path) -> None:
        candidates.append(path)

    def add_root(root: Path) -> None:
        add_exe(root / "bin" / "64bit" / "obs64.exe")
        add_exe(root / "bin" / "32bit" / "obs32.exe")
        add_exe(root)

    if explicit:
        p = Path(explicit.strip('"'))
        add_root(p.parent if p.is_file() else p)
    for proc in get_process_snapshot():
        if proc.name in OBS_PROCESS_NAMES:
            exe = process_exe_path(proc.pid)
            if exe:
                add_exe(exe)
    for drive in _existing_drive_roots():
        for rel in (r"Program Files (x86)\obs-studio", r"Program Files\obs-studio", r"obs-studio"):
            add_root(Path(drive) / rel)
    seen: set[str] = set()
    for exe in candidates:
        key = str(exe).lower()
        if key in seen:
            continue
        seen.add(key)
        if exe.is_file():
            return str(exe)
    return None


@dataclass
class WallpaperEntry:
    project: str
    title: str
    wtype: str
    file: str
    origin: str
    launch_file: str

    @property
    def type_label(self) -> str:
        return {"scene": "场景", "web": "网页", "video": "视频"}.get(self.wtype, "其他")


def _resolve_launch_file(project: Path, data: Optional[dict[str, Any]] = None) -> tuple[str, str, str]:
    """返回 (标题, 类型, 传给 openWallpaper 的启动文件)。"""
    if data is None:
        try:
            data = json.loads(project.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    title = str(data.get("title") or project.stem).strip() or project.stem
    wtype = str(data.get("type") or "").strip().lower()
    file_field = str(data.get("file") or "").strip()
    launch = project
    if wtype == "web":
        candidate = project.parent / (file_field or "index.html")
        if candidate.is_file():
            launch = candidate
    elif wtype == "video":
        candidate = project.parent / file_field if file_field else None
        if candidate is not None and candidate.is_file():
            launch = candidate
    return title, wtype, str(launch)


def discover_wallpapers(we_dir: Path) -> list[WallpaperEntry]:
    projects: list[tuple[Path, str]] = []
    local_projects = we_dir / "projects"
    if local_projects.is_dir():
        for project in local_projects.rglob("project.json"):
            parts = {part.lower() for part in project.parts}
            if "templates" in parts:
                continue
            origin = "我的" if "myprojects" in parts else "内置"
            projects.append((project, origin))
    steamapps = we_dir.parent.parent
    workshop_roots: list[Path] = [steamapps / "workshop" / "content" / "431960"]
    for root in _steam_roots():
        for lib in _read_vdf_paths(root / "steamapps" / "libraryfolders.vdf"):
            workshop_roots.append(lib / "steamapps" / "workshop" / "content" / "431960")
    seen_roots: set[str] = set()
    for workshop in workshop_roots:
        key = str(workshop).lower()
        if key in seen_roots or not workshop.is_dir():
            continue
        seen_roots.add(key)
        for child in workshop.iterdir():
            project = child / "project.json"
            if project.is_file():
                projects.append((project, "创意工坊"))

    entries: list[WallpaperEntry] = []
    seen_projects: set[str] = set()
    for project, origin in projects:
        key = str(project.resolve()).lower()
        if key in seen_projects:
            continue
        seen_projects.add(key)
        try:
            data = json.loads(project.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            log.warning("跳过读不了的壁纸项目 %s：%s", project, exc)
            continue
        if not isinstance(data, dict):
            continue
        wtype_raw = str(data.get("type") or "").strip().lower()
        if wtype_raw in ("application", "system"):
            continue
        title, wtype, launch = _resolve_launch_file(project, data)
        if not title:
            continue
        entries.append(WallpaperEntry(
            project=str(project), title=title, wtype=wtype,
            file=str(data.get("file") or ""), origin=origin, launch_file=launch,
        ))
    entries.sort(key=lambda e: (e.title.casefold(), e.origin, e.project))
    return entries


def describe_wallpaper(path_text: str) -> dict[str, str]:
    if not str(path_text or "").strip():
        raise WallpaperError("还没有选择壁纸")
    path = Path(path_text)
    if not path.is_file():
        raise WallpaperError(f"找不到壁纸文件：{path}")
    if path.name.lower() == "project.json":
        title, wtype, launch = _resolve_launch_file(path)
    else:
        title, wtype, launch = path.stem, "自定义", str(path)
    if not Path(launch).is_file():
        raise WallpaperError(f"壁纸启动文件不存在：{launch}")
    return {"title": title, "type": wtype, "launch_file": launch, "project": str(path)}


def read_we_fps(we_dir: Optional[Path]) -> Optional[float]:
    if not we_dir:
        return None
    try:
        data = json.loads((we_dir / "config.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for value in data.values():
        if isinstance(value, dict):
            try:
                fps = value["general"]["user"]["fps"]
            except (KeyError, TypeError):
                continue
            if isinstance(fps, (int, float)):
                return float(fps)
    return None


def obs_ws_config_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"


def read_obs_ws_file() -> Optional[dict[str, Any]]:
    path = obs_ws_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def resolve_ws_settings(cfg: dict[str, Any]) -> tuple[str, int, str]:
    """返回 (host, port, password)。端口或密码留空时自动读取 OBS 自己的 WebSocket 配置。"""
    data = read_obs_ws_file() or {}
    host = str(cfg.get("obs_host") or "127.0.0.1")
    port = int(cfg.get("obs_port") or 0)
    if port <= 0:
        try:
            port = int(data.get("server_port") or 4455)
        except (TypeError, ValueError):
            port = 4455
    password = str(cfg.get("obs_password") or "")
    if not password:
        password = str(data.get("server_password") or "")
    return host, port, password


# ---------------------------------------------------------------------------
# 极简 OBS WebSocket 客户端（RFC 6455 + obs-websocket v5）
# ---------------------------------------------------------------------------

class ObsError(Exception):
    pass


class ObsConnectionError(ObsError):
    pass


class ObsTimeoutError(ObsConnectionError):
    pass


class ObsConnectionClosed(ObsConnectionError):
    def __init__(self, code: Optional[int], reason: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"OBS 关闭了 WebSocket 连接（代码 {code}：{reason or '无说明'}）")


class ObsAuthError(ObsError):
    pass


class ObsRequestError(ObsError):
    def __init__(self, code: Any, comment: str, request_type: str = ""):
        self.code = code
        self.comment = comment
        self.request_type = request_type
        text = comment or "OBS 没有说明原因"
        if code not in (None, 100):  # 100 只是“调用成功”的通用状态码
            text = f"{text}（代码 {code}）"
        super().__init__(text)


class ObsClient:
    """只实现本程序用到的功能：握手、密码认证、发一个请求并读回结果。"""

    def __init__(self, host: str, port: int, password: str = "", timeout: float = 1.2):
        self.host = host
        self.port = int(port)
        self.password = password or ""
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self._buf = b""

    def _close_socket(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            if self.sock is None:
                raise ObsConnectionError("还没有连上 OBS")
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as exc:
                raise ObsTimeoutError("等待 OBS 回话超时") from exc
            except OSError as exc:
                raise ObsConnectionError(f"和 OBS 的连接出错了：{exc}") from exc
            if not chunk:
                raise ObsConnectionError("OBS 关闭了连接")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        if self.sock is None:
            raise ObsConnectionError("还没有连上 OBS")
        first = 0x80 | (opcode & 0x0F)
        length = len(payload)
        mask_bit = 0x80
        if length < 126:
            header = bytes([first, mask_bit | length])
        elif length < 65536:
            header = bytes([first, mask_bit | 126]) + struct.pack("!H", length)
        else:
            header = bytes([first, mask_bit | 127]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self.sock.sendall(header + mask + masked)
        except OSError as exc:
            raise ObsConnectionError(f"给 OBS 发消息失败：{exc}") from exc

    def _send_json(self, message: dict[str, Any]) -> None:
        self._send_frame(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 1)

    def _recv_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > 16 * 1024 * 1024:
            raise ObsConnectionError("OBS 发来的消息长度异常")
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _recv_message(self) -> dict[str, Any]:
        fragments = bytearray()
        text_opcode = False
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 9:  # ping
                self._send_frame(payload, 10)
                continue
            if opcode == 10:  # pong
                continue
            if opcode == 8:  # close
                code: Optional[int] = None
                reason = ""
                if len(payload) >= 2:
                    code = struct.unpack("!H", payload[:2])[0]
                    reason = payload[2:].decode("utf-8", errors="replace")
                raise ObsConnectionClosed(code, reason)
            if opcode == 1:
                fragments = bytearray(payload)
                text_opcode = True
            elif opcode == 0 and text_opcode:
                fragments.extend(payload)
            elif opcode == 0 and not text_opcode:
                raise ObsConnectionError("OBS 发来的消息顺序不对")
            else:
                continue
            if fin:
                try:
                    return json.loads(fragments.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise ObsConnectionError("OBS 发来的消息不是合法 JSON") from exc

    def connect(self) -> None:
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.sock.settimeout(self.timeout)
        except OSError as exc:
            self._close_socket()
            raise ObsConnectionError(f"连不上 OBS WebSocket（{self.host}:{self.port}）：{exc}") from exc
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET / HTTP/1.1\r\n"
                f"Host: {self.host}:{self.port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            try:
                self.sock.sendall(request.encode("ascii"))
            except OSError as exc:
                raise ObsConnectionError(f"给 OBS 发握手消息失败：{exc}") from exc
            header = b""
            while b"\r\n\r\n" not in header:
                if len(header) > 16384:
                    raise ObsConnectionError("OBS 的握手回复异常")
                try:
                    chunk = self.sock.recv(4096)
                except socket.timeout as exc:
                    raise ObsTimeoutError("等待 OBS 握手回复超时") from exc
                except OSError as exc:
                    raise ObsConnectionError(f"读取 OBS 握手回复失败：{exc}") from exc
                if not chunk:
                    raise ObsConnectionError("OBS 在握手时关闭了连接")
                header += chunk
            head, self._buf = header.split(b"\r\n\r\n", 1)
            status_line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            if " 101 " not in f"{status_line} ":
                raise ObsConnectionError(f"OBS WebSocket 没有接受连接：{status_line}")

            hello = self._recv_message()
            if hello.get("op") != 0:
                raise ObsConnectionError("OBS 没有按 WebSocket 协议发送 Hello")
            hello_data = hello.get("d") or {}
            identify: dict[str, Any] = {"rpcVersion": 1, "eventSubscriptions": 0}
            auth = hello_data.get("authentication")
            if isinstance(auth, dict):
                if not self.password:
                    raise ObsAuthError(
                        "OBS 要求 WebSocket 密码，但没拿到密码。请确认 OBS 已在“工具 → WebSocket 服务器设置”启用服务，"
                        "或检查 config.json 里的 obs_password。"
                    )
                salt = str(auth.get("salt") or "")
                challenge = str(auth.get("challenge") or "")
                secret = base64.b64encode(hashlib.sha256((self.password + salt).encode("utf-8")).digest()).decode("ascii")
                proof = base64.b64encode(hashlib.sha256((secret + challenge).encode("utf-8")).digest()).decode("ascii")
                identify["authentication"] = proof
            self._send_json({"op": 1, "d": identify})
            while True:
                try:
                    reply = self._recv_message()
                except ObsConnectionClosed as exc:
                    if exc.code in (4009, 4008, 4003):
                        raise ObsAuthError("OBS WebSocket 认证没通过（密码不对，或 OBS 端拒绝登录）") from exc
                    raise
                op = reply.get("op")
                if op == 2:
                    return
                if op == 7:
                    status = (reply.get("d") or {}).get("requestStatus") or {}
                    raise ObsAuthError(f"OBS 拒绝了识别请求：{status.get('comment') or status}")
                if op == 0:
                    raise ObsConnectionError("OBS 要求重新握手")
        except ObsError:
            self._close_socket()
            raise
        except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
            self._close_socket()
            raise ObsConnectionError(f"连接 OBS WebSocket 失败：{exc}") from exc

    def request(self, request_type: str, request_data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        self._send_json({
            "op": 6,
            "d": {"requestType": request_type, "requestId": request_id, "requestData": request_data or {}},
        })
        while True:
            message = self._recv_message()
            if message.get("op") != 7:
                continue  # 不订阅事件；万一收到事件或别的消息就跳过
            data = message.get("d") or {}
            if data.get("requestId") != request_id:
                continue
            status = data.get("requestStatus") or {}
            if not status.get("result"):
                raise ObsRequestError(status.get("code"), str(status.get("comment") or ""), request_type)
            return data.get("responseData") or {}

    def get_source_active(self, source_name: str) -> tuple[bool, dict[str, Any]]:
        """返回 (OBS 是否在显示/使用这个源, OBS 原始返回值)。"""
        response = self.request("GetSourceActive", {"sourceName": source_name})
        active = bool(response.get("videoActive")) or bool(response.get("videoShowing"))
        return active, response

    def close(self) -> None:
        if self.sock is not None:
            try:
                self._send_frame(struct.pack("!H", 1000), 8)
            except ObsError:
                pass
            self._close_socket()


WGC_CAPTURE_METHOD = 2  # OBS 窗口采集：0=自动，1=BitBlt，2=WGC（Windows Graphics Capture）


def ensure_wgc_capture(ws: ObsClient, source: str) -> tuple[bool, str]:
    """把 OBS 的窗口采集源切换为 WGC 捕获，返回 (是否做了修改, 源类型)。

    OBS 的“自动”方式对 Wallpaper Engine 的窗口会选成老式 BitBlt，抓屏幕外的窗口只会得到黑屏；
    WGC 才能抓到屏幕外由 GPU 绘制的画面。不是窗口采集类型的源不动；已经是 WGC 的不重复设置。
    """
    info = ws.request("GetInputSettings", {"inputName": source})
    kind = str(info.get("inputKind") or "")
    settings = info.get("inputSettings") or {}
    if kind != "window_capture":
        return False, kind
    if settings.get("method") == WGC_CAPTURE_METHOD:
        return False, kind
    ws.request("SetInputSettings", {
        "inputName": source,
        "inputSettings": {"method": WGC_CAPTURE_METHOD},
        "overlay": True,
    })
    return True, kind


# ---------------------------------------------------------------------------
# Wallpaper Engine 窗口控制
# ---------------------------------------------------------------------------
GWL_EXSTYLE = -20
GWL_HWNDPARENT = -8
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
WS_CHILD = 0x40000000
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SW_SHOWNOACTIVATE = 4


def window_title_notice(title: str, exe_name: str) -> list[str]:
    """壁纸窗口打开并就绪后，醒目提示 OBS 里要选的窗口标题。"""
    return [
        "",
        "=" * 60,
        "[提示] 壁纸窗口已打开并就绪。",
        f"窗口标题：{title}",
        "OBS 窗口采集的“窗口”下拉列表里，请选择：",
        f"  [{exe_name}]: {title}",
        "（壁纸窗口在屏幕外，桌面上看不到属于正常。）",
        "（OBS 暂时没用它时，窗口也会留在后台，不显示画面是正常的。）",
        "=" * 60,
        "",
    ]


def obs_listable_exstyle(exstyle: int) -> int:
    """返回能被 OBS 窗口下拉列表列出、又不会抢焦点的扩展样式。

    OBS 33.0.3 的窗口枚举会直接跳过带 WS_EX_TOOLWINDOW 的窗口，所以这里必须去掉它；
    去掉后为了不让屏幕外的窗口占任务栏，程序会把窗口挂到 WE 自己隐藏的托盘窗口名下。
    """
    return (exstyle | WS_EX_NOACTIVATE) & ~WS_EX_TOOLWINDOW & ~WS_EX_APPWINDOW


class WallpaperController:
    def __init__(self, we: dict[str, Any], cfg: dict[str, Any], out: Callable[..., None] = say):
        self.we = we
        self.cfg = cfg
        self.out = out
        self.exe = Path(we["control_exe"])
        self.title = str(cfg["window_title"])
        self.source_name = str(cfg["obs_source_name"])
        self.width = int(cfg["width"])
        self.height = int(cfg["height"])
        self.target_rect: Optional[tuple[int, int, int, int]] = None

    def _we_pids(self) -> list[int]:
        return [p.pid for p in get_process_snapshot() if p.name in WE_PROCESS_NAMES]

    def window(self) -> Optional[WindowInfo]:
        pids = set(self._we_pids())
        if not pids:
            return None
        matches = [w for w in enum_top_windows(pids) if w.title == self.title]
        if not matches:
            return None
        matches.sort(key=lambda w: (w.cls != "WPEOverlappedWallpaper", not w.visible))
        return matches[0]

    def window_exists(self) -> bool:
        return self.window() is not None

    def _control(self, *args: Any, timeout: float = 15.0) -> bool:
        """调用 wallpaper64.exe 的控制命令。用 DEVNULL 防止子进程继承管道导致卡死。"""
        flags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW
        try:
            cp = subprocess.run(
                [str(self.exe), *[str(a) for a in args]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, creationflags=flags,
            )
        except subprocess.TimeoutExpired:
            log.warning("Wallpaper Engine 控制命令超时：%s", args[:2])
            return False
        except OSError as exc:
            log.warning("Wallpaper Engine 控制命令启动失败：%s", exc)
            return False
        if cp.returncode != 0:
            log.warning("Wallpaper Engine 控制命令返回 %s：%s", cp.returncode, args[:2])
        return cp.returncode == 0

    def _wait_for_window(self, timeout: float) -> Optional[WindowInfo]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            win = self.window()
            if win is not None:
                return win
            time.sleep(0.05)
        return self.window()

    def _wait_gone(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.window_exists():
                return True
            time.sleep(0.08)
        return not self.window_exists()

    def _target_position(self) -> tuple[int, int]:
        left, top, _sw, _sh = virtual_screen_rect()
        # 放到所有显示器左边之外，整扇窗都不可见；位置要留出整扇窗加一点余量
        return left - self.width - 120, top + 40

    def _find_owner_window(self) -> int:
        """找 Wallpaper Engine 隐藏的托盘窗口，作为壁纸窗口的“主人”。"""
        pids = set(self._we_pids())
        if not pids:
            return 0
        rows = enum_top_windows(pids)
        for cls in ("WPETrayWindow", "WPEEventWindow"):
            for w in rows:
                if w.cls == cls and not w.visible and not (w.style & WS_CHILD):
                    return w.hwnd
        return 0

    def _current_owner(self, hwnd: int) -> int:
        return int(user32.GetWindowLongPtrW(hwnd, GWL_HWNDPARENT)) & (2**64 - 1)

    def _apply_style(self, hwnd: int) -> None:
        """让 OBS 的下拉列表能列出窗口，同时不抢焦点、不占任务栏和 Alt+Tab。

        实测 OBS 33.0.3 枚举窗口时会把 WS_EX_TOOLWINDOW（工具窗口）整个跳过，
        因此不能再用它来隐藏任务栏；改用“归到一个隐藏的窗口名下”的办法：
        有主人的窗口不会出现在任务栏和 Alt+Tab 里，但 OBS 仍然能枚举到。
        """
        # 先挂到 WE 隐藏的托盘窗口名下，再去掉工具窗口样式，尽量避免任务栏闪一下按钮
        owner = self._find_owner_window()
        if owner and self._current_owner(hwnd) != owner:
            user32.SetWindowLongPtrW(hwnd, GWL_HWNDPARENT, owner)
            # 这个函数的返回值是“旧的主人”，旧值为 0 不代表失败；直接读回来核对最可靠
            if self._current_owner(hwnd) != owner:
                log.warning("把壁纸窗口挂到 WE 托盘窗口名下失败：期望 %s，实际 %s", owner, self._current_owner(hwnd))
        ex = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
        new = obs_listable_exstyle(ex)
        if new != ex:
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new)
            got = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
            if got != new:
                log.warning("设置壁纸窗口扩展样式失败：期望 0x%X，实际 0x%X", new, got)

    def _place_offscreen(self, hwnd: int) -> bool:
        x, y = self._target_position()
        self._apply_style(hwnd)
        ok = bool(user32.SetWindowPos(
            hwnd, 0, x, y, self.width, self.height,
            SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        ))
        if ok:
            self.target_rect = (x, y, x + self.width, y + self.height)
        return ok

    def open(self) -> bool:
        try:
            info = describe_wallpaper(self.cfg["wallpaper"])
        except WallpaperError as exc:
            self.out(str(exc))
            return False
        if not self.exe.is_file():
            self.out(f"找不到 Wallpaper Engine 主程序：{self.exe}")
            return False
        if not self._we_pids():
            self.out("Wallpaper Engine 没在运行。请先启动它（挂在托盘里也可以），再打开壁纸窗口。")
            return False
        # 同名的旧窗口（例如上次异常退出留下的）先关掉，保证壁纸和尺寸都是当前配置
        if self.window_exists():
            log.info("发现同名旧壁纸窗口，先关闭重置")
            if not self.close():
                self.out("有一个同名旧壁纸窗口关不掉，请先手动关闭 Wallpaper Engine 的“屏保”窗口再试。")
                return False
        left, top, sw, _sh = virtual_screen_rect()
        # WE 会把完全负数的 x 夹回 0，所以先开在屏幕最右边缘（只露约 2 像素），随后用 Win32 移出屏幕
        stage_x = left + max(0, sw - 2)
        stage_y = top + 24
        args = [
            "-control", "openWallpaper", "-file", info["launch_file"],
            "-playInWindow", self.title,
            "-width", str(self.width), "-height", str(self.height),
            "-x", str(stage_x), "-y", str(stage_y), "-borderless",
        ]
        log.info("打开壁纸：%s，标题=%s，%sx%s，启动文件=%s", info["title"], self.title, self.width, self.height, info["launch_file"])
        self._control(*args, timeout=12.0)
        win = self._wait_for_window(12.0)
        if win is None:
            log.error("等待壁纸窗口超时，标题=%s", self.title)
            self.out(f"等了 12 秒没看到标题为「{self.title}」的 Wallpaper Engine 窗口。请确认 Wallpaper Engine 能正常在窗口里播放这个壁纸。")
            return False
        if win.iconic:
            user32.ShowWindow(win.hwnd, SW_SHOWNOACTIVATE)
        ok = self._place_offscreen(win.hwnd)
        time.sleep(0.15)
        win2 = self.window()
        if win2 is not None and (not win2.visible or win2.rect != self.target_rect):
            self._place_offscreen(win2.hwnd)
            time.sleep(0.15)
            win2 = self.window()
        if not ok or win2 is None or win2.rect != self.target_rect:
            log.warning("壁纸窗口摆放结果不符合预期：%s", win2)
            self.out("壁纸窗口已打开，但移到屏幕外的位置/尺寸没有完全生效。可以再试一次，或看日志。")
            return False
        if not win2.visible or win2.iconic:
            self.out("壁纸窗口打开了，但系统把它隐藏或最小化了，OBS 可能采集不到。")
            return False
        if win2.exstyle & WS_EX_TOOLWINDOW:
            log.warning("壁纸窗口仍带工具窗口样式，OBS 下拉列表会跳过它：exstyle=0x%X", win2.exstyle)
            self.out("壁纸窗口打开了，但没能取消“工具窗口”标记，OBS 的窗口下拉列表会跳过它。请把日志发给开发者。")
            return False
        log.info("壁纸窗口已就绪：hwnd=%s rect=%s style=0x%X exstyle=0x%X", win2.hwnd, win2.rect, win2.style, win2.exstyle)
        for line in window_title_notice(self.title, self.exe.name):
            self.out(line)
        return True

    def patrol(self) -> None:
        """守护循环里检查窗口有没有被系统/WE 挪回屏幕内或改了大小，有就摆回去。"""
        win = self.window()
        if win is None or self.target_rect is None:
            return
        if win.iconic:
            user32.ShowWindow(win.hwnd, SW_SHOWNOACTIVATE)
        owner = self._find_owner_window()
        style_bad = (
            bool(win.exstyle & WS_EX_TOOLWINDOW)
            or not bool(win.exstyle & WS_EX_NOACTIVATE)
            or (bool(owner) and self._current_owner(win.hwnd) != owner)
        )
        if win.rect != self.target_rect or not win.visible or style_bad:
            log.info("发现壁纸窗口位置/尺寸变化，重新摆回屏幕外：%s", win.rect)
            self._place_offscreen(win.hwnd)

    def close(self) -> bool:
        if not self._we_pids():
            return True
        win = self.window()
        if win is None:
            return True
        log.info("关闭壁纸窗口：标题=%s hwnd=%s", self.title, win.hwnd)
        self._control("-control", "closeWallpaper", "-location", self.title, timeout=10.0)
        if self._wait_gone(4.0):
            return True
        # 个别情况下第一次关闭没反应，再发一次
        self._control("-control", "closeWallpaper", "-location", self.title, timeout=10.0)
        ok = self._wait_gone(3.0)
        if not ok:
            log.warning("关闭壁纸窗口超时，标题=%s", self.title)
            self.out(f"没能关掉标题为「{self.title}」的壁纸窗口，请到 Wallpaper Engine 托盘里手动关闭它。")
        return ok

    def describe(self) -> str:
        win = self.window()
        if win is None:
            return "（当前没有打开的壁纸窗口）"
        cw, ch = get_client_size(win.hwnd)
        toolwindow = bool(win.exstyle & WS_EX_TOOLWINDOW)
        obs_listable = bool(win.visible and not win.iconic and not toolwindow and cw > 0 and ch > 0)
        owned = self._current_owner(win.hwnd) != 0
        return (
            f"标题「{self.title}」，窗口 {win.width}×{win.height}，客户区 {cw}×{ch}，"
            f"位置 ({win.rect[0]}, {win.rect[1]})，在屏幕外隐藏={not self._is_on_screen(win)}，"
            f"OBS 下拉可列出={obs_listable}，任务栏隐藏={owned and not toolwindow}"
        )

    @staticmethod
    def _is_on_screen(win: WindowInfo) -> bool:
        left, top, sw, sh = virtual_screen_rect()
        return not (win.rect[2] <= left or win.rect[0] >= left + sw or win.rect[3] <= top or win.rect[1] >= top + sh)


# ---------------------------------------------------------------------------
# 右下角托盘图标（纯 ctypes，不依赖第三方库）
# ---------------------------------------------------------------------------
TRAY_WINDOW_CLASS = "OBSWallpaperScreensaverTrayWnd"
TRAY_WINDOW_TITLE = APP_NAME + " 托盘"
TRAY_CALLBACK_MESSAGE = 0x8000 + 0x4F42  # WM_APP + 自定义值；发给隐藏窗口的消息
TRAY_STATUS_COMMAND = 40010
TRAY_EXIT_COMMAND = 40011
TRAY_TOOLTIP = f"{APP_NAME} v{APP_VERSION} — 点此退出（不关闭 OBS）"
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_NULL = 0x0000
WM_COMMAND = 0x0111
WM_CONTEXTMENU = 0x007B
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100
PM_REMOVE = 0x0001


if IS_WINDOWS:
    _TRAY_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class _TrayGuid(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _TrayNotifyIconDataW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("hWnd", wt.HWND),
            ("uID", wt.UINT),
            ("uFlags", wt.UINT),
            ("uCallbackMessage", wt.UINT),
            ("hIcon", wt.HICON),
            ("szTip", wt.WCHAR * 128),
            ("dwState", wt.DWORD),
            ("dwStateMask", wt.DWORD),
            ("szInfo", wt.WCHAR * 256),
            ("uVersion", wt.UINT),
            ("szInfoTitle", wt.WCHAR * 64),
            ("dwInfoFlags", wt.DWORD),
            ("guidItem", _TrayGuid),
            ("hBalloonIcon", wt.HICON),
        ]

    class _TrayWndClassExW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("style", wt.UINT),
            ("lpfnWndProc", _TRAY_WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm", wt.HICON),
        ]

    _tray_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _tray_hinst_type = wt.HINSTANCE
    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HINSTANCE
    user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wt.HICON
    user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.LoadCursorW.restype = wt.HANDLE
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_TrayWndClassExW)]
    user32.RegisterClassExW.restype = wt.ATOM
    user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    user32.UnregisterClassW.restype = wt.BOOL
    user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    user32.CreateWindowExW.restype = wt.HWND
    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.DestroyWindow.restype = wt.BOOL
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    user32.PeekMessageW.restype = wt.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.TranslateMessage.restype = wt.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wt.HMENU
    user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
    user32.AppendMenuW.restype = wt.BOOL
    user32.TrackPopupMenuEx.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, wt.HWND, wt.LPVOID]
    user32.TrackPopupMenuEx.restype = wt.UINT
    user32.DestroyMenu.argtypes = [wt.HMENU]
    user32.DestroyMenu.restype = wt.BOOL
    user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wt.UINT
    _tray_shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(_TrayNotifyIconDataW)]
    _tray_shell32.Shell_NotifyIconW.restype = wt.BOOL


class TrayIcon:
    """系统右下角通知区域的托盘图标（一个隐藏消息窗口 + 一项菜单）。

    左键或右键点击图标都会弹出菜单；目前菜单只有“退出壁纸屏保（不关闭 OBS）”。
    选退出只会把 ``exit_requested`` 置为 True，由 Guardian 主循环统一收尾，
    这样壁纸窗口、互斥量和临时目录都能按正常路径清理。
    """

    def __init__(self, tooltip: str = TRAY_TOOLTIP):
        if not IS_WINDOWS:
            raise OSError("托盘图标只支持 Windows")
        self.exit_requested = False
        self.hwnd: Optional[int] = None
        self._icon_added = False
        self._class_registered = False
        self._wndproc_ref: Any = None
        self._hinst: Any = None
        self._nid: Optional[_TrayNotifyIconDataW] = None
        self._taskbar_created_msg = 0
        self._create(str(tooltip))

    def _create(self, tooltip: str) -> None:
        self._hinst = kernel32.GetModuleHandleW(None)
        # 优先用打包进 EXE 的应用图标（RT_GROUP_ICON 的 1 号）；源码运行时退回到系统图标。
        hicon = user32.LoadIconW(self._hinst, ctypes.c_void_p(1))
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.c_void_p(32512))
        self._wndproc_ref = _TRAY_WNDPROC(self._wndproc)
        wc = _TrayWndClassExW()
        wc.cbSize = ctypes.sizeof(_TrayWndClassExW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self._hinst
        wc.hIcon = hicon
        wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))
        wc.lpszClassName = TRAY_WINDOW_CLASS
        wc.hIconSm = hicon
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            raise OSError(f"注册托盘窗口类失败（错误码 {ctypes.get_last_error()}）")
        self._class_registered = True
        hwnd = user32.CreateWindowExW(
            0, TRAY_WINDOW_CLASS, TRAY_WINDOW_TITLE, 0,
            0, 0, 0, 0, None, None, self._hinst, None,
        )
        if not hwnd:
            err = ctypes.get_last_error()
            self.close()
            raise OSError(f"创建托盘消息窗口失败（错误码 {err}）")
        self.hwnd = int(hwnd)
        self._taskbar_created_msg = int(user32.RegisterWindowMessageW("TaskbarCreated"))
        nid = _TrayNotifyIconDataW()
        nid.cbSize = ctypes.sizeof(_TrayNotifyIconDataW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = TRAY_CALLBACK_MESSAGE
        nid.hIcon = hicon
        nid.szTip = tooltip[:127]
        self._nid = nid
        if not _tray_shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            err = ctypes.get_last_error()
            self.close()
            raise OSError(f"向任务栏添加托盘图标失败（错误码 {err}）")
        self._icon_added = True

    def _show_menu(self, hwnd: int) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        log.info("正在打开托盘菜单")
        try:
            # 第一行是灰色版号，纯提示；下面才是可点的退出项。
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, TRAY_STATUS_COMMAND, f"{APP_NAME} v{APP_VERSION}")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, TRAY_EXIT_COMMAND, "退出壁纸屏保（不关闭 OBS）")
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenuEx(
                menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN,
                pt.x, pt.y, hwnd, None,
            )
            log.info("托盘菜单已关闭：返回命令=%s", int(cmd))
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            if int(cmd) == TRAY_EXIT_COMMAND:
                self.exit_requested = True
        finally:
            user32.DestroyMenu(menu)

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            msg_i = int(msg)
            if msg_i == TRAY_CALLBACK_MESSAGE:
                event = int(lparam) & 0xFFFF
                # 只在按键松开时弹菜单；同一设备可能还会发 DBLCLK/CONTEXTMENU，忽略它们避免连弹两次。
                if event in (WM_LBUTTONUP, WM_RBUTTONUP):
                    self._show_menu(hwnd)
                return 0
            if msg_i == WM_COMMAND:
                if (int(wparam) & 0xFFFF) == TRAY_EXIT_COMMAND:
                    self.exit_requested = True
                    return 0
            if self._taskbar_created_msg and msg_i == int(self._taskbar_created_msg) and self._nid is not None:
                # 资源管理器重启后通知区域会被清空，收到广播后把图标重新加回来。
                _tray_shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid))
                return 0
        except Exception:  # noqa: BLE001 - 窗口过程里绝不能把异常抛回 Windows
            log.exception("处理托盘图标消息时出错")
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def pump(self) -> None:
        """处理当前积压的窗口消息（点击图标、菜单命令等）。"""
        if not self.hwnd:
            return
        msg = wt.MSG()
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def close(self) -> None:
        """删除托盘图标并销毁隐藏窗口；重复调用也安全。"""
        try:
            if self._icon_added and self._nid is not None:
                _tray_shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
        finally:
            self._icon_added = False
            if self.hwnd:
                user32.DestroyWindow(self.hwnd)
                self.hwnd = None
            if self._class_registered:
                user32.UnregisterClassW(TRAY_WINDOW_CLASS, self._hinst)
                self._class_registered = False
            self._wndproc_ref = None


# ---------------------------------------------------------------------------
# 守护循环
# ---------------------------------------------------------------------------
class Guardian:
    def __init__(
        self,
        cfg: dict[str, Any],
        we: dict[str, Any],
        out: Callable[..., None] = say,
        config_path: Optional[Path] = None,
    ):
        self.cfg = cfg
        self.we = we
        self.out = out
        self.poll = float(cfg.get("poll_interval", 0.5))
        self.wallpaper = WallpaperController(we, cfg, out)
        # 只有正式运行（或测试显式传入）时才轮询配置文件；这样旧的单元测试不会读到真实配置。
        self.config_path = Path(config_path) if config_path else None
        self.applied_gen = int(cfg.get("wallpaper_generation", 0) or 0)
        self._config_warn_sig: Optional[str] = None
        self._waiting_we_sig: Optional[str] = None

    def _rollback_wallpaper_config(
        self, old_wallpaper: str, failed_generation: int
    ) -> tuple[Optional[int], Optional[int]]:
        """把配置里的壁纸改回旧的，并把代数加 1（避免被当成一次新的失败请求）。

        返回 (成功写回的代数或 None, 当前磁盘上看到的代数或 None)。
        如果切换期间用户又选了一张（代数又变了），就不覆盖用户的新选择。
        """
        if self.config_path is None:
            return None, None
        try:
            current = load_config(self.config_path)
        except (ConfigError, OSError, ValueError) as exc:
            log.error("换壁纸回退时读取配置失败：%s", exc)
            return None, None
        if int(current["wallpaper_generation"]) != failed_generation:
            return None, int(current["wallpaper_generation"])
        current["wallpaper"] = str(old_wallpaper or "")
        current["wallpaper_generation"] = int(failed_generation) + 1
        try:
            save_config(current, self.config_path)
        except OSError as exc:
            log.error("换壁纸回退时写配置失败：%s", exc)
            return None, int(failed_generation)
        return int(current["wallpaper_generation"]), int(current["wallpaper_generation"])

    def _sync_wallpaper_request(self, obs_running: bool, procs: list[ProcInfo]) -> str:
        """检查 config.json 里有没有新的换壁纸请求。

        返回：none / queued（OBS 没开，只记下）/ unchanged（已经是这张）/
        switched（成功）/ rolled_back（失败并退回旧壁纸）/ waiting_we（等 WE 恢复）/
        error（配置暂时读不了，保持现状）。
        """
        if self.config_path is None:
            return "none"
        try:
            desired = load_config(self.config_path)
        except (ConfigError, OSError, ValueError) as exc:
            sig = str(exc)
            if sig != self._config_warn_sig:
                log.warning("换壁纸轮询：配置暂时读不出来，保持当前壁纸：%s", exc)
                self._config_warn_sig = sig
            return "error"
        self._config_warn_sig = None
        desired_gen = int(desired.get("wallpaper_generation", 0) or 0)
        if desired_gen == self.applied_gen:
            return "none"

        active_cfg = getattr(self.wallpaper, "cfg", None) or self.cfg
        active_path = str(active_cfg.get("wallpaper") or "")
        desired_path = str(desired.get("wallpaper") or "")

        if not obs_running:
            new_active = dict(active_cfg)
            new_active["wallpaper"] = desired_path
            new_active["wallpaper_generation"] = desired_gen
            self.wallpaper = WallpaperController(self.we, new_active, self.out)
            self.cfg["wallpaper"] = desired_path
            self.cfg["wallpaper_generation"] = desired_gen
            self.applied_gen = desired_gen
            message = "OBS 没有运行，已记下新壁纸；下次启动时自动使用它。"
            write_switch_status(desired_gen, "queued", desired_path, message, self.config_path)
            log.info("换壁纸请求（代数 %s）：OBS 未运行，只保存选择 %s", desired_gen, desired_path)
            return "queued"

        if same_wallpaper_path(desired_path, active_path):
            self.applied_gen = desired_gen
            write_switch_status(desired_gen, "unchanged", active_path, "这张壁纸已经在使用中。", self.config_path)
            log.info("换壁纸请求（代数 %s）：已经是当前壁纸，不重新打开", desired_gen)
            return "unchanged"

        we_available = any(p.name in WE_PROCESS_NAMES for p in procs)
        if not we_available:
            sig = f"{desired_gen}:{desired_path}"
            if sig != self._waiting_we_sig:
                log.info("换壁纸请求（代数 %s）：Wallpaper Engine 暂不可用，等它恢复后再切", desired_gen)
                self._waiting_we_sig = sig
            return "waiting_we"

        old_ctrl = self.wallpaper
        old_active = dict(active_cfg)
        new_active = dict(old_active)
        new_active["wallpaper"] = desired_path
        new_active["wallpaper_generation"] = desired_gen
        new_ctrl = WallpaperController(self.we, new_active, self.out)
        self.out("收到换壁纸请求，正在切换（OBS 窗口标题保持不变，不用改采集设置）……")
        log.info("开始换壁纸：代数 %s，旧=%s，新=%s", desired_gen, active_path, desired_path)

        failure = ""
        old_still_open = False
        try:
            if old_ctrl.window_exists():
                if not old_ctrl.close():
                    failure = "原来的壁纸窗口没能正常关闭，为防止 OBS 画面丢失，这次不切换。"
                    old_still_open = True
            if not failure:
                if new_ctrl.open():
                    self.wallpaper = new_ctrl
                    self.cfg["wallpaper"] = desired_path
                    self.cfg["wallpaper_generation"] = desired_gen
                    self.applied_gen = desired_gen
                    message = "已切换成功，OBS 不用改任何设置。"
                    write_switch_status(desired_gen, "switched", desired_path, message, self.config_path)
                    log.info("换壁纸成功：代数 %s，当前=%s", desired_gen, desired_path)
                    self.out("换壁纸成功：OBS 采集窗口没变，不用改任何设置。")
                    return "switched"
                failure = "新壁纸没能打开（可能文件损坏、Wallpaper Engine 不支持这个壁纸或超时），已退回原来的壁纸。"
        except Exception as exc:  # noqa: BLE001 - 守护不能因为换壁纸异常而退出
            failure = f"切换过程中出现异常（{exc}），已尽量退回原来的壁纸。"
            log.exception("换壁纸过程中出现异常")

        # ---- 失败：收拾新窗口，重新打开旧壁纸，并把配置文件改回旧壁纸 ----
        self.wallpaper = old_ctrl
        if not old_still_open:
            try:
                if new_ctrl.window_exists():
                    new_ctrl.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("回退时清理新壁纸窗口失败：%s", exc)
                failure += f" 清理新壁纸窗口时出错：{exc}。"
            try:
                restored = old_ctrl.open()
            except Exception as exc:  # noqa: BLE001
                restored = False
                log.exception("回退时重新打开旧壁纸异常")
            if not restored:
                failure += " 旧壁纸重新打开也失败了，守护会继续重试旧壁纸。"

        rollback_gen, disk_gen = self._rollback_wallpaper_config(active_path, desired_gen)
        if rollback_gen is not None:
            if isinstance(getattr(old_ctrl, "cfg", None), dict):
                old_ctrl.cfg["wallpaper"] = active_path
                old_ctrl.cfg["wallpaper_generation"] = rollback_gen
            self.cfg["wallpaper"] = active_path
            self.cfg["wallpaper_generation"] = rollback_gen
            self.applied_gen = rollback_gen
        elif disk_gen == desired_gen:
            # 磁盘没写成功：这次先不反复重试坏壁纸；内存里仍是旧壁纸。
            self.applied_gen = desired_gen
            failure += " 配置文件没能写回，请检查磁盘或文件权限。"
        # 否则说明切换期间用户又选了更新的壁纸：保留新请求，下一轮继续处理。

        write_switch_status(desired_gen, "rolled_back", active_path, failure, self.config_path)
        log.warning("换壁纸失败（代数 %s），已回退到 %s：%s", desired_gen, active_path, failure)
        self.out("换壁纸失败，已自动退回原来的壁纸：" + failure)
        return "rolled_back"

    def run(
        self,
        max_iterations: Optional[int] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        exit_when_obs_stops: bool = False,
        start_grace: Optional[float] = 20.0,
        close_grace: float = LINKED_STOP_GRACE_SECONDS,
        use_tray: bool = False,
        tray_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        """守护主循环。

        exit_when_obs_stops=True：一旦看到过 OBS，之后 OBS 关闭就收起壁纸窗口，
        但保留守护和托盘图标 close_grace 秒（默认 600 秒 = 10 分钟）。这期间每秒检查
        一次，OBS 回来就继续；连续关闭满 close_grace 秒仍未回来才自动退出。
        手动 --run 与联动 --linked 都启用它；区别是联动只等 start_grace 秒（默认 20）
        让 OBS 首次出现，而手动传 start_grace=None 表示 OBS 没开也一直等（可随时托盘退出）。
        exit_when_obs_stops=False 仅供旧调用/测试，OBS 关闭后不自动退出。
        close_grace=0 表示恢复“OBS 一关就立刻退出”的旧行为。
        use_tray/tray_factory：正式运行传 use_tray=True 创建右下角托盘图标；测试可注入假对象。
        """
        host, port, password = resolve_ws_settings(self.cfg)
        source = str(self.cfg["obs_source_name"])
        title = str(self.cfg["window_title"])
        poll = self.poll
        self.out("")
        self.out(f"开始守护（v{APP_VERSION}）：只要 OBS 在运行，就一直保留壁纸窗口；每 {poll:g} 秒顺便问一次 OBS“{source}”源有没有在用它。按 Ctrl+C 或点右下角托盘图标退出。")
        self.out(f"壁纸窗口标题固定为「{title}」，分辨率 {self.cfg['width']}×{self.cfg['height']}，放在所有屏幕之外。")
        self.out("OBS 暂时没用这个源时，窗口也不会关闭（没有画面是正常的），这样在 OBS 的窗口下拉列表里随时都能选到它。")
        log.info("守护启动：source=%s title=%s size=%sx%s we=%s", source, title, self.cfg['width'], self.cfg['height'], self.we.get("dir"))
        tray: Optional[Any] = None
        tray_factory_to_use = tray_factory
        if tray_factory_to_use is None and use_tray:
            tray_factory_to_use = TrayIcon
        if tray_factory_to_use is not None:
            try:
                tray = tray_factory_to_use()
            except Exception as exc:  # noqa: BLE001 - 托盘失败不应影响核心守护
                tray = None
                log.warning("托盘图标创建失败，继续无托盘守护：%s", exc)
                self.out(f"提示：右下角托盘图标没能创建（{exc}），但不影响守护；可用 Ctrl+C 或正常停止。")
            else:
                self.out("右下角托盘图标已出现：左键或右键点它，选“退出壁纸屏保（不关闭 OBS）”即可退出。")
                log.info("托盘图标已创建：hwnd=%s", getattr(tray, "hwnd", None))
        ws: Optional[ObsClient] = None
        next_ws_attempt = 0.0
        ws_warned = False
        req_warned_sig: Optional[str] = None
        last_state: Optional[bool] = None
        obs_was_running: Optional[bool] = None
        obs_seen = False
        obs_gone_since: Optional[float] = None
        tray_exit = False
        started_at = time.monotonic()
        next_open_attempt = 0.0
        first_loop = True
        iteration = 0
        wgc_checked = False
        wgc_warned = False
        try:
            while max_iterations is None or iteration < max_iterations:
                if tray is not None:
                    tray.pump()
                    if tray.exit_requested:
                        tray_exit = True
                        self.out("收到托盘退出请求 → 正在关闭壁纸窗口并退出守护（OBS 不受影响）。")
                        log.info("收到托盘图标退出请求，停止守护")
                        break
                iteration += 1
                now = time.monotonic()
                procs = get_process_snapshot()
                obs_running = any(p.name in OBS_PROCESS_NAMES for p in procs)
                switch_state = self._sync_wallpaper_request(obs_running, procs)
                if switch_state == "switched":
                    first_loop = False  # 新窗口刚按当前配置开好，不要再当“旧窗口”关掉
                elif switch_state == "waiting_we":
                    sleep_fn(poll)
                    continue
                if not obs_running:
                    if ws is not None:
                        ws.close()
                        ws = None
                    if self.wallpaper.window_exists():
                        self.wallpaper.close()
                    if obs_was_running is not False:
                        self.out("OBS 没有在运行 → 壁纸窗口保持关闭，等待 OBS 启动（守护继续运行）。")
                        log.info("OBS 未运行，等待中")
                    obs_was_running = False
                    ws_warned = False
                    req_warned_sig = None
                    last_state = None
                    wgc_checked = False
                    if exit_when_obs_stops:
                        if obs_seen:
                            if close_grace <= 0:
                                self.out("OBS 已退出 → 联动守护自动结束，壁纸窗口已收起，不用手动关闭。")
                                log.info("联动守护：OBS 已退出，自动结束")
                                break
                            if obs_gone_since is None:
                                obs_gone_since = now
                                grace_label = f"{close_grace / 60:g} 分钟" if close_grace >= 60 else f"{close_grace:g} 秒"
                                self.out(
                                    f"OBS 已关闭 → 壁纸窗口先收起，守护和托盘图标保留 {grace_label}（每秒检查一次）；"
                                    f"OBS 回来会自动继续，满 {grace_label}仍未回来就自动退出。"
                                )
                                log.info("守护：检测到 OBS 已关闭，保留 %g 秒宽限，改为每秒检查一次", close_grace)
                            elapsed = max(0.0, now - obs_gone_since)
                            if elapsed >= close_grace:
                                grace_label = f"{close_grace / 60:g} 分钟" if close_grace >= 60 else f"{close_grace:g} 秒"
                                self.out(f"OBS 已连续关闭 {elapsed:.0f} 秒（满 {grace_label}）仍未回来 → 守护自动退出，托盘图标一起收起。")
                                log.info("守护：OBS 已连续关闭 %.1f 秒（宽限 %g 秒），自动退出", elapsed, close_grace)
                                break
                            sleep_fn(LINKED_ABSENT_POLL_SECONDS)
                            continue
                        if start_grace is not None and time.monotonic() - started_at >= start_grace:
                            self.out(f"联动守护等了 {start_grace:g} 秒仍没看到 OBS 启动 → 自动退出。")
                            log.info("联动守护：等待 OBS 启动超时（%g 秒），退出", start_grace)
                            break
                    sleep_fn(poll)
                    continue
                obs_was_running = True
                obs_seen = True
                if obs_gone_since is not None:
                    self.out("OBS 已重新运行 → 继续守护，并重新打开壁纸窗口。")
                    log.info("联动守护：OBS 在宽限期内重新运行，继续守护")
                    obs_gone_since = None

                if first_loop:
                    first_loop = False
                    # 守护启动先清理同名旧窗口，避免沿用错误壁纸或错误尺寸
                    if self.wallpaper.window_exists():
                        self.out(f"发现已有标题为「{title}」的壁纸窗口，先关闭，按当前配置重新开始。")
                        self.wallpaper.close()

                # 1) 关键：不管 OBS 源现在有没有在用它，只要 OBS 在运行就保证窗口存在。
                #    否则“源没选窗口→源不活动→不开窗→下拉列表里没窗口可选”会变成死循环。
                if not self.wallpaper.window_exists():
                    if time.monotonic() >= next_open_attempt:
                        self.out(f"OBS 正在运行 → 打开壁纸窗口（“{source}”源暂时没选它也没关系，窗口会一直保留）……")
                        log.info("确保壁纸窗口：OBS 在运行，当前没有壁纸窗口")
                        if self.wallpaper.open():
                            self.out("壁纸窗口已打开：" + self.wallpaper.describe())
                        else:
                            # 没摆好就别留半截窗口在屏幕上：清掉，过几秒重新来一次
                            if self.wallpaper.window_exists():
                                self.wallpaper.close()
                            next_open_attempt = time.monotonic() + 3.0
                            self.out("这次没打开成功，3 秒后重试。")
                    # 这次先不查状态也行；下面还会尝试连 WebSocket，连不上也不影响窗口保留
                else:
                    self.wallpaper.patrol()

                # 2) WebSocket 现在只负责“报告状态”，不再决定窗口开不开、关不关。
                if ws is None:
                    if now < next_ws_attempt:
                        sleep_fn(poll)
                        continue
                    try:
                        ws = ObsClient(host, port, password, timeout=min(1.2, max(0.5, poll * 2)))
                        ws.connect()
                        wgc_checked = False
                        self.out(f"已连上 OBS WebSocket（{host}:{port}）。")
                        log.info("已连接 OBS WebSocket %s:%s", host, port)
                        ws_warned = False
                        req_warned_sig = None
                    except ObsError as exc:
                        ws = None
                        next_ws_attempt = time.monotonic() + max(0.8, poll)
                        if not ws_warned:
                            self.out(f"暂时连不上/用不了 OBS WebSocket：{exc}")
                            self.out("  → 请确认 OBS 已打开，且在“工具 → WebSocket 服务器设置”里启用了服务。")
                            self.out("  → 连不上也不影响使用：壁纸窗口仍会保持打开；只是暂时无法告诉你 OBS 有没有在用它。")
                            log.warning("OBS WebSocket 不可用：%s", exc)
                            ws_warned = True
                        sleep_fn(poll)
                        continue

                try:
                    active, raw = ws.get_source_active(source)
                    # OBS 对壁纸窗口的“自动”捕获方式会选成老式 BitBlt，抓屏幕外的 GPU 窗口只会得到黑屏。
                    # 连上 WebSocket 且源存在时，自动把窗口采集源的捕获方式设为 WGC（Windows 10 1903 及以上）。
                    if not wgc_checked:
                        try:
                            changed, kind = ensure_wgc_capture(ws, source)
                        except ObsRequestError as exc:
                            wgc_checked = True
                            if not wgc_warned:
                                self.out(f"没能自动把“{source}”源切换为 WGC 捕获：{exc}")
                                self.out("  → 仍可手动在 OBS 的窗口采集属性里把“捕获方式”改成“Windows 10 (1903 及以上)”。")
                                log.warning("自动设置 WGC 捕获失败：%s", exc)
                                wgc_warned = True
                        else:
                            wgc_checked = True
                            if changed:
                                self.out(f"已把 OBS 窗口采集源“{source}”的捕获方式切换为 WGC（原自动/BitBlt 抓屏幕外的壁纸会黑屏）。")
                                log.info("已自动设置捕获方式 WGC：source=%s kind=%s", source, kind)
                            elif kind and kind != "window_capture":
                                log.info("源不是窗口采集类型，不自动修改捕获方式：source=%s kind=%s", source, kind)
                except ObsRequestError as exc:
                    sig = f"{exc.code}:{exc.comment}"
                    if sig != req_warned_sig:
                        self.out(f"查询 OBS 的“{source}”源失败：{exc}")
                        self.out("  → 请确认 OBS 当前场景里确实有这个源；查询失败期间壁纸窗口仍保持打开。")
                        log.warning("GetSourceActive 失败：%s", exc)
                        req_warned_sig = sig
                    sleep_fn(poll)
                    continue
                except ObsError as exc:
                    # 连接断了或超时：扔掉连接重新来；窗口保持打开，不跟着连接状态折腾
                    try:
                        ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                    ws = None
                    wgc_checked = False
                    next_ws_attempt = time.monotonic() + max(0.5, poll)
                    if not ws_warned:
                        self.out(f"和 OBS WebSocket 的连接断了：{exc} → 壁纸窗口保持打开，正在自动重连。")
                        log.warning("OBS WebSocket 连接中断：%s", exc)
                        ws_warned = True
                    sleep_fn(poll)
                    continue
                req_warned_sig = None

                # 3) 只报告状态，不根据 active/inactive 开关窗口。
                if active:
                    if last_state is not True:
                        log.info("状态：active (%s)", raw)
                        self.out(f"OBS 正在使用“{source}”源 → 壁纸窗口保持打开。")
                else:
                    if last_state is not False:
                        log.info("状态：inactive (%s)", raw)
                        self.out(f"OBS 现在没有在用“{source}”源（不显示画面或显示黑屏是正常的）→ 壁纸窗口保持打开，方便在 OBS 里随时选中它。")
                last_state = active
                sleep_fn(poll)
        except KeyboardInterrupt:
            self.out("")
            self.out("收到停止信号（Ctrl+C），正在收尾……")
        finally:
            if tray is not None:
                try:
                    tray.close()
                except Exception as exc:  # noqa: BLE001
                    log.warning("关闭托盘图标时出错：%s", exc)
                tray = None
            if ws is not None:
                ws.close()
            if self.wallpaper.window_exists():
                self.wallpaper.close()
                self.out("已关闭壁纸窗口，守护结束。")
            else:
                self.out("守护结束。")
            if tray_exit:
                self.out("已按托盘图标里的退出选项完成收尾（OBS 没有被关闭）。")
            log.info("守护结束")

# ---------------------------------------------------------------------------
# 环境检查
# ---------------------------------------------------------------------------

def run_check(cfg: dict[str, Any], out: Callable[..., None] = say) -> dict[str, Any]:
    result: dict[str, Any] = {}
    procs = get_process_snapshot()
    we_procs = [p for p in procs if p.name in WE_PROCESS_NAMES]
    obs_procs = [p for p in procs if p.name in OBS_PROCESS_NAMES]

    out("")
    out(f"========== {APP_NAME} v{APP_VERSION} 环境检查 ==========")
    we = discover_we(cfg.get("we_path", ""))
    result["we"] = we
    if we:
        out(f"[Wallpaper Engine] 找到：{we['dir']}")
        out(f"  主程序：{Path(we['control_exe']).name}；运行状态：{'正在运行' if we_procs else '没在运行'}")
        fps = read_we_fps(Path(we["dir"]))
        if fps is not None:
            out(f"  当前全局帧率上限（只读）：{fps:g} 帧/秒")
        out("  想改帧率：打开 Wallpaper Engine → 设置 → 性能 → 帧率（建议 30 或 60）。本程序不改这一项。")
    else:
        out("[Wallpaper Engine] 没找到。请确认它已安装；也可以先启动它再检查，或在 config.json 里填 we_path。")

    obs_exe = discover_obs(cfg.get("obs_path", ""))
    result["obs_exe"] = obs_exe
    out("")
    if obs_exe:
        out(f"[OBS] 找到：{obs_exe}；运行状态：{'正在运行' if obs_procs else '没在运行'}")
    else:
        out("[OBS] 没找到。可在 config.json 里填 obs_path（指向 obs64.exe）。")
    ws_data = read_obs_ws_file()
    host, port, password = resolve_ws_settings(cfg)
    result["ws_port"] = port
    if ws_data is None:
        out(f"[OBS WebSocket] 没读到 OBS 的 WebSocket 配置文件：{obs_ws_config_path()}")
        out("  请打开 OBS → 工具 → WebSocket 服务器设置，确认已勾选“启用 WebSocket 服务器”。")
    else:
        enabled = bool(ws_data.get("server_enabled"))
        out(f"[OBS WebSocket] 配置显示：{'已启用' if enabled else '未启用'}；端口 {port}；认证密码：{'已设置（自动读取）' if password else '未设置'}")
        if not enabled:
            out("  → 需要在 OBS 里启用：工具 → WebSocket 服务器设置 → 勾选“启用 WebSocket 服务器”，点确定。")

    out("")
    out(f"[我的设置] 壁纸窗口标题「{cfg['window_title']}」；OBS 源名称「{cfg['obs_source_name']}」；窗口大小 {cfg['width']}×{cfg['height']}；轮询间隔 {cfg['poll_interval']:g} 秒")
    try:
        info = describe_wallpaper(cfg.get("wallpaper", ""))
        out(f"[壁纸] 已选择：{info['title']}（类型：{info['type']}）")
        out(f"  项目文件：{info['project']}")
        out(f"  启动文件：{info['launch_file']}")
        result["wallpaper"] = info
    except WallpaperError as exc:
        out(f"[壁纸] 尚未选好：{exc}")
        result["wallpaper"] = None

    out("")
    if we_procs:
        we = we or discover_we(cfg.get("we_path", ""))
    win = None
    if we:
        try:
            ctl = WallpaperController(we, cfg, out)
            win = ctl.window()
            result["window"] = win
            out(f"[当前壁纸窗口] {ctl.describe()}")
            if win is not None:
                out("  提示：若这不是用当前设置打开的最新窗口，可在菜单里“关闭壁纸窗口”再“立即打开”。")
        except Exception as exc:  # noqa: BLE001
            out(f"[当前壁纸窗口] 检查失败：{exc}")
    else:
        out("[当前壁纸窗口] 无（没找到 Wallpaper Engine）")

    out("")
    if obs_procs:
        try:
            client = ObsClient(host, port, password, timeout=1.5)
            client.connect()
            try:
                active, raw = client.get_source_active(str(cfg["obs_source_name"]))
                result["source_active"] = active
                result["source_active_raw"] = raw
                out(f"[OBS 源实测] 已连上；源“{cfg['obs_source_name']}”现在：{'正在使用（活动）' if active else '没有被使用（不活动）'}")
                out(f"  OBS 原始回答：videoActive={raw.get('videoActive')}，videoShowing={raw.get('videoShowing')}")
                if not active:
                    out("  → 这可能是正常的：只有该源在节目画面/预览/投影里显示时，这里才会是“正在使用”。")
            finally:
                client.close()
        except ObsError as exc:
            result["source_active"] = None
            out(f"[OBS 源实测] 查询失败：{exc}")
    else:
        out("[OBS 源实测] OBS 没在运行，跳过实测。启动 OBS 并启用 WebSocket 后再检查一次。")
    out("")
    return result


# ---------------------------------------------------------------------------
# 菜单与命令行入口
# ---------------------------------------------------------------------------

def _we_for(cfg: dict[str, Any], out: Callable[..., None] = say) -> Optional[dict[str, Any]]:
    we = discover_we(cfg.get("we_path", ""))
    if not we:
        out("没找到 Wallpaper Engine。请确认它已安装并启动过；或在 config.json 的 we_path 填它所在的文件夹。")
    return we


def print_wallpaper_table(entries: list[WallpaperEntry], out: Callable[..., None] = say) -> None:
    if not entries:
        out("没有找到可选的壁纸（场景/网页/视频）。请确认 Wallpaper Engine 已安装，并且创意工坊内容已下载。")
        return
    out("")
    out("找到这些壁纸（输入序号选择）：")
    for i, e in enumerate(entries, 1):
        title = e.title.replace("\n", " ").strip()
        if len(title) > 64:
            title = title[:62] + "…"
        out(f"  {i:>2}. [{e.type_label}][{e.origin}] {title}")


def choose_wallpaper_interactive(cfg: dict[str, Any], out: Callable[..., None] = say, ask: Callable[[str], str] = input) -> bool:
    we = _we_for(cfg, out)
    if not we:
        return False
    entries = discover_wallpapers(Path(we["dir"]))
    print_wallpaper_table(entries, out)
    if not entries:
        return False
    while True:
        try:
            raw = ask("请输入壁纸序号（输入 q 返回）：").strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return False
        if raw.lower() in ("q", "quit", "exit", ""):
            return False
        if raw.isdigit() and 1 <= int(raw) <= len(entries):
            chosen = entries[int(raw) - 1]
            request_wallpaper_change(cfg, chosen.project)
            out(f"已选择：{chosen.title}（{chosen.type_label}）")
            out("提示：壁纸自己的颜色/速度等设置要在 Wallpaper Engine 里调，本程序只负责在窗口里播放它。")
            return True
        out(f"请输入 1 到 {len(entries)} 之间的序号。")


def filter_wallpapers(entries: list[WallpaperEntry], query: str) -> list[WallpaperEntry]:
    """按空格分词；每个词都要能在 标题/类型/来源 里找到（不区分大小写）。"""
    terms = [part.casefold() for part in str(query or "").split() if part.strip()]
    if not terms:
        return list(entries)
    result: list[WallpaperEntry] = []
    for entry in entries:
        haystack = " ".join((entry.title, entry.type_label, entry.wtype, entry.origin)).casefold()
        if all(term in haystack for term in terms):
            result.append(entry)
    return result


def run_wallpaper_picker(
    cfg: dict[str, Any],
    config_path: Optional[Path] = None,
    we: Optional[dict[str, Any]] = None,
    out: Callable[..., None] = say,
    ask: Callable[[str], str] = input,
    poll_interval: float = 0.25,
    wait_seconds: float = PICKER_WAIT_SECONDS,
    guardian_running_fn: Optional[Callable[[], bool]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """桌面「换壁纸」入口：列清单 → 关键字筛选 → 即时切换（或保存给下次）。"""
    we = we or _we_for(cfg, out)
    if not we:
        return 1
    entries = discover_wallpapers(Path(we["dir"]))
    if not entries:
        out("没有找到可用的壁纸（场景/网页/视频）。请确认 Wallpaper Engine 里有已安装的壁纸。")
        return 1
    config_path = Path(config_path) if config_path else CONFIG_PATH
    out("=" * 60)
    out(f"  {APP_NAME} v{APP_VERSION} · 换壁纸")
    out("  选一张，OBS 里的窗口标题和分辨率都不变，OBS 不用改设置。")
    out("=" * 60)
    current_title = "（尚未选择）"
    if cfg.get("wallpaper"):
        try:
            current_title = describe_wallpaper(str(cfg["wallpaper"]))["title"]
        except WallpaperError as exc:
            current_title = f"（当前配置不可用：{exc}）"
    out(f"当前壁纸：{current_title}")

    query = ""
    chosen: Optional[WallpaperEntry] = None
    while True:
        shown = filter_wallpapers(entries, query)
        out("")
        if query:
            out(f"筛选“{query}”找到 {len(shown)} 张（★ 是当前在用；输入 * 看全部）：")
        else:
            out(f"已安装 {len(shown)} 张壁纸（★ 是当前在用）：")
        for i, entry in enumerate(shown, 1):
            title = entry.title.replace("\n", " ").strip()
            mark = "★" if same_wallpaper_path(entry.project, str(cfg.get("wallpaper") or "")) else " "
            out(f"  {i:>3}. {mark} [{entry.type_label}][{entry.origin}] {title}")
        if not shown:
            out("   （没有匹配的壁纸，换个关键字试试）")
        try:
            raw = ask("输入序号选择；输入关键字筛选（* 看全部，q 退出，直接回车也退出）：").strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return 0
        if raw.lower() in ("", "q", "quit", "exit"):
            return 0
        if raw == "*":
            query = ""
            continue
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(shown):
                chosen = shown[index - 1]
                break
            out(f"序号要在 1 到 {len(shown)} 之间。")
            continue
        query = raw
        if not filter_wallpapers(entries, query):
            out(f"没有名称/类型/来源包含“{query}”的壁纸。")

    if same_wallpaper_path(chosen.project, str(cfg.get("wallpaper") or "")):
        out(f"当前已经在用这张壁纸：{chosen.title}，不需要切换。")
        return 0
    try:
        generation = request_wallpaper_change(cfg, chosen.project, config_path)
    except OSError as exc:
        out(f"没能保存壁纸配置：{exc}")
        log.error("换壁纸保存配置失败：%s", exc)
        return 1
    out(f"已选择：{chosen.title}（{chosen.type_label}）")
    log.info("换壁纸请求：%s（代数 %s）", chosen.title, generation)
    is_running = (guardian_running_fn or guardian_is_running)()
    if not is_running:
        out("已保存。后台守护现在没在运行；下次启动 OBS / 联动守护时会用这张壁纸。")
        return 0
    out("已通知后台守护，正在换壁纸……")
    deadline = time.monotonic() + max(0.1, float(wait_seconds))
    while time.monotonic() < deadline:
        status = read_switch_status(config_path)
        if status and status.get("generation") == generation:
            kind = str(status.get("status") or "")
            message = str(status.get("message") or "")
            if kind == "switched":
                out("已切换成功！OBS 不用改任何设置。")
                return 0
            if kind == "unchanged":
                out("这张壁纸已经在使用中。")
                return 0
            if kind == "queued":
                out("已保存。" + (message or "OBS 当前没有运行，下次启动时生效。"))
                return 0
            if kind == "rolled_back":
                out("换壁纸失败，已自动退回原来的壁纸。")
                if message:
                    out("原因：" + message)
                return 1
        # 回执文件万一没写成，再用配置本身兜底判断“是否被退回了旧壁纸”。
        try:
            latest = load_config(config_path)
        except (ConfigError, OSError):
            latest = None
        if latest is not None and latest["wallpaper_generation"] != generation:
            if not same_wallpaper_path(latest["wallpaper"], chosen.project):
                out("换壁纸失败，已自动退回原来的壁纸。")
                return 1
        sleep_fn(poll_interval)
    out("已提交，但暂时没收到后台守护的回执。可以过几秒看 OBS 画面；如果没变化，请查看 logs\\运行日志.log 或重启 OBS。")
    return 0


def settings_menu(cfg: dict[str, Any], out: Callable[..., None] = say, ask: Callable[[str], str] = input) -> None:
    while True:
        out("")
        out("---------- 设置 ----------")
        out(f"  当前分辨率：{cfg['width']}×{cfg['height']}（壁纸窗口的像素大小，也是场景壁纸大致的渲染分辨率）")
        out(f"  壁纸窗口标题：{cfg['window_title']}    （OBS 窗口采集靠它认窗口）")
        out(f"  OBS 里的源名称：{cfg['obs_source_name']}    （程序查询 OBS 靠它认源）")
        out(f"  OBS WebSocket 端口：{'自动读取 OBS 配置' if not cfg['obs_port'] else cfg['obs_port']}")
        out(f"  OBS WebSocket 密码：{'自动读取 OBS 配置' if not cfg['obs_password'] else '已在配置中设置'}")
        out("  a. 改分辨率（例如 1920x1080、1280x720）")
        out("  b. 改壁纸窗口标题")
        out("  c. 改 OBS 里的源名称")
        out("  d. 改 OBS WebSocket 端口（0 = 自动读取）")
        out("  e. 改 OBS WebSocket 密码（留空 = 恢复自动读取 OBS 配置；正常不需要手填）")
        out("  f. 帧率上限怎么改（说明）")
        out("  q. 返回主菜单")
        try:
            choice = ask("请选择：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            out("")
            return
        if choice in ("q", ""):
            return
        if choice == "a":
            raw = ask(f"输入新的分辨率，直接回车保留 {cfg['width']}x{cfg['height']}：").strip()
            if raw:
                try:
                    cfg["width"], cfg["height"] = parse_resolution(raw)
                    save_config(cfg)
                    out(f"分辨率已保存：{cfg['width']}×{cfg['height']}。")
                    out("修改分辨率会在下一次打开壁纸窗口时生效；守护运行时一启动就会按新分辨率重开窗口。")
                except ValueError as exc:
                    out(f"没改成功：{exc}")
        elif choice in ("b", "c"):
            key, label = ("window_title", "壁纸窗口标题") if choice == "b" else ("obs_source_name", "OBS 里的源名称")
            raw = ask(f"输入新的{label}（直接回车保留「{cfg[key]}」）：").strip()
            if raw:
                if len(raw) > 80:
                    out("名字太长了（最多 80 个字符），没有改。")
                elif key == "window_title" and not is_valid_window_title(raw):
                    out("窗口标题只能是英文、数字和常见符号（不能有中文、冒号，首尾不能有空格），没有改。")
                    out("建议直接用默认的 OBSWallpaper-Screensaver，既稳定又好认。")
                else:
                    cfg[key] = raw
                    save_config(cfg)
                    out(f"{label}已保存：「{raw}」")
                    if key == "window_title":
                        out("注意：如果已经有壁纸窗口开着，它还是旧标题；请先“关闭壁纸窗口”，再“立即打开壁纸窗口”。")
                    out("同时请确认 OBS 窗口采集/源名称与这里的设置对得上。")
        elif choice == "d":
            raw = ask("输入端口号（1–65535；输入 0 表示自动读取 OBS 配置；直接回车不改）：").strip()
            if raw:
                try:
                    port = int(raw)
                    if not 0 <= port <= 65535:
                        raise ValueError
                    cfg["obs_port"] = port
                    save_config(cfg)
                    out(f"端口已保存：{'自动读取' if port == 0 else port}")
                except ValueError:
                    out("端口应是 0 到 65535 的整数，没有改。")
        elif choice == "e":
            raw = ask("输入新密码（直接回车 = 自动读取 OBS 配置里的密码）：").strip()
            cfg["obs_password"] = raw
            save_config(cfg)
            out("密码设置已保存（不会显示或写进日志）。")
            out("提示：正常情况下 OBS 的密码会被自动读取，不需要在这里手填。")
        elif choice == "f":
            out("")
            out("帧率上限不是在壁纸窗口上改的，本程序也不直接改 Wallpaper Engine 的帧率。")
            out("请打开 Wallpaper Engine → 设置 → 性能 → 帧率，选择 30 或 60（越低越省显卡）。")
            we = discover_we(cfg.get("we_path", ""))
            if we:
                fps = read_we_fps(Path(we["dir"]))
                if fps is not None:
                    out(f"当前读到的 WE 全局帧率设置：{fps:g} 帧/秒。")
                out("另外确认 WE 里没有设置“其他程序全屏/前台时暂停壁纸”，否则 OBS 这边可能看到壁纸停住。")
            out("分辨率越低越省显卡，但 OBS 里放大可能变糊；1080p 16:9 用 1920×1080 就可以。")
        else:
            out("没有这个选项。")


def interactive_menu(cfg: dict[str, Any], out: Callable[..., None] = say, ask: Callable[[str], str] = input) -> int:
    out("=" * 58)
    out(f"  {APP_NAME}  v{APP_VERSION}")
    out("  在 OBS 里稳定捕获无边框 Wallpaper Engine 壁纸窗口")
    out("=" * 58)
    while True:
        out("")
        title_text = "（尚未选择）"
        if cfg.get("wallpaper"):
            try:
                title_text = describe_wallpaper(cfg["wallpaper"])["title"]
            except WallpaperError as exc:
                title_text = f"（不可用：{exc}）"
        out(f"当前壁纸：{title_text}")
        out(f"当前设置：{cfg['width']}×{cfg['height']}；窗口标题「{cfg['window_title']}」；OBS 源「{cfg['obs_source_name']}」")
        out("-" * 58)
        out("  1. 选择壁纸")
        out("  2. 查看/修改设置（分辨率、窗口标题、OBS 源名等）")
        out("  3. 检查 OBS / Wallpaper Engine 环境")
        out("  4. 立即打开壁纸窗口（测试用，保持打开）")
        out("  5. 关闭壁纸窗口")
        out("  6. 开始守护（自动跟随 OBS，推荐日常使用）")
        out("  0. 退出")
        try:
            choice = ask("请输入序号：").strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            choice = "0"
        if choice == "1":
            choose_wallpaper_interactive(cfg, out, ask)
        elif choice == "2":
            settings_menu(cfg, out, ask)
        elif choice == "3":
            run_check(cfg, out)
        elif choice == "4":
            if not cfg.get("wallpaper"):
                out("请先选一个壁纸（输入 1）。")
                continue
            we = _we_for(cfg, out)
            if we:
                ctl = WallpaperController(we, cfg, out)
                out("正在打开壁纸窗口。窗口会放在所有屏幕之外，桌面上不会出现；OBS 用窗口采集抓它。")
                if ctl.open():
                    out("壁纸窗口已打开：" + ctl.describe())
                    out("这个窗口会保持打开，方便你去 OBS 里配置窗口采集。回到本菜单选 5 可以关闭它；选 0 退出时也会自动关闭。")
        elif choice == "5":
            we = _we_for(cfg, out)
            if we:
                ctl = WallpaperController(we, cfg, out)
                if ctl.window_exists():
                    if ctl.close():
                        out("壁纸窗口已关闭。")
                else:
                    out("当前没有标题为「" + cfg["window_title"] + "」的壁纸窗口。")
        elif choice == "6":
            if not cfg.get("wallpaper"):
                out("请先选一个壁纸（输入 1）。")
                continue
            we = _we_for(cfg, out)
            if we:
                guard = acquire_guardian_mutex()
                if guard is None:
                    out("已经有一个壁纸屏保守护在运行（可能是联动启动的后台守护），本次不重复启动。")
                    continue
                try:
                    Guardian(cfg, we, out, config_path=CONFIG_PATH).run()
                finally:
                    release_guardian_mutex(guard)
        elif choice == "0":
            we = discover_we(cfg.get("we_path", ""))
            if we:
                ctl = WallpaperController(we, cfg, out)
                if ctl.window_exists():
                    ctl.close()
                    out("已关闭壁纸窗口。")
            out(f"{APP_NAME} v{APP_VERSION} 已退出。")
            return 0
        else:
            out("没有这个选项，请输入菜单里的数字。")


def _select_wallpaper_by_value(cfg: dict[str, Any], value: str, out: Callable[..., None] = say) -> bool:
    value = value.strip().strip('"')
    if value.isdigit():
        we = _we_for(cfg, out)
        if not we:
            return False
        entries = discover_wallpapers(Path(we["dir"]))
        idx = int(value)
        if not 1 <= idx <= len(entries):
            out(f"序号超出范围：找到 {len(entries)} 个壁纸，请输入 1 到 {len(entries)}。")
            return False
        chosen = entries[idx - 1]
        request_wallpaper_change(cfg, chosen.project)
        out(f"已选择：{chosen.title}（{chosen.type_label}）")
        return True
    p = Path(value)
    if p.is_dir():
        p = p / "project.json"
    if not p.is_file():
        out(f"找不到壁纸文件：{p}")
        return False
    try:
        info = describe_wallpaper(str(p))
    except WallpaperError as exc:
        out(str(exc))
        return False
    request_wallpaper_change(cfg, str(p.resolve()))
    out(f"已选择：{info['title']}（{info['type']}）")
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="OBS壁纸屏保",
        description=f"{APP_NAME} v{APP_VERSION}：不打开菜单时可用下列参数直接操作（Windows）。",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--version", action="store_true", help="显示版号")
    group.add_argument("--check", action="store_true", help="检查 OBS / Wallpaper Engine / WebSocket 环境")
    group.add_argument("--list", dest="list_wallpapers", action="store_true", help="列出可选的壁纸")
    group.add_argument("--set-wallpaper", metavar="序号或路径", help="选择壁纸并保存（序号来自 --list）")
    group.add_argument("--set-resolution", metavar="宽x高", help="设置壁纸窗口分辨率并保存，例如 1920x1080")
    group.add_argument("--run", action="store_true", help="直接开始守护（等同菜单 6；右下角出现托盘图标，可用它退出）")
    group.add_argument("--linked", action="store_true", help="联动守护（由一键关联的 OBS 快捷方式在后台调用；OBS 关闭后满 10 分钟仍未回来才自动结束）")
    group.add_argument("--open", dest="open_now", action="store_true", help="立即打开壁纸窗口（测试用，命令结束后窗口保持打开）")
    group.add_argument("--close", dest="close_now", action="store_true", help="关闭标题匹配的壁纸窗口")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        say(f"{APP_NAME} v{APP_VERSION}")
        return 0
    if not IS_WINDOWS:
        say("这个程序目前只支持 Windows。")
        return 2
    enable_dpi_awareness()
    setup_logging()
    try:
        cfg = load_config()
    except ConfigError as exc:
        say(str(exc))
        return 2
    log.info("%s v%s 启动，参数=%s", APP_NAME, APP_VERSION, argv if argv is not None else sys.argv[1:])

    if args.list_wallpapers:
        we = _we_for(cfg)
        if not we:
            return 1
        print_wallpaper_table(discover_wallpapers(Path(we["dir"])))
        return 0
    if args.set_wallpaper is not None:
        return 0 if _select_wallpaper_by_value(cfg, args.set_wallpaper) else 1
    if args.set_resolution is not None:
        try:
            cfg["width"], cfg["height"] = parse_resolution(args.set_resolution)
        except ValueError as exc:
            say(f"没改成功：{exc}")
            return 1
        save_config(cfg)
        say(f"分辨率已保存：{cfg['width']}×{cfg['height']}。下一次打开壁纸窗口时生效。")
        return 0
    if args.check:
        run_check(cfg)
        return 0
    if args.open_now or args.close_now:
        we = _we_for(cfg)
        if not we:
            return 1
        ctl = WallpaperController(we, cfg)
        if args.close_now:
            ok = ctl.close()
            say("壁纸窗口已关闭。" if ok else "没有成功关闭壁纸窗口。")
            return 0 if ok else 1
        if not cfg.get("wallpaper"):
            say("还没有选择壁纸。请先运行程序，在菜单里选 1；或者用 --set-wallpaper。")
            return 1
        if ctl.open():
            say("壁纸窗口已打开：" + ctl.describe())
            return 0
        return 1
    if args.run or args.linked:
        linked = bool(args.linked)
        if linked:
            # pythonw 后台运行时没有控制台；错误只写日志，不弹窗打扰。
            out: Callable[..., None] = lambda *_a, **_k: None
        else:
            out = say
        if not cfg.get("wallpaper"):
            if linked:
                log.error("联动守护未能启动：还没有选择壁纸")
            out("还没有选择壁纸。请先运行程序，在菜单里选 1；或者用 --set-wallpaper。")
            return 1
        try:
            describe_wallpaper(cfg["wallpaper"])
        except WallpaperError as exc:
            if linked:
                log.error("联动守护未能启动：%s", exc)
            out(str(exc))
            return 1
        we = _we_for(cfg, out)
        if not we:
            if linked:
                log.error("联动守护未能启动：没找到 Wallpaper Engine")
            return 1
        guard = acquire_guardian_mutex()
        if guard is None:
            if not linked:
                out("已经有一个壁纸屏保守护在运行（可能是联动启动的后台守护），本次不重复启动。")
            log.info("已有守护实例在运行，本次不重复启动（linked=%s）", linked)
            return 0
        try:
            if linked:
                log.info("联动守护启动：OBS 关闭后保留 %g 秒宽限，期间每秒检查一次；超时才自动结束", LINKED_STOP_GRACE_SECONDS)
                Guardian(cfg, we, out, config_path=CONFIG_PATH).run(
                    exit_when_obs_stops=True, start_grace=20.0,
                    close_grace=LINKED_STOP_GRACE_SECONDS, use_tray=True,
                )
            else:
                log.info("手动守护启动：启动时 OBS 没开也会一直等；OBS 运行过再关闭后，保留 %g 秒宽限，期间每秒检查一次，超时自动结束", LINKED_STOP_GRACE_SECONDS)
                Guardian(cfg, we, out, config_path=CONFIG_PATH).run(
                    exit_when_obs_stops=True, start_grace=None,
                    close_grace=LINKED_STOP_GRACE_SECONDS, use_tray=True,
                )
        finally:
            release_guardian_mutex(guard)
        return 0
    return interactive_menu(cfg)


if __name__ == "__main__":
    sys.exit(main())
