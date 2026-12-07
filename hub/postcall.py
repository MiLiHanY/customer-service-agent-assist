"""挂断后处理。结果都只进“提请复核”，由人确认后才算数。顺序是：

  1. 定稿      用整段录音重新识别（比通话中的实时识别准），再按实时转写的句子切开，得到每句话的定稿版本。
  2. 模型      整理稿、来电诉求、话术核对。给模型的稿子：文字取定稿，说话人取实时转写。
               模型整理稿里多出来的句子标出来（模型会替坐席补话术）。
  3. 打分      八项（scoring.py）。开头语、结束语由程序对照两份识别来判，不交给模型（模型会把没说的判成“说了”）；
               模型的话术核对、程序量出来的慢答和抢话、禁语，都变成带分值的复核项，主管确认后才扣分。

  4. 工单      模型起草了工单的，留成一张“草稿”工单（tickets.py），主管在管理页核对、修改、流转。

每条模型提出的复核项都指回一句原话；那句话如果两份识别差别大，会提示先回听。
重做（管理页上的“重做挂断后处理”）：走同一个流程，定稿已经有了就不再识别一遍；同一件事不会生出第二条复核项，已经判过的保持原判。
"""
from __future__ import annotations

import asyncio
import logging
import re

from . import prompts, quality, scoring, tickets
from .asr import Aligned, align
from .sessions import ROLE_AGENT
from .textutil import coverage, han_count, mask_sensitive

log = logging.getLogger('hub.postcall')

DISAGREE = 0.6       # 一句话里按读音对得上的不到六成，算两份识别差别大
_CLAUSE = re.compile(r'[。！？!?；;]')


def find_added_lines(tidy: list, raw: str) -> list[str]:
    """整理稿里，在识别结果（实时转写加定稿）中找不到对应内容的分句。"""
    added = []
    for item in tidy or []:
        content = str((item or {}).get('内容', ''))
        for clause in _CLAUSE.split(content):
            if han_count(clause) >= 6 and '听不清' not in clause and coverage(clause, raw) < 0.3:
                added.append(f"{(item or {}).get('角色', '')}：{clause.strip()}")
    return added


_CALLER_NAMES = {'游客', '客户', '用户', '来电者', '顾客', '乘客', '咨询人'}
_AGENT_NAMES = {'客服', '话务员', '接线员', '座席'}


def normalise_tidy(items) -> list[dict]:
    """模型给的整理稿，键名和角色叫法不稳定（出现过 content、游客）。统一成 {'角色': 坐席/来电人, '内容': …}。"""
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        role = str(item.get('角色') or item.get('role') or item.get('说话人') or '').strip()
        role = '来电人' if role in _CALLER_NAMES else '坐席' if role in _AGENT_NAMES else role
        text = item.get('内容') or item.get('content') or item.get('text') or item.get('文字') or ''
        if str(text).strip():
            out.append({'角色': role, '内容': str(text).strip()})
    return out


def find_utterance(saying: str, utts: list[dict], aligned: dict[str, Aligned]) -> dict | None:
    """模型说的“坐席说法”对应的是哪一句原话。找不到就返回 None。"""
    best, best_score = None, 0.25
    for u in utts:
        if u['role'] != ROLE_AGENT:
            continue
        score = max(coverage(saying, u['text']), coverage(saying, aligned[u['utt_id']].text if u['utt_id'] in aligned else ''))
        if score > best_score:
            best, best_score = u, score
    return best


def mmss(t: float | None) -> str:
    t = t or 0
    return f'{int(t // 60):02d}:{int(t % 60):02d}'


async def wait_recording(hub, call_id: str, seconds: float):
    """等坐席代理把录音传上来。等不到就返回 None。"""
    for _ in range(max(1, int(seconds * 2))):
        call = hub.store.get_call(call_id)
        if call and call.get('recording'):
            path = hub.cfg.data_dir / 'recordings' / call['recording']
            if path.exists():
                return path
        await asyncio.sleep(0.5)
    return None


class StoredCall:
    """重做挂断后处理时，代替通话会话的那个东西（只用到这几样）。"""

    def __init__(self, call: dict):
        self.id, self.seat_id, self.source, self.name = call['id'], call.get('seat_id') or '', call.get('source') or '', call.get('name') or ''
        self.speed, self._t = 1.0, float(call.get('duration') or 0)

    def now(self) -> float:
        return self._t


async def progress(hub, session, stage: str):
    await hub.ui_send(session.seat_id, {'type': 'postcall_progress', 'call_id': session.id, 'stage': stage})


