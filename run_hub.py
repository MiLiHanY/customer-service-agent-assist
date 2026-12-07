"""启动中枢服务。用法：python run_hub.py"""
import _bootstrap

ROOT = _bootstrap.prepare()

from hub.app import main  # noqa: E402

if __name__ == '__main__':
    main(ROOT)
