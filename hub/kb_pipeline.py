"""本地话术版本比对。段落位置从 1 起算，与跨版本引用的稳定 id 分开。"""
from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from html import escape
from itertools import zip_longest
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
BLIP = '{http://schemas.openxmlformats.org/drawingml/2006/main}blip'
VML_IMAGE = '{urn:schemas-microsoft-com:vml}imagedata'
STATES = {'active', 'suspect_void', 'suspect_expired', 'void', 'deleted'}
TERMINAL = {'void', 'deleted'}
KINDS = ('same', 'changed', 'added', 'removed')


def _grey(run):
    props = run.find(W + 'rPr')
    if props is None:
        return False
    mark = props.find(W + 'highlight')
    if mark is not None and mark.get(W + 'val') in ('lightGray', 'darkGray'):
        return True
    color = props.find(W + 'color')
    value = color.get(W + 'val', '') if color is not None else ''
    if not re.fullmatch(r'[a-fA-F0-9]{6}', value):
        return False
    rgb = [int(value[i:i + 2], 16) for i in (0, 2, 4)]
    return min(rgb) >= 160 and max(rgb) - min(rgb) <= 12


def _paragraph(p):
    # 先按原提取器的顺序标灰、归一空白，再剔除整行/表格中的灰段。
    # 例如全灰的单元格，原提取器仍会留下单元格两侧的分隔符。
    groups = []
    pictures = []
    for run in p.iter(W + 'r'):
        grey = _grey(run)
        # 字色只作用于文字。原件的图 41 恰在一个带灰色字色、没有文字的 run 中。
        for node in run.iter():
            if node.tag == BLIP and node.get(R + 'embed'):
                pictures.append(node.get(R + 'embed'))
            elif node.tag == VML_IMAGE and node.get(R + 'id'):
                pictures.append(node.get(R + 'id'))
        value = ''.join((n.text or '') if n.tag == W + 't' else '\t'
                        for n in run if n.tag in (W + 't', W + 'tab'))
        if value:
            if groups and groups[-1][0] == grey:
                groups[-1][1].append(value)
            else:
                groups.append((grey, [value]))
    pieces = []
    for grey, runs in groups:
        raw = ''.join(runs)
        if grey and raw.strip():
            raw = raw[:len(raw) - len(raw.lstrip())] + '〔灰〕' + raw.strip() + '〔/灰〕' + raw[len(raw.rstrip()):]
        pieces.append(raw)
    return re.sub(r'[ \t　]+', ' ', ''.join(pieces)).strip(), pictures


def _document_lines(body):
    for child in body:
        if child.tag == W + 'p':
            yield _paragraph(child)
        elif child.tag == W + 'tbl':
            for row in child.iter(W + 'tr'):
                cells, refs = [], []
                for cell in row.findall(W + 'tc'):
                    paragraphs = []
                    for p in cell.iter(W + 'p'):
                        value, pictures = _paragraph(p)
                        if value:
                            paragraphs.append(value)
                        refs.extend(pictures)
                    cells.append(' '.join(paragraphs))
                yield ' | '.join(cells), refs


def _head(line):
    return bool(re.match(r'\d+\s*[、.．)）]', line) or line.endswith(('？', '?'))
                or (len(line) < 45 and line.endswith(('：', ':'))))


