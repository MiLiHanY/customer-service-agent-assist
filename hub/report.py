"""日报、周报和导出。

给一段日期，统计这段时间的真电话：通话量、时长、来电类型、评分、情绪、预警、复核、工单；按天一行、按坐席一行。
口径（页面和导出的文件里都写着）：
  · 只算真电话（从线路接进来的）而且没有被主管标成演练的。回放、文件送识别、演练另外数个数，不进任何一项统计。
  · 一通电话按它开始的那一天算，按这台电脑的本地时间；一通只算一次。
  · 平均分只算全部复核结清的通话（还有待确认或缺证的不出总分，和通话详情里的规则一致）。
  · 预警、复核项、工单跟着所属的通话走；和电话无关的手工工单按建单日期算。
报表和导出的文件里号码是完整的（工单要靠它回拨）。导出的文件往外发之前，发的人自己把关。
"""
from __future__ import annotations

import csv
import io
import statistics
from datetime import date, datetime, timedelta

from . import quality, scoring, tickets

MAX_DAYS = 92
NOTES = ['只算真电话（从线路接进来的）且没有标成演练的；回放、文件送识别和演练另外列出个数，不进统计。',
         '一通电话按开始的那一天算（这台电脑的本地时间），一通只算一次。',
         '平均分只算全部复核结清的通话；还有待主管确认或缺证的通话不出总分。',
         '预警、复核项、工单跟着所属的通话走；和电话无关的手工工单按建单日期算。',
         '打分用的是演示规则，分值和秒数没有按使用方的质检标准标定。']


def parse_range(first: str | None, last: str | None) -> tuple[str, str] | str:
    """返回（第一天，最后一天）；有问题返回一句说明。不给就是今天。"""
    today = datetime.now().astimezone().date()
    try:
        a = date.fromisoformat(first) if first else today
        b = date.fromisoformat(last) if last else a
    except ValueError:
        return '日期要写成 2026-11-21 这样'
    if b < a:
        a, b = b, a
    if (b - a).days + 1 > MAX_DAYS:
        return f'一次最多看 {MAX_DAYS} 天'
    return a.isoformat(), b.isoformat()


