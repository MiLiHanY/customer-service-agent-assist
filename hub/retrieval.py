"""第一级：本地检索话术，不调用模型。

现在只有一种做法 lexical（文字加读音匹配），它是基线：坐席或来电人说出话术里的词时能命中，
口语问法（“啥时候开园”）命中差。接口固定为 search()，以后换成“预生成口语问法”或向量检索时只换这个类。
"""
from __future__ import annotations

import math
import re
from collections import Counter

from .textutil import han, pinyin_list, strip_fillers

_DIGITS = re.compile(r'\d+(?:[.:：]\d+)?')


def features(text: str) -> Counter:
    """一段文字的特征：相邻两个字、相邻两个字的读音、数字。"""
    out: Counter = Counter()
    chars = han(text)
    for i in range(len(chars) - 1):
        out['c:' + chars[i:i + 2]] += 1
    py = pinyin_list(chars)
    for i in range(len(py) - 1):
        out['p:' + py[i] + ' ' + py[i + 1]] += 1
    for number in _DIGITS.findall(text or ''):
        out['n:' + number] += 1
    return out


class LexicalIndex:
    K1, B = 1.4, 0.6
    WEIGHT = {'c': 1.0, 'p': 0.5, 'n': 0.6}   # 字形相同比读音相同更可信
    TITLE_BOOST = 2                            # 段落第一行（通常是问题或小标题）算两遍

    def __init__(self, passages: list[dict]):
        self.passages = passages
        self.docs: list[Counter] = []
        df: Counter = Counter()
        for p in passages:
            first_line = p['text'].split('\n', 1)[0]
            f = features(p['text'])
            for k, v in features(first_line).items():
                f[k] += v * (self.TITLE_BOOST - 1)
            self.docs.append(f)
            df.update(f.keys())
        n = max(1, len(passages))
        self.idf = {k: math.log(1 + (n - v + 0.5) / (v + 0.5)) for k, v in df.items()}
        self.lengths = [sum(d.values()) for d in self.docs]
        self.avg_len = (sum(self.lengths) / n) or 1.0
        self.postings: dict[str, list[int]] = {}
        for i, d in enumerate(self.docs):
            for k in d:
                self.postings.setdefault(k, []).append(i)

    def search(self, text: str, k: int = 3, min_score: float = 0.0) -> list[dict]:
        query = features(strip_fillers(text))
        scores: dict[int, float] = {}
        hits: dict[int, set] = {}
        for feat in query:
            idf = self.idf.get(feat)
            if idf is None:
                continue
            w = self.WEIGHT[feat[0]] * idf
            for i in self.postings[feat]:
                tf = self.docs[i][feat]
                norm = tf * (self.K1 + 1) / (tf + self.K1 * (1 - self.B + self.B * self.lengths[i] / self.avg_len))
                scores[i] = scores.get(i, 0.0) + w * norm
                if feat[0] == 'c':
                    hits.setdefault(i, set()).add(feat[2:])
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        out = []
        for i, score in ranked:
            # 至少有两处字面相同，避免只靠一个常见词或一个读音就弹出来
            if score < min_score or len(hits.get(i, ())) < 2:
                continue
            p = self.passages[i]
            out.append({'id': p['id'], 'score': round(score, 2), 'matched': sorted(hits[i])[:6]})
            if len(out) >= k:
                break
        return out

    def find(self, query: str, k: int = 20) -> list[dict]:
        """坐席手动搜索：先找字面包含的，再按相似度补齐。"""
        q = (query or '').strip()
        if not q:
            return []
        out, seen = [], set()
        for p in self.passages:
            pos = p['text'].find(q)
            if pos >= 0:
                out.append({'id': p['id'], 'score': 100.0 - min(pos, 99) * 0.1, 'matched': [q]})
                seen.add(p['id'])
        out.sort(key=lambda r: -r['score'])
        if len(out) < k:
            out += [r for r in self.search(q, k=k, min_score=0.0) if r['id'] not in seen]
            if len(out) < 3 and len(han(q)) >= 2:   # 只打了两三个字时，放宽到一处相同
                for p in self.passages:
                    if p['id'] not in seen and any(ch in p['text'] for ch in (q[i:i + 2] for i in range(len(q) - 1))):
                        out.append({'id': p['id'], 'score': 1.0, 'matched': []})
                        seen.add(p['id'])
        return out[:k]
