# -*- coding: utf-8 -*-
"""OBS 壁纸屏保 · 联动小助手（只使用 Python 标准库 + Windows 自带的 PowerShell）

源码版由 python 运行；打包成独立 EXE 后，同一个文件和主程序一起编进 EXE，
快捷方式直接指向 EXE，不再需要电脑上安装 Python。

用法（一般由同目录的 .cmd 调用）：
  python -X utf8 obs_link.py --link     一键关联：把桌面/任务栏/开始菜单的 OBS 快捷方式
                                        改成先经过本助手；原快捷方式先备份，可一键恢复。
  python -X utf8 obs_link.py --unlink   一键取消关联：把原快捷方式还原。
  python -X utf8 obs_link.py --status   查看当前关联状态。
  python -X utf8 obs_link.py --start    联动启动（由改过的 OBS 快捷方式调用）：
                                        没开 OBS 就先开 OBS，再启动联动守护。
                                        源码版另起 pythonw 后台进程；独立 EXE 版
                                        直接在同一个进程里守护，不再二次启动自己。
  python -X utf8 obs_link.py --pick-wallpaper
                                        桌面「换壁纸」入口：选壁纸并通知后台守护即时切换。

联动后的效果：
  * 点击 OBS 图标 → OBS 和壁纸屏保守护一起起来，没有黑框，任务栏仍只有你熟悉的 OBS。
  * 关闭 OBS → 壁纸窗口先收起，右下角托盘图标和守护保留 10 分钟（每秒检查一次）：
    期间重新打开 OBS 会自动继续；连续关闭满 10 分钟仍未回来，守护才自动退出。
  * 守护运行期间托盘有图标，左键或右键点它选“退出壁纸屏保”可随时退出（不会关 OBS）。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
LAUNCHER_PATH = Path(sys.executable).resolve() if IS_FROZEN else Path(__file__).resolve()
# PyInstaller 单文件版把内部模块放在 _MEIPASS；主程序别名 obs_wp_main 在打包时生成。
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", str(APP_DIR))) if IS_FROZEN else APP_DIR
EXE_CONSOLE_NAME = "OBS壁纸屏保.exe"
EXE_BACKGROUND_NAME = "OBS壁纸屏保_后台.exe"
STATE_PATH = APP_DIR / "obs_link_state.json"
BACKUP_DIR = APP_DIR / "obs_link_backups"
LOG_DIR = APP_DIR / "logs"
IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

MAIN_RE = re.compile(r"^OBS壁纸屏保_v(\d+(?:\.\d+)*)\.py$")
PICKER_LNK_NAMES = ("换壁纸.lnk", "换壁纸 (OBS屏保).lnk")
PICKER_DESCRIPTION = "OBS 壁纸屏保 · 换壁纸（OBS 不用改采集设置）"


# ---------------------------------------------------------------------------
# 找主程序、加载主程序
# ---------------------------------------------------------------------------

def find_main_script(base_dir: Optional[Path] = None) -> Path:
    if base_dir is None:
        base_dir = APP_DIR
    candidates: list[tuple[tuple[int, ...], Path]] = []
    for path in Path(base_dir).glob("OBS壁纸屏保_v*.py"):
        match = MAIN_RE.match(path.name)
        if match:
            candidates.append((tuple(int(x) for x in match.group(1).split(".")), path))
    if not candidates:
        raise FileNotFoundError(f"同目录没有找到主程序 OBS壁纸屏保_v*.py：{base_dir}")
    return max(candidates, key=lambda item: (item[0], item[1].name))[1]


def load_main_module(base_dir: Optional[Path] = None) -> tuple[Any, Path]:
    if IS_FROZEN:
        # 打包时 build_exe.py 把带版本号的主程序复制成 obs_wp_main 一起编进 EXE。
        return importlib.import_module("obs_wp_main"), Path(sys.executable).resolve()
    main_path = find_main_script(base_dir if base_dir is not None else APP_DIR)
    spec = importlib.util.spec_from_file_location("obs_wp_main_for_link", main_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"加载主程序失败：{main_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, main_path


def pythonw_path() -> Path:
    if IS_FROZEN:
        # 后台守护用无黑框的「后台」EXE，和界面用的控制台 EXE 放在一起。
        return APP_DIR / EXE_BACKGROUND_NAME
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        return exe
    candidate = exe.with_name("pythonw.exe")
    return candidate if candidate.is_file() else exe


def python_console_path(pythonw: Optional[str] = None) -> Path:
    """找用来显示“换壁纸”控制台的 python.exe；找不到就退回当前解释器。"""
    if IS_FROZEN:
        return APP_DIR / EXE_CONSOLE_NAME
    if pythonw:
        exe = Path(str(pythonw))
        if exe.name.lower() == "python.exe":
            return exe
        candidate = exe.with_name("python.exe")
        if candidate.is_file():
            return candidate
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        return candidate if candidate.is_file() else exe
    return exe


# ---------------------------------------------------------------------------
# 与 PowerShell 的快捷方式读写
# ---------------------------------------------------------------------------

def _ps_json(script: str, payload: Any = None, timeout: int = 45) -> Any:
    """用 Windows PowerShell 的 WScript.Shell COM 读写 .lnk，返回解析后的 JSON。"""
    prelude = ""
    if payload is not None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        b64 = base64.b64encode(raw).decode("ascii")
        prelude = (
            "$payload = [Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{b64}')) | ConvertFrom-Json\n"
        )
    full = "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + prelude + script
    encoded = base64.b64encode(full.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded,
        ],
        capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW,
    )
    stdout = proc.stdout.decode("utf-8-sig", "replace").strip()
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell 操作快捷方式失败：{stderr or stdout or proc.returncode}")
    if not stdout:
        return None
    try:
        return json.loads(stdout)
    except ValueError as exc:
        raise RuntimeError(f"PowerShell 返回了无法解析的内容：{stdout[:300]}") from exc


def read_shortcuts(paths: list[Path]) -> dict[str, dict[str, Any]]:
    if not paths:
        return {}
    script = r'''
$sh = New-Object -ComObject WScript.Shell
$items = @()
foreach ($p in @($payload.paths)) {
    if (Test-Path -LiteralPath $p) {
        $l = $sh.CreateShortcut($p)
        $items += [pscustomobject]@{
            path = [string]$p
            target = [string]$l.TargetPath
            arguments = [string]$l.Arguments
            working_directory = [string]$l.WorkingDirectory
            icon_location = [string]$l.IconLocation
            description = [string]$l.Description
            window_style = [int]$l.WindowStyle
            hotkey = [string]$l.Hotkey
        }
    }
}
[pscustomobject]@{ items = @($items) } | ConvertTo-Json -Depth 5 -Compress
'''
    result = _ps_json(script, {"paths": [str(p) for p in paths]}) or {}
    items = result.get("items") or []
    if isinstance(items, dict):
        items = [items]
    return {os.path.normcase(os.path.abspath(str(it["path"]))): it for it in items}


def write_shortcut(
    path: Path, target: str, arguments: str, working_directory: str,
    icon_location: str, description: Optional[str] = None, window_style: Optional[int] = None,
) -> None:
    script = r'''
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject WScript.Shell
$l = $sh.CreateShortcut([string]$payload.path)
$l.TargetPath = [string]$payload.target
$l.Arguments = [string]$payload.arguments
$l.WorkingDirectory = [string]$payload.working_directory
$l.IconLocation = [string]$payload.icon_location
if ($null -ne $payload.description -and [string]$payload.description -ne '') {
    $l.Description = [string]$payload.description
}
if ($null -ne $payload.window_style) {
    $l.WindowStyle = [int]$payload.window_style
}
$l.Save()
'''
    _ps_json(script, {
        "path": str(path), "target": target, "arguments": arguments,
        "working_directory": working_directory, "icon_location": icon_location,
        "description": description, "window_style": window_style,
    })


def _norm_path(value: str) -> str:
    text = str(value or "").strip().strip('"')
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(os.path.expandvars(text)))
    except (OSError, ValueError):
        return text.lower()


def is_our_link(info: dict[str, Any], launcher_path: Path = LAUNCHER_PATH) -> bool:
    target = _norm_path(info.get("target", ""))
    args = str(info.get("arguments", "") or "")
    launcher_path = Path(launcher_path)
    if launcher_path.suffix.lower() == ".exe":
        # v0.3.0 独立 EXE：快捷方式直接指向无黑框的「后台」EXE，参数只有 --start。
        return (
            Path(target).name.lower() == EXE_BACKGROUND_NAME.lower()
            and args.strip().lower() == "--start"
        )
    return (
        Path(target).name == "pythonw.exe"
        and launcher_path.name.lower() in args.lower()
        and "--start" in args.lower()
    )


def is_our_picker_link(info: dict[str, Any], launcher_path: Path = LAUNCHER_PATH) -> bool:
    target = _norm_path(info.get("target", ""))
    args = str(info.get("arguments", "") or "").lower()
    launcher_path = Path(launcher_path)
    if launcher_path.suffix.lower() == ".exe":
        # 换壁纸需要显示控制台窗口，所以指向控制台主 EXE。
        return (
            Path(target).name.lower() == launcher_path.name.lower()
            and args.strip() == "--pick-wallpaper"
        )
    return (
        Path(target).name in ("python.exe", "pythonw.exe")
        and launcher_path.name.lower() in args
        and "--pick-wallpaper" in args
    )


# ---------------------------------------------------------------------------
# 常用文件夹
# ---------------------------------------------------------------------------

def known_folder(csidl: int) -> Optional[Path]:
    if not IS_WINDOWS:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        fn = ctypes.windll.shell32.SHGetFolderPathW
        fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p]
        fn.restype = ctypes.c_long
        if fn(None, csidl, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return None


def default_dirs() -> dict[str, Path]:
    """返回 desktop / taskbar / start_menu 三个快捷方式目录。"""

    appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    desktop = known_folder(0x0010) or Path(os.environ.get("USERPROFILE") or str(Path.home())) / "Desktop"
    start_menu = known_folder(0x0002) or appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    taskbar = appdata / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar"
    return {"desktop": desktop, "taskbar": taskbar, "start_menu": start_menu}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _load_state(state_path: Path) -> Optional[dict[str, Any]]:
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("shortcuts"), list) else None


def _link_spec(obs_exe: str, pythonw: str, launcher_path: Path) -> dict[str, Any]:
    if Path(launcher_path).suffix.lower() == ".exe":
        return {
            "target": pythonw,
            "arguments": "--start",
            "working_directory": str(Path(launcher_path).parent),
            "icon_location": f"{obs_exe},0",
        }
    return {
        "target": pythonw,
        "arguments": f'"{launcher_path}" --start',
        "working_directory": str(launcher_path.parent),
        "icon_location": f"{obs_exe},0",
    }


def _apply_link(path: Path, obs_exe: str, pythonw: str, launcher_path: Path,
                description: Optional[str], window_style: Optional[int]) -> None:
    spec = _link_spec(obs_exe, pythonw, launcher_path)
    write_shortcut(
        path, spec["target"], spec["arguments"], spec["working_directory"],
        spec["icon_location"], description=description, window_style=window_style,
    )


def _picker_spec(python_exe: str, launcher_path: Path, icon_location: str) -> dict[str, Any]:
    if Path(launcher_path).suffix.lower() == ".exe":
        return {
            "target": python_exe,
            "arguments": "--pick-wallpaper",
            "working_directory": str(Path(launcher_path).parent),
            "icon_location": icon_location,
        }
    return {
        "target": python_exe,
        "arguments": f'-X utf8 "{launcher_path}" --pick-wallpaper',
        "working_directory": str(launcher_path.parent),
        "icon_location": icon_location,
    }


def _apply_picker_link(path: Path, python_exe: str, launcher_path: Path, icon_location: str,
                       description: Optional[str] = None, window_style: Optional[int] = 1) -> None:
    spec = _picker_spec(python_exe, launcher_path, icon_location)
    write_shortcut(
        path, spec["target"], spec["arguments"], spec["working_directory"], spec["icon_location"],
        description=description or PICKER_DESCRIPTION, window_style=window_style or 1,
    )


def _ensure_picker_entry(
    manifest: dict[str, Any], kind: str, label: str, directory: Path,
    python_exe: str, launcher_path: Path, icon_location: str,
) -> None:
    """给旧版（v0.1.0）的关联记录补建「换壁纸」快捷方式；不覆盖同名的别人的文件。"""
    existing = next(
        (e for e in manifest["shortcuts"] if e.get("role") == "picker" and e.get("kind") == kind),
        None,
    )
    if existing is not None:
        path = Path(existing["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        _apply_picker_link(path, python_exe, launcher_path, existing.get("icon_location") or icon_location,
                           existing.get("description"), existing.get("window_style"))
        return
    directory.mkdir(parents=True, exist_ok=True)
    chosen: Optional[Path] = None
    for name in PICKER_LNK_NAMES:
        path = directory / name
        if not path.exists():
            chosen = path
            break
        info = read_shortcuts([path]).get(os.path.normcase(os.path.abspath(str(path))))
        if info and is_our_picker_link(info, launcher_path):
            chosen = path
            break
    if chosen is None:
        for i in range(2, 100):
            path = directory / f"换壁纸 (OBS屏保 {i}).lnk"
            if not path.exists():
                chosen = path
                break
    if chosen is None:
        raise RuntimeError(f"桌面/开始菜单里叫“换壁纸”的快捷方式太多了，没法新建：{directory}")
    _apply_picker_link(chosen, python_exe, launcher_path, icon_location)
    manifest["shortcuts"].append({
        "kind": kind, "role": "picker", "label": label, "path": str(chosen),
        "backup": None, "created": True, "description": PICKER_DESCRIPTION,
        "window_style": 1, "icon_location": icon_location, "original": None,
    })


# ---------------------------------------------------------------------------
# 一键关联 / 取消关联 / 状态
# ---------------------------------------------------------------------------

def link_shortcuts(
    obs_exe: str,
    *,
    dirs: Optional[dict[str, Path]] = None,
    state_path: Path = STATE_PATH,
    backup_dir: Path = BACKUP_DIR,
    pythonw: Optional[str] = None,
    python: Optional[str] = None,
    picker_icon: Optional[str] = None,
    launcher_path: Path = LAUNCHER_PATH,
    out: Callable[..., None] = print,
) -> int:
    dirs = dirs or default_dirs()
    state_path = Path(state_path)
    backup_dir = Path(backup_dir)
    launcher_path = Path(launcher_path).resolve()
    exe_mode = launcher_path.suffix.lower() == ".exe"
    pythonw = str(pythonw or pythonw_path())
    python_exe = str(python or python_console_path(pythonw))
    if not Path(python_exe).is_file():
        out(f"找不到程序：{python_exe}" if exe_mode else f"找不到 python.exe：{python_exe}")
        return 1
    obs_exe = str(Path(obs_exe).resolve())
    picker_icon_location = str(picker_icon or f"{python_exe},0")
    if not Path(obs_exe).is_file():
        out(f"找不到 OBS 程序：{obs_exe}")
        return 1
    if not Path(pythonw).is_file():
        out(f"找不到后台程序：{pythonw}" if exe_mode else f"找不到 pythonw.exe：{pythonw}")
        return 1
    if not launcher_path.is_file():
        out(f"找不到主程序：{launcher_path}" if exe_mode else f"找不到联动助手：{launcher_path}")
        return 1

    existing_state = _load_state(state_path)
    if existing_state is not None:
        # 已经关联过：按当前路径重新写一遍（幂等），不重复备份原始快捷方式；
        # v0.1.0 的记录里没有“换壁纸”，这里顺便补齐桌面和开始菜单入口。
        for entry in existing_state["shortcuts"]:
            path = Path(entry["path"])
            try:
                if not entry.get("created") and not path.exists():
                    backup = state_path.parent / entry["backup"]
                    if backup.is_file():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(backup, path)
                if path.exists() or entry.get("created"):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if entry.get("role") == "picker":
                        _apply_picker_link(
                            path, python_exe, launcher_path,
                            entry.get("icon_location") or picker_icon_location,
                            entry.get("description"), entry.get("window_style"),
                        )
                    else:
                        _apply_link(path, obs_exe, pythonw, launcher_path, entry.get("description"), entry.get("window_style"))
            except Exception as exc:  # noqa: BLE001
                out(f"更新快捷方式失败：{path}\n  {exc}")
                return 1
        try:
            for kind, label in (("desktop", "桌面「换壁纸」"), ("start_menu", "开始菜单「换壁纸」")):
                directory = dirs.get(kind)
                if directory:
                    _ensure_picker_entry(
                        existing_state, kind, label, Path(directory), python_exe, launcher_path, picker_icon_location,
                    )
        except Exception as exc:  # noqa: BLE001
            out(f"创建换壁纸快捷方式失败：{exc}")
            return 1
        existing_state["obs_exe"] = obs_exe
        existing_state["pythonw"] = pythonw
        existing_state["python"] = python_exe
        existing_state["launcher"] = str(launcher_path)
        existing_state["version"] = 3
        _atomic_write_json(state_path, existing_state)
        out("这些入口已经关联过了（已刷新为当前程序位置）：")
        for entry in existing_state["shortcuts"]:
            out(f"  [{entry.get('label', entry.get('kind', '快捷方式'))}] {entry['path']}")
        out("不用重复操作。想恢复原样，请双击“一键取消关联OBS.cmd”。")
        return 0

    # 第一次关联：找出桌面/任务栏/开始菜单里原本指向 OBS 的快捷方式。
    scan: list[tuple[str, str, Path]] = []
    for kind, label in (("desktop", "桌面"), ("taskbar", "任务栏"), ("start_menu", "开始菜单")):
        directory = Path(dirs.get(kind, "")) if dirs.get(kind) else None
        if not directory or not directory.is_dir():
            continue
        for lnk in sorted(directory.glob("*.lnk"), key=lambda p: p.name.lower()):
            scan.append((kind, label, lnk))
    infos = read_shortcuts([item[2] for item in scan])

    targets: list[tuple[str, str, Path, dict[str, Any]]] = []
    for kind, label, lnk in scan:
        info = infos.get(os.path.normcase(os.path.abspath(str(lnk))))
        if not info:
            continue
        if _norm_path(info.get("target", "")) == _norm_path(obs_exe) or is_our_link(info, launcher_path):
            targets.append((kind, label, lnk, info))

    # 开始菜单一个都没有？新建一个，保证按 Win 键搜 OBS 也能走联动。
    start_menu_dir = Path(dirs["start_menu"]) if dirs.get("start_menu") else None
    need_created = not any(kind == "start_menu" for kind, _l, _p, _i in targets)
    if need_created and start_menu_dir is not None:
        start_menu_dir.mkdir(parents=True, exist_ok=True)
        created_name = "OBS Studio.lnk"
        if (start_menu_dir / created_name).exists():
            created_name = "OBS Studio (壁纸屏保联动).lnk"
        created_link = start_menu_dir / created_name
    else:
        created_link = None

    if not targets and created_link is None:
        out("没有找到任何 OBS 快捷方式，也没有可写入的开始菜单目录，关联没有进行。")
        return 1

    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "version": 3,
        "obs_exe": obs_exe,
        "pythonw": pythonw,
        "python": python_exe,
        "launcher": str(launcher_path),
        "shortcuts": [],
    }
    try:
        used_names: set[str] = set()
        for index, (kind, label, lnk, info) in enumerate(targets):
            if is_our_link(info, launcher_path):
                # 文件已经是我们的联动入口，但状态文件丢了：按已关联处理，不能把它当原件备份。
                backup_name = None
                backup_rel = None
                created = True
            else:
                original_stem = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", lnk.stem).strip("_") or "OBS"
                backup_name = f"{kind}_{index}_{original_stem}.lnk.bak"
                while backup_name.lower() in used_names:
                    backup_name = f"{kind}_{index}_{len(used_names)}_{original_stem}.lnk.bak"
                used_names.add(backup_name.lower())
                backup_path = backup_dir / backup_name
                shutil.copy2(lnk, backup_path)
                if _sha256(lnk) != _sha256(backup_path):
                    raise RuntimeError(f"备份校验失败：{lnk}")
                backup_rel = os.path.relpath(str(backup_path), str(state_path.parent))
                created = False
            entry = {
                "kind": kind, "label": label, "path": str(lnk),
                "backup": backup_rel, "created": created,
                "description": info.get("description", ""),
                "window_style": int(info.get("window_style") or 1),
                "original": {
                    "target": info.get("target", ""), "arguments": info.get("arguments", ""),
                    "working_directory": info.get("working_directory", ""),
                    "icon_location": info.get("icon_location", ""),
                },
            }
            manifest["shortcuts"].append(entry)
            _apply_link(lnk, obs_exe, pythonw, launcher_path, entry["description"], entry["window_style"])
        if created_link is not None:
            entry = {
                "kind": "start_menu", "label": "开始菜单（新建）", "path": str(created_link),
                "backup": None, "created": True,
                "description": "OBS Studio（点它启动 OBS + 壁纸屏保）",
                "window_style": 1,
                "original": None,
            }
            manifest["shortcuts"].append(entry)
            _apply_link(created_link, obs_exe, pythonw, launcher_path, entry["description"], 1)
        for kind, label in (("desktop", "桌面「换壁纸」"), ("start_menu", "开始菜单「换壁纸」")):
            directory = dirs.get(kind)
            if directory:
                _ensure_picker_entry(
                    manifest, kind, label, Path(directory), python_exe, launcher_path, picker_icon_location,
                )
        _atomic_write_json(state_path, manifest)
    except Exception as exc:  # noqa: BLE001
        # 半路失败就按已写入的清单回滚，避免留下半关联状态。
        try:
            if manifest["shortcuts"]:
                _atomic_write_json(state_path, manifest)
                unlink_shortcuts(
                    state_path=state_path, backup_dir=backup_dir, launcher_path=launcher_path,
                    out=lambda *_a, **_k: None,
                )
        except Exception:
            pass
        out(f"关联失败：{exc}")
        return 1

    out("")
    out("一键关联完成！以后从这些入口启动 OBS，壁纸屏保会跟着一起工作：")
    for entry in manifest["shortcuts"]:
        out(f"  [{entry['label']}] {entry['path']}")
    out("")
    out("联动后的效果：")
    out("  · 点 OBS 图标：先开 OBS，再在后台自动启动壁纸屏保（没有黑框，不打扰你）。")
    out("  · 关闭 OBS：壁纸窗口先自动收起，右下角托盘图标和守护再等 10 分钟（每秒检查一次）。")
    out("    10 分钟内重新打开 OBS 会自动继续；超过 10 分钟还没回来，守护才自动退出。")
    out("  · 想立刻退出：左键或右键点右下角托盘图标，选“退出壁纸屏保（不关闭 OBS）”。")
    out("  · OBS 已经在运行时再点图标：不会重复开 OBS，也不会重复开守护。")
    out("  · 桌面多了一个「换壁纸」图标：双击选壁纸，正在显示的画面马上跟着换，OBS 不用改设置。")
    out(f"原来的快捷方式已原样备份到：{backup_dir}")
    out("想恢复原样：双击同目录的“一键取消关联OBS.cmd”。")
    return 0


def unlink_shortcuts(
    *,
    state_path: Path = STATE_PATH,
    backup_dir: Path = BACKUP_DIR,
    launcher_path: Path = LAUNCHER_PATH,
    out: Callable[..., None] = print,
) -> int:
    state_path = Path(state_path)
    backup_dir = Path(backup_dir)
    state = _load_state(state_path)
    if state is None:
        out("当前没有发现关联记录，可能本来就没有关联。")
        return 0
    restored = 0
    for entry in state["shortcuts"]:
        path = Path(entry["path"])
        try:
            if entry.get("created"):
                if path.exists():
                    info = read_shortcuts([path]).get(os.path.normcase(os.path.abspath(str(path))))
                    state_launcher = Path(state.get("launcher", str(launcher_path)))
                    is_ours = bool(info and (
                        is_our_picker_link(info, state_launcher)
                        if entry.get("role") == "picker" else is_our_link(info, state_launcher)
                    ))
                    if is_ours:
                        path.unlink()
                        out(f"已删除联动时新建的快捷方式：{path}")
                    else:
                        out(f"这个快捷方式后来被改过，为安全起见没有删除：{path}")
                restored += 1
                continue
            backup = state_path.parent / entry["backup"]
            if not backup.is_file():
                out(f"缺少备份文件，无法还原：{backup}")
                return 1
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, path)
            if _sha256(path) != _sha256(backup):
                out(f"还原后校验失败：{path}")
                return 1
            out(f"已恢复原来的快捷方式：{path}")
            restored += 1
        except Exception as exc:  # noqa: BLE001
            out(f"恢复失败：{path}\n  {exc}")
            return 1
    try:
        state_path.unlink()
    except OSError as exc:
        out(f"快捷方式已恢复，但关联记录没能删除：{exc}")
        return 1
    # 只清理我们自己的备份目录（确认里面只有 .bak 之类文件，不做危险递归）。
    if backup_dir.is_dir():
        try:
            for child in backup_dir.iterdir():
                if child.is_file() and child.name.lower().endswith(".lnk.bak"):
                    child.unlink()
            if not any(backup_dir.iterdir()):
                backup_dir.rmdir()
        except OSError:
            pass
    out(f"一键取消关联完成，共恢复 {restored} 个入口。现在双击 OBS 原图标就是纯粹的原版 OBS。")
    return 0


def status_shortcuts(*, state_path: Path = STATE_PATH, out: Callable[..., None] = print) -> int:
    state_path = Path(state_path)
    state = _load_state(state_path)
    if state is None:
        out("当前未关联 OBS。运行“一键关联OBS.cmd”即可关联。")
        return 1
    launcher = Path(state.get("launcher", str(LAUNCHER_PATH)))
    out(f"已关联 OBS：{state.get('obs_exe', '')}")
    all_ok = True
    paths = [Path(e["path"]) for e in state["shortcuts"]]
    infos = read_shortcuts(paths)
    for entry in state["shortcuts"]:
        path = Path(entry["path"])
        info = infos.get(os.path.normcase(os.path.abspath(str(path))))
        ok = bool(info and (
            is_our_picker_link(info, launcher)
            if entry.get("role") == "picker" else is_our_link(info, launcher)
        ))
        all_ok = all_ok and ok
        out(f"  [{'正常' if ok else '异常'}] {entry['label']}：{path}")
        if info and not ok:
            out(f"        现在指向：{info.get('target', '')} {info.get('arguments', '')}")
    return 0 if all_ok else 1


# ---------------------------------------------------------------------------
# 联动启动（后台运行）
# ---------------------------------------------------------------------------

def _runtime_log(base_dir: Path, message: str) -> None:
    try:
        log_dir = Path(base_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "联动启动日志.log").open("a", encoding="utf-8") as fp:
            fp.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


def start_linked(
    *,
    base_dir: Path = APP_DIR,
    pythonw: Optional[str] = None,
    popen: Callable[..., Any] = subprocess.Popen,
    module: Any = None,
) -> int:
    base_dir = Path(base_dir)
    try:
        if module is None:
            module, main_py = load_main_module()
        else:
            main_py = Path(sys.executable).resolve() if IS_FROZEN else find_main_script(base_dir)
        cfg = module.load_config(base_dir / "config.json")
        obs_exe = module.discover_obs(str(cfg.get("obs_path") or ""))
        if not obs_exe or not Path(obs_exe).is_file():
            _runtime_log(base_dir, "联动启动失败：没找到 OBS（可在主程序里检查环境）")
            return 2
        running = any(p.name in module.OBS_PROCESS_NAMES for p in module.get_process_snapshot())
        if not running:
            _runtime_log(base_dir, f"联动启动：正在打开 OBS：{obs_exe}")
            popen([obs_exe], cwd=str(Path(obs_exe).parent), close_fds=True)
        else:
            _runtime_log(base_dir, "联动启动：OBS 已经在运行，直接确保后台守护启动")
        if IS_FROZEN:
            # 独立 EXE 版：不再启动第二个自己。
            # PyInstaller 单文件 EXE 如果启动自身副本并马上退出，会提前清理
            # 解压目录，轻则副进程缺库，重则弹“Failed to remove temporary directory”。
            # 这里直接在本进程进入 --linked 守护：OBS 关闭后先等 10 分钟宽限，
            # 超时或从托盘退出后自然结束，由外层引导程序完成唯一一次临时目录清理。
            _runtime_log(base_dir, "联动启动：转入联动守护（同一进程）")
            rc = int(module.main(["--linked"]) or 0)
            _runtime_log(base_dir, f"联动守护已结束，返回码={rc}")
            return rc
        pyw = str(pythonw or pythonw_path())
        cmd = [pyw, str(main_py), "--linked"]
        proc = popen(
            cmd, cwd=str(base_dir),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=CREATE_NO_WINDOW,
        )
        pid = getattr(proc, "pid", None)
        _runtime_log(base_dir, f"联动启动：已启动后台守护 pid={pid}；OBS 关闭满 10 分钟宽限后才自动结束")
        return 0
    except Exception as exc:  # noqa: BLE001
        _runtime_log(base_dir, f"联动启动失败：{type(exc).__name__}: {exc}")
        return 1


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------

def emit(*args: Any) -> None:
    if sys.stdout is None:
        return
    try:
        print(*args, flush=True)
    except (OSError, ValueError):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OBS 壁纸屏保 · 一键关联/取消关联/联动启动")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--link", action="store_true", help="一键关联 OBS 快捷方式")
    group.add_argument("--unlink", action="store_true", help="一键取消关联，恢复原快捷方式")
    group.add_argument("--status", action="store_true", help="查看关联状态")
    group.add_argument("--start", action="store_true", help="联动启动（内部使用）")
    group.add_argument("--pick-wallpaper", action="store_true", help="换壁纸（桌面「换壁纸」图标，内部使用）")
    return parser


def pick_wallpaper_cli() -> int:
    """桌面「换壁纸」入口：用主程序的清单选择器，选完写配置并等后台守护回执。"""
    if not IS_WINDOWS:
        emit("这个助手目前只支持 Windows。")
        return 2
    rc = 1
    try:
        module, _main_py = load_main_module()
        module.setup_logging()
        config_path = APP_DIR / "config.json"
        cfg = module.load_config(config_path)
        rc = module.run_wallpaper_picker(cfg, config_path=config_path, out=emit)
    except KeyboardInterrupt:
        emit("")
        emit("已取消换壁纸。")
        rc = 130
    except Exception as exc:  # noqa: BLE001
        emit(f"换壁纸时出错：{exc}")
        rc = 1
    finally:
        # 双击快捷方式时控制台是新建的，不按回车就会一闪而过，来不及看结果。
        try:
            if sys.stdin is not None and sys.stdin.isatty():
                input("\n按回车键关闭这个窗口……")
        except (EOFError, KeyboardInterrupt):
            emit("")
    return rc


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.start:
        return start_linked()
    if args.pick_wallpaper:
        return pick_wallpaper_cli()
    if args.unlink:
        return unlink_shortcuts(out=emit)
    if args.status:
        return status_shortcuts(out=emit)
    if not IS_WINDOWS:
        emit("这个助手目前只支持 Windows。")
        return 2
    emit("=" * 58)
    emit("  OBS 壁纸屏保 · 一键关联")
    emit("=" * 58)
    try:
        module, _main_py = load_main_module()
        cfg = module.load_config(APP_DIR / "config.json")
        obs_exe = module.discover_obs(str(cfg.get("obs_path") or ""))
        we = module.discover_we(str(cfg.get("we_path") or ""))
    except Exception as exc:  # noqa: BLE001
        emit(f"准备关联时出错：{exc}")
        return 1
    if not obs_exe:
        emit("没找到 OBS。请确认 OBS 已安装；也可以在 config.json 的 obs_path 填入 obs64.exe 的完整路径后再试。")
        return 1
    emit(f"找到 OBS：{obs_exe}")
    emit(f"主程序：{LAUNCHER_PATH.name}（独立 EXE 版）" if IS_FROZEN else f"主程序：{find_main_script(APP_DIR).name}")
    emit("")
    picker_icon = f"{we['control_exe']},0" if we and we.get("control_exe") else None
    return link_shortcuts(obs_exe, picker_icon=picker_icon, out=emit)


if __name__ == "__main__":
    sys.exit(main())