def _mmss(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    return f'{seconds // 60}:{seconds % 60:02d}'


def _text(number: str) -> str:
    """号码写进 CSV 时前面加一个制表符：Excel 和 WPS 会把一长串数字当成数值，显示成 1.38E+10、丢掉开头的 0；加了以后按文字显示，看起来不变。"""
    return '\t' + number if number else ''


def _blank() -> dict:
    return {'calls': 0, 'seconds': 0.0, 'kinds': {}, 'business': 0, 'settled': 0, 'percents': [], 'pending': 0, 'missing': 0, 'with_emotion': 0, 'upset': 0,
            'alerts': 0, 'alerts_open': 0, 'alerts_done': 0, 'alerts_false': 0, 'urgent': 0,
            'reviews': 0, 'reviews_open': 0, 'reviews_confirmed': 0, 'reviews_dismissed': 0, 'tickets': 0, 'no_summary': 0}


def _close(x: dict) -> dict:
    """把累加用的中间量换成给人看的数。"""
    out = {k: v for k, v in x.items() if k != 'percents'}
    out['average'] = round(statistics.mean(x['percents']), 1) if x['percents'] else None
    out['seconds'] = round(x['seconds'])
    out['mean_seconds'] = round(x['seconds'] / x['calls']) if x['calls'] else 0
    return out


def build(hub, first: str, last: str) -> dict:
    store = hub.store
    calls = store.calls_between(first, last)
    ids = [c['id'] for c in calls]
    reviews = store.reviews_of(ids)
    ticket_by_call = {cid: found for cid in ids if (found := store.tickets(call_id=cid))}
    loose = [t for t in store.tickets_between(first, last) if not t.get('call_id')]      # 和电话无关的手工工单

    days: dict[str, dict] = {}
    d, end = date.fromisoformat(first), date.fromisoformat(last)
    while d <= end:
        days[d.isoformat()] = _blank()
        d += timedelta(days=1)
    total, seats = _blank(), {}
    skipped = {'replay': 0, 'drill': 0}
    rows, ticket_rows = [], []
    scored_on = quality.enabled(hub)
    for c in calls:
        day = str(c.get('started_at') or '')[:10]
        if c.get('source') != 'live':
            skipped['replay'] += 1
            continue
        if c.get('drill'):
            skipped['drill'] += 1
            continue
        mine = reviews.get(c['id'], [])
        card = quality.card_of(hub, c, [r for r in mine if r.get('item')]) if scored_on else {}
        summary = c.get('summary') if isinstance(c.get('summary'), dict) else {}
        emo = c.get('emotion') if isinstance(c.get('emotion'), dict) else {}
        kind = str(summary.get('来电类型') or (c.get('card') or {}).get('类型') or '') or '没有小结'
        alerts = [r for r in mine if r['kind'] == 'alert']
        others = [r for r in mine if r['kind'] != 'alert']
        tks = ticket_by_call.get(c['id'], [])
        seat = seats.setdefault(c.get('seat_id') or '—', _blank())
        for x in (days.setdefault(day, _blank()), total, seat):
            x['calls'] += 1
            x['seconds'] += float(c.get('duration') or 0)
            x['kinds'][kind] = x['kinds'].get(kind, 0) + 1
            x['no_summary'] += bool(summary.get('错误')) or not summary
            if emo.get('peak') is not None:
                x['with_emotion'] += 1
                x['upset'] += emo['peak'] >= 2
            if card and card.get('state') != 'none':
                x['business'] += 1
                if card['state'] == 'settled':
                    x['settled'] += 1
                    x['percents'].append(card['percent'])
                else:
                    x['pending'] += bool(card.get('pending'))
                    x['missing'] += bool(card.get('missing')) and not card.get('pending')
            x['alerts'] += len(alerts)
            x['alerts_open'] += sum(r['status'] == 'open' for r in alerts)
            x['alerts_done'] += sum(r['status'] == 'confirmed' for r in alerts)
            x['alerts_false'] += sum(r['status'] == 'dismissed' for r in alerts)
            x['urgent'] += sum((r.get('priority') or 0) >= 2 for r in alerts)
            x['reviews'] += len(others)
            x['reviews_open'] += sum(r['status'] == 'open' for r in others)
            x['reviews_confirmed'] += sum(r['status'] == 'confirmed' for r in others)
            x['reviews_dismissed'] += sum(r['status'] in ('dismissed', 'na') for r in others)
            x['tickets'] += len(tks)
        rows.append({'id': c['id'], 'started_at': c.get('started_at') or '', 'seat_id': c.get('seat_id') or '', 'duration': round(float(c.get('duration') or 0)),
                     'caller': c.get('caller') or '', 'kind': kind, 'need': str(summary.get('来电诉求') or (c.get('card') or {}).get('诉求') or ''),
                     'score': card.get('percent') if card.get('state') == 'settled' else None,
                     'score_state': {'settled': '已结清', 'none': '没有评分'}.get(card.get('state'), '待复核' if card.get('pending') else '资料不足') if card else '没有开打分',
                     'emotion': ['平稳', '着急', '不满', '激动'][emo['peak']] if emo.get('peak') is not None else '',
                     'alerts': len(alerts), 'reviews_open': sum(r['status'] == 'open' for r in others),
                     'tickets': [{'id': t['id'], 'status': t['status']} for t in tks]})
        ticket_rows += tks
    for t in loose:
        total['tickets'] += 1
        days.setdefault(str(t.get('created_at') or '')[:10], _blank())['tickets'] += 1
    ticket_rows += loose
    by_status: dict[str, int] = {}
    for t in ticket_rows:
        by_status[t['status']] = by_status.get(t['status'], 0) + 1
    return {'first': first, 'last': last, 'days_count': len(days), 'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'total': _close(total), 'days': [{'day': k, **_close(v)} for k, v in sorted(days.items())],
            'seats': [{'seat_id': k, **_close(v)} for k, v in sorted(seats.items())],
            'skipped': skipped, 'calls': rows, 'ticket_status': by_status, 'status_names': tickets.STATUS,
            'tickets': [{'id': t['id'], 'status': t['status'], 'kind': t.get('kind') or '', 'title': t.get('title') or '', 'seat_id': t.get('seat_id') or '',
                         'call_id': t.get('call_id') or '', 'source': t.get('source') or '', 'created_at': t.get('created_at') or '', 'updated_at': t.get('updated_at') or '',
                         'contact': t.get('contact') or '', 'caller': t.get('caller') or ''} for t in ticket_rows],
            'rules_version': hub.rules.version if scored_on else '', 'notes': NOTES}


def to_csv(report: dict, which: str) -> str:
    """导出成 CSV。which：days 按天汇总 / calls 通话明细 / tickets 工单。开头几行写明时间范围和口径。
    文件开头带 BOM，Excel 和 WPS 双击打开不乱码。"""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\r\n')
    title = {'days': '按天汇总', 'calls': '通话明细', 'tickets': '工单'}[which]
    w.writerow([f"坐席辅助 · {title}", f"{report['first']} 到 {report['last']}", f"生成于 {report['generated_at'][:16].replace('T', ' ')}"])
    for n in report['notes']:
        w.writerow(['口径', n])
    w.writerow(['没有计入', f"回放和文件送识别 {report['skipped']['replay']} 通", f"演练 {report['skipped']['drill']} 通"])
    w.writerow([])
    if which == 'days':
        kinds = sorted({k for d in report['days'] for k in d['kinds']})
        w.writerow(['日期', '真电话', '总时长（分:秒）', '平均时长（分:秒）', *[f'类型：{k}' for k in kinds], '计分通话', '已结清', '平均分', '待主管复核', '资料不足',
                    '有情绪记录', '到过不满或激动', '主管预警', '其中现场安全', '预警已处置', '预警误报', '预警未处置', '复核项', '复核属实', '复核不属实或不适用', '复核待判', '工单', '小结没做成'])
        for d in [*report['days'], {'day': '合计', **report['total']}]:
            w.writerow([d['day'], d['calls'], _mmss(d['seconds']), _mmss(d['mean_seconds']), *[d['kinds'].get(k, 0) for k in kinds], d['business'], d['settled'],
                        '' if d['average'] is None else d['average'], d['pending'], d['missing'], d['with_emotion'], d['upset'], d['alerts'], d['urgent'], d['alerts_done'],
                        d['alerts_false'], d['alerts_open'], d['reviews'], d['reviews_confirmed'], d['reviews_dismissed'], d['reviews_open'], d['tickets'], d['no_summary']])
    elif which == 'calls':
        w.writerow(['开始时间', '坐席', '时长（分:秒）', '来电号码', '类型', '诉求', '评分', '评分状态', '情绪最高', '主管预警', '待判复核项', '工单', '通话编号'])
        for c in report['calls']:
            w.writerow([c['started_at'][:19].replace('T', ' '), c['seat_id'], _mmss(c['duration']), _text(c['caller']), c['kind'], c['need'], '' if c['score'] is None else c['score'],
                        c['score_state'], c['emotion'], c['alerts'], c['reviews_open'],
                        '、'.join(f"{t['id']}号{report['status_names'].get(t['status'], t['status'])}" for t in c['tickets']), c['id']])
    else:
        w.writerow(['工单号', '状态', '类型', '诉求', '来电人报的号码', '来电号码', '坐席', '来源', '建单时间', '最近改动', '通话编号'])
        for t in report['tickets']:
            w.writerow([t['id'], report['status_names'].get(t['status'], t['status']), t['kind'], t['title'], _text(t['contact']), _text(t['caller']), t['seat_id'],
                        '挂断后自动留' if t['source'] == 'auto' else '手工建', t['created_at'][:19].replace('T', ' '), t['updated_at'][:19].replace('T', ' '), t['call_id']])
    return '﻿' + buf.getvalue()
