"""文字处理：读音、固定用语比对、脱敏。"""
from __future__ import annotations

import re
from functools import lru_cache

from pypinyin import lazy_pinyin

HAN = re.compile(r'[一-鿿]')
NOT_HAN = re.compile(r'[^一-鿿]')


def han(text: str) -> str:
    return NOT_HAN.sub('', text or '')


def han_count(text: str) -> int:
    return len(HAN.findall(text or ''))


@lru_cache(maxsize=20000)
def _pinyin_of(ch: str) -> str:
    return lazy_pinyin(ch)[0]


def pinyin_list(text: str) -> list[str]:
    return [_pinyin_of(c) for c in han(text)]


def pinyin_grams(text: str) -> set[str]:
    """按读音切成两字和三字片段。同音错字（开园 / 开源）会得到相同的片段。"""
    s = pinyin_list(text)
    return {' '.join(s[i:i + 2]) for i in range(len(s) - 1)} | {' '.join(s[i:i + 3]) for i in range(len(s) - 2)}


def coverage(needle: str, haystack: str) -> float:
    """needle 这句话有多大比例（按读音）出现在 haystack 里，0 到 1。"""
    want = pinyin_grams(needle)
    if not want:
        return 0.0
    return round(len(want & pinyin_grams(haystack)) / len(want), 2)


# ---- 来电人口述的号码：不打码 ----
# 默认：来电人说出来的手机号、证件号不打码。理由：遇到有人受伤这类紧急情况，坐席没记或者记错时，
# 系统里必须留着完整的号码。所以文字稿、界面、数据库、管理页，以及发给模型和向量接口的文字，都保留原样
# （用云端识别的话，通话的声音本来就发给了云端）。这是一个要使用方自己拿主意的取舍，不是技术限制。
# 开关：config.toml 的 [privacy] mask_spoken_numbers。要求发往云端的文字里不带号码时改成 true；
# 那时也只影响发往云端的文字，界面和数据库里仍然是原文。
MASK_SPOKEN = False
_ID_CARD = re.compile(r'(?<!\d)\d{17}[\dXx](?!\d)')
_LONG_DIGITS = re.compile(r'(?<!\d)\d{7,}(?!\d)')


def mask_sensitive(text: str) -> str:
    """发往云端的文字过一遍这里。默认原样返回；MASK_SPOKEN 打开时才把手机号、证件号、长数字串换掉。"""
    if not MASK_SPOKEN:
        return text or ''
    text = _ID_CARD.sub('〔证件号〕', text or '')
    return _LONG_DIGITS.sub(lambda m: '〔号码' + m.group(0)[-2:] + '〕' if len(m.group(0)) >= 11 else '〔数字串〕', text)


# ---- 线路带来的来电号码：存完整的 ----
# 默认存完整号码，因为可能要回拨。通话记录（calls.caller）、侧边栏、管理页显示完整号码。
# 日志和事件留痕是给排查用的，仍然只写前三后四。开关：config.toml 的 [privacy] mask_caller_number。
MASK_CALLER = False


def caller_number(number) -> str:
    """来电号码，存进通话记录和给界面显示用。默认完整；MASK_CALLER 打开时只留前三后四。"""
    text = re.sub(r'[^\d+*]', '', str(number or ''))[:20]
    return mask_phone(text) if MASK_CALLER and '*' not in text else text


def mask_phone(number: str) -> str:
    """号码只保留前三后四。日志和事件留痕里用这个。"""
    if '*' in (number or ''):
        return number
    digits = re.sub(r'\D', '', number or '')
    if len(digits) >= 7:
        return digits[:3] + '****' + digits[-4:]
    return '*' * len(digits)


# ---- 口语里的填充词，检索前去掉 ----
_FILLERS = ['我想问一下', '我想咨询一下', '想问一下', '问一下', '咨询一下', '麻烦问一下', '请问一下', '请问',
            '你好', '您好', '那个', '这个', '就是说', '就是', '咱们', '我们', '然后', '的话', '是不是', '是吧', '对吧']
_FILLER_RE = re.compile('|'.join(sorted(map(re.escape, _FILLERS), key=len, reverse=True)))
_INTERJECTION = re.compile(r'[哎嗯啊呃哦呀吧呢嘛哈唉诶欸]')


def strip_fillers(text: str) -> str:
    return _INTERJECTION.sub('', _FILLER_RE.sub('', text or ''))


_ACK = re.compile(r'^(好的?|行|可以|知道了?|明白了?|谢谢|再见|拜拜|没有了?|没了|对|是的?|稍等|等一下|我知道了)+$')


