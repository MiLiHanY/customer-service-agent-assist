"""打分规则、禁语词表、情绪词表的载入和词表匹配。

文件在 rules\\ 下。它们是演示用的默认规则：项目、分值、秒数和词条都要按使用方自己的质检标准改，改文件就行，不用改程序。

词表怎么匹配（两份词表写的是同一套办法）：
  先按句末标点把一句话拆成分句，再去掉分句里的标点和空格；
  “整句”要求整个分句就是这个说法（“不知道。”算，“我不知道您说的是哪个场馆”不算）；其余在分句里找；
  词条带“局部排除模式”的，排除的那段文字要盖住命中的那段才算排除（“不能保证全额退款”里的“保证…退款”）。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger('hub.rules')

_END = re.compile(r'[。！？!?；;\n]+')
_NOISE = re.compile(r'[\s，,、：:“”"\'‘’（）()《》〈〉【】\[\]—…·~～\-]+')
# 政务服务热线：来电人会直接说号码或者别的叫法。匹配前统一换成词表里的占位写法。这是公开的服务热线短号，不是谁的电话
_HOTLINE = re.compile(r'12345|一二三四五|幺二三四五')


def clauses(text: str) -> list[str]:
    """拆成分句，去掉句内标点和空格。"""
    out = []
    for part in _END.split(text or ''):
        part = _NOISE.sub('', _HOTLINE.sub('〔政务热线〕', part))
        if part:
            out.append(part)
    return out


@dataclass
class Entry:
    id: str
    label: str                      # 词或句式
    pattern: re.Pattern
    mode: str = '需要上下文'         # 整句 / 单独出现 / 需要上下文
    level: int = 0                  # 情绪词：这条证据最多支持升到第几档
    handle: str = ''                # 禁语：主管确认 / 自动候选强句
    group: str = ''                 # 类别或档位的名字
    note: str = ''                  # 排除条件（给主管看的文字）
    excludes: list[re.Pattern] = field(default_factory=list)

    @property
    def strong(self) -> bool:
        return self.handle == '自动候选强句'


@dataclass
class Hit:
    entry: Entry
    clause: str                     # 命中的分句（去了标点的）
    words: str                      # 命中的那几个字


def _entry(raw: dict, **more) -> Entry | None:
    try:
        return Entry(id=str(raw['id']), label=str(raw.get('词或句式', '')), pattern=re.compile(raw['模式']),
                     mode=str(raw.get('匹配方式', '需要上下文')), handle=str(raw.get('处理', '')),
                     note='；'.join(raw['排除条件']) if isinstance(raw.get('排除条件'), list) else str(raw.get('排除条件', '')),
                     excludes=[re.compile(x) for x in raw.get('局部排除模式') or []], **more)
    except (KeyError, re.error) as e:
        log.warning('词表里有一条读不了，跳过：%s（%s）', raw.get('id'), e)
        return None


def match(entries: list[Entry], text: str) -> list[Hit]:
    """一句话命中了哪些词条。同一词条在一句话里只算一次。"""
    hits, seen = [], set()
    for clause in clauses(text):
        for e in entries:
            if e.id in seen:
                continue
            found = [e.pattern.fullmatch(clause)] if e.mode == '整句' else e.pattern.finditer(clause)
            barred = [x.span() for ex in e.excludes for x in ex.finditer(clause)]
            # 一个分句里可能先有一处被排除的、后面又有一处真的（“不能保证退款，但是我保证给您退钱”），所以每一处都看
            m = next((m for m in found if m and not any(a <= m.start() and b >= m.end() for a, b in barred)), None)
            if not m:
                continue
            seen.add(e.id)
            hits.append(Hit(e, clause, m.group(0)))
    return hits


URGENT_ALERTS = ('W06', 'W07', 'W08')      # 词表里说的“现场伤害、警情优先处置”：报警、受伤、摔倒


class Rules:
    """生效的那一套规则。文件缺了或者读不了，对应的功能就不做，不影响通话。"""

    def __init__(self, folder: Path):
        self.folder = folder
        self.scoring: dict = {}
        self.items: dict[str, dict] = {}        # Q01…Q08
        self.banned: list[Entry] = []
        self.tiers: list[dict] = []             # 情绪四档：{级, 档位, 显示, 颜色}
        self.emotion: list[Entry] = []          # 着急、不满、激动三档的词
        self.neutral: list[Entry] = []          # 平稳档的词（降档时算缓和的表达）
        self.alerts: list[Entry] = []           # 主管预警词
        self.urgent: set[str] = set()           # 要优先处置的预警词编号
        self.version = ''
        self.problems: list[str] = []
        self.load()

    def _read(self, name: str) -> dict:
        path = self.folder / name
        try:
            return json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as e:
            self.problems.append(f'{name} 读不了：{e}')
            log.warning('规则文件 %s 读不了：%s', path, e)
            return {}

    def load(self):
        self.problems = []
        self.scoring = self._read('打分规则.json')
        self.items = {p['编号']: p for p in self.scoring.get('项目') or [] if p.get('编号')}
        ban = self._read('禁语词表.json')
        self.banned = [e for c in ban.get('类别') or [] for raw in c.get('条目') or []
                       if (e := _entry(raw, group=str(c.get('类别', ''))))]
        emo = self._read('情绪词表.json')
        self.tiers = [{'级': int(t.get('级', 0)), '档位': t.get('档位', ''), '显示': t.get('显示', ''), '颜色': t.get('颜色', '')}
                      for t in emo.get('四档') or []]
        self.emotion, self.neutral = [], []
        for t in emo.get('四档') or []:
            for raw in t.get('条目') or []:
                e = _entry(raw, level=int(t.get('级', 0)), group=str(t.get('档位', '')))
                if e:
                    (self.emotion if e.level > 0 else self.neutral).append(e)
        self.alerts = [e for raw in (emo.get('主管预警') or {}).get('条目') or [] if (e := _entry(raw, group='主管预警'))]
        self.urgent = set(URGENT_ALERTS)
        # 补充的常见说法（见那个文件里的说明）。和词表分开放，词表本身不动
        if (self.folder / '情绪词表-补充.json').exists():
            extra = self._read('情绪词表-补充.json')
            for t in extra.get('四档') or []:
                for raw in t.get('条目') or []:
                    e = _entry(raw, level=int(t.get('级', 0)), group=str(t.get('档位', '')) + '（补充）')
                    if e:
                        (self.emotion if e.level > 0 else self.neutral).append(e)
            for raw in (extra.get('主管预警') or {}).get('条目') or []:
                e = _entry(raw, group='主管预警（补充）')
                if e:
                    self.alerts.append(e)
                    if raw.get('优先'):
                        self.urgent.add(e.id)
        self.version = str(self.scoring.get('版本') or emo.get('版本') or '')
        log.info('规则已载入（%s）：打分 %s 项共 %s 分，禁语 %s 条，情绪词 %s 条，预警词 %s 条', self.version or '没有版本号', len(self.items),
                 sum(int(p.get('分值', 0)) for p in self.items.values()), len(self.banned), len(self.emotion) + len(self.neutral), len(self.alerts))

    def threshold(self, item: str, key: str, default: float) -> float:
        try:
            return float((self.items.get(item) or {}).get('阈值', {}).get(key, default))
        except (TypeError, ValueError):
            return default

    def points(self, item: str) -> int:
        return int((self.items.get(item) or {}).get('分值', 0))

    def name(self, item: str) -> str:
        return str((self.items.get(item) or {}).get('名称', item))
