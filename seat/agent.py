"""坐席代理：坐席电脑上的后台程序。连中枢、跑引擎、挂断后上传录音。这里的逻辑尽量少，参数由中枢下发。

两种来电：
  回放      中枢下命令（开发面板），拿 samples 里的样例当一通电话。不联网，离线演示走的就是这一条
  真电话    config.toml 的 [line] enabled = true 时，装载使用方自己写的线路适配器（line.py）听通话状态：
            接通 → 开始读录音设备、送实时识别；挂断 → 收尾、上传录音
"""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import tomllib
from pathlib import Path
from urllib.parse import quote

import httpx
import websockets

from . import line as lines
from .audio import DeviceSource, FileSource, describe_endpoints, list_capture_endpoints, pick_endpoint
from .engines import LiveEngine, ReplayEngine

VERSION = '0.3.0'
log = logging.getLogger('seat')


def describe_system_proxy(use: bool) -> str:
    """这台电脑有没有设系统代理（代理软件、加速器会设）。只报地址，不报账号。"""
    import re
    import urllib.request
    try:
        found = {k: re.sub(r'//[^/@]*@', '//', str(v)) for k, v in urllib.request.getproxies().items()}
    except Exception:
        found = {}
    if not found:
        return '这台电脑没有设系统代理。'
    how = '按配置走代理' if use else '本程序直连，不走它（config.toml 的 [network]）'
    return f"这台电脑设了系统代理：{'，'.join(f'{k}={v}' for k, v in found.items())}。{how}。"


