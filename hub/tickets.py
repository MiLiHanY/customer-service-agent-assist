"""工单留底。

挂断后，模型在小结里起草的“工单草稿”原先只在通话详情里显示一下，刷新就是它，改不了、也没有状态。
这里把它留成一张工单：人核对、修改、改状态，每一步留痕；从通话能找到工单，从工单能找回通话。
不接外部工单系统：工单就留在管理后台里。要推到自己的工单系统，从这里的数据接出去。

什么时候自动留：来电类型是投诉、求助、建议，或者模型给了工单草稿。咨询类不自动留，主管可以在通话详情里手工建。
模型起草的内容只是草稿（状态“草稿”），有人看过、点了“转待处理”才算一张正式的工单——和“模型的判断只进提请复核”是同一条原则。
"""
from __future__ import annotations

import logging
import re

from .store import now_iso
from .textutil import mask_phone

log = logging.getLogger('hub.tickets')

STATUS = {'draft': '草稿', 'open': '待处理', 'doing': '处理中', 'done': '已办结', 'void': '作废'}
KINDS = ('咨询', '投诉', '求助', '建议')
AUTO_KINDS = ('投诉', '求助', '建议')
EDITABLE = ('title', 'kind', 'contact', 'note')
ROLE_CALLER = '来电人'

_DIGITS = str.maketrans('零〇幺一二两三四五六七八九', '0011223456789')
_NUMBER = re.compile(r'(?<![0-9])[0-9](?:[ \-－—,，、]?[0-9]){6,19}(?![0-9])')


def spoken_numbers(utts: list[dict]) -> list[str]:
    """来电人在电话里报出来的号码（7 位以上的数字串），按出现的先后，去重。
    识别结果里的号码有时写成汉字（幺三八……），先换成数字再找。号码不打码：紧急情况下坐席可能没记或者记错，系统里要留着完整的。"""
    found: list[str] = []
    for u in utts or []:
        if u.get('role') not in (ROLE_CALLER, '', None, '未知'):
            continue
        text = str(u.get('text') or '')
        # 只有一长串汉字数字连在一起才换：免得把“一个大人两个孩子”里的字也换掉
        text = re.sub(r'[零〇幺一二两三四五六七八九]{7,}', lambda m: m.group(0).translate(_DIGITS), text)
        for m in _NUMBER.finditer(text):
            digits = re.sub(r'\D', '', m.group(0))
            if len(digits) >= 7 and digits not in found:
                found.append(digits)
    return found


def _fields(draft) -> dict:
    """模型的工单草稿 → {要素: 内容}，内容一律是字符串。"""
    if isinstance(draft, dict):
        out = {}
        for k, v in draft.items():
            if isinstance(v, (list, tuple)):
                v = '；'.join(str(x) for x in v)
            elif isinstance(v, dict):
                v = '；'.join(f'{a}：{b}' for a, b in v.items())
            out[str(k)[:20]] = '' if v is None else str(v)[:500]
        return out
    return {'内容': str(draft)[:1000]} if draft else {}


def _from_summary(call: dict, summary: dict, utts: list[dict]) -> dict:
    numbers = spoken_numbers(utts)
    kind = str(summary.get('来电类型') or (call.get('card') or {}).get('类型') or '')
    return {'call_id': call['id'], 'seat_id': call.get('seat_id') or '', 'kind': kind if kind in KINDS else '',
            'title': str(summary.get('来电诉求') or (call.get('card') or {}).get('诉求') or '')[:80],
            'caller': call.get('caller') or '', 'contact': numbers[0] if numbers else '',
            'fields': _fields(summary.get('工单草稿')),
            'draft': {'工单草稿': summary.get('工单草稿'), '来电诉求': summary.get('来电诉求'), '来电类型': summary.get('来电类型'),
                      '复述稿': summary.get('复述稿'), '来电人报的号码': numbers, '模型': summary.get('model'), '模拟': summary.get('simulated') or ''}}


def _step(who: str, what: str) -> dict:
    return {'t': now_iso(), 'who': who, 'what': what}


