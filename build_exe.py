# -*- coding: utf-8 -*-
"""把 OBS 壁纸屏保打包成免安装 Python 的 Windows 独立 EXE。

用法（建议在项目自己的构建虚拟环境里运行）：
    .venv_build\\Scripts\\python.exe build_exe.py
    .venv_build\\Scripts\\python.exe build_exe.py --no-zip

产物：
    dist\\exe\\OBS壁纸屏保.exe          控制台主程序：菜单、换壁纸、关联/取消关联
    dist\\exe\\OBS壁纸屏保_后台.exe     无黑框后台程序：OBS 联动启动与守护
    dist\\OBS-Wallpaper-Screensaver-v<版本>-win64.zip

为什么是两个 EXE：
    Windows 上控制台程序（.exe）双击会开黑框，而联动启动 OBS 时不能闪黑框。
    PyInstaller 的 --console 与 --windowed 是编译期固定属性，不能像 .py 那样
    用 pythonw.exe 换个解释器就切换，所以分别编译一个控制台版、一个后台无窗版。
    两份源码相同，只是入口外壳的编译选项不同；必须放在同一个文件夹里。

本脚本只使用 Python 标准库 + 构建期依赖 PyInstaller 与 Pillow（仅用于生成图标）。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STAGE = ROOT / "build_exe" / "stage"
ENTRY = STAGE / "exe_entry.py"
WORK = ROOT / "build_exe" / "pyi"
SPEC = ROOT / "build_exe" / "spec"
DIST_EXE = ROOT / "dist" / "exe"
ICON = ROOT / "assets" / "app.ico"
DIST_ZIP_ROOT = ROOT / "dist"

CONSOLE_EXE = "OBS壁纸屏保.exe"
BACKGROUND_EXE = "OBS壁纸屏保_后台.exe"
ZIP_WRAPPERS = ("启动_屏保.cmd", "一键关联OBS.cmd", "一键取消关联OBS.cmd")
MAIN_RE = re.compile(r"^OBS壁纸屏保_v(\d+(?:\.\d+)*)\.py$")

# 入口外壳需要直接 import obs_wp_main，PyInstaller 才会把主程序用到的标准库都收集进去。
# build_exe.py 会先把带版本号的主程序复制成 stage/obs_wp_main.py。
ENTRY_SOURCE = r'''# -*- coding: utf-8 -*-
"""独立 EXE 的统一入口：按程序名和参数分流到联动助手或主程序。"""
import sys

import obs_link
import obs_wp_main

LINK_FLAGS = {"--link", "--unlink", "--status", "--start", "--pick-wallpaper"}


def main():
    argv = list(sys.argv[1:])
    exe_name = obs_link.LAUNCHER_PATH.name.lower()
    if exe_name == obs_link.EXE_BACKGROUND_NAME.lower():
        # 「后台」EXE 不面向人操作：只有快捷方式用到的内部动作才执行，双击时安静退出。
        if argv == ["--start"]:
            return obs_link.main(argv)
        if argv == ["--linked"]:
            return obs_wp_main.main(argv)
        return 0
    if any(arg in LINK_FLAGS for arg in argv):
        return obs_link.main(argv)
    # 包括 --version / --check / --list / --run / --linked / --open / --close / 无参数菜单。
    return obs_wp_main.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def find_main_script() -> Path:
    candidates: list[tuple[tuple[int, ...], Path]] = []
    for path in ROOT.glob("OBS壁纸屏保_v*.py"):
        match = MAIN_RE.match(path.name)
        if match:
            candidates.append((tuple(int(x) for x in match.group(1).split(".")), path))
    if not candidates:
        raise FileNotFoundError("项目里没有找到 OBS壁纸屏保_v*.py")
    return max(candidates, key=lambda item: (item[0], item[1].name))[1]


def find_version(main_path: Path) -> str:
    text = main_path.read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.M)
    if not match:
        raise RuntimeError("主程序里没有找到 APP_VERSION")
    version = match.group(1)
    file_version = MAIN_RE.match(main_path.name)
    if not file_version or file_version.group(1) != version:
        raise RuntimeError(f"版本号不一致：{main_path.name} 与 APP_VERSION={version}")
    return version


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for block in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_icon(path: Path = ICON) -> Path:
    """生成一个简单的显示器 + 播放图标（只在图标缺失时调用，需 Pillow）。"""
    if path.is_file():
        return path
    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("缺少 Pillow，无法生成图标；请先安装构建依赖：pip install pyinstaller pillow") from exc

    base = 1024
    img = Image.new("RGBA", (base, base), (0, 0, 0, 0))
    # 深蓝到青蓝的竖向渐变圆角底。
    gradient = Image.new("RGBA", (base, base))
    gd = ImageDraw.Draw(gradient)
    top = (11, 23, 54)
    bottom = (22, 82, 128)
    for y in range(base):
        t = y / (base - 1)
        gd.line(
            [(0, y), (base, y)],
            fill=tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3)) + (255,),
        )
    mask = Image.new("L", (base, base), 0)
    ImageDraw.Draw(mask).rounded_rectangle((40, 40, base - 40, base - 40), radius=200, fill=255)
    img.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(img)
    # 显示器外框、底座。
    cyan = (96, 235, 255, 255)
    draw.rounded_rectangle((170, 220, 854, 670), radius=70, outline=cyan, width=42)
    draw.rounded_rectangle((452, 672, 572, 772), radius=22, fill=cyan)
    draw.rounded_rectangle((330, 772, 694, 822), radius=25, fill=cyan)
    # 屏幕里的暖黄色播放三角。
    draw.polygon([(445, 345), (445, 575), (655, 460)], fill=(255, 209, 102, 255))
    # 右下角一点小星光，像动态壁纸的闪烁。
    draw.ellipse((748, 700, 804, 756), fill=(255, 120, 220, 255))

    sizes = [256, 128, 64, 48, 32, 24, 16]
    frames = [img.resize((size, size), Image.Resampling.LANCZOS) for size in sizes]
    path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(path, format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[1:])
    return path


def _prepare_stage(main_path: Path) -> None:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)
    shutil.copy2(main_path, STAGE / "obs_wp_main.py")
    ENTRY.write_text(ENTRY_SOURCE, encoding="utf-8", newline="\n")
    if sha256(main_path) != sha256(STAGE / "obs_wp_main.py"):
        raise RuntimeError("主程序复制到打包目录后字节不一致")


def _run_build(name: str, role: str, windowed: bool) -> Path:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--noupx",
        "--name", name,
        "--icon", str(ICON),
        "--distpath", str(DIST_EXE),
        "--workpath", str(WORK / role),
        "--specpath", str(SPEC),
        "--paths", str(STAGE),
        "--paths", str(ROOT),
        "--windowed" if windowed else "--console",
        str(ENTRY),
    ]
    print("\n[打包] " + " ".join(f'"{x}"' if " " in x else x for x in cmd[1:]), flush=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env)
    if proc.returncode != 0:
        raise SystemExit(f"PyInstaller 打包 {name} 失败，退出码 {proc.returncode}")
    exe = DIST_EXE / f"{name}.exe"
    if not exe.is_file() or exe.stat().st_size < 1_000_000:
        raise SystemExit(f"没有生成有效的 {exe}")
    return exe


def _package_zip(version: str, console_exe: Path, background_exe: Path) -> Path:
    zip_path = DIST_ZIP_ROOT / f"OBS-Wallpaper-Screensaver-v{version}-win64.zip"
    root_name = f"OBS-Wallpaper-Screensaver-v{version}-win64"
    items: list[tuple[Path, str]] = [
        (console_exe, f"{root_name}/{CONSOLE_EXE}"),
        (background_exe, f"{root_name}/{BACKGROUND_EXE}"),
        (ROOT / "README.md", f"{root_name}/README.md"),
    ]
    for wrapper in ZIP_WRAPPERS:
        items.append((ROOT / wrapper, f"{root_name}/{wrapper}"))
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for source, arcname in items:
            zf.write(source, arcname)
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise SystemExit(f"压缩包校验失败：{bad}")
    return zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 OBS 壁纸屏保独立 EXE")
    parser.add_argument("--no-zip", action="store_true", help="只生成 EXE，不打 zip")
    parser.add_argument("--skip-check", action="store_true", help="跳过打包前源码编译检查（不推荐）")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        raise SystemExit("独立 EXE 只能在 Windows 上打包")
    if sys.version_info < (3, 10):
        raise SystemExit("打包需要 Python 3.10 或更高版本")
    main_path = find_main_script()
    version = find_version(main_path)
    print(f"[信息] 打包 {main_path.name}，版本 {version}，解释器 {sys.version.split()[0]}")

    if not args.skip_check:
        import py_compile

        for source in (main_path, ROOT / "obs_link.py", ROOT / "test_obs_wp.py"):
            py_compile.compile(str(source), doraise=True)
        print("[检查] 源码编译通过")

    make_icon()
    _prepare_stage(main_path)
    if DIST_EXE.exists():
        shutil.rmtree(DIST_EXE)
    DIST_EXE.mkdir(parents=True, exist_ok=True)
    console_exe = _run_build("OBS壁纸屏保", "console", windowed=False)
    background_exe = _run_build("OBS壁纸屏保_后台", "background", windowed=True)

    print("\n[完成] EXE 产物：")
    for exe in (console_exe, background_exe):
        print(f"  {exe.name}  {exe.stat().st_size:,} 字节  SHA256 {sha256(exe)}")
    if not args.no_zip:
        zip_path = _package_zip(version, console_exe, background_exe)
        print(f"\n[完成] 发布压缩包：{zip_path}\n        大小 {zip_path.stat().st_size:,} 字节  SHA256 {sha256(zip_path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
