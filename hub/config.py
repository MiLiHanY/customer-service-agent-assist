"""读配置和密钥。密钥只从 keys.toml 来，不进日志。"""
from __future__ import annotations

import secrets
import tomllib
from pathlib import Path

KEYS_TEMPLATE = '''# 密钥文件：整个系统只有这里放密钥。填一次即可，要换就改这里再重启。
# 这个文件的内容不会被写进日志。

# 管理网页的登录密码（首次启动时随机生成，可以改成你自己的）
admin_password = "{admin_password}"

# 坐席代理连接中枢用的口令（坐席电脑和中枢不在同一个文件夹时，两边要填成一样的）
seat_token = "{seat_token}"

[api_keys]
# 名字对应 config.toml 里各处的 key_name（[providers.*]、[embedding]、[asr_realtime.profiles.*]、[asr_providers.*]）。
# 离线演示一个都不用填。接真实接口时在下面加一行，例如：
# my_llm = "sk-……"
'''


class Config:
    def __init__(self, root: Path):
        self.root = root
        self.raw = tomllib.loads((root / 'config.toml').read_text(encoding='utf-8-sig'))
        keys_path = root / 'keys.toml'
        self.keys_created = False
        if not keys_path.exists():
            keys_path.write_text(KEYS_TEMPLATE.format(
                admin_password=secrets.token_urlsafe(8), seat_token=secrets.token_urlsafe(16)), encoding='utf-8')
            self.keys_created = True
        self._keys = tomllib.loads(keys_path.read_text(encoding='utf-8-sig'))
        self.data_dir = (root / self.section('hub').get('data_dir', 'data')).resolve()
        for sub in ('', 'recordings', 'logs'):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)
        self.samples_dir = (root / self.section('seat').get('samples_dir', 'samples')).resolve()

    def section(self, name: str) -> dict:
        return self.raw.get(name, {})

    # ---- 密钥：只通过这几个方法取，调用方不要打印返回值 ----
    @property
    def use_system_proxy(self) -> bool:
        """调用云端接口时走不走电脑上设的系统代理。默认不走：绕代理常常又慢又容易断。"""
        return bool(self.raw.get('network', {}).get('use_system_proxy', False))

    def describe_system_proxy(self) -> str:
        import re
        import urllib.request
        try:
            found = {k: re.sub(r'//[^/@]*@', '//', str(v)) for k, v in urllib.request.getproxies().items()}
        except Exception:
            found = {}
        if not found:
            return '这台电脑没有设系统代理。'
        how = '按配置走代理' if self.use_system_proxy else '本程序直连，不走它（config.toml 的 [network]）'
        return f"这台电脑设了系统代理：{'，'.join(f'{k}={v}' for k, v in found.items())}。{how}。"

    @property
    def admin_password(self) -> str:
        return str(self._keys.get('admin_password', ''))

    @property
    def seat_token(self) -> str:
        return str(self._keys.get('seat_token', ''))

    def api_key(self, name: str) -> str:
        return str(self._keys.get('api_keys', {}).get(name, '')).strip()

    def provider(self, name: str) -> dict | None:
        return self.raw.get('providers', {}).get(name)
