"""声音来源和几个不依赖第三方包的声音小工具。

声音来源的统一约定：chunks() 一段一段地给出声音，每段约 100 毫秒，16 位有符号整数、小端、多声道交错。
  FileSource    把一个 WAV 文件按真实速度放出来，当成一通来电（用来在没有线路的时候试实时识别）
  DeviceSource  读电脑上的录音设备（线路的声音从这里进来）。底下用 win_audio.py，只支持 Windows；别的系统要自己写一个同样约定的来源
"""
from __future__ import annotations

import asyncio
import logging
import operator
import time
import wave
from array import array
from pathlib import Path


class FileSource:
    kind = 'file'
    live = False            # 不是真电话：识别不通时没必要把文件放完

    def __init__(self, path: Path, speed: float = 1.0, chunk_ms: int = 100):
        self.path = path
        self.speed = max(0.1, float(speed or 1))
        with wave.open(str(path)) as w:
            if w.getsampwidth() != 2:
                raise ValueError('只支持 16 位的 WAV')
            self.rate, self.channels, self.frames = w.getframerate(), w.getnchannels(), w.getnframes()
        self.duration = self.frames / self.rate
        self.chunk_frames = int(self.rate * chunk_ms / 1000)

    async def chunks(self):
        """按真实速度（或倍速）给出声音。声音还没“说到”的部分不会提前给。"""
        t0 = time.monotonic()
        sent = 0
        with wave.open(str(self.path)) as w:
            while sent < self.frames:
                data = w.readframes(self.chunk_frames)
                if not data:
                    break
                sent += len(data) // (2 * self.channels)
                wait = sent / self.rate / self.speed - (time.monotonic() - t0)
                if wait > 0:
                    await asyncio.sleep(wait)
                yield data

    async def open(self):
        pass

    def stop(self):
        pass

    async def close(self):
        pass


log = logging.getLogger('seat.audio')


def open_capture(name_contains: str, rate: int, channels: int, chunk_ms: int):
    """打开 Windows 的录音设备。单独成一个函数，是为了在没有 Windows 的地方测试时能换成假的。"""
    from .win_audio import Capture
    return Capture(name_contains, rate, channels, chunk_ms)


def list_capture_endpoints() -> dict:
    """这台电脑上现在有哪些录音设备，按状态分开：{'在用': [...], '已停用': [...], '未插入': [...]}。
    用的是 win_audio.py 里现成的枚举。哪一类读不出来，就把出错原因放在那一类里，不影响别的。"""
    from . import win_audio
    result = {}
    with win_audio._enumerator() as enum:
        for label, state in (('在用', 1), ('已停用', 2), ('未插入', 8)):
            try:
                result[label] = [{'name': r['name'], 'rate': r['rate'], 'channels': r['channels']}
                                 for r in win_audio._endpoints(enum, 'capture', state)]
            except Exception as e:
                result[label] = f'读不出来（{type(e).__name__}：{e}）'[:160]
    return result


def describe_endpoints(found: dict) -> str:
    parts = []
    for label, rows in found.items():
        if isinstance(rows, str):
            parts.append(f'{label}：{rows}')
        elif rows:
            parts.append(f'{label}：' + '、'.join(f"{r['name']}（{r['rate']} Hz，{r['channels']} 声道）" for r in rows))
    return '；'.join(parts) or '一个录音设备都没有'


def pick_endpoint(found: dict, hint: str) -> tuple[str, str]:
    """从“在用”的录音设备里挑线路用的那一个。返回 (设备名称, 是怎么挑中的)；挑不出来名称为空。
    先按名称里含 hint；没有的话，如果恰好只有一个 16 kHz 双声道的设备，就认它（电话设备的声卡常是这个格式，电脑自带的一般不是）。"""
    active = found.get('在用')
    if not isinstance(active, list):
        return '', ''
    for r in active:
        if hint and hint.casefold() in r['name'].casefold():
            return r['name'], '按名称'
    same_format = [r for r in active if r['rate'] == 16000 and r['channels'] == 2]
    if len(same_format) == 1:
        return same_format[0]['name'], '按格式（16 kHz 双声道，名称对不上）'
    return '', ''