class Agent:
    def __init__(self, root: Path):
        self.root = root
        raw = tomllib.loads((root / 'config.toml').read_text(encoding='utf-8-sig'))
        self.cfg = raw.get('seat', {})
        self.data_dir = (root / raw.get('hub', {}).get('data_dir', 'data')).resolve()
        (self.data_dir / 'logs').mkdir(parents=True, exist_ok=True)
        self.samples_dir = (root / self.cfg.get('samples_dir', 'samples')).resolve()
        self.seat_id = self.cfg.get('seat_id', 'A-01')
        self.use_proxy = bool(raw.get('network', {}).get('use_system_proxy', False))
        self.asr_cfg = {**raw.get('asr_realtime', {}), 'use_system_proxy': self.use_proxy}
        self.hub_ws = self.cfg.get('hub_url', 'ws://127.0.0.1:8787').rstrip('/')
        self.hub_http = self.hub_ws.replace('ws://', 'http://', 1).replace('wss://', 'https://', 1)
        self.ws = None
        self.call_task: asyncio.Task | None = None
        self.engine = None
        self.line_cfg = raw.get('line', {})
        self.line: lines.Line | None = None
        self.line_problem = ''
        self._closing: set[asyncio.Task] = set()     # 已经挂断、正在收尾（等最后一句、上传录音）的通话
        if self.line_cfg.get('enabled', False):
            try:
                self.line = lines.load(self.line_cfg.get('adapter', ''))(self.line_cfg, self.on_line, self.data_dir / 'logs', root)
            except Exception as e:
                self.line_problem = f'线路适配器没有装上：{e}'[:200]

    def _keys(self) -> dict:
        keys = self.root / 'keys.toml'
        return tomllib.loads(keys.read_text(encoding='utf-8-sig')) if keys.exists() else {}

    def token(self) -> str:
        return str(self._keys().get('seat_token', ''))

    def api_key(self, name: str) -> str:
        return str(self._keys().get('api_keys', {}).get(name, '')).strip() if name else ''

    def profile_key(self, profile: dict) -> str:
        """这个识别档位要用的密钥。档位里没写 key_name 就用 [asr_realtime] 里的；都没写（比如本地识别）就是空的。"""
        return self.api_key(str(profile.get('key_name') or self.asr_cfg.get('key_name') or ''))

    def make_engine(self, m: dict):
        """按中枢的命令造一个引擎。返回 (引擎, 出错说明)。"""
        name, speed, kind = str(m.get('name', '')), float(m.get('speed') or 1), str(m.get('engine') or 'recorded')
        if kind == 'recorded':
            engine = ReplayEngine(self.samples_dir, name, speed)
            return (engine, '') if engine.exists() else (None, f'没有找到回放样本“{name}”')
        # 其余的是“拿一段 WAV 录音当声音来源，送去实时识别”：用来在没有线路的时候试自己接的识别
        profile = (self.asr_cfg.get('profiles') or {}).get(kind)
        if not profile:
            return None, f'config.toml 的 [asr_realtime.profiles] 里没有“{kind}”'
        wav = self.samples_dir / f'{name}.wav'
        if not wav.exists():
            return None, f'没有找到声音文件 {wav.name}（拿录音试实时识别时，samples 里要有和样例同名的 WAV）'
        try:
            source = FileSource(wav, speed=1.0)      # 按真实速度送声音，不加速
        except (OSError, ValueError) as e:
            return None, f'声音文件读不了：{e}'
        return LiveEngine(source, name, self.profile_key(profile), self.asr_cfg, profile, self.data_dir / 'seat-recordings'), ''

    async def emit(self, msg: dict):
        """发给中枢。连接断了就丢掉这条——通话和本地录音不受影响，中枢那边会把这通电话记成中断。"""
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps(msg, ensure_ascii=False))
        except Exception:
            pass

    async def run(self):
        delay = 1.0
        while True:
            token = self.token()
            if not token:
                log.info('还没有 keys.toml（中枢第一次启动时会生成），2 秒后再试 …')
                await asyncio.sleep(2)
                continue
            url = f'{self.hub_ws}/ws/agent?seat={quote(self.seat_id)}&token={quote(token)}'
            try:
                async with websockets.connect(url, max_size=4_000_000, ping_interval=20, ping_timeout=20,
                                              proxy=True if self.use_proxy else None) as ws:
                    self.ws = ws
                    delay = 1.0
                    log.info('已连上中枢 %s，坐席 %s', self.hub_ws, self.seat_id)
                    await self.emit({'type': 'hello', 'seat_id': self.seat_id, 'seat_name': self.cfg.get('seat_name', self.seat_id),
                                     'agent_version': VERSION, 'engine': self.cfg.get('engine', 'replay')})
                    if self.line_problem:
                        await self.emit({'type': 'notice', 'text': self.line_problem})
                    await self.push_line()
                    async for raw in ws:
                        await self.on_message(json.loads(raw))
            except (OSError, websockets.WebSocketException) as e:
                log.info('连不上中枢（%s），%.0f 秒后重试', type(e).__name__, delay)
            finally:
                self.ws = None
                if not getattr(self.engine, 'live', False):     # 真电话不因为中枢断线而停：录音接着录，挂断后照样上传
                    await self.stop_call()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)

    async def on_message(self, m: dict):
        if m.get('type') == 'welcome':
            log.info('中枢版本 %s，事件格式版本 %s', m.get('hub_version'), m.get('protocol'))
        elif m.get('type') == 'command':
            if m.get('cmd') == 'start_replay':
                if self.call_task and not self.call_task.done() and getattr(self.engine, 'live', False):
                    await self.emit({'type': 'notice', 'text': '正在通话中，回放开始不了。'})
                    return
                await self.stop_call()
                engine, problem = self.make_engine(m)
                if engine is None:
                    await self.emit({'type': 'notice', 'text': problem})
                    return
                self.start_engine(engine)
            elif m.get('cmd') == 'stop':
                # 这个命令来自开发面板的“停止”，只用来停回放。真电话不能被它掐掉：电话还通着，转写和录音却停了。
                # 真电话只在线路挂断时结束。
                if self.call_task and not self.call_task.done() and getattr(self.engine, 'live', False):
                    await self.emit({'type': 'notice', 'text': '正在通话中，“停止”只能停回放，这通电话的转写和录音不受影响。'})
                    return
                await self.stop_call()
            elif m.get('cmd') in ('line_answer', 'line_hangup'):
                ok = bool(self.line) and await (self.line.answer() if m['cmd'] == 'line_answer' else self.line.hangup())
                if not ok:
                    await self.emit({'type': 'notice', 'text': '命令没有发出去：没有连上线路，或者这条线路不支持从电脑上接听、挂断。'})

    async def stop_call(self):
        task, self.call_task = self.call_task, None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def start_engine(self, engine):
        self.engine = engine
        self.call_task = asyncio.create_task(self.run_call(engine))

    async def run_call(self, engine):
        log.info('通话开始：%s（%s，%s，%.0f 倍速）', engine.call_id[:8], engine.sample, engine.name, engine.speed)
        try:
            await engine.run(self.emit)
        finally:
            log.info('通话结束：%s%s', engine.call_id[:8], f'（{engine.error}）' if getattr(engine, 'error', '') else '')
            if self.engine is engine:
                self.engine = None
        await self.upload(engine.call_id, engine.recording)

    # ---- 线路 ----
    async def log_endpoints(self, when: str):
        """把电脑上现在有哪些录音设备记进日志，方便排查“找不到这条线路的录音设备”。只有 Windows 上能列。"""
        try:
            found = await asyncio.to_thread(list_capture_endpoints)
            name, how = pick_endpoint(found, str(self.line_cfg.get('audio_device', '')))
            log.info('%s的录音设备：%s。线路用的那一个：%s', when, describe_endpoints(found), f'{name}（{how}）' if name else '没认出来')
        except Exception as e:
            log.info('%s列不出录音设备：%s：%s', when, type(e).__name__, str(e)[:160])

    async def push_line(self):
        if self.line:
            await self.emit({'type': 'line', **self.line.snapshot()})

    async def on_line(self, kind: str, data: dict):
        """线路那边有变化。接通 → 开一通电话；挂断或空闲 → 收尾。"""
        if kind == 'state':
            state = data.get('state', '')
            if state in lines.TALKING:
                await self.line_call_start(data)
            elif state in lines.OVER:
                self.line_call_end()
            elif state == lines.INCOMING:
                asyncio.ensure_future(self.log_endpoints('来电振铃时'))
        elif kind == 'link' and not data.get('up'):
            self.line_call_end()         # 和线路断了，拿不到挂断事件，按挂断处理
        await self.push_line()

    async def line_call_start(self, data: dict):
        live = self.call_task and not self.call_task.done() and getattr(self.engine, 'live', False)
        if live:
            return                       # 这通电话已经开始了（重复上报，或者重连后查到的）
        await self.stop_call()           # 正在回放就让路
        direction = 'out' if data.get('direction') == 'out' else 'in'
        source = DeviceSource(str(self.line_cfg.get('audio_device', '')), int(self.line_cfg.get('sample_rate', 16000)),
                              int(self.line_cfg.get('channels', 2)))
        profile = (self.asr_cfg.get('profiles') or {}).get(str(self.line_cfg.get('asr_profile', '')), {})
        # 来电号码完整地交给中枢（通话记录里要留着，可能要回拨）；本机的日志里不写号码
        meta = {'caller': str(data.get('number') or ''), 'direction': direction, 'line_talk_id': str(data.get('talk_id') or '')}
        engine = LiveEngine(source, '呼出' if direction == 'out' else '呼入', self.profile_key(profile), self.asr_cfg, profile,
                            self.data_dir / 'seat-recordings', meta)
        self.start_engine(engine)

    def line_call_end(self):
        task, engine = self.call_task, self.engine
        if not task or task.done() or not getattr(engine, 'live', False):
            return
        self.call_task = None
        engine.request_stop()            # 不取消：让它把最后一句等回来、把录音传完
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def upload(self, call_id: str, path: Path | None):
        if path is None or not path.exists():
            return
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=self.use_proxy) as client:
                r = await client.post(f'{self.hub_http}/api/agent/recording', params={'call_id': call_id, 'token': self.token()},
                                      content=path.read_bytes(),
                                      headers={'Content-Type': {'.wav': 'audio/wav', '.mp3': 'audio/mpeg'}.get(path.suffix.lower(), 'application/octet-stream')})
            log.info('录音上传%s：%s', '成功' if r.status_code == 200 else f'失败（HTTP {r.status_code}）', path.name)
        except httpx.HTTPError as e:
            log.warning('录音上传失败：%s', type(e).__name__)


