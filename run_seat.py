"""启动坐席代理。用法：python run_seat.py"""
import _bootstrap

ROOT = _bootstrap.prepare()

from seat.agent import main  # noqa: E402

if __name__ == '__main__':
    main(ROOT)