class DeviceSource:
    """线路的录音设备。打不开不放弃：通话期间每半秒重试一次，中途断了也会重新打开，直到 stop()。
    每次状态变化（打不开、接上了、断了）通过 on_status(文字) 告诉外面。"""
    kind = 'live'           # 中枢按这个认“真电话”：只有真电话计入成绩和报表
    live = True             # 真电话：识别不通也要把录音录完
    speed = 1.0
    RETRY = 0.5

    def __init__(self, name_contains: str, rate: int = 16000, channels: int = 2, chunk_ms: int = 100):
        self.name_contains = name_contains
        self.rate, self.channels, self.chunk_ms = rate, channels, chunk_ms
        self.dropped = 0
        self.received = 0           # 收到了多少段声音
        self.open_failures = 0      # 打开失败了多少次
        self.gaps = 0               # 中途断了多少次
        self.problem = ''           # 最近一次打不开或断开的原因
        self.opened_as = ''         # 实际打开的设备名称
        self.on_status = None
        self._cap = None
        self._stop = False
        self._listed = False

    async def _tell(self, text: str):
        log.info('%s', text)
        if self.on_status:
            try:
                await self.on_status(text)
            except Exception:
                pass

    async def _try_open(self) -> str:
        """试着打开一次。成功返回空字符串，失败返回原因。"""
        name, how = self.name_contains, '按名称'
        try:
            cap = open_capture(name, self.rate, self.channels, self.chunk_ms)
            await asyncio.to_thread(cap.start)
        except Exception as first:
            reason = f'{type(first).__name__}：{first}'[:160]
            try:        # 看看电脑上现在到底有哪些录音设备
                found = await asyncio.to_thread(list_capture_endpoints)
            except Exception as e:
                found = None
                if not self._listed:
                    log.info('列不出录音设备：%s：%s', type(e).__name__, e)
            if found is not None:
                if not self._listed:
                    log.info('打不开“%s”（%s）。电脑上现在的录音设备：%s', self.name_contains, reason, describe_endpoints(found))
                name, how = pick_endpoint(found, self.name_contains)
                if name and how != '按名称':
                    try:
                        cap = open_capture(name, self.rate, self.channels, self.chunk_ms)
                        await asyncio.to_thread(cap.start)
                    except Exception as second:
                        self._listed = True
                        return f'{type(second).__name__}：{second}'[:160]
                    self._cap, self.opened_as = cap, name
                    log.info('声卡已打开：%s（%s）', name, how)
                    return ''
            self._listed = True
            return reason
        self._cap, self.opened_as = cap, name
        log.info('声卡已打开：%s', name)
        return ''

    async def open(self):
        """先试一次。打不开也不报错，chunks() 里会接着试。"""
        self.problem = await self._try_open()
        if self.problem:
            self.open_failures += 1
            await self._tell(f'还读不到线路的录音设备，正在重试。{self.problem}')

    async def chunks(self):
        while not self._stop:
            if self._cap is None:
                await asyncio.sleep(self.RETRY)
                if self._stop:
                    break
                problem = await self._try_open()
                if problem:
                    self.open_failures += 1
                    self.problem = problem
                    continue
                self.problem = ''
                await self._tell(f'线路的录音设备接上了（试了 {self.open_failures + self.gaps} 次之后）。')
            try:
                data = await asyncio.to_thread(self._cap.read, 0.3)
            except Exception as e:
                self.gaps += 1
                self.problem = f'{type(e).__name__}：{e}'[:160]
                await self._release()
                await self._tell(f'录音设备的声音断了，正在重新连接。{self.problem}')
                continue
            if data:
                self.received += 1
                yield data

    def stop(self):
        self._stop = True

    @property
    def stopped(self) -> bool:
        return self._stop

    async def _release(self):
        cap, self._cap = self._cap, None
        if cap is not None:
            self.dropped += int(getattr(cap, 'dropped', 0) or 0)
            try:
                await asyncio.to_thread(cap.stop)
            except Exception:
                pass

    async def close(self):
        self._stop = True
        await self._release()