def main(root: Path):
    agent = Agent(root)
    fmt = '%(asctime)s %(levelname)s %(name)s  %(message)s'
    file = logging.handlers.RotatingFileHandler(agent.data_dir / 'logs' / 'seat.log', maxBytes=2_000_000, backupCount=5, encoding='utf-8')
    file.setFormatter(logging.Formatter(fmt))
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(fmt, '%H:%M:%S'))
    logging.basicConfig(level=logging.INFO, handlers=[file, console])
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('websockets').setLevel(logging.WARNING)
    log.info('坐席代理启动，版本 %s，引擎 %s', VERSION, agent.cfg.get('engine', 'replay'))
    print('\n  这是坐席代理。关掉这个窗口就是停止。\n', flush=True)
    log.info('%s', describe_system_proxy(agent.use_proxy))
    if agent.line:
        log.info('线路：已开启，适配器 %s，录音设备名称含“%s”', agent.line_cfg.get('adapter', ''), agent.line_cfg.get('audio_device', ''))
    elif agent.line_problem:
        log.warning('%s', agent.line_problem)
    else:
        log.info('线路：没有开启（config.toml 的 [line]）。现在只能在开发面板里回放样例。')

    async def everything():
        jobs = [agent.run()] + ([agent.line.run(), agent.log_endpoints('启动时')] if agent.line else [])
        await asyncio.gather(*jobs)

    try:
        asyncio.run(everything())
    except KeyboardInterrupt:
        pass
