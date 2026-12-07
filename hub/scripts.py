"""话术库：版本、段落、状态。第一次启动时载入 samples 里的种子（段落.json），以后的更新走管理页的“话术更新”（kb.py）。

开源版自带的是一份虚构景区的小样例。换成自己的话术：把 samples 里的 段落.json、话术增补.json、固定用语.json 换掉，
删掉 data 目录再启动；格式见 docs/接入.md。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

from .retrieval import LexicalIndex
from .store import Store

log = logging.getLogger('hub.scripts')

# 固定用语：开头语、结束语里坐席必须说到的几句。打分的开头语、结束语两项按它来对（scoring.py，按读音比，标点不影响）。
# 从 samples/固定用语.json 读；没有这个文件时用下面这份通用的。
FIXED_PHRASES = {
    '开头语': ['您好，欢迎来电。', '请问有什么可以帮您？'],
    '结束语': ['您还有其它问题需要咨询吗？', '祝您生活愉快，再见！'],
}

STATE_NAMES = {'active': '现行', 'suspect_void': '疑似作废', 'suspect_expired': '待确认是否过期', 'void': '作废', 'deleted': '已删除'}


def text_hash(text: str) -> str:
    return hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()[:16]


def title_of(text: str, limit: int = 34) -> str:
    first = text.split('\n', 1)[0].strip()
    return first if len(first) <= limit else first[:limit] + '…'


# 场馆名里会出现、但平常说话也常说的两个字：不能凭这些字就认为来电人提到了某个场馆。
# 这是按景区热线攒的一份；换了行业要补，写在 话术增补.json 的“普通词”里，不用改这里。
PLAIN_WORDS = {'活动', '广场', '公园', '乐园', '运动', '绿色', '演出', '景区', '园区', '国际', '整体', '体验', '门票', '游乐',
               '音乐', '世界', '中心', '服务', '儿童', '亲子', '自行', '行车', '租赁', '观光', '电动', '停车', '车场', '游客',
               '交通', '寄存', '美食', '四季', '火车', '生态'}
_NUMBERISH = re.compile(r'[第届一二三四五六七八九十百零〇两0-9]+')

_SENTENCE_END = re.compile(r'(?<=[。；;！？!?])')
MORE = '…（图上还有更多文字）'


def _pieces(text: str, longest: int = 140) -> list[tuple[int, str]]:
    """把一段长文字切成一行一行的；一行太长的（有的图整张是一大段）再按句号、分号切，还长就硬切。返回（第几行，文字）。"""
    out: list[tuple[int, str]] = []
    for n, line in enumerate(text.split('\n')):
        parts = [line] if len(line) <= longest else [x for x in _SENTENCE_END.split(line) if x]
        for part in parts:
            while len(part) > longest:
                cut = max(part.rfind('，', 0, longest), part.rfind('、', 0, longest), part.rfind(' ', 0, longest))
                cut = cut + 1 if cut >= longest // 2 else longest
                out.append((n, part[:cut]))
                part = part[cut:]
            out.append((n, part))
    return out


def excerpt_for(text: str, query: str, limit: int = 600, head: int = 120) -> str:
    """一段很长的图片转写，给模型看哪一截。开头几行（图号、标题、表头）照留；其余的按“和来电人的话有几个相同的两字片段”
    挑最相关的几行，连同它上面那行很短的小标题（例如“收费标准”），按原来的先后排，中间跳过的地方用“……”标出来。
    还有余量就按原来的顺序往后补。来电人的话和哪一行都不沾边时，就只给开头（和原先一样，只是截在整行上）。"""
    def grams(t: str) -> set[str]:
        t = ''.join(c for c in t if c.isalnum())
        return {t[i:i + 2] for i in range(len(t) - 1)}

    segs = _pieces(text)
    want = grams(query or '')
    have = [want & grams(t) for _, t in segs]
    # 每行都有的片段（场馆的名字）不说明问题，只在一两行里出现的（“押金”“停租”）才说明这一行相关：出现的行越多，分量越轻
    lines_with = {g: sum(g in h for h in have) for g in want}
    scores = [sum(1 / lines_with[g] for g in h) for h in have]
    chosen: set[int] = set()
    used = 0
    for i, (_, t) in enumerate(segs):                    # 开头
        if used + len(t) > head and i >= 2:
            break
        chosen.add(i)
        used += len(t) + 1
    for i in sorted((i for i in range(len(segs)) if scores[i] > 0 and i not in chosen), key=lambda i: (-scores[i], i)):
        group = [i - 1, i] if i - 1 not in chosen and i > 0 and len(segs[i - 1][1]) <= 20 else [i]
        cost = sum(len(segs[j][1]) + 1 for j in group)
        if used + cost <= limit:
            chosen.update(group)
            used += cost
    for i, (_, t) in enumerate(segs):                    # 还有余量：按原来的顺序往后补
        if i not in chosen and used + len(t) + 1 <= limit:
            chosen.add(i)
            used += len(t) + 1
        elif i not in chosen:
            break
    out, prev = '', None
    for i in sorted(chosen):
        if prev is not None:
            out += ('\n……\n' if i != prev + 1 else '' if segs[i][0] == segs[prev][0] else '\n')
        out += segs[i][1]
        prev = i
    return out if prev == len(segs) - 1 else out + MORE


class ScriptLibrary:
    def __init__(self, store: Store, samples_dir: Path):
        self.store = store
        self.samples_dir = samples_dir
        self.version: dict | None = None
        self.active: list[dict] = []       # 现行段落：进检索、进提示词、能显示
        self.by_id: dict[int, dict] = {}
        self.index: LexicalIndex | None = None
        self.fixed_phrases = self._load_fixed()
        self.embedder = None               # 向量检索：算向量的客户端
        self.vectors = None                # 向量检索：现行段落的向量表。没准备好时是 None，调用方退回“带整份话术”
        self.vector_note = '没有启用'
        self.venue_marks: dict[str, set[str]] = {}   # 场馆名 → 能认出它的两个字
        self.venue_words: set[str] = set()           # 所有场馆的特征字里，不是普通词的那些
        self.labels: dict[int, dict] = {}      # 每段的场馆、事项、条件、是否疑似过期、不对客说（samples\话术增补.json）
        self.pictures: dict[int, dict] = {}    # 话术原件里的图，按图号
        self.image_base = 1000                 # 图 N 当成一段话术时的段落号是 1000 + N

    def _load_fixed(self) -> dict:
        path = self.samples_dir / '固定用语.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
        except (OSError, ValueError) as e:
            log.warning('固定用语文件读不了，先用通用的：%s', e)
            data = {}
        return {name: [str(x) for x in data.get(name) or default if str(x).strip()] for name, default in FIXED_PHRASES.items()}

    def ensure_seed(self):
        """数据库里还没有话术时，把 samples\\段落.json 作为第一个版本载入。段落号用文件里写的，以后的更新不会改已有段落的号。"""
        if self.store.active_script_version():
            return
        seed = self.samples_dir / '段落.json'
        if not seed.exists():
            log.warning('没有找到话术种子文件 %s，话术库是空的', seed)
            return
        passages = json.loads(seed.read_text(encoding='utf-8-sig'))
        rows = [{'id': int(p['id']), 'section': p.get('section', ''), 'text': p['text'], 'hash': text_hash(p['text']), 'state': 'active'} for p in passages]
        vid = self.store.create_script_version('种子话术（samples/段落.json）', 'samples/段落.json', rows)
        log.info('已载入话术种子：版本 %s，%s 段', vid, len(rows))

    def reload(self):
        self.version = self.store.active_script_version()
        self.active = self.store.passages(self.version['id'], states=('active',)) if self.version else []
        self._load_supplement()
        self.by_id = {p['id']: p for p in self.active}
        self.index = LexicalIndex(self.active)
        log.info('话术版本 %s，现行 %s 段', self.version['id'] if self.version else '无', len(self.active))

    # ---- 话术增补：场馆标注和图片里的内容 ----
    def _load_supplement(self):
        """为什么要有增补：话术原件里常有图（价目表、须知），有的答案只写在图里；段落本身往往只有栏目、没有标明说的是哪个场馆，
        模型分不清“儿童票”是哪一处的。增补文件（samples\\话术增补.json）给每段标上场馆和事项，并把图转写成的文字带进来。
        这里把标注挂到段落上，把有文字的图当成额外的段落加进现行话术。文件不存在就什么都不做。
        “场馆”是按景区的叫法起的名字，意思是“这段话术说的是哪一个对象”：换了行业可以是产品线、网点、套餐。"""
        self.labels, self.pictures, self.venue_marks = {}, {}, {}
        path = self.samples_dir / '话术增补.json'
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as e:
            log.warning('话术增补文件读不了，先不用：%s', e)
            return
        self.image_base = int(data.get('图片段落号起点', 1000))
        self.labels = {int(k): v for k, v in (data.get('段落') or {}).items()}
        known = {p['id'] for p in self.active}
        added = 0
        for pic in data.get('图片') or []:
            n = int(pic['编号'])
            self.pictures[n] = pic
            pid = self.image_base + n
            if not pic.get('当作话术') or pid in known:
                continue
            venues = [v for v in pic.get('场馆') or [] if v]
            self.active.append({'id': pid, 'section': '、'.join(venues), 'state': 'active', 'image': n,
                                'text': f"图 {n}（{pic.get('类型') or '图片'}）{'、'.join(venues)}\n{pic['文字']}"})
            self.labels[pid] = {'场馆': venues, '事项': [], '条件': '', '时间范围': '', '疑似过期': False, '不对客说': '', '相关图片': [n]}
            added += 1
        # 每个场馆名里“别家场馆名里少见”的两个字（萤火虫馆 → 萤火、火虫）：来电人说“萤火馆”也算提到了它。用在“要不要提示追问”的兜底判断里。
        # “游船码头·电动船”这类算游船码头一家，数“少见”时按家数。
        names = sorted({v for lab in self.labels.values() for v in lab.get('场馆') or [] if v}, key=len)
        root = {n: next(m for m in names if n.startswith(m)) for n in names}
        pairs = {n: {n[i:i + 2] for i in range(len(n) - 1) if n[i:i + 2].isalnum()} for n in names}
        homes: dict[str, set[str]] = {}
        for n, grams in pairs.items():
            for g in grams:
                homes.setdefault(g, set()).add(root[n])
        family: dict[str, set[str]] = {}
        for n, grams in pairs.items():
            family.setdefault(root[n], set()).update({g for g in grams if len(homes[g]) <= 2} or {n})
        self.venue_marks = {n: family[root[n]] for n in names}      # 一家共用：说到这一家下面任何一个项目，都算提到了那一家
        # 判断“来电人有没有提到过任何一个场馆”时用的词：上面那些特征字里去掉平常说话也会出现的（活动、广场、十一……）
        plain = PLAIN_WORDS | {str(w) for w in data.get('普通词') or []}
        self.venue_words = {g for marks in self.venue_marks.values() for g in marks if g not in plain and not _NUMBERISH.fullmatch(g)}
        log.info('话术增补已载入：%s 段有场馆标注，%s 张图当作话术（疑似过期 %s 段，带“不对客说”的 %s 段）', len(self.labels) - added, added,
                 sum(1 for v in self.labels.values() if v.get('疑似过期')), sum(1 for v in self.labels.values() if v.get('不对客说')))

    def label_of(self, passage_id: int) -> str:
        """给模型看的一小段标签：场馆、事项、是否疑似过期。没有标注时用原来的栏目。"""
        p, lab = self.by_id.get(passage_id) or {}, self.labels.get(passage_id) or {}
        parts = ['、'.join(lab.get('场馆') or []) or (p.get('section') or '').strip(), '、'.join((lab.get('事项') or [])[:2])]
        if lab.get('疑似过期'):
            parts.append('疑似过期')
        return '｜'.join(x for x in parts if x)

    @staticmethod
    def _for_prompt(p: dict, limit: int = 600, query: str = '') -> str:
        """图上的须知有的几千字，给模型看时截短，不然提示词会大很多。
        只给开头 600 字不行：价目表的价格常在最后几行（遇到过价格和押金写在第 900 字以后的图）。
        所以按来电人的话挑最相关的几行（excerpt_for），字数不变。"""
        text = p['text']
        if not p.get('image') or len(text) <= limit:
            return text
        return excerpt_for(text, query, limit)

    # ---- 向量检索（口语问法上比词面检索找得准得多；两种各有找不到的时候，所以实时确认时两边的结果都带上）----
    async def prepare_vectors(self, cfg):
        """中枢启动后在后台准备段落向量。有缓存就秒好；没有就现算（几百段要等几十秒），算完之前通话照常走老办法。"""
        from .embed import Embedder, VectorIndex, passage_vectors
        spec = cfg.raw.get('embedding', {})
        if not spec.get('base_url') or not spec.get('model'):
            self.vector_note = '没有配置向量接口（config.toml 的 [embedding]），实时确认带整份话术'
            log.info('向量检索没有启用：%s', self.vector_note)
            return
        key = cfg.api_key(str(spec.get('key_name', ''))) if spec.get('key_name') else ''
        if spec.get('key_name') and not key:
            self.vector_note = f"keys.toml 里没有填 {spec.get('key_name')} 的 key，用不了"
            log.warning('向量检索用不了：%s', self.vector_note)
            return
        if not self.active:
            self.vector_note = '话术库是空的'
            return
        try:
            self.embedder = Embedder(key, spec, trust_env=cfg.use_system_proxy)
            self.vector_note = '正在准备段落向量'
            table, fresh = await passage_vectors(self.embedder, self.active, cfg.data_dir)
            self.vectors = VectorIndex(self.active, table)
            self.vector_note = f'已就绪（{len(table)} 段，{self.embedder.model}）'
            log.info('向量检索已就绪：%s 段，%s', len(table), '新算的' if fresh else '用的缓存')
        except Exception as e:
            self.vector_note = f'没准备好：{type(e).__name__}：{e}'[:160]
            log.warning('向量检索%s', self.vector_note)

    async def vector_search(self, text: str, k: int = 8) -> tuple[list[tuple[int, float]], int] | None:
        """返回 ([(段落号, 相似度), …], 用了多少毫秒)。没准备好或者接口出错时返回 None。"""
        if self.vectors is None or self.embedder is None or not text.strip():
            return None
        try:
            vec = (await self.embedder.embed([text]))[0]
        except Exception as e:
            log.warning('向量检索这一次没成：%s', str(e)[:160])
            return None
        return self.vectors.search(vec, k), self.embedder.last_ms

    # ---- 给界面和模型用的几种形式 ----
    def card(self, passage_id: int, score: float | None = None, matched: list | None = None) -> dict | None:
        p = self.by_id.get(int(passage_id))
        if not p:
            return None
        out = {'id': p['id'], 'section': p['section'], 'title': title_of(p['text']), 'text': p['text']}
        lab = self.labels.get(p['id'])
        if lab:      # 场馆和事项给坐席一眼看清这段说的是哪里；疑似过期和不对客说要标出来
            out.update({'venues': lab.get('场馆') or [], 'topics': (lab.get('事项') or [])[:3], 'condition': lab.get('条件') or '',
                        'expired': bool(lab.get('疑似过期')), 'when': lab.get('时间范围') or '', 'internal': lab.get('不对客说') or '',
                        'images': [{'n': n, 'url': f'/script-image/{n}', 'kind': (self.pictures.get(n) or {}).get('类型', '')}
                                   for n in lab.get('相关图片') or [] if n in self.pictures]})
        if p.get('image'):
            out['from_image'] = p['image']
        if score is not None:
            out['score'] = score
        if matched:
            out['matched'] = matched
        return out

    def card_at(self, passage_id: int, version_id: int | None) -> dict | None:
        """某一版话术里的这一段。回看旧通话时用：话术后来改了，旧通话指向的仍然是当时那一版的原文。
        版本就是现行版、没有记版本、或者是图片当成的段落，都直接给现在的。"""
        current = self.card(passage_id)
        if not version_id or (self.version and version_id == self.version['id']) or int(passage_id) >= self.image_base:
            return current
        cache = self.__dict__.setdefault('_old_versions', {})
        if version_id not in cache:
            cache[version_id] = {p['id']: p for p in self.store.passages(version_id)}
        old = cache[version_id].get(int(passage_id))
        if not old:
            return current
        if current and current['text'] == old['text']:
            return current
        out = dict(current) if current else {'id': old['id'], 'section': old.get('section') or ''}
        out.update({'title': title_of(old['text']), 'text': old['text'], 'section': old.get('section') or out.get('section', ''), 'at_version': version_id,
                    'changed_since': True, 'now_text': current['text'] if current else None})
        return out

    def search(self, text: str, k: int, min_score: float) -> list[dict]:
        if not self.index:
            return []
        return [c for c in (self.card(r['id'], r['score'], r.get('matched')) for r in self.index.search(text, k, min_score)) if c]

    def find(self, query: str, k: int = 20) -> list[dict]:
        if not self.index:
            return []
        return [c for c in (self.card(r['id'], r['score'], r.get('matched')) for r in self.index.find(query, k)) if c]

    def sectioned_text(self, ids: list[int], query: str = '') -> str:
        """只带几段给模型看时用：每段前面标出它属于哪个栏目，不然模型分不清“儿童票”说的是哪个场馆。
        query 是来电人最近说的话：太长的图片转写按它挑最相关的几行给模型看。"""
        rows = [self.by_id[i] for i in ids if i in self.by_id]
        return '\n'.join(f"[{p['id']}]" + (f"〔{self.label_of(p['id'])}〕" if self.label_of(p['id']) else '') + f" {self._for_prompt(p, query=query)}" for p in rows)

    def numbered_text(self, ids: list[int] | None = None) -> str:
        """带段落号的话术文本。ids 为空时给全部现行段落。同一版本下逐字相同，放在提示词最前面才能命中缓存。"""
        rows = self.active if ids is None else [self.by_id[i] for i in ids if i in self.by_id]
        return '\n'.join(f"[{p['id']}] {self._for_prompt(p)}" for p in rows)