def is_small_talk(text: str) -> bool:
    """寒暄、应答、道别：不值得去查话术，也不值得问模型。"""
    core = _INTERJECTION.sub('', han(strip_fillers(text)))
    return len(core) < 3 or bool(_ACK.match(core))


# ---- 核对模型抄的“原话”是不是真在那一段话术里 ----
# 实时确认时让模型在给段落号的同时，抄出那一段里回答问题的那几个字；这里核对这几个字确实在那一段里。
# 比的时候不看标点、空格、表格竖线和全角半角：模型抄表格里的一行时，常把竖线换成空格或逗号。
_QUOTE_GAP = re.compile(r'(?:…|\.{2,}|。{2,}|～|~|\|)+')
_NUMERIC = set('0123456789零〇一二三四五六七八九十百千万两半')


def _plain(text: str) -> tuple[str, list[int]]:
    """只留汉字、字母、数字（全角转半角、字母小写），同时记下每个字在原文里的位置。"""
    import unicodedata
    out, where = [], []
    for i, ch in enumerate(text or ''):
        for c in unicodedata.normalize('NFKC', ch):
            if c.isalnum():
                out.append(c.lower())
                where.append(i)
    return ''.join(out), where


def locate_quote(text: str, quote: str, min_len: int = 4) -> dict | None:
    """quote 是不是 text 里的原话。是：返回 {'how': 怎么对上的, 'shown': 原文里对应的那几个字}；不是：None。
    how：exact 整句都在；pieces 用“……”连起来的几处都在，而且先后和原文一样（至少对上七成）；close 多了、少了、改了个别字，八成五以上对得上。
    后两种里只要有一个数字对不上就不认。shown 一律取自话术原文，不用模型写的字。
    太短的不认（少于 min_len 个字，例如只抄了“可以”两个字，哪一段里都有）；整段话术本身很短时放宽到 2 个字。"""
    body, where = _plain(text)
    want, _ = _plain(quote)
    if not body or not want:
        return None
    floor = 2 if len(body) < 12 else min_len
    if len(want) < floor:
        return None

    def span(a: int, n: int) -> str:
        i, j = where[a], where[a + n - 1] + 1
        for left, right in ('（）', '()', '【】', '《》', '“”', '「」'):      # 括号、引号只抄了一半的，补齐
            piece = text[i:j]
            if piece.count(left) > piece.count(right) and text[j:j + 1] == right:
                j += 1
            elif piece.count(right) > piece.count(left) and i > 0 and text[i - 1] == left:
                i -= 1
        return text[i:j].strip()

    at = body.find(want)
    if at >= 0:
        return {'how': 'exact', 'shown': span(at, len(want))}
    # 分在两三处、中间用省略号连起来的
    pieces = [p for p in (_plain(x)[0] for x in _QUOTE_GAP.split(quote or '')) if len(p) >= 2]
    if len(pieces) > 1:
        found, at = [], 0
        for piece in pieces:                         # 每一处都要在上一处的后面找到：不许把别处的字倒着拼过来
            hit = body.find(piece, at)
            found.append((hit, len(piece)))
            if hit >= 0:
                at = hit + len(piece)
        hit = [(a, n) for a, n in found if a >= 0]
        wrong_number = any(a < 0 and set(p) & _NUMERIC for (a, _), p in zip(found, pieces))     # 对不上的那一处里有数字：不认
        if hit and not wrong_number and sum(n for _, n in hit) >= 0.7 * len(want) and max(n for _, n in hit) >= floor:
            return {'how': 'pieces', 'shown': ' …… '.join(span(a, n) for a, n in hit)}
    # 抄的时候改了、多了、少了个别字：在原文里找到最像的那一截，对得上八成五以上才算；数字一个都不许错
    # （“13:25”和“13:55”只差一个字，意思完全不同）
    from difflib import SequenceMatcher
    anchor = SequenceMatcher(None, want, body, autojunk=False).find_longest_match(0, len(want), 0, len(body))
    if anchor.size < min(6, len(want)):
        return None
    lo = max(0, anchor.b - anchor.a - 3)
    window = body[lo:anchor.b - anchor.a + len(want) + 3]
    blocks = [b for b in SequenceMatcher(None, want, window, autojunk=False).get_matching_blocks() if b.size >= 2]
    covered = set()
    for b in blocks:
        covered.update(range(b.a, b.a + b.size))
    if len(want) < 8 or len(covered) < 0.85 * len(want) or any(c in _NUMERIC for i, c in enumerate(want) if i not in covered):
        return None
    first, last = blocks[0], blocks[-1]
    return {'how': 'close', 'shown': span(lo + first.b, last.b + last.size - first.b)}
