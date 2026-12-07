"""打分和情绪跟数据库、界面之间的那一层：把分析结果写成复核项，按最新的复核结果算出分数，给坐席和管理页各自要看的东西。"""
from __future__ import annotations

import logging
from datetime import datetime

from . import scoring
from .emotion import replay
from .textutil import han

log = logging.getLogger('hub.quality')
KIND = {'Q01': 'fixed_phrase', 'Q02': 'fixed_phrase', 'Q03': 'script_check'}        # 其余各项的复核项类型是 score
SCORE_KINDS = ('score', 'fixed_phrase', 'script_check')


def enabled(hub) -> bool:
    rules = getattr(hub, 'rules', None)
    return bool(rules and rules.items) and bool(hub.cfg.section('scoring').get('enabled', True))


def check_key(utt_id: str, saying: str) -> str:
    return f"Q03.{utt_id or 'x'}.{han(saying)[:12]}"


def apply(hub, call_id: str, utts: list[dict], aligned: dict, summary: dict, checks: list[dict]) -> dict | None:
    """挂断后（或重做时）给一通电话打分：写底子，把要主管确认的事放进复核队列。返回底子。"""
    if not enabled(hub):
        return None
    store = hub.store
    call = store.get_call(call_id) or {}
    base, proposals = scoring.analyse(hub.rules, call, utts, aligned, summary, call.get('emotion'), hub.scripts.fixed_phrases, checks)
    keys = set()
    for p in proposals:
        store.add_review(call_id, KIND.get(p['item'], 'score'), p['source'], p['title'], p['detail'], utt_id=p['utt_id'],
                         item=p['item'], points=p['points'], key=p['key'], auto=p['auto'])
        keys.add(p['key'])
    store.retire_reviews(call_id, keys, SCORE_KINDS)
    store.update_call(call_id, score=base)
    return base


def card_of(hub, call: dict, reviews: list[dict] | None = None) -> dict:
    if not enabled(hub):
        return {'state': 'none', 'rows': [], 'note': '打分没有启用'}
    if reviews is None:
        reviews = hub.store.reviews(call_id=call['id'], scored=True, limit=500)
    return scoring.card(call.get('score') if isinstance(call.get('score'), dict) else None, reviews, hub.rules, drill=bool(call.get('drill')))


def today(hub, seat_id: str, day: str | None = None) -> dict:
    """坐席本人看的当天汇总：已结几通、平均多少、还有几通没结、被确认最多的问题。不含别人，不排名。"""
    day = day or datetime.now().astimezone().date().isoformat()
    calls = [c for c in hub.store.calls_on(day) if c.get('seat_id') == seat_id]
    reviews = hub.store.scored_reviews([c['id'] for c in calls])
    rows = scoring.day_summary([{'seat_id': seat_id, 'card': card_of(hub, c, reviews[c['id']]), 'emotion': c.get('emotion')} for c in calls])['seats']
    return rows[0] if rows else {'seat_id': seat_id, 'calls': 0, 'business': 0, 'settled': 0, 'average': None, 'pending': 0, 'missing': 0, 'top': [], 'drill': 0}


def overview(hub, day: str | None = None) -> dict:
    """管理页首页：当天的均分、待核、缺证，按坐席一行。"""
    day = day or datetime.now().astimezone().date().isoformat()
    calls = hub.store.calls_on(day)
    reviews = hub.store.scored_reviews([c['id'] for c in calls])
    summary = scoring.day_summary([{'seat_id': c.get('seat_id'), 'card': card_of(hub, c, reviews[c['id']]), 'emotion': c.get('emotion')} for c in calls])
    return {'day': day, 'calls': len(calls), **summary, 'rules_version': hub.rules.version if enabled(hub) else ''}


async def push_score(hub, call_id: str):
    """分数有变化（挂断后算完、主管判了一条）：告诉这个坐席的侧边栏。"""
    call = hub.store.get_call(call_id)
    if not call or not enabled(hub):
        return
    await hub.ui_send(call['seat_id'], {'type': 'score', 'call_id': call_id, 'score': scoring.seat_view(card_of(hub, call)),
                                        'today': today(hub, call['seat_id'])})


def rescore(hub, call_id: str) -> dict | None:
    """不调用任何云端接口，用库里已有的文字、定稿、话术核对和复核结果，把一通电话重新分析一遍。
    给以前的通话补评分，或者改了规则以后重算时用。判过的复核项保持原判。"""
    from .postcall import find_utterance, mmss        # 放在这里引用：postcall 也要用本模块
    from .asr import Aligned
    store = hub.store
    call = store.get_call(call_id)
    if not call or not enabled(hub):
        return None
    utts = store.utterances(call_id)
    summary = call.get('summary') if isinstance(call.get('summary'), dict) else {}
    if not utts:
        return None
    per = ((summary.get('定稿') or {}).get('逐句') or {})
    aligned = {k: {'文字': v.get('文字', ''), '吻合': v.get('吻合', 0)} for k, v in per.items() if isinstance(v, dict)}
    if not isinstance(call.get('emotion'), dict):       # 以前的通话没有情绪记录：按文字重放一遍
        store.update_call(call_id, emotion={**replay(hub.rules, utts).summary(), 'rebuilt': True})
    as_aligned = {k: Aligned(v['文字'], v['吻合']) for k, v in aligned.items()}
    checks = []
    for c in summary.get('话术核对') or []:
        if not isinstance(c, dict) or str(c.get('结论', '')) not in ('超出话术', '与话术冲突'):
            continue
        u = find_utterance(str(c.get('坐席说法', '')), utts, as_aligned)
        detail = {**c, 'utt_id': u['utt_id'] if u else ''}
        if u:
            detail['原话（实时转写）'] = f"{mmss(u['t_start'])} {u['text']}"
        checks.append(detail)
    # 以前的复核项没有编号：话术核对的那些认领过来（保留已经判过的结果）；合在一条里的“固定用语没有识别到”换成一个动作一条
    for r in store.reviews(call_id=call_id, limit=500):
        if r.get('key'):
            continue
        if r['kind'] == 'script_check':
            verdict = str((r.get('detail') or {}).get('结论', ''))
            saying = str((r.get('detail') or {}).get('坐席说法', ''))
            store.adopt_review(r['id'], 'Q03', 10 if verdict == '与话术冲突' else 5, check_key(r.get('utt_id') or '', saying))
        elif r['kind'] == 'fixed_phrase' and r['status'] == 'open':
            store.decide_review(r['id'], 'replaced', 'system')
    return apply(hub, call_id, utts, aligned, summary, checks)


def backfill(hub, limit: int = 200) -> int:
    """启动时给还没有评分的旧通话补上。只用本地已有的数据。"""
    if not enabled(hub):
        return 0
    done = 0
    for call in hub.store.calls_without_score(limit):
        try:
            if rescore(hub, call['id']) is not None:
                done += 1
            else:
                hub.store.update_call(call['id'], score={'版本': hub.rules.version, 'items': {}, 'note': '这通电话没有内容'})
        except Exception:
            log.exception('给旧通话 %s 补评分时出错', call['id'][:8])
    if done:
        log.info('给 %s 通以前的通话补了评分（只用本地已有的文字，没有调用云端）', done)
    return done