def parse_docx(path) -> dict:
    """读取正文和正文表格。near_passage 是新稿中的段序，空文档的图片可为 None。"""
    passages, images = [], []
    skipped = 0
    with ZipFile(path) as archive:
        body = ET.fromstring(archive.read('word/document.xml')).find(W + 'body')
        if body is None:
            raise ValueError('Word 文件缺少正文')
        rels_path = 'word/_rels/document.xml.rels'
        rels = ET.fromstring(archive.read(rels_path)) if rels_path in archive.namelist() else []
        targets = {r.get('Id'): r.get('Target') for r in rels
                   if r.get('Type', '').endswith('/image') and r.get('TargetMode') != 'External'}
        lines = []
        for raw, refs in _document_lines(body):
            clean, count = re.subn(r'〔灰〕.*?〔/灰〕', '', raw, flags=re.S)
            skipped += count
            parts = clean.split('\n')
            lines.extend((s.strip(), refs if i == len(parts) - 1 else []) for i, s in enumerate(parts))
        front = [s for s, _ in lines if s][:7]
        # 有固定前言的原模板跳过七行。无前言的补稿也可以从第一条业务开始。
        template = len(front) == 7 and sum(front[i].startswith(label) for i, label in
                                           ((2, '开头语'), (5, '等待用语'), (6, '结束语'))) >= 2
        sections = set(front[1].split()) if template else set()
        section, open_head, visible = '', False, 0
        last_pos = None
        pending = []
        media = {}
        for line, refs in lines:
            pos = None
            if line:
                visible += 1
                if template and visible <= 7:
                    pass
                elif line in sections or re.fullmatch(r'[一二三四五六七八九十]+、.{2,24}', line):
                    section, open_head, last_pos = line, False, None
                else:
                    heading = _head(line)
                    if heading or not open_head or len(passages[-1]['text']) > 420 or passages[-1]['text'].count('\n') >= 6:
                        passages.append({'section': section, 'text': line, 'images': []})
                        open_head = heading
                    else:
                        passages[-1]['text'] += '\n' + line
                    pos = last_pos = len(passages)
                    for picture in pending:
                        picture['near_passage'] = pos
                        passages[-1]['images'].append(picture['index'])
                    pending.clear()
            for ref in refs:
                if ref not in targets:
                    raise ValueError('正文中的图片缺少内嵌资源')
                member = posixpath.normpath(posixpath.join('word', unquote(targets[ref]))).lstrip('/')
                if member not in media:
                    media[member] = hashlib.sha256(archive.read(member)).hexdigest()
                anchor = pos or last_pos
                picture = {'index': len(images) + 1, 'sha256': media[member],
                           'ext': Path(member).suffix.lower().lstrip('.'), 'near_passage': anchor}
                images.append(picture)
                if anchor:
                    passages[anchor - 1]['images'].append(picture['index'])
                else:
                    pending.append(picture)
    return {'passages': passages, 'images': images, 'skipped_gray': skipped}


# 将一个日期、时刻、小数或带区号的电话作为一个数字值展示。中文数词仅在数量语境匹配。
PHONE = (r'(?:[+＋]86[- －]?)?(?:1[3-9]\d[ －-]?\d{4}[ －-]?\d{4}|[（(]?0\d{2,3}[)）]?[ －-]?\d{7,8}'
         r'|[48]00[ －-]?\d{3}[ －-]?\d{4})')
DATE = r'(?:\d{4}[年./-])?\d{1,2}月\d{1,2}[日号]?|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}'
CLOCK = r'\d{1,2}[:：]\d{2}(?:[:：]\d{2})?|\d{1,2}[点时]\d{1,2}分'
NUMBER = re.compile(PHONE + '|' + DATE + '|' + CLOCK +
                    r'|\d{1,3}(?:[,，]\d{3})+(?:[.．]\d+)?[%％]?|\d+(?:[.．]\d+)?[%％]?'
                    r'|[零〇一二两三四五六七八九十百千万]+(?=[元角分折年月日号点时])')


def _tokens(text):
    pos = 0
    for m in NUMBER.finditer(text):
        yield from text[pos:m.start()]
        yield ('number', m.group())
        pos = m.end()
    yield from text[pos:]


def _numeric_key(s):
    value = unicodedata.normalize('NFKC', s)
    if re.fullmatch(PHONE, value):
        return re.sub(r'\D', '', value)
    if re.fullmatch(r'\d{4}[-/.]\d{1,2}[-/.]\d{1,2}', value):
        return re.sub(r'[-/.]', '-', value)
    return value.replace(',', '')


def _number_changes(old, new):
    if old == new:
        return []
    a, b = list(_tokens(old)), list(_tokens(new))
    result = []
    for op, i, j, k, l in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == 'equal':
            continue
        for x, y in zip_longest((s[1] for s in a[i:j] if isinstance(s, tuple)),
                                (s[1] for s in b[k:l] if isinstance(s, tuple)), fillvalue=''):
            if _numeric_key(x) != _numeric_key(y):
                result.append({'old': x, 'new': y})
    return result


def _spans(old, new):
    if old == new:
        return [{'op': 'equal', 'text': old}] if old else []
    result = []
    for op, i, j, k, l in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op == 'equal':
            result.append({'op': op, 'text': old[i:j]})
        else:
            if i < j:
                result.append({'op': 'delete', 'text': old[i:j]})
            if k < l:
                result.append({'op': 'insert', 'text': new[k:l]})
    return result