async def finish(hub, session, summary: dict):
    """把结果告诉侧边栏：小结、还有几条待复核、这通电话的评分和今天的汇总。"""
    store = hub.store
    reviews = len(store.reviews(call_id=session.id, status='open', limit=500))
    msg = {'type': 'postcall', 'call_id': session.id, 'reviews': reviews,
           'summary': {k: summary.get(k) for k in ('来电诉求', '来电类型', '需要主管关注', '关注原因', '工单草稿', '复述稿', '错误', 'simulated')},
           'ticket': tickets.brief(tickets.of_call(hub, session.id))}       # 这通电话留了工单的话，告诉坐席是第几号、什么状态
    if quality.enabled(hub):
        call = store.get_call(session.id) or {}
        msg['score'] = scoring.seat_view(quality.card_of(hub, call))
        msg['today'] = quality.today(hub, session.seat_id)
    await hub.ui_send(session.seat_id, msg)
    return reviews


async def run(hub, session, redo: bool = False):
    store = hub.store
    try:
        utts = store.utterances(session.id)
        before = (store.get_call(session.id) or {}).get('summary') if redo else None
        before = before if isinstance(before, dict) else {}
        summary: dict = {}

        # ---- 1. 定稿 ----
        # 真电话即使通话中一句都没识别出来（实时识别不通），只要有录音、又配了整段识别，也用整段录音补一份文字。
        final_text, aligned = '', {}
        if (before.get('定稿') or {}).get('文字'):          # 重做：定稿已经有了，不再识别一遍
            final_text = before['定稿']['文字']
            aligned = align(utts, final_text) if utts else {}
            summary['定稿'] = before['定稿']
        elif hub.file_asr is not None and (utts or session.source == 'live'):
            acfg = hub.cfg.section('postcall_asr')
            await progress(hub, session, '等录音上传')
            path = await wait_recording(hub, session.id, 1 if redo else float(acfg.get('wait_recording_seconds', 15)))
            if path is None:
                summary['定稿'] = {'错误': '没有等到录音，定稿没有做'}
            else:
                await progress(hub, session, '用整段录音出定稿')
                gaps = [u['t_end'] for u in utts if u.get('t_end')]
                res = await hub.file_asr.recognise(path, gaps, timeout=float(acfg.get('timeout_seconds', 120)))
                store.add_event(session.id, session.now(), 'asr_final', res.log_payload())
                if res.ok:
                    final_text = res.text
                    aligned = align(utts, final_text) if utts else {}
                    differ = [u['utt_id'] for u in utts if han_count(u['text']) >= 4 and aligned[u['utt_id']].agree < DISAGREE]
                    summary['定稿'] = {'文字': final_text, '引擎': res.engine, '耗时秒': round(res.total_ms / 1000, 1), '分段': res.parts,
                                       '逐句': {k: {'文字': v.text, '吻合': v.agree} for k, v in aligned.items()}, '差别大的句子': differ}
                else:
                    summary['定稿'] = {'错误': res.error, '引擎': res.engine}

        # 一个字都没有（没接通声音、点了就停的回放）：不打分、不调用模型，免得凭空生出复核项
        if not utts and not final_text.strip():
            duration = float((store.get_call(session.id) or {}).get('duration') or 0)
            summary['错误'] = '这通电话没有识别到任何内容'
            if session.source == 'live' and duration >= 3:
                store.add_review(session.id, 'no_content', 'rule', f'这通电话（{duration:.0f} 秒）没有录到声音，也没有转写',
                                 {'说明': '坐席代理没有读到这条线路的声音，或者没有配实时识别。原因见坐席代理的日志。', '定稿': summary.get('定稿')}, key='no_content')
            store.update_call(session.id, summary=summary, status='processed',
                              score={'版本': hub.rules.version, 'items': {}, 'note': '这通电话没有内容'} if quality.enabled(hub) else None)
            await finish(hub, session, summary)
            log.info('通话 %s 没有内容，挂断后处理跳过', session.id[:8])
            return

        # 分了声道、却一句坐席的话都没有（比如坐席的耳麦没有接进线路）：坐席说了什么无从核对，不采纳模型的话术核对，相关的几项记“缺证未评”
        agent_silent = any(u['role'] for u in utts) and not any(u['role'] == ROLE_AGENT for u in utts)
        if agent_silent:
            store.add_review(session.id, 'no_agent_audio', 'rule', '这通电话只录到来电人，没有录到坐席的声音',
                             {'说明': '开头语、结束语、话术核对、服务用语都没法评。常见原因：坐席的耳麦没有接进线路，或者坐席那一路声音没有进电脑。'}, key='no_agent_audio')

        # ---- 2. 模型：整理稿、诉求、话术核对 ----
        await progress(hub, session, '核对话术')
        cfg = hub.cfg.section('postcall')

        def line(u: dict) -> str:
            # 有定稿就用定稿的文字（更准），说话人仍取实时转写分的
            text = aligned[u['utt_id']].text if u['utt_id'] in aligned and aligned[u['utt_id']].text else u['text']
            return f"{u['role'] or '未知'}：{mask_sensitive(text)}"

        transcript = '\n'.join(line(u) for u in utts if not (u['utt_id'] in aligned and not aligned[u['utt_id']].text and han_count(u['text']) < 4))
        if not utts:        # 只有整段定稿，没有分句也没有说话人
            transcript = f'未知：{mask_sensitive(final_text)}'
        res = await hub.postcall.complete(system=prompts.postcall_system(hub.scripts.numbered_text()), user=f'【机器转写稿】\n{transcript}',
                                          max_tokens=4000, timeout=float(cfg.get('timeout_seconds', 120)),
                                          meta={'call_name': session.name, 'speed': session.speed},
                                          # 挂断后不赶时间：连不上就隔 2、5、10 秒再发，一共最多 4 次
                                          retries=int(cfg.get('retries', 3)), retry_wait=(2, 5, 10))
        store.add_event(session.id, session.now(), 'llm_request', {'task': 'postcall', **res.log_payload()})
        summary.update({'provider': res.provider, 'model': res.model, 'simulated': res.simulated, 'total_ms': res.total_ms})
        checks: list[dict] = []          # 模型话术核对里要主管看的条目，交给打分那一步变成复核项（与话术一致这一项）
        if res.ok and res.data:
            data = res.data
            if '整理稿' in data:
                data['整理稿'] = normalise_tidy(data['整理稿'])
            for key in ('来电诉求', '来电类型', '整理稿', '话术核对', '需要主管关注', '关注原因', '工单草稿', '复述稿'):
                if key in data:
                    summary[key] = data[key]
            added = find_added_lines(data.get('整理稿'), ''.join(u['text'] for u in utts) + final_text)
            if added:
                summary['整理稿多出的句子'] = added
                store.add_review(session.id, 'transcript_added', 'rule', f'整理稿里有 {len(added)} 句在识别结果里找不到对应的话',
                                 {'句子': added, '说明': '可能是模型补的，也可能是识别漏了。这些句子不能当作坐席说过，以录音为准。'}, key='transcript_added')
            if agent_silent:
                summary['话术核对'] = []
            for check in ([] if agent_silent else data.get('话术核对') or []):
                verdict = str((check or {}).get('结论', ''))
                if verdict not in ('超出话术', '与话术冲突'):
                    continue
                detail = {**check, '来源': {'recorded': '录制回放', 'mock': '程序模拟'}.get(res.simulated, res.model)}
                u = find_utterance(str(check.get('坐席说法', '')), utts, aligned)
                if u:
                    detail['时间'] = mmss(u['t_start'])
                    detail['原话（实时转写）'] = f"{mmss(u['t_start'])} {u['text']}"
                    a = aligned.get(u['utt_id'])
                    if a and a.text:
                        detail['原话（定稿）'] = a.text
                        if a.agree < DISAGREE:
                            detail['识别提示'] = '这句话两份识别结果差别大，请先回听再判断。'
                checks.append({**detail, 'utt_id': u['utt_id'] if u else ''})
        else:
            summary['错误'] = res.error or '模型没有返回内容'
            log.warning('通话 %s 的小结没有生成（发了 %s 次）：%s', session.id[:8], res.attempts, summary['错误'][:200])
        store.update_call(session.id, summary=summary, status='processed')

        # ---- 工单留底：投诉、求助、建议，或者模型给了工单草稿的，留一张“草稿”状态的工单，人看过才算数 ----
        try:
            tickets.after_call(hub, session.id, summary, utts)
        except Exception:
            log.exception('工单留底出错（通话 %s），不影响别的', session.id)

        # ---- 3. 打分 ----
        if quality.enabled(hub):
            await progress(hub, session, '评分')
            quality.apply(hub, session.id, utts, {k: {'文字': v.text, '吻合': v.agree} for k, v in aligned.items()}, summary, checks)
        else:                       # 没开打分：话术核对照旧只进复核队列
            for c in checks:
                store.add_review(session.id, 'script_check', 'model', f"{c.get('结论', '')}：{str(c.get('坐席说法', ''))[:40]}",
                                 {k: v for k, v in c.items() if k != 'utt_id'}, utt_id=c['utt_id'], key=quality.check_key(c['utt_id'], str(c.get('坐席说法', ''))))
        reviews = await finish(hub, session, summary)
        log.info('通话 %s 挂断后处理完成：待复核 %s 条', session.id[:8], reviews)
    except Exception:
        log.exception('挂断后处理出错（通话 %s）', session.id)
        store.update_call(session.id, summary={'错误': '挂断后处理出错，见中枢日志'}, status='processed')
        await hub.ui_send(session.seat_id, {'type': 'postcall', 'call_id': session.id, 'reviews': 0, 'summary': {'错误': '挂断后处理出错，见中枢日志'}})
