"""中枢起来以后把坐席侧边栏打开。按顺序试三种办法，前一种不行就用后一种：

1. 停靠外壳 AssistBar.exe（源码在 外壳/，要先在 Windows 上编译，见 外壳/README.md）：独立窗口，贴在屏幕一侧并占住位置，
   别的窗口最大化不会盖住它；不抢键盘焦点；有托盘图标。它自己会等中枢、断了自己重连。
2. Edge 的“应用模式”：没有地址栏和标签页的独立窗口，贴在屏幕右边。还是 Edge 在显示，也不占位。
3. 默认浏览器。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

log = logging.getLogger('hub.launcher')


def find_edge() -> Path | None:
    """Edge 的安装位置。先看注册表登记的，再看几个常见位置。"""
    if sys.platform != 'win32':
        return None
    found: list[str] = []
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe') as key:
                    found.append(winreg.QueryValue(key, None))
            except OSError:
                pass
    except ImportError:
        pass
    for base in (os.environ.get('ProgramFiles(x86)'), os.environ.get('ProgramFiles'), os.environ.get('LOCALAPPDATA')):
        if base:
            found.append(str(Path(base) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe'))
    for item in found:
        if item and Path(item).is_file():
            return Path(item)
    return None


def work_area() -> tuple[int, int, int, int] | None:
    """主屏幕上除去任务栏以后的可用区域：左、上、右、下。取不到返回 None。"""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        from ctypes import wintypes
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):     # SPI_GETWORKAREA
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:       # 拿不到屏幕大小不是大事，窗口照开，只是位置由 Edge 自己定
        pass
    return None


def app_command(edge: Path, url: str, profile: Path, width: int, area: tuple[int, int, int, int] | None) -> list[str]:
    """Edge 应用模式的命令行。单独用一个资料夹：窗口大小和位置才会照我们给的来，也不带上用户自己 Edge 里的扩展和登录。"""
    args = [str(edge), f'--app={url}', f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check']
    if area:
        left, top, right, bottom = area
        width = max(320, min(width, right - left))
        args += [f'--window-size={width},{bottom - top}', f'--window-position={right - width},{top}']
    else:
        args.append(f'--window-size={max(320, width)},900')
    return args


def sync_shell_config(folder: Path, hub_url: str, seat_id: str) -> None:
    """外壳读它自己文件夹里的 assistbar.json。中枢地址和坐席号以我们的 config.toml 为准，不一样就改过去；别的项不动。"""
    path = folder / 'assistbar.json'
    try:
        current = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    except (OSError, ValueError):
        current = {}
    wanted = {**current, 'hub_url': hub_url, 'seat_id': seat_id}
    if wanted != current:
        path.write_text(json.dumps(wanted, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        log.info('外壳的配置已经和 config.toml 对齐：中枢 %s，坐席 %s', hub_url, seat_id)


def start_shell(exe: Path, hub_url: str, seat_id: str) -> None:
    sync_shell_config(exe.parent, hub_url, seat_id)
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen([str(exe)], cwd=str(exe.parent), creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_ui(url: str, cfg: dict, data_dir: Path, root: Path | None = None, seat_id: str = 'A-01') -> str:
    """打开侧边栏。返回实际用的办法：'shell'（停靠外壳）、'app'（Edge 应用模式）或 'browser'（默认浏览器）。"""
    mode = str(cfg.get('ui_window', 'shell'))
    if mode == 'shell':
        exe = ((root or Path.cwd()) / str(cfg.get('shell_exe', '外壳/out/AssistBar/AssistBar.exe'))).resolve()
        if sys.platform == 'win32' and exe.is_file():
            try:
                start_shell(exe, url.rsplit('/seat', 1)[0], seat_id)
                log.info('侧边栏用停靠外壳打开了：%s。开发面板在 %s?dev=1', exe, url)
                return 'shell'
            except Exception as e:
                log.warning('停靠外壳没开成（%s %s），改用 Edge 的应用模式', type(e).__name__, str(e)[:120])
        else:
            log.info('没找到停靠外壳（%s），改用 Edge 的应用模式', exe)
        mode = 'app'
    if mode == 'app':
        edge = find_edge()
        if edge:
            try:
                profile = data_dir / 'ui-profile'
                profile.mkdir(parents=True, exist_ok=True)
                command = app_command(edge, url, profile, int(cfg.get('ui_width', 420)), work_area())
                flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                subprocess.Popen(command, creationflags=flags, close_fds=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info('侧边栏用 Edge 的应用模式打开了（独立窗口，贴在屏幕右边）。开发面板在 %s?dev=1', url)
                return 'app'
            except Exception as e:
                log.warning('Edge 应用模式没开成（%s %s），改用默认浏览器', type(e).__name__, str(e)[:120])
        else:
            log.info('这台电脑上没找到 Edge，侧边栏用默认浏览器打开')
    webbrowser.open(url)
    return 'browser'
