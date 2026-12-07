"""实时识别的接口。开源版不带任何厂商的实时识别，这里只有约定和装载办法。

一条识别连接只听一路单声道的声音，边送边出字。LiveEngine（engines.py）每一路声音开一条：
左右声道分开送时是两条，混成一路时是一条。要接自己的识别服务（云端的、本地的都行），
写一个类照下面的 StreamRecognizer 实现，然后在 config.toml 里指给它：

    [asr_realtime.profiles.my_asr]
    label = "我的实时识别"
    recognizer = "my_package.my_module:MyRecognizer"    # 模块路径:类名，模块要能被 import 到
    sample_rate = 8000                                  # 引擎会把声音降采样到这个采样率再送来
    key_name = "my_asr"                                 # 可选：keys.toml 的 [api_keys] 里的名字，本地识别不用填
    parameters = { }                                    # 可选：原样交给你的类

接口细节和一个骨架见 docs/接入.md。
"""
from __future__ import annotations

import importlib


class StreamRecognizer:
    """一路声音的流式识别。下面这些属性和方法 LiveEngine 都会用到。

    on_text 是引擎给的回调，识别出字时调用：
        await on_text(text, begin, end, final)
          text   这句话到现在为止的文字
          begin  这句话开口的时间，从这条连接开始听算起的秒数
          end    这句话说完的时间（秒）。还没说完时给 None
          final  True = 这句话的定稿，之后不会再改；False = 还在说，文字可能还会变
    """

    error = ''              # 出了问题就写在这里（一句人话）。引擎看到它不为空，会关掉这条连接重新开一条
    billed_seconds = None   # 这条连接计费的秒数。不知道就留 None
    connect_ms = None       # 从发起连接到可以送声音用了多少毫秒。不知道就留 None

    def __init__(self, key: str, cfg: dict, profile: dict, on_text, label: str = ''):
        """key：keys.toml 里按 key_name 取到的密钥，没有配就是空字符串。
        cfg：config.toml 的 [asr_realtime] 整节，另外带一项 use_system_proxy。
        profile：正在用的那个 [asr_realtime.profiles.*]。label：日志里用来区分是哪一路（“声道0”）。"""
        self.key, self.cfg, self.profile, self.on_text, self.label = key, cfg, profile, on_text, label

    async def start(self, timeout: float = 10) -> bool:
        """建立连接。连上了返回 True；没连上返回 False，并把原因写进 self.error。"""
        raise NotImplementedError

    async def feed(self, pcm: bytes):
        """送一段声音：16 位有符号整数、小端、单声道，采样率是 profile 里的 sample_rate，每段约 100 毫秒。
        不要在这里等网络：读声卡和录音都排在它后面，这里卡住，录音就会丢。要发网络就自己排队。"""
        raise NotImplementedError

    async def finish(self, timeout: float = 8):
        """电话挂了，或者引擎要换一条新连接：把最后一句的定稿等回来（最多等 timeout 秒），然后关掉。可以被调用多次。"""
        raise NotImplementedError


def load(spec: str) -> type:
    """按 "模块路径:类名" 取到识别类。写法不对或者找不到时抛 ValueError，文字可以直接给人看。"""
    module_name, _, class_name = str(spec or '').partition(':')
    if not module_name or not class_name:
        raise ValueError(f'recognizer 要写成 "模块路径:类名"，现在是 "{spec}"')
    try:
        cls = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError) as e:
        raise ValueError(f'找不到识别类 {spec}（{type(e).__name__}：{e}）') from None
    return cls