def _plain(s):
    return ''.join(c for c in s if not (c.isspace() or unicodedata.category(c).startswith('P')))


def _align(old, new):
    """先锁定完全相同的段落，再在剩余内容中做确定性的一对一配对。"""
    pairs, used = {}, set()
    for with_section in (True, False):
        groups = defaultdict(list)
        waiting = defaultdict(list)
        for i, p in enumerate(old):
            if i not in used:
                groups[(p['section'] if with_section else '', p['text'])].append(i)
        for j, p in enumerate(new):
            if j not in pairs:
                waiting[(p['section'] if with_section else '', p['text'])].append(j)
        # 重复的「请出示凭证」等短答，优先跟它旁边能唯一识别的段落走。
        ambiguous = []
        for key, indices in waiting.items():
            candidates = groups[key]
            if len(candidates) == len(indices) == 1:
                pairs[indices[0]] = candidates[0]
                used.add(candidates[0])
            elif candidates:
                ambiguous.append((indices, candidates))
        for indices, candidates in ambiguous:
            ranked = []
            for j in indices:
                for i in candidates:
                    neighbors = sum(pairs.get(j + offset) == i + offset for offset in (-1, 1))
                    ranked.append((old[i]['state'] in TERMINAL, -neighbors, abs(i - j), j, i))
            for _, _, _, j, i in sorted(ranked):
                if j not in pairs and i not in used:
                    pairs[j] = i
                    used.add(i)
    # 已作废/已删除的行可按原文识别，但不借它的号给一段相似的新业务。
    left = {i: _plain(p['text']) for i, p in enumerate(old) if i not in used and p['state'] not in TERMINAL}
    right = {j: _plain(p['text']) for j, p in enumerate(new) if j not in pairs}
    candidates = []
    for j, b in right.items():
        skeleton = NUMBER.sub('#', new[j]['text'])
        matcher = SequenceMatcher(None, '', b, autojunk=False)
        for i, a in left.items():
            same_section = old[i]['section'] == new[j]['section']
            if a == b and (a or same_section):
                score = 1.0
            elif same_section and '#' in skeleton and NUMBER.sub('#', old[i]['text']) == skeleton:
                score = 0.98
            elif not a or not b:
                continue
            elif min(len(a), len(b)) >= 12 and (a in b or b in a) and same_section:
                ratio = min(len(a), len(b)) / max(len(a), len(b))
                if ratio < 0.28:
                    continue
                score = 0.62 + 0.35 * ratio
            else:
                threshold = 0.62 if same_section else 0.78
                matcher.set_seq1(a)
                if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
                    continue
                score = matcher.ratio()
                if score < threshold:
                    continue
            candidates.append((-score, not same_section, abs(i - j), j, i))
    for _, _, _, j, i in sorted(candidates):
        if j not in pairs and i not in used:
            pairs[j] = i
            used.add(i)
    return pairs


def _id(value):
    if isinstance(value, bool) or not re.fullmatch(r'[1-9]\d*', str(value)) or int(value) >= 1000:
        raise ValueError('文字段落号须在 1 到 999 之间，图片请送入图片比对')
    return int(value)


def _item(pid, old, new, i, j, moved=False):
    a, b = old['text'] if old else '', new['text'] if new else ''
    old_section, new_section = old['section'] if old else '', new['section'] if new else ''
    if old is None:
        kind = 'added'
    elif new is None:
        kind = 'removed'
    else:
        kind = 'same' if a == b and old_section == new_section else 'changed'
    numbers = _number_changes(a, b)
    spans = _spans(a, b)
    equal_chars = sum(len(s['text']) for s in spans if s['op'] == 'equal')
    return {
        'id': pid, 'kind': kind, 'section': new_section if new else old_section,
        'old_section': old_section, 'new_section': new_section, 'old_text': a, 'new_text': b,
        'old_state': old['state'] if old else None,
        'suggested_state': 'suspect_void' if kind == 'removed' else (old['state'] if old else 'active'),
        'old_position': i, 'new_position': j, 'moved': moved,
        'similarity': round(2 * equal_chars / (len(a) + len(b)), 4),
        'spans': spans, 'numbers_changed': numbers,
        'trivial': kind == 'changed' and a != b and old_section == new_section and _plain(a) == _plain(b)
                   and not numbers,
        'images': list(new.get('images', [])) if new else [],
    }


