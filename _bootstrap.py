"""启动前的准备：检查 Python 版本和依赖，把程序所在的文件夹加进搜索路径。只用标准库。"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MIN_PYTHON = (3, 11)
NEEDED = ('starlette', 'uvicorn', 'httpx', 'websockets', 'pypinyin')


def prepare():
    if sys.version_info < MIN_PYTHON:
        raise SystemExit(f'需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} 或更高版本，当前是 {sys.version.split()[0]}')
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    missing = [name for name in NEEDED if importlib.util.find_spec(name) is None]
    if missing:
        raise SystemExit(f"缺少依赖：{'、'.join(missing)}。请先在这个文件夹里运行：python -m pip install -r requirements.txt")
    return ROOT