class ChannelStats:
    """一通电话里左右两个声道各有多少声音、像不像同一路。用来弄清这条线路的两个声道分别是谁。"""
    ACTIVE = 200.0          # 一段（约 100 毫秒）的均方根超过这个值，算“这一段有人说话”

    def __init__(self):
        self.n = 0
        self.sq = [0, 0]
        self.cross = 0
        self.peak = [0, 0]
        self.segments = {'只有左': 0, '只有右': 0, '都有': 0, '都没有': 0}

    def add(self, left: array, right: array):
        if not left:
            return
        sl, sr = sum(map(operator.mul, left, left)), sum(map(operator.mul, right, right))
        self.n += len(left)
        self.sq[0] += sl
        self.sq[1] += sr
        self.cross += sum(map(operator.mul, left, right))
        self.peak[0] = max(self.peak[0], max(left), -min(left))
        self.peak[1] = max(self.peak[1], max(right), -min(right))
        a, b = (sl / len(left)) ** 0.5 > self.ACTIVE, (sr / len(right)) ** 0.5 > self.ACTIVE
        self.segments['都有' if a and b else '只有左' if a else '只有右' if b else '都没有'] += 1

    def summary(self) -> dict:
        if not self.n:
            return {}
        norm = (self.sq[0] * self.sq[1]) ** 0.5
        return {'rms_left': round((self.sq[0] / self.n) ** 0.5, 1), 'rms_right': round((self.sq[1] / self.n) ** 0.5, 1),
                'peak_left': self.peak[0], 'peak_right': self.peak[1],
                'correlation': round(self.cross / norm, 3) if norm else None, 'segments': dict(self.segments)}


def split_channels(data: bytes, channels: int) -> list[array]:
    """交错的多声道 → 每个声道一个数组。"""
    samples = array('h')
    samples.frombytes(data)
    if channels == 1:
        return [samples]
    return [samples[c::channels] for c in range(channels)]


def mix_down(parts: list[array]) -> array:
    if len(parts) == 1:
        return parts[0]
    n = len(parts)
    return array('h', (sum(vals) // n for vals in zip(*parts)))


class Downsampler:
    """整数倍降采样（例如 16000 → 8000）。先做一个很短的平滑再抽取；跨段时记住上一段的尾巴。"""

    def __init__(self, src_rate: int, dst_rate: int):
        if src_rate % dst_rate:
            raise ValueError(f'只支持整数倍降采样，{src_rate} → {dst_rate} 不行')
        self.factor = src_rate // dst_rate
        self._tail = array('h')

    def feed(self, samples: array) -> array:
        if self.factor == 1:
            return samples
        buf = self._tail + samples
        f = self.factor
        usable = (len(buf) // f) * f
        out = array('h', (sum(buf[i:i + f]) // f for i in range(0, usable, f)))
        self._tail = buf[usable:]
        return out


def rms(samples: array) -> float:
    if not samples:
        return 0.0
    return (sum(v * v for v in samples) / len(samples)) ** 0.5


class WavRecorder:
    """把一通电话的声音原样存成 WAV（挂断后上传给中枢，用来回听和出定稿）。"""

    def __init__(self, path: Path, rate: int, channels: int):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._w = wave.open(str(path), 'wb')
        self._w.setnchannels(channels)
        self._w.setsampwidth(2)
        self._w.setframerate(rate)

    def write(self, data: bytes):
        self._w.writeframes(data)

    def close(self):
        try:
            self._w.close()
        except Exception:
            pass
