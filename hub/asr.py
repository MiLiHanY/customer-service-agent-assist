"""挂断后的整段识别（出定稿）。统一接口 recognise()，识别服务由使用方自己接。

为什么要有这一步：通话中的实时识别要快，准确率让了步；挂断后不赶时间，用整段录音再识别一遍，文字更准，
质检和打分以它为准，同时拿它和实时转写逐句对照（两份识别差别大的句子会提示“先回听再判断”）。
开源版不带任何厂商的整段识别：没有配置时这一步跳过，质检直接用实时转写。

要接自己的识别服务，写一个类照下面的 FileASR 实现，然后在 config.toml 里指给它：

    [postcall_asr]
    provider = "my_file_asr"

    [asr_providers.my_file_asr]
    adapter = "my_package.my_module:MyFileASR"    # 模块路径:类名
    key_name = "my_asr"                           # 可选：keys.toml 的 [api_keys] 里的名字
    # 其余的项原样交给你的类（spec）

这里另外提供三样现成的：mono_wav()（双声道合成单声道）、wav_pieces()（太长的录音切成几段）、
align()（把定稿按实时转写的句子切开，得到“每句话的定稿版本”和两份识别的吻合程度）。
"""
from __future__ import annotations

import difflib
import importlib
import io
import logging
import wave
from dataclasses import asdict, dataclass
from pathlib import Path

from .textutil import HAN, pinyin_list

log = logging.getLogger('hub.asr')
CHUNK_SECONDS = 150          # 录音太长要分段时，每段大约这么长，切在两句话之间


@dataclass
class ASRResult:
    ok: bool
    text: str = ''
    engine: str = ''
    total_ms: int = 0
    audio_seconds: float | None = None
    parts: int = 1
    error: str = ''

    def log_payload(self) -> dict:
        d = asdict(self)
        d['chars'] = len(d.pop('text'))
        return d


class FileASR:
    """整段识别的基类。"""
    name = 'none'

    def __init__(self, name: str, spec: dict, api_key: str, trust_env: bool = False):
        """name：config.toml 里 [asr_providers.*] 的名字。spec：那一节的内容。api_key：按 key_name 取到的密钥，没有配就是空字符串。
        trust_env：要不要走电脑上设的系统代理（config.toml 的 [network]）。"""
        self.name, self.spec, self._key, self.trust_env = name, spec, api_key, trust_env

    async def recognise(self, path: Path, gaps: list[float] | None = None, timeout: float = 120) -> ASRResult:
        """识别一个录音文件（wav 或 mp3）。gaps 是实时转写里每句话结束的时间（秒），录音要分段送时可以切在这些地方。
        成功返回 ASRResult(ok=True, text=全文, engine=模型名)；失败返回 ok=False 并把原因写进 error，不要抛异常。"""
        raise NotImplementedError

    def describe(self) -> dict:
        return {'name': self.name}

    async def close(self):
        pass


def mono_wav(raw: bytes) -> bytes:
    """双声道的录音先合成单声道再送去识别：左右各是一方，合起来才是完整的对话，文件也小一半。
    两路相加（不是取平均），超出范围的截平。不是 16 位双声道的原样返回。"""
    from array import array
    with wave.open(io.BytesIO(raw)) as w:
        rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
        if channels < 2 or width != 2:
            return raw
        samples = array('h')
        samples.frombytes(w.readframes(w.getnframes()))
    left, right = samples[0::channels], samples[1::channels]
    mixed = array('h', (32767 if v > 32767 else -32768 if v < -32768 else v for v in map(int.__add__, left, right)))
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(mixed.tobytes())
    return buf.getvalue()