def diff_versions(current, new) -> dict:
    old = [dict(p, id=_id(p['id']), state=p.get('state', 'active'), section=p.get('section', '')) for p in current]
    new = [dict(p, section=p.get('section', '')) for p in new]
    if len(new) > 999:
        raise ValueError('新稿超过 999 个文字段落，文字段落号已用尽')
    if len({p['id'] for p in old}) != len(old):
        raise ValueError('现行版有重复的段落号')
    if any(p['state'] not in STATES for p in old):
        raise ValueError('现行版有未知的段落状态')
    if any(not isinstance(p['text'], str) or not p['text'].strip() or not isinstance(p['section'], str)
           for p in old + new):
        raise ValueError('段落正文须为非空文字，栏目须为文字')
    pairs = _align(old, new)
    old_order = sorted(pairs.values())
    new_order = [pairs[j] for j in sorted(pairs)]
    moved = {i for i, k in zip(new_order, old_order) if i != k}
    next_id = max((p['id'] for p in old), default=0) + 1
    items, retained = [], []
    for j, p in enumerate(new):
        if j in pairs:
            i = pairs[j]
            items.append(_item(old[i]['id'], old[i], p, i + 1, j + 1, i in moved))
        else:
            if next_id >= 1000:
                raise ValueError('文字段落号已用尽，无法分配新增段落')
            items.append(_item(next_id, None, p, None, j + 1))
            next_id += 1
    matched = set(old_order)
    for i, p in enumerate(old):
        if i not in matched:
            if p['state'] in TERMINAL:
                retained.append({**p, 'old_position': i + 1})
            else:
                items.append(_item(p['id'], p, None, i + 1, None))
    summary = {kind: sum(x['kind'] == kind for x in items) for kind in KINDS}
    summary.update(moved=len(moved), trivial=sum(x['trivial'] for x in items),
                   numbers_changed=sum(bool(x['numbers_changed']) for x in items))
    return {'items': items, 'summary': summary, 'retained': retained}


def _row(pid, section, text, state):
    digest = hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()[:16]
    return {'id': pid, 'section': section, 'text': text, 'hash': digest, 'state': state}


def to_rows(diff, decisions) -> list[dict]:
    """未决定的项按拒绝处理。新稿相对次序用于已接受的移动和新增。"""
    choices = {}
    known_ids = {p['id'] for p in diff['items']}
    for key, value in decisions.items():
        pid = _id(key)
        if pid not in known_ids or value not in ('accept', 'reject') or pid in choices:
            raise ValueError(f'段落 {pid} 的决定无效或重复')
        choices[pid] = value
    fixed = {}
    ordered = {}
    incoming = {}
    for p in diff['items']:
        pid, kind = p['id'], p['kind']
        accept = choices.get(pid) == 'accept'
        if kind == 'added' and not accept:
            continue
        if kind == 'removed' or not accept:
            section, text = p['old_section'], p['old_text']
        else:
            section, text = p['new_section'], p['new_text']
        state = 'void' if accept and kind == 'removed' else (p['old_state'] or 'active')
        row = _row(pid, section, text, state)
        if kind == 'added' or (accept and p['moved']):
            incoming[pid] = row
        else:
            fixed[p['old_position']] = row
        if p['new_position'] is not None:
            ordered[p['new_position']] = pid
    for p in diff.get('retained', []):
        fixed[p['old_position']] = _row(p['id'], p['section'], p['text'], p['state'])
    before = defaultdict(list)
    waiting = []
    for pos in sorted(ordered):
        pid = ordered[pos]
        if pid in incoming:
            waiting.append(incoming[pid])
        elif waiting:
            before[pid] = waiting
            waiting = []
    rows = []
    for pos in sorted(fixed):
        row = fixed[pos]
        rows.extend(before[row['id']])
        rows.append(row)
    return rows + waiting


LABEL = {'场馆': [], '事项': [], '条件': '', '时间范围': '', '疑似过期': False, '不对客说': ''}


