"""引擎：把一通电话变成一串事件。不管声音从哪里来、用什么识别，发给中枢的事件格式都一样：

    call_start → partial（边说边出的字）/ final（一句话的定稿）/ role_fix（改判说话人）… → call_end

  ReplayEngine  按样例里写好的时间点重放一通电话的识别结果。不联网，离线演示用的就是它
  LiveEngine    声音来源（WAV 文件，或者电脑上的录音设备）+ 实时识别。识别服务由使用方自己接（recognizer.py）
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

log = logging.getLogger('seat.engine')
ROLES = {0: '坐席', 1: '来电人'}


class ReplayEngine:
    name = 'replay'

    def __init__(self, samples_dir: Path, sample: str, speed: float = 1.0):
        self.sample = sample
        self.speed = max(0.1, float(speed or 1))
        self.path = samples_dir / f'{sample}.json'
        wav = samples_dir / f'{sample}.wav'
        self.recording = wav if wav.exists() else samples_dir / f'{sample}.mp3'
        self.call_id = uuid.uuid4().hex

    def exists(self) -> bool:
        return self.path.exists()

    def timeline(self) -> tuple[float, list[tuple[float, dict]]]:
        data = json.loads(self.path.read_text(encoding='utf-8-sig'))
        items: list[tuple[float, dict]] = []
        for i, s in enumerate(data['sentences']):
            utt = f'u{i}'
            for part in s.get('interim', []):
                if part['at'] < s['text_at']:
                    items.append((part['at'], {'type': 'partial', 'utt_id': utt, 'text': part['text'], 'role': ''}))
            roles = s.get('roles') or [{'at': s['text_at'], 'voice': 0}]
            items.append((s['text_at'], {'type': 'final', 'utt_id': utt, 'text': s['text'], 'role': ROLES.get(roles[0]['voice'], ''),
                                         'start': s['start'], 'end': s['end'], 'engine': '录制回放'}))
            for change in roles[1:]:        # 后面听得多了，改判这句话是谁说的
                items.append((change['at'], {'type': 'role_fix', 'utt_id': utt, 'role': ROLES.get(change['voice'], '')}))
        items.sort(key=lambda x: x[0])
        return float(data['duration']), items

    async def run(self, emit):
        """emit(msg) 把一个事件发给中枢。被取消时也会补发 call_end。"""
        duration, items = self.timeline()
        await emit({'type': 'call_start', 'call_id': self.call_id, 'source': 'replay', 'name': self.sample, 'speed': self.speed,
                    'started_at': datetime.now().astimezone().isoformat(timespec='seconds')})
        t0 = time.monotonic()
        clock = lambda: (time.monotonic() - t0) * self.speed
        try:
            for at, msg in items:
                wait = (at - clock()) / self.speed
                if wait > 0:
                    await asyncio.sleep(wait)
                await emit({**msg, 'call_id': self.call_id})
            wait = (duration - clock()) / self.speed
            if wait > 0:
                await asyncio.sleep(wait)
        finally:
            await emit({'type': 'call_end', 'call_id': self.call_id, 'duration': round(min(clock(), duration), 1)})


class LiveEngine:
    """声音来源 + 实时识别。声音从 source 来（WAV 文件，或者电脑上的录音设备），边送边出字，同时原样录成 WAV。

    channels = "mix"   两个声道混成一路，分不出是谁说的（角色留空，由中枢和模型去判断）
    channels = "split" 左右声道各一路，角色按配置里的 left_role / right_role 定

    真电话（source.live）时，录音优先：识别连不上或中途断了，录音照常录完，挂断后中枢仍然能用整段录音出定稿
    （前提是配了挂断后的整段识别，见 hub/asr.py）。识别类按档位里的 recognizer 装载；没有配，这通电话就只录音、没有文字。
    """
    name = 'live'
    KEEP_SECONDS = 30       # 每一路留着最近这么多秒的声音。识别还没连上、或者中途断了重连时，从这里补送
    MAX_RESTARTS = 4        # 一通电话里，识别连接断了最多重连几次

    def __init__(self, source, sample: str, key: str, cfg: dict, profile: dict, record_dir: Path, meta: dict | None = None):
        from . import recognizer             # 用到时才导入，回放引擎不依赖它
        self.profile = profile or {}
        self._stream_cls, self._load_problem = None, ''
        if self.profile.get('recognizer'):
            try:
                self._stream_cls = recognizer.load(self.profile['recognizer'])
            except ValueError as e:
                self._load_problem = str(e)[:160]
        self.source = source
        self.sample = sample
        self.speed = getattr(source, 'speed', 1.0)
        self.live = bool(getattr(source, 'live', False))
        self.key = key
        self.cfg = cfg
        self.meta = meta or {}
        self.call_id = uuid.uuid4().hex
        self.recording = record_dir / f'{self.call_id}.wav'
        self.split = cfg.get('channels', 'mix') == 'split' and source.channels >= 2
        self.error = ''
        self.audio = {}

    def exists(self) -> bool:
        return True

    def request_stop(self):
        """电话挂了：让声音来源停下来，run() 会把最后一句等回来再正常结束。"""
        self.source.stop()

    async def run(self, emit):
        from .audio import ChannelStats, Downsampler, WavRecorder, mix_down, split_channels
        src = self.source
        model = self.profile.get('model', '')
        rate = int(self.profile.get('sample_rate', 16000))
        roles = [self.cfg.get('left_role', '来电人'), self.cfg.get('right_role', '坐席')] if self.split else ['']
        counters = [0] * len(roles)
        t0 = time.monotonic()
        clock = lambda: (time.monotonic() - t0) * self.speed

        def handler(c, shift: list):
            # shift[0]：这条识别连接是从通话录音的第几秒开始听的（中途重连过的话不是 0），加回去才是录音里的时间
            ch = c.ch

            async def on_text(text, begin, end, final):
                utt = f'c{ch}u{counters[ch]}'
                if final:
                    counters[ch] += 1
                    if end is not None:
                        c.done_until = max(c.done_until, int((end + shift[0]) * rate))     # 到这里为止的声音已经出了定稿
                    await emit({'type': 'final', 'call_id': self.call_id, 'utt_id': utt, 'text': text, 'role': roles[ch],
                                'start': round(begin + shift[0], 2), 'end': round(end + shift[0] if end is not None else clock(), 2), 'engine': model})
                else:
                    # 没说完的话也带上开口时间，界面才能一出字就排在对的位置
                    await emit({'type': 'partial', 'call_id': self.call_id, 'utt_id': utt, 'text': text, 'role': roles[ch],
                                'start': round(begin + shift[0], 2)})
            return on_text

        async def notice(text: str):
            await emit({'type': 'notice', 'text': text})

        # 先把声音接上（真电话一秒都不能丢），再去连实时识别
        source_problem = ''
        if self.live:
            src.on_status = notice       # 声卡打不开、接上了、断了，都告诉侧边栏
        try:
            await src.open()
        except Exception as e:
            source_problem = f'{type(e).__name__}：{e}'[:120]
        t0 = time.monotonic()
        await emit({'type': 'call_start', 'call_id': self.call_id, 'source': src.kind, 'name': self.sample, 'speed': self.speed,
                    'engine': model, 'started_at': datetime.now().astimezone().isoformat(timespec='seconds'), **self.meta})
        keep = '录音照常，挂断后仍然会出定稿。' if self.live else ''
        used: list = []                  # 这通电话用过的所有识别连接（算计费、连接耗时）

        class Chan:
            """一路声音（一个声道，或者混成的一路）和它的识别连接。各路各管各的：一路断了重连，不影响另一路。"""
            def __init__(self, ch: int):
                self.ch = ch
                self.on = False          # 还在不在送识别
                self.stream = None
                self.connecting = None   # 正在连的时候是一个任务，连好了是 None
                self.shift = [0.0]
                self.pos = 0             # 下一段声音在这通电话里的位置（采样点数）
                self.done_until = 0      # 到这个位置为止的声音已经出了定稿
                self.recent: deque = deque()      # 最近 KEEP 秒的声音（位置，内容）。连接没连上或者中途断了，从这里补送
                self.restarts = 0

        chans = [Chan(ch) for ch in range(len(roles))]
        keep_samples = int(self.KEEP_SECONDS * rate)

        def connect(c: Chan, delay: float = 0.0):
            c.shift = [0.0]
            c.stream = self._stream_cls(self.key, self.cfg, self.profile, handler(c, c.shift), label=f'声道{c.ch}')
            used.append(c.stream)
            stream = c.stream

            async def start():
                if delay:
                    await asyncio.sleep(delay)
                return await stream.start()
            c.connecting = asyncio.ensure_future(start())
            c.on = True

        async def reconnect(c: Chan, reason: str) -> bool:
            """这一路的识别连接坏了：关掉旧的，开新的。重连太多次就放弃，返回 False。"""
            asyncio.ensure_future(c.stream.finish(timeout=1))
            if c.restarts >= self.MAX_RESTARTS:
                c.on, self.error = False, reason
                await notice(f'实时识别不通：{reason}。{keep}')
                return False
            c.restarts += 1
            log.warning('通话 %s 声道%s 实时识别断了（%s），第 %s 次重新连接', self.call_id[:8], c.ch, reason, c.restarts)
            await notice(f'实时识别断了，正在重新连接（第 {c.restarts} 次）。{reason}')
            connect(c, delay=min(c.restarts - 1, 3))
            return True

        async def pump(c: Chan, piece: bytes) -> bool:
            """把一段声音交给这一路。返回 False 表示这一路已经放弃了。"""
            c.recent.append((c.pos, piece))
            c.pos += len(piece) // 2
            while c.recent and c.pos - c.recent[0][0] > keep_samples:
                c.recent.popleft()
            if not c.on:
                return False
            if c.connecting is None and c.stream.error and not await reconnect(c, c.stream.error):
                return False
            if c.connecting is not None:             # 正在连（刚开始，或者中途重连）：声音已经留在 recent 里了
                if not c.connecting.done():
                    return True
                ok, c.connecting = c.connecting.result(), None
                if not ok:
                    return await reconnect(c, c.stream.error or '没连上')
                # 连上了。新连接从“上一句定稿结束的地方”开始听：之前已经出了定稿的不重复送，没出定稿的一点不漏。
                held = [(at, data) for at, data in c.recent if at + len(data) // 2 > c.done_until]
                c.shift[0] = (held[0][0] if held else c.pos) / rate
                for _, data in held:
                    await c.stream.feed(data)
                if c.restarts:
                    await notice('实时识别重新连上了。')
                return True
            await c.stream.feed(piece)
            return True

        if source_problem:
            self.error = f'读不到声音（{source_problem}）'
            await notice(f'读不到这条线路的录音设备，这通电话没有转写也没有录音。{source_problem}')
        elif self._stream_cls is None:
            self.error = self._load_problem or '没有配置实时识别（见 config.toml 的 [asr_realtime.profiles] 和 docs/接入.md）'
            await notice(f'实时识别没有开始：{self.error}。{keep}')
        else:
            for c in chans:
                connect(c)
        stats = ChannelStats() if src.channels >= 2 else None
        recorder, first_audio = None, None
        try:
            if not source_problem:
                samplers = [Downsampler(src.rate, rate) for _ in roles]
                async for data in src.chunks():
                    if recorder is None:         # 真有声音了才建录音文件
                        recorder = WavRecorder(self.recording, src.rate, src.channels)
                        first_audio = round(clock(), 2)
                    recorder.write(data)
                    parts = split_channels(data, src.channels)
                    if stats:
                        stats.add(parts[0], parts[1])
                    if not any(c.on for c in chans):
                        if self.live:
                            continue             # 识别放弃了，录音接着录
                        break
                    monos = parts[:2] if self.split else [mix_down(parts)]
                    for c, d, m in zip(chans, samplers, monos):
                        await pump(c, d.feed(m).tobytes())
            else:
                while not getattr(src, 'stopped', True):  # 没有声音也把这通电话的起止记下来
                    await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.error = f'声音中断（{type(e).__name__}：{e}）'[:160]
            log.warning('通话 %s %s', self.call_id[:8], self.error)
            await notice(f'录音设备的声音断了，这通电话后面的内容没有转写。{type(e).__name__}')
        finally:
            duration = round(clock(), 1)
            if recorder:
                recorder.close()
            try:
                await src.close()
            except Exception:
                pass
            pending = [c.connecting for c in chans if c.connecting is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)        # 把结果收掉，免得日志里出现“异常没有人取”
            await asyncio.gather(*(c.stream.finish() for c in chans if c.stream is not None), return_exceptions=True)     # 等最后一句的定稿回来
            billed = [st.billed_seconds for st in used if st.billed_seconds is not None]
            if not self.error:
                self.error = next((c.stream.error for c in chans if c.on and c.stream is not None and c.stream.error), '')
            if self.live:
                self.audio = {**(stats.summary() if stats and stats.n else {}), 'dropped_chunks': int(getattr(src, 'dropped', 0) or 0),
                              'device': getattr(src, 'opened_as', ''), 'open_failures': int(getattr(src, 'open_failures', 0) or 0),
                              'gaps': int(getattr(src, 'gaps', 0) or 0), 'first_audio_t': first_audio}
                if not getattr(src, 'received', 1) and not self.error:
                    self.error = f"整通电话都没读到声音（{getattr(src, 'problem', '') or '原因不明'}）"
                log.info('通话 %s 声音统计：%s', self.call_id[:8], json.dumps(self.audio, ensure_ascii=False))
            await emit({'type': 'call_end', 'call_id': self.call_id, 'duration': duration,
                        'asr': {'model': model, 'billed_seconds': billed, 'error': self.error,
                                'connect_ms': [st.connect_ms for st in used if st.connect_ms is not None],
                                'restarts': sum(c.restarts for c in chans)},
                        **({'audio': self.audio} if self.audio else {})})