def wav_pieces(path: Path, gaps: list[float] | None = None, max_bytes: int = 7_000_000) -> list[bytes]:
    """把一个 WAV 录音变成一段或几段单声道的 WAV，每段不超过 max_bytes（很多接口对一次请求的大小有上限）。
    要分段时优先切在两句话之间（gaps）。"""
    gaps = gaps or []
    raw = mono_wav(path.read_bytes())
    with wave.open(io.BytesIO(raw)) as w:
        rate, width, channels, frames = w.getframerate(), w.getsampwidth(), w.getnchannels(), w.getnframes()
        duration = frames / rate
        max_seconds = max(1.0, max_bytes / (rate * width * channels) - 1)
        if duration <= max_seconds:
            cuts = [0.0, duration]
        else:
            step = min(CHUNK_SECONDS, max_seconds)
            cuts, at = [0.0], 0.0
            while duration - at > step:
                target = at + step
                near = [g for g in gaps if at + step * 0.5 < g <= target]      # 优先切在两句话之间
                at = max(near) if near else target
                cuts.append(at)
            cuts.append(duration)
        out = []
        for a, b in zip(cuts, cuts[1:]):
            w.setpos(int(a * rate))
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as piece:
                piece.setnchannels(channels)
                piece.setsampwidth(width)
                piece.setframerate(rate)
                piece.writeframes(w.readframes(int((b - a) * rate)))
            out.append(buf.getvalue())
        return out


def build_file_asr(cfg) -> FileASR | None:
    name = cfg.section('postcall_asr').get('provider', 'none')
    if name in ('', 'none'):
        return None
    spec = cfg.raw.get('asr_providers', {}).get(name)
    if not spec:
        log.error('config.toml 里没有 [asr_providers.%s]，挂断后不做整段识别', name)
        return None
    module_name, _, class_name = str(spec.get('adapter', '')).partition(':')
    try:
        cls = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError, ValueError) as e:
        log.error('[asr_providers.%s] 的 adapter 装不上（要写成 "模块路径:类名"）：%s：%s。挂断后不做整段识别', name, type(e).__name__, e)
        return None
    return cls(name, spec, cfg.api_key(str(spec.get('key_name', ''))) if spec.get('key_name') else '', trust_env=cfg.use_system_proxy)


# ---- 把定稿按实时转写的句子切开 ----
@dataclass
class Aligned:
    text: str = ''          # 这句话在定稿里的版本
    agree: float = 1.0      # 两份识别按读音的吻合程度，0 到 1


def align(utts: list[dict], final_text: str) -> dict[str, Aligned]:
    """按读音把两份文字对齐。每句话的定稿版本，是定稿里从这句的第一个对上的字到下一句第一个对上的字之前。"""
    f_pos = [i for i, ch in enumerate(final_text) if HAN.match(ch)]
    f_py = pinyin_list(final_text)
    r_py: list[str] = []
    bounds = []
    for u in utts:
        py = pinyin_list(u['text'])
        bounds.append((u['utt_id'], len(r_py), len(r_py) + len(py)))
        r_py += py
    if not f_py or not r_py:
        return {u['utt_id']: Aligned('', 0.0) for u in utts}
    matcher = difflib.SequenceMatcher(None, r_py, f_py, autojunk=False)
    r2f: dict[int, int] = {}
    for a, b, size in matcher.get_matching_blocks():
        for k in range(size):
            r2f[a + k] = b + k
    firsts, lasts, agrees = [], [], []
    for _, start, end in bounds:
        matched = [r2f[i] for i in range(start, end) if i in r2f]
        firsts.append(min(matched) if matched else None)
        lasts.append(max(matched) if matched else None)
        agrees.append(round(len(matched) / (end - start), 2) if end > start else 1.0)
    # 每句话在定稿原文里从哪个位置开始。两句之间没对上的那段文字，按句末标点分给前后两句。
    n = len(bounds)
    begin: list[int | None] = [None] * n
    prev_last = None
    for k in range(n):
        if firsts[k] is None:
            continue
        if prev_last is None:
            begin[k] = 0
        else:
            lo, hi = f_pos[prev_last] + 1, f_pos[firsts[k]]
            cut = max(final_text.rfind(p, lo, hi) for p in '。？！?!')
            begin[k] = cut + 1 if cut >= 0 else hi
        prev_last = lasts[k]
    nxt = len(final_text)        # 没对上任何字的句子，定稿版本是空的
    for k in range(n - 1, -1, -1):
        if begin[k] is None:
            begin[k] = nxt
        else:
            nxt = begin[k]
    out: dict[str, Aligned] = {}
    for k, (utt_id, _, _) in enumerate(bounds):
        finish = begin[k + 1] if k + 1 < n else len(final_text)
        out[utt_id] = Aligned(final_text[begin[k]:finish].strip(), agrees[k])
    return out
