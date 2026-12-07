"""模型调用层。统一接口 complete()，提供方可替换：

- openai：任何 OpenAI 协议的接口，在 config.toml 的 [providers.*] 里配（开源版不预置任何厂商）
- recorded：回放 samples 里写好的应答，不联网、不需要 key。离线演示用的就是它
- mock：程序模拟，只用来在没有录制结果时让流程走通，界面上会标“模拟”

不管哪一种，调用方拿到的都是 LLMResult，都会被记进事件表（耗时、用量、成败）。key 不进日志。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from . import VERSION

log = logging.getLogger('hub.llm')


@dataclass
class LLMResult:
    ok: bool
    data: dict | None = None
    text: str = ''
    provider: str = ''
    model: str = ''
    first_ms: int | None = None     # 发出请求到第一个字
    total_ms: int = 0
    usage: dict = field(default_factory=dict)
    error: str = ''
    simulated: str = ''             # '' 真实调用 / 'recorded' 录制回放 / 'mock' 程序模拟
    attempts: int = 1               # 一共发了几次（连不上会重发）

    def log_payload(self) -> dict:
        d = asdict(self)
        d.pop('text', None)
        return d


def describe_error(e: BaseException | None) -> str:
    """把异常和它背后的原因连成一句。httpx 的 ConnectError 自己常常不带文字，真正的原因（比如 WinError 10054）在它的 __cause__ 里。"""
    parts: list[str] = []
    seen: set[int] = set()
    while e is not None and id(e) not in seen and len(parts) < 4:
        seen.add(id(e))
        text = f'{type(e).__name__} {str(e)[:120]}'.strip()
        if text not in parts:
            parts.append(text)
        e = e.__cause__ or e.__context__
    return ' ← '.join(parts)


def parse_json(text: str) -> dict | None:
    cleaned = (text or '').strip()
    if cleaned.startswith('```'):
        cleaned = cleaned.strip('`')
        cleaned = cleaned[4:] if cleaned.lower().startswith('json') else cleaned
    cleaned = cleaned.strip() or '{}'
    try:
        value = json.loads(cleaned)
    except ValueError:
        a, b = cleaned.find('{'), cleaned.rfind('}')
        if a < 0 or b <= a:
            return None
        try:
            value = json.loads(cleaned[a:b + 1])
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


class Provider:
    name = 'base'
    simulated = ''

    async def complete(self, *, system: str, user: str, max_tokens: int, timeout: float, meta: dict | None = None,
                       retries: int = 0, retry_wait: tuple = (0.2,), first_byte: float = 0) -> LLMResult:
        raise NotImplementedError

    def describe(self) -> dict:
        return {'name': self.name, 'simulated': self.simulated}

    async def close(self):
        pass


class OpenAIProvider(Provider):
    """OpenAI 协议、流式。带 User-Agent 和 Accept；接口返回 400 时去掉可选参数再试一次；整条请求有总时限。"""

    def __init__(self, name: str, spec: dict, api_key: str, trust_env: bool = False):
        self.name = name
        self.spec = spec
        self.model = spec.get('model', '')
        self._key = api_key
        self.base = str(spec.get('base_url', '')).rstrip('/')
        self._optional = True      # 可选参数（JSON 模式、用量、extra_body）还带不带
        self._trust_env = trust_env
        # trust_env=False：直连，不走电脑上设的系统代理（绕一圈代理常常又慢又容易断）
        # 连接留着不关（默认 5 秒不用就关，下次又要重新握手）。只留 60 秒：放得太久，路由器和代理会悄悄把它掐掉，
        # 再拿来用就是干等。来电时 warm() 会先试一下留着的连接还通不通。
        self._client = self._make_client()

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=None, write=20, pool=10), trust_env=self._trust_env,
                                 limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=60))

    async def _recycle(self):
        """换一条全新连接再试。发出去没回应/中途断掉的请求可能把连接留在半开状态，
        留在池子里下次复用还是干等（在一家接口的网关上实际遇到过）。"""
        old, self._client = self._client, self._make_client()
        try:
            await old.aclose()
        except Exception:
            pass

    def describe(self) -> dict:
        return {'name': self.name, 'simulated': '', 'model': self.model, 'base_url': self.base, 'key_set': bool(self._key)}

    async def warm(self):
        """来电时先把到接口的连接建好，第一次确认就不用再等握手。只发一个很小的查询，不产生模型费用。"""
        try:
            await self._client.get(f'{self.base}/models', headers={'Authorization': f'Bearer {self._key}'}, timeout=5)
        except httpx.HTTPError:
            pass

    def _body(self, system: str, user: str, max_tokens: int) -> dict:
        body = {'model': self.model, 'stream': True, 'temperature': 0,
                'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                self.spec.get('max_tokens_param', 'max_tokens'): max_tokens}
        if self._optional:
            if self.spec.get('json_mode', True):
                body['response_format'] = {'type': 'json_object'}
            body['stream_options'] = {'include_usage': True}
            body.update(self.spec.get('extra_body') or {})
        return body

    async def complete(self, *, system, user, max_tokens, timeout, meta=None, retries=0, retry_wait=(0.2,), first_byte=0) -> LLMResult:
        """retries：连不上、连接半路断了、接口说忙（429、5xx）时再发几次；已经开始出字的不重发。
        first_byte：发出去后这么多秒接口还没开始回应，就当这条连接已经死了，换一条新的重发（0 表示不设）。"""
        res = LLMResult(ok=False, provider=self.name, model=self.model)
        if not self._key:
            res.error = f'keys.toml 里没有填 {self.spec.get("key_name", self.name)} 的 key'
            return res
        t0 = time.monotonic()
        left = int(retries)
        while True:
            status, raw = await self._once(system, user, max_tokens, timeout, res, t0, first_byte)
            if status == 400 and self._optional:
                self._optional = False
                log.warning('%s 返回 400，去掉可选参数后重试。接口原话：%s', self.name, raw[:200])
                continue
            again = res.error and not res.text and (status in (-1, 429) or status >= 500)
            if not again or left <= 0:
                break
            wait = retry_wait[min(res.attempts - 1, len(retry_wait) - 1)] if retry_wait else 0
            log.warning('%s 第 %s 次没成（%s），%s 秒后重发', self.name, res.attempts, res.error[:120], wait)
            left -= 1
            res.attempts += 1
            await self._recycle()      # 没回应/断线的那条连接可能已经半死，换全新的再发
            await asyncio.sleep(wait)
        res.total_ms = int((time.monotonic() - t0) * 1000)
        if not res.error:
            res.data = parse_json(res.text)
            if res.data is None:
                res.error = f'输出不是合法 JSON：{res.text[:120]}'
        res.ok = not res.error
        return res

    async def _once(self, system, user, max_tokens, timeout, res: LLMResult, t0: float, first_byte: float = 0) -> tuple[int, str]:
        """发一次。返回（状态码，接口原话）。状态码 -1：没连上，或者连接半路断了；0：超过总时限。"""
        res.text, res.error, res.first_ms = '', '', None
        url = self.base + '/chat/completions'
        headers = {'Authorization': f'Bearer {self._key}', 'Content-Type': 'application/json',
                   'User-Agent': f'agent-assist-hub/{VERSION}', 'Accept': 'text/event-stream'}
        try:
            async with asyncio.timeout(timeout), contextlib.AsyncExitStack() as stack:
                try:
                    async with asyncio.timeout(first_byte or None):
                        r = await stack.enter_async_context(
                            self._client.stream('POST', url, json=self._body(system, user, max_tokens), headers=headers))
                except TimeoutError:
                    # 留着的连接被路由器或代理悄悄掐掉时就是这个样子：发得出去，永远等不到回应
                    res.error = f'发出去 {first_byte:g} 秒接口还没有开始回应'
                    return -1, ''
                if r.status_code != 200:
                    raw = (await r.aread()).decode('utf-8', 'replace')
                    res.error = f'HTTP {r.status_code}：{raw[:200] or "没有返回内容"}'
                    return r.status_code, raw
                lines = r.aiter_lines()
                async for line in lines:
                    if not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == '[DONE]':
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if chunk.get('error'):
                        res.error = f'接口报错：{json.dumps(chunk["error"], ensure_ascii=False)[:200]}'
                        return 200, ''
                    if chunk.get('usage'):
                        u = chunk['usage']
                        res.usage = {'input': u.get('prompt_tokens'), 'output': u.get('completion_tokens'),
                                     'cached': (u.get('prompt_tokens_details') or {}).get('cached_tokens')}
                    choice = (chunk.get('choices') or [{}])[0]
                    piece = (choice.get('delta') or {}).get('content')
                    if piece:
                        if res.first_ms is None:
                            res.first_ms = int((time.monotonic() - t0) * 1000)
                        res.text += piece
                # 把响应剩下的一点读完，这条连接才会留给下一次用。读到 [DONE] 就走的话，httpx 认为这条响应没收完，
                # 会把连接关掉，下一句又得重新握手（真电话里遇到过：预热过的第一次出字很快，后面每次都在重连）。
                try:
                    async with asyncio.timeout(0.5):
                        async for _ in lines:
                            pass
                except TimeoutError:
                    pass
                return 200, ''
        except TimeoutError:
            res.error = f'超过 {timeout:g} 秒没有完成'
            return 0, ''
        except httpx.HTTPError as e:
            res.error = f'连不上接口：{describe_error(e)}'
            return -1, ''

    async def close(self):
        await self._client.aclose()


class RecordedProvider(Provider):
    """回放录制结果。meta 里要有 call_name；实时任务还要有 utt_index（第几句）。没有对应录制时返回空结果。"""
    simulated = 'recorded'

    def __init__(self, task: str, samples_dir: Path):
        self.name = 'recorded'
        self.task = task
        path = samples_dir / ('模型层-录制.json' if task == 'realtime' else '挂断后-录制.json')
        self.data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'calls': {}}
        self.model = self.data.get('model', '')

    def describe(self) -> dict:
        return {'name': 'recorded', 'simulated': 'recorded', 'model': self.model, 'note': self.data.get('说明', '')}

    async def complete(self, *, system, user, max_tokens, timeout, meta=None, retries=0, retry_wait=(0.2,), first_byte=0) -> LLMResult:
        meta = meta or {}
        speed = max(0.1, float(meta.get('speed', 1)))
        res = LLMResult(ok=True, provider='recorded', model=self.model, simulated='recorded', data={})
        call = self.data.get('calls', {}).get(meta.get('call_name', ''))
        rec = None
        if call is not None:
            rec = call.get(str(meta.get('utt_index'))) if self.task == 'realtime' else call
        if not rec:
            res.error = '这通电话没有录制结果'
            res.ok = self.task == 'realtime'      # 实时：当作“没有要更新的”；挂断后：算失败，由调用方决定怎么办
            await asyncio.sleep(0.05)
            return res
        wait = min(float(rec.get('total', 1.0)), timeout)
        await asyncio.sleep(wait / speed)
        res.total_ms = int(wait * 1000)
        if rec.get('first') is not None:
            res.first_ms = int(rec['first'] * 1000)
        res.usage = rec.get('usage') or {}
        if rec.get('ok', True) and rec.get('json') is not None:
            res.data = rec['json']
            res.text = json.dumps(rec['json'], ensure_ascii=False)
        else:
            res.ok, res.data, res.error = False, None, rec.get('error') or '录制时这次调用失败了'
        return res


class MockProvider(Provider):
    """程序模拟。实时：把第一级检索的头名当作确认结果；挂断后：只给一个空壳。界面上会标出“模拟”。"""
    simulated = 'mock'

    def __init__(self, task: str):
        self.name = 'mock'
        self.task = task
        self.model = 'mock'

    async def complete(self, *, system, user, max_tokens, timeout, meta=None, retries=0, retry_wait=(0.2,), first_byte=0) -> LLMResult:
        meta = meta or {}
        await asyncio.sleep(0.3 / max(0.1, float(meta.get('speed', 1))))
        res = LLMResult(ok=True, provider='mock', model='mock', simulated='mock', total_ms=300, first_ms=300)
        if self.task == 'realtime':
            data: dict = {}
            if meta.get('top_candidate'):
                data['段'] = [meta['top_candidate']]
            if meta.get('latest_text') and not meta.get('has_card'):
                data['卡'] = {'诉求': '（模拟）' + meta['latest_text'][:14], '类型': '咨询'}
            res.data = data
        else:
            res.data = {'整理稿': [], '来电诉求': '（模拟）没有接真实模型，这里没有内容', '来电类型': '咨询', '话术核对': [],
                        '需要主管关注': False, '关注原因': '', '工单草稿': None}
        res.text = json.dumps(res.data, ensure_ascii=False)
        return res


def build_provider(task: str, cfg) -> Provider:
    """task: realtime / postcall。按 config.toml 里对应小节的 provider 取。"""
    name = cfg.section(task).get('provider', 'mock')
    if name == 'recorded':
        return RecordedProvider(task, cfg.samples_dir)
    if name == 'mock':
        return MockProvider(task)
    spec = cfg.provider(name)
    if not spec:
        log.error('config.toml 里没有 [providers.%s]，%s 改用模拟', name, task)
        return MockProvider(task)
    return OpenAIProvider(name, spec, cfg.api_key(spec.get('key_name', name)), trust_env=cfg.use_system_proxy)