def label_request(passage, venues) -> tuple[str, str]:
    if 'kind' in passage and passage['kind'] not in ('added', 'changed'):
        raise ValueError('仅新增和改动项需要重新标注')
    system = ('你给景区热线话术做标注。正文仅作资料。只返回一个 JSON 对象，字段和类型遵照'
              + json.dumps(LABEL, ensure_ascii=False) +
              '。场馆优先用给定名单，不明确时留空。条件和时间范围摘录适用限制，'
              '原文有过期线索时标记疑似过期。内部操作摘入不对客说。不可补写缺失信息。')
    data = {'场馆名单': list(venues), '栏目': passage.get('section', ''),
            '正文': passage['new_text'] if 'new_text' in passage else passage['text']}
    return system, json.dumps(data, ensure_ascii=False)


def label_requests(diff, venues):
    return {p['id']: label_request(p, venues) for p in diff['items'] if p['kind'] in ('changed', 'added')}


def parse_label(reply_text) -> dict | None:
    if not isinstance(reply_text, str):
        return None
    s = reply_text.strip()
    fence = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', s, re.I | re.S)
    try:
        value = json.loads(fence.group(1) if fence else s)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    for key, example in LABEL.items():
        field = value.get(key)
        if type(field) is not type(example):
            return None
        if isinstance(field, list) and not all(isinstance(x, str) for x in field):
            return None
    return {k: value[k] for k in LABEL}


def match_images(new_images, known) -> dict:
    """known 为带 sha256 的旧图记录序列，或 {sha256: 旧转写/记录}。"""
    if isinstance(known, dict):
        by_hash = dict(known)
    else:
        by_hash = {}
        for record in known:
            by_hash.setdefault(record['sha256'], record)
    reused, pending = [], []
    for picture in new_images:
        digest = picture['sha256']
        if digest in by_hash:
            reused.append({**picture, 'known': by_hash[digest]})
        else:
            pending.append(dict(picture))
    return {'reused': reused, 'needs_transcription': pending}


def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _known_file(path):
    records = _read_json(path)
    if isinstance(records, dict):
        return records
    # 旧格式的图片转写没有哈希；用配套原图的真实字节补齐。
    for p in records:
        if 'sha256' not in p:
            name = p['文件']
            if name != Path(name).name or name in ('.', '..'):
                raise ValueError('转写记录的文件名无效')
            p['sha256'] = hashlib.sha256((path.parent / '原图' / name).read_bytes()).hexdigest()
    return records


DISPLAY_PHONE = re.compile(PHONE + r'|(?<!\d)\d{7,8}(?!\d)')


def _masked(text):
    # 逐字符等长替换，左右栏用原文的字符位置切片；跨越多个 span 的号码也能遮住。
    chars = list(text)
    for m in DISPLAY_PHONE.finditer(text):
        digits = [i for i in range(m.start(), m.end()) if text[i].isdigit()]
        for i in digits[2:-2]:
            chars[i] = '*'
    return ''.join(chars)


def _side(p, side):
    source = _masked(p[side + '_text'])
    if not source:
        return '<p class="empty">此版本无此段</p>'
    chunks = []
    pos = 0
    for span in p['spans']:
        op = span['op']
        if (side == 'old' and op == 'insert') or (side == 'new' and op == 'delete'):
            continue
        end = pos + len(span['text'])
        value = escape(source[pos:end])
        if op != 'equal':
            tag = 'del' if op == 'delete' else 'ins'
            value = f'<{tag}>{value}</{tag}>'
        chunks.append(value)
        pos = end
    return '<p>' + ''.join(chunks) + '</p>'