def after_call(hub, call_id: str, summary: dict, utts: list[dict]) -> dict | None:
    """挂断后处理做完小结时调用。返回这通电话的工单（没有就是 None）。
    重做挂断后处理时：工单还是没人动过的草稿，就按新的小结更新；有人改过或者改过状态的，一个字都不动。"""
    store = hub.store
    call = store.get_call(call_id)
    if not call or summary.get('错误'):
        return of_call(hub, call_id)
    wanted = bool(summary.get('工单草稿')) or str(summary.get('来电类型') or '') in AUTO_KINDS
    existing = next((t for t in store.tickets(call_id=call_id) if t['source'] == 'auto'), None)
    if existing:
        untouched = existing['status'] == 'draft' and len(existing.get('history') or []) <= 1
        if untouched and wanted:
            new = _from_summary(call, summary, utts)
            store.update_ticket(existing['id'], **{k: new[k] for k in ('kind', 'title', 'contact', 'fields', 'draft')},
                                history=(existing.get('history') or []) + [_step('系统', '重做了挂断后处理，草稿按新的小结更新')])
        return of_call(hub, call_id)
    if not wanted:
        return None
    new = _from_summary(call, summary, utts)
    tid = store.create_ticket({**new, 'source': 'auto', 'status': 'draft', 'history': [_step('系统', '挂断后按模型的工单草稿自动留底')]})
    store.add_event(call_id, float(call.get('duration') or 0), 'ticket', {'ticket_id': tid, 'how': 'auto', 'kind': new['kind'],
                                                                         'contact': mask_phone(new['contact']) if new['contact'] else ''})
    log.info('通话 %s 留了工单草稿 %s', call_id[:8], tid)
    return of_call(hub, call_id)


def create_manual(hub, call_id: str = '', who: str = '主管') -> dict | None:
    """主管手工建一张。带通话号：内容取那通电话的小结（咨询类也可以建）；不带：一张空白的。"""
    store = hub.store
    if call_id:
        call = store.get_call(call_id)
        if not call:
            return None
        summary = call.get('summary') if isinstance(call.get('summary'), dict) else {}
        new = _from_summary(call, summary, store.utterances(call_id))
    else:
        new = {'call_id': '', 'seat_id': '', 'kind': '', 'title': '', 'caller': '', 'contact': '', 'fields': {}, 'draft': {}}
    tid = store.create_ticket({**new, 'source': 'manual', 'status': 'draft', 'history': [_step(who, '手工新建' + ('（从通话带入）' if call_id else ''))]})
    if call_id:
        store.add_event(call_id, float((store.get_call(call_id) or {}).get('duration') or 0), 'ticket', {'ticket_id': tid, 'how': 'manual'})
    return store.get_ticket(tid)


def update(hub, ticket_id: int, body: dict, who: str = '主管') -> tuple[dict | None, str]:
    """改内容、改状态。返回（改完的工单，出错说明）。每次改动在 history 里记一条：改了哪几栏、状态从什么变成什么。"""
    store = hub.store
    t = store.get_ticket(ticket_id)
    if not t:
        return None, '没有这张工单'
    changes, did = {}, []
    for key in EDITABLE:
        if key in body and str(body[key] or '').strip() != str(t.get(key) or ''):
            value = str(body[key] or '').strip()[:2000 if key == 'note' else 200]
            if key == 'kind' and value and value not in KINDS:
                return None, f"类型只能是{'、'.join(KINDS)}"
            changes[key] = value
            did.append({'title': '诉求', 'kind': '类型', 'contact': '联系号码', 'note': '处理记录'}[key])
    if isinstance(body.get('fields'), dict):
        fields = {str(k).strip()[:20]: str(v or '').strip()[:500] for k, v in body['fields'].items() if str(k).strip()}
        if fields != (t.get('fields') or {}):
            changes['fields'] = fields
            did.append('要素')
    status = body.get('status')
    if status and status != t['status']:
        if status not in STATUS:
            return None, f"状态只能是 {'、'.join(STATUS)}"
        changes['status'] = status
    if not changes:
        return t, ''
    what = []
    if did:
        what.append('改了' + '、'.join(did))
    if 'status' in changes:
        what.append(f"状态：{STATUS[t['status']]} → {STATUS[changes['status']]}")
    store.update_ticket(ticket_id, **changes, history=(t.get('history') or []) + [_step(who, '；'.join(what))])
    return store.get_ticket(ticket_id), ''


def brief(t: dict | None) -> dict | None:
    """给侧边栏和列表用的一小条。"""
    if not t:
        return None
    return {'id': t['id'], 'status': t['status'], 'status_name': STATUS.get(t['status'], t['status']), 'kind': t.get('kind') or '', 'title': t.get('title') or '',
            'source': t.get('source') or ''}


def of_call(hub, call_id: str) -> dict | None:
    """这通电话的工单（有好几张时取最早自动留的那张）。"""
    rows = hub.store.tickets(call_id=call_id)
    return (next((t for t in reversed(rows) if t['source'] == 'auto'), None) or (rows[-1] if rows else None)) if rows else None
