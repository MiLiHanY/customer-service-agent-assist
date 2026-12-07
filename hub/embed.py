"""向量检索：把话术段落和来电人的话都变成向量，按相似度找最接近的段落。

向量由使用方自己配的接口算：任何 OpenAI 协议的 /embeddings 接口都行，在 config.toml 的 [embedding] 里填
base_url、model、dimensions、key_name（开源版不预置任何厂商；没有配就不做向量检索，实时确认退回“带整份话术”）。
段落的向量算一次就存到 data\\embeddings\\ 里，话术没变就不重算；来电人的每句话现算，一次请求。
"""
from __future__ import annotations

import hashlib
import json
import math
import operator
import time
from pathlib import Path

import httpx

BATCH = 10      # 一次请求最多带几条。不少接口的上限是 10


def _unit(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(map(operator.mul, vec, vec))) or 1.0
    return [v / norm for v in vec]


class Embedder:
    def __init__(self, api_key: str, spec: dict | None = None, trust_env: bool = False):
        spec = spec or {}
        self._key = api_key
        self.base = str(spec.get('base_url') or '').rstrip('/')
        self.model = str(spec.get('model') or '')
        self.dimensions = int(spec.get('dimensions', 1024))
        # 连接留着不关（默认 5 秒不用就关，下次又要重新握手，每次都要多等一会儿）
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=30, write=20, pool=10), trust_env=trust_env,
                                       limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=300))
        self.last_ms = 0
        self.tokens = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """返回和 texts 一一对应的单位向量。出错时抛 RuntimeError，文字里不含 key。"""
        out: list[list[float]] = []
        t0 = time.monotonic()
        for i in range(0, len(texts), BATCH):
            chunk = [t if t.strip() else '（空）' for t in texts[i:i + BATCH]]
            try:
                r = await self._http.post(f'{self.base}/embeddings', headers={'Authorization': f'Bearer {self._key}'},
                                          json={'model': self.model, 'input': chunk, 'dimensions': self.dimensions, 'encoding_format': 'float'})
            except httpx.HTTPError as e:
                raise RuntimeError(f'连不上向量接口：{type(e).__name__}') from None
            if r.status_code != 200:
                raise RuntimeError(f'向量接口返回 HTTP {r.status_code}：{r.text[:200]}')
            body = r.json()
            rows = sorted(body.get('data') or [], key=lambda d: d.get('index', 0))
            if len(rows) != len(chunk):
                raise RuntimeError(f'向量接口返回了 {len(rows)} 条，应该是 {len(chunk)} 条')
            out += [_unit(d['embedding']) for d in rows]
            self.tokens += int((body.get('usage') or {}).get('total_tokens') or 0)
        self.last_ms = int((time.monotonic() - t0) * 1000)
        return out

    async def close(self):
        await self._http.aclose()


class VectorIndex:
    """段落向量表。search() 给出最接近的几个段落和相似度（0 到 1，越大越像）。"""

    def __init__(self, passages: list[dict], vectors: dict[int, list[float]]):
        self.rows = [(int(p['id']), vectors[int(p['id'])]) for p in passages if int(p['id']) in vectors]

    def search(self, query_vec: list[float], k: int = 5) -> list[tuple[int, float]]:
        scored = [(pid, sum(map(operator.mul, query_vec, vec))) for pid, vec in self.rows]
        scored.sort(key=lambda x: -x[1])
        return [(pid, round(score, 4)) for pid, score in scored[:k]]


def passage_text(p: dict) -> str:
    """送去算向量的文字：小节名加正文。小节名能帮着区分“哪个场馆的票价”这类问题。"""
    section = (p.get('section') or '').strip()
    text = p['text'][:2000]          # 图上的须知有的几千字，算向量只取前面一段
    return f'{section}：{text}' if section else text


def cache_path(data_dir: Path, model: str, dimensions: int, passages: list[dict]) -> Path:
    digest = hashlib.sha256('\n'.join(f'{p["id"]}|{passage_text(p)}' for p in passages).encode('utf-8')).hexdigest()[:16]
    return data_dir / 'embeddings' / f'{model}-{dimensions}-{digest}.json'


async def passage_vectors(embedder: Embedder, passages: list[dict], data_dir: Path) -> tuple[dict[int, list[float]], bool]:
    """取所有段落的向量。有缓存用缓存，没有就算一遍存起来。返回 (向量表, 这次是不是新算的)。"""
    path = cache_path(data_dir, embedder.model, embedder.dimensions, passages)
    if path.exists():
        try:
            return {int(k): v for k, v in json.loads(path.read_text(encoding='utf-8')).items()}, False
        except (ValueError, OSError):
            pass
    # 话术增补加进来的图片段落会让这份缓存对不上。原来那些文字段落的向量不用重算：从只含它们的那份旧缓存里取，只算新增的。
    table: dict[int, list[float]] = {}
    base = [p for p in passages if not p.get('image')]
    if len(base) != len(passages):
        old = cache_path(data_dir, embedder.model, embedder.dimensions, base)
        if old.exists():
            try:
                table = {int(k): v for k, v in json.loads(old.read_text(encoding='utf-8')).items()}
            except (ValueError, OSError):
                table = {}
    missing = [p for p in passages if int(p['id']) not in table]
    vectors = await embedder.embed([passage_text(p) for p in missing])
    table.update({int(p['id']): [round(x, 5) for x in v] for p, v in zip(missing, vectors)})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(table), encoding='utf-8')
    return table, True