def _card(p, expanded):
    label = {'same': '正文相同', 'changed': '修改', 'added': '新增', 'removed': '疑似作废'}[p['kind']]
    if p['trivial']:
        label = '仅标点或空格'
    if p['moved']:
        label = ('位置调整' if p['kind'] == 'same' else label + ' · 位置调整')
    if p['kind'] == 'same' and p['old_state'] in TERMINAL:
        label += ' · 历史状态'
    changes = []
    for n in p['numbers_changed']:
        a, b = (escape(_masked(n[key])) or '无' for key in ('old', 'new'))
        changes.append(f'<span class="delta">{a} → <b>{b}</b></span>')
    numbers = '<div class="numbers">数字变更 ' + ''.join(changes) + '</div>' if changes else ''
    sides = []
    for side, title in [('old', '现行版'), ('new', '新文档')]:
        pos = p[side + '_position']
        section = escape(_masked(p[side + '_section'])) or '未分栏'
        where = f'第 {pos} 段 · {section}' if pos is not None else '—'
        sides.append(f'<div class="side"><div class="where"><b>{title}</b> {where}</div>{_side(p, side)}</div>')
    section = escape(_masked(p['section'])) or '未分栏'
    snippet = escape(_masked(p['new_text'] or p['old_text']).splitlines()[0])
    flag = ' open' if expanded else ''
    return (f'<details class="card"{flag}><summary><span class="id">#{p["id"]:03}</span>'
            f'<span class="subject"><strong>{section}</strong><small>{snippet}</small></span>'
            f'<span class="badge {p["kind"]}">{label}</span></summary>'
            f'{numbers}<div class="sides">{"".join(sides)}</div></details>')


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eef1f5;color:#1b2430;font:15px/1.6 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
header{background:#14213d;color:white;padding:13px max(5vw,calc((100vw - 1160px)/2));white-space:nowrap;font-weight:650}
header span{border-left:1px solid #8593a9;margin-left:14px;padding-left:14px;color:#c7d5e8;font-weight:400}
main{max-width:1216px;padding:30px 28px 64px;margin:auto}h1,h2,p{margin:0}h1{font-size:clamp(26px,4vw,34px);color:#14213d}
.files{margin:4px 0 20px;color:#4a5565;overflow-wrap:anywhere}.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.tiles a{display:block;color:#4a5565;text-decoration:none;background:white;border:1px solid #d5dae1;border-radius:8px;padding:11px 18px}
.tiles b{display:block;color:#14213d;font:650 28px/1.3 system-ui}.tiles a:first-child{border-left:4px solid #b65e13}.tiles a:first-child b{color:#8a4500}
.group{margin-top:24px;scroll-margin-top:12px}.group h2{font-size:19px;color:#14213d;margin-bottom:8px}.group h2 small{font-size:13px;color:#58677c;font-weight:400;margin-left:8px}
.card,.all{background:white;border:1px solid #d5dae1;border-radius:8px;margin:8px 0;overflow:hidden}
summary{cursor:pointer;list-style:none}summary::-webkit-details-marker{display:none}
.card>summary,.all>summary{display:flex;align-items:center;gap:12px;padding:12px 16px}
summary:after{content:"⌄";margin-left:3px;font-size:17px;color:#495c78}details[open]>summary:after{content:"⌃"}
summary:focus-visible,a:focus-visible{outline:3px solid #1e5bbf;outline-offset:-3px}
.id{color:#31557f;font:600 13px/1.5 Consolas,monospace}.subject{display:flex;align-items:baseline;min-width:0;gap:12px;flex:1}
.subject strong{flex-shrink:0;max-width:40%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.subject small{color:#526073;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge,.delta{border-radius:4px;display:inline-block;padding:1px 7px;font-size:12px;background:#edf2f8;color:#31557f}
.changed{background:#fff1df;color:#804000}.added{background:#e4f4ee;color:#17593d}.removed{background:#fbe9e6;color:#8a2619}
.numbers{padding:8px 16px;background:#fff8ec;border-top:1px solid #f2d3a4;color:#73450c;font-size:13px}
.delta{background:#ffe7c2;color:#683807;margin:2px 4px;font:600 14px/1.55 Consolas,monospace}
.sides{display:grid;grid-template-columns:1fr 1fr;border-top:1px solid #e3e7ed}.side{padding:12px 16px;min-width:0}.side+.side{border-left:1px solid #e3e7ed}
.where{font-size:12px;color:#536175;margin-bottom:5px}.where b{color:#243751;margin-right:6px}.side p{white-space:pre-wrap;overflow-wrap:anywhere}
del{background:#fce0db;color:#812518}ins{background:#d9f1e5;color:#155838;text-decoration:underline}.empty,.all>summary{color:#526073}
.all[open]{padding-bottom:6px}.all .card{margin:6px 12px}.quiet{color:#5b6779;font-size:14px;margin:5px 0}
@media(max-width:700px){main{padding:20px 12px 40px}.tiles{grid-template-columns:1fr 1fr;gap:7px}
.subject{display:block}.subject strong{display:block;max-width:100%}.subject small{display:block}.sides{grid-template-columns:1fr}
.side+.side{border-left:0;border-top:1px solid #e3e7ed}.card>summary{gap:8px;padding:10px}.tiles a{padding:8px 12px}}
"""


def render_html(diff, current_name, new_name):
    groups = {k: [] for k in ('numbers', 'content', 'moves', 'trivial', 'same')}
    for p in diff['items']:
        if p['trivial']:
            key = 'trivial'
        elif p['numbers_changed']:
            key = 'numbers'
        elif p['kind'] != 'same':
            key = 'content'
        else:
            key = 'moves' if p['moved'] else 'same'
        groups[key].append(p)
    groups['numbers'].sort(key=lambda p: p['kind'] != 'changed')
    names = {'numbers': '数字变更', 'content': '其他内容变更', 'moves': '仅调整位置',
             'trivial': '仅标点或空格', 'same': '未变段落'}
    sections = []
    for key, rows in groups.items():
        if not rows:
            continue
        cards = ''.join(_card(p, key in ('numbers', 'content')) for p in rows)
        if key == 'same':
            cards = f'<details class="all"><summary>查看 {len(rows)} 段原文</summary>{cards}</details>'
        sections.append(f'<section class="group" id="{key}"><h2>{names[key]}<small>{len(rows)} 段</small></h2>{cards}</section>')
    tiles = []
    for key, label in [('numbers', '数字变更'), ('content', '其他内容变更'), ('moves', '仅调整位置'), ('trivial', '仅标点或空格')]:
        href = f' href="#{key}"' if groups[key] else ''
        tiles.append(f'<a{href}><b>{len(groups[key])}</b>{label}</a>')
    s = diff['summary']
    counts = f"新增 {s['added']} 段 · 修改 {s['changed']} 段 · 新稿缺少 {s['removed']} 段"
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>话术变更清单</title>'
            f'<style>{STYLE}</style></head><body><header>坐席辅助 · 管理<span>话术库</span></header>'
            f'<main><h1>话术变更清单</h1><p class="files">{escape(_masked(current_name))} → {escape(_masked(new_name))}</p>'
            f'<div class="tiles">{"".join(tiles)}</div><p class="quiet">{counts}</p>{"".join(sections)}</main></body></html>')


def _write_pair(json_path, payload, page):
    pending = []
    try:
        for dst, body in ((json_path, json.dumps(payload, ensure_ascii=False, indent=2)),
                          (json_path.with_suffix('.html'), page)):
            with NamedTemporaryFile(dir=dst.parent, delete=False, mode='w', encoding='utf-8') as f:
                pending.append((Path(f.name), dst))
                f.write(body)
        for tmp, dst in pending:
            tmp.replace(dst)
    finally:
        for tmp, _ in pending:
            tmp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    compare = sub.add_parser('diff', help='生成 JSON 清单和同名的离线 HTML')
    compare.add_argument('document', type=Path)
    compare.add_argument('--current', type=Path, required=True, help='现行段落 JSON；初次演示也可用甲版 docx')
    compare.add_argument('--out', type=Path, required=True)
    compare.add_argument('--known-images', type=Path, help='带哈希的旧图记录，或旁有原图目录的图片转写.json')
    args = parser.parse_args(argv)
    try:
        outputs = {args.out.resolve(), args.out.with_suffix('.html').resolve()}
        inputs = {p.resolve() for p in (args.current, args.document, args.known_images) if p}
        if args.out.suffix.lower() != '.json' or outputs & inputs:
            raise ValueError('清单应为单独的 .json 输出路径')
        if args.current.suffix.lower() == '.docx':
            current = [dict(p, id=i) for i, p in enumerate(parse_docx(args.current)['passages'], 1)]
        else:
            current = _read_json(args.current)
        parsed = parse_docx(args.document)
        diff = diff_versions(current, parsed['passages'])
        known = _known_file(args.known_images) if args.known_images else []
        diff['image_review'] = match_images(parsed['images'], known)
        diff['skipped_gray'] = parsed['skipped_gray']
        page = render_html(diff, args.current.name, args.document.name)
        _write_pair(args.out, diff, page)
    except (OSError, BadZipFile, ET.ParseError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f'无法生成清单（{type(error).__name__}）：{_masked(str(error))}\n')
    print('已生成 JSON 和 HTML。', json.dumps(diff['summary'], ensure_ascii=False))


if __name__ == '__main__':
    main()
