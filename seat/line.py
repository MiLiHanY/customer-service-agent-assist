"""线路：电话从哪里来。开源版不带任何线路适配，这里只有约定和装载办法。

通讯线路由使用方自己解决（软电话、语音网关、电话盒、运营商的接口……都可以），并自己负责合规。
坐席代理只需要从线路这里知道两件事：

  1. 通话状态：什么时候接通、什么时候挂断（来电号码、呼入还是呼出，有就给，没有可以不给）。
  2. 声音：接通以后，电脑上有一个能读到这通电话的录音设备（见 audio.py 的 DeviceSource），
     最好是双声道、来电人和坐席各占一个声道。

要接自己的线路，写一个类照下面的 Line 实现，然后在 config.toml 里打开：

    [line]
    enabled = true
    adapter = "my_package.my_module:MyLine"     # 模块路径:类名
    audio_device = "USB Audio"                  # 录音设备名称里含的几个字
    sample_rate = 16000
    channels = 2
    asr_profile = "my_asr"                      # 真电话用哪个识别档位（[asr_realtime.profiles] 里的名字）

接口细节和一个骨架见 docs/接入.md。
"""
from __future__ import annotations

import importlib
from pathlib import Path

# 线路状态。适配器只报这几种，侧边栏按它们显示“来电 / 呼出中 / 通话中 / 空闲”
IDLE, INCOMING, OUTGOING, RINGBACK, CONNECTED, ENDED = 'idle', 'incoming', 'outgoing', 'ringback', 'connected', 'ended'
TALKING = (CONNECTED,)
OVER = (IDLE, ENDED)


class Line:
    """线路适配器的基类。

    on_event 是坐席代理给的回调：
        await on_event('state', {'state': 'connected', 'number': '…', 'direction': 'in', 'talk_id': '…'})
            state      上面那几种状态之一。报 connected 时坐席代理开始读声音、送识别；报 idle 或 ended 时收尾、上传录音
            number     对方的号码，没有就给空字符串
            direction  'in' 呼入 / 'out' 呼出，不知道就给空字符串
            talk_id    线路那边给这通电话的编号，没有就给空字符串（只用来留痕，方便以后和线路的话单对账）
        await on_event('link', {'up': False})
            和线路的连接断了。坐席代理拿不到挂断事件，会按挂断处理正在进行的通话
    self.report() 把这两步包好了，一般用它就够。
    """

    def __init__(self, cfg: dict, on_event, log_dir: Path, root: Path):
        """cfg：config.toml 的 [line] 整节。log_dir：日志目录，要另写日志可以放这里。root：程序所在的文件夹。"""
        self.cfg, self.on_event, self.log_dir, self.root = cfg, on_event, log_dir, root
        self.link = False       # 和线路连着没有
        self.device = ''        # 给人看的线路名称（设备型号、分机号……），显示在开发面板里
        self.state = IDLE
        self.number = ''
        self.direction = ''

    async def run(self):
        """一直运行到程序退出：连上线路，线路有变化时调用 self.report()。断了要自己重连。"""
        raise NotImplementedError

    async def answer(self) -> bool:
        """坐席在侧边栏点了“接听”。线路支持就去接，返回命令发出去没有；不支持就不用实现。"""
        return False

    async def hangup(self) -> bool:
        """坐席在侧边栏点了“挂断”。同上。"""
        return False

    def snapshot(self) -> dict:
        """给中枢和侧边栏看的线路状态。号码是完整的（坐席要看、可能要回拨）；写日志的地方另外打码。"""
        return {'link': self.link, 'device': self.device, 'state': self.state, 'number': self.number, 'direction': self.direction}

    async def report(self, state: str, number: str = '', direction: str = '', talk_id: str = ''):
        """线路状态变了。"""
        self.state = state
        if state in OVER:
            self.number, self.direction = '', ''
        else:
            self.number, self.direction = number or self.number, direction or self.direction
        await self.on_event('state', {'state': state, 'number': self.number, 'direction': self.direction, 'talk_id': talk_id})

    async def report_link(self, up: bool, device: str = ''):
        """和线路连上了，或者断了。"""
        self.link, self.device = up, device if up else self.device
        if not up:
            self.state, self.number, self.direction = IDLE, '', ''
        await self.on_event('link', {'up': up})


def load(spec: str) -> type:
    """按 "模块路径:类名" 取到线路适配类。写法不对或者找不到时抛 ValueError，文字可以直接给人看。"""
    module_name, _, class_name = str(spec or '').partition(':')
    if not module_name or not class_name:
        raise ValueError(f'[line] 的 adapter 要写成 "模块路径:类名"，现在是 "{spec}"')
    try:
        cls = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError) as e:
        raise ValueError(f'找不到线路适配类 {spec}（{type(e).__name__}：{e}）') from None
    return cls
