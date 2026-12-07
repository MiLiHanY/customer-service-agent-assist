"""挂断后打分。规则在 rules\\打分规则.json（演示用的默认规则，分值和秒数要按自己的质检标准调），八项共 100 分：

  Q01 开头语 10    Q02 结束语 10    Q03 与话术一致 30    Q04 应答及时 10
  Q05 不抢话 10    Q06 服务用语 15  Q07 情绪安抚 10      Q08 等待服务 5

做法只有一条：程序和模型只提出，主管确认以后才扣分。
  程序自己能定的只有两种——“做到了”（开头、结束、等待的固定动作，两份识别都清楚对上）和词表里少数几句
  一听就错的重话（两份识别都有、是真电话的坐席声道）。其余全部变成复核项，带着原话和时间，等主管点“属实”。
每一项有四种状态：已评、待主管确认、缺证未评（比如小结没做成，话术一致就没法评）、无适用机会（没等待就没有等待服务这一项）。
还有待确认或缺证的时候不出总分，只显示已经评完的部分；全部结清以后按“实际适用的分值”折成百分。

应答及时、不抢话、等待服务要靠两个人各自说话的时间，只有真电话（左右声道分开）能评，回放的样例这三项不适用。
这里只做分析和算分，不写数据库：analyse() 给出每项的底子和要提请复核的事，card() 拿底子加复核结果算出分数。
主管每点一次，分数就按最新的复核结果重算，不用另外存。
"""
from __future__ import annotations

import difflib
import re
import statistics

from .rules import Rules, match
from .textutil import coverage, han, han_count, is_small_talk

ITEMS = ('Q01', 'Q02', 'Q03', 'Q04', 'Q05', 'Q06', 'Q07', 'Q08')
ROLE_AGENT, ROLE_CALLER = '坐席', '来电人'
STATUS = {'done': '已评', 'pending': '待主管确认', 'no_evidence': '缺证未评', 'na': '无适用机会'}
HEARD = 0.3                 # 按读音对上三成，算“识别到一部分”（只用来写提示，不用来判做到）
WAIT_NOTICE = re.compile(r'稍等|稍候|等一下|等一会|请.{0,2}等|[帮给]您查|[帮给]您看|[帮给]您问|查一下|查询一下|核实一下|确认一下')
WAIT_BACK = re.compile(r'久等|不好意思|抱歉|对不起|感谢.{0,4}等|谢谢.{0,4}等|让您等')
LOOKED_UP = re.compile(r'查到|查了|查询到|问了|核实了|确认了|看了一下')
SOOTHE = re.compile(r'抱歉|不好意思|对不起|理解您|理解你|您别着急|别着急|给您带来|添麻烦|马上|这就|我来处理|帮您处理|帮您反馈|帮您登记|帮您核实|帮您查')
QUESTION = re.compile(r'[吗呢么]$|[?？]$|多少$|几[点位个张]$|哪[里个位天]$|是不是$|对吗$|好吗$|可以吗$')


def mmss(t: float | None) -> str:
    t = max(0.0, float(t or 0))
    return f'{int(t // 60):02d}:{int(t % 60):02d}'


def _norm(text: str) -> str:
    return han(text).replace('其它', '其他').replace('你', '您')


def similarity(template: str, text: str) -> float:
    """这段话里最像模板的那一截，和模板有多像：2 × 对上的字数 ÷（模板的字数 + 那一截的字数）。"""
    a, b = _norm(template), _norm(text)
    if not a or not b:
        return 0.0
    blocks = [x for x in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() if x.size]
    if not blocks:
        return 0.0
    span = blocks[-1].b + blocks[-1].size - blocks[0].b
    return round(2 * sum(x.size for x in blocks) / (len(a) + span), 2)


def _final(u: dict, aligned: dict) -> str:
    return str((aligned.get(u['utt_id']) or {}).get('文字') or '')


def _timed(utts: list[dict]) -> list[dict]:
    return sorted((u for u in utts if isinstance(u.get('t_start'), (int, float)) and isinstance(u.get('t_end'), (int, float))),
                  key=lambda u: (u['t_start'], u.get('idx', 0)))


# ---------- 分析：每一项的底子，和要提请复核的事 ----------
def analyse(rules: Rules, call: dict, utts: list[dict], aligned: dict, summary: dict, emotion: dict | None,
            fixed: dict, checks: list[dict]) -> tuple[dict, list[dict]]:
    """aligned: {utt_id: {'文字': 定稿里的这句, '吻合': 0~1}}；checks: 模型话术核对里要复核的条目（已带 utt_id）。
    返回（底子，提请复核的事）。提请复核的事每条都有稳定的 key，重做一遍不会生出重复的。"""
    agents = [u for u in utts if u.get('role') == ROLE_AGENT]
    callers = [u for u in utts if u.get('role') == ROLE_CALLER]
    dual = call.get('source') == 'live' and bool(agents) and bool(callers)
    items: dict[str, dict] = {}
    proposals: list[dict] = []
    no_agent = '这通电话没有录到坐席的声音' if (callers and not agents) else '分不出哪些话是坐席说的' if not agents else ''

    def propose(item: str, key: str, title: str, detail: dict, points: int, utt: dict | None = None, source: str = 'rule', auto: bool = False):
        proposals.append({'item': item, 'key': key, 'kind': 'score', 'source': source, 'title': title, 'points': points, 'auto': auto,
                          'utt_id': utt['utt_id'] if utt else '',
                          'detail': {**detail, '确认后': f'{rules.name(item)}扣 {points} 分', '规则': f'{item} {rules.name(item)}'}})

    # ---- Q01 开头语、Q02 结束语 ----
    strong = rules.threshold('Q01', '强匹配最低相似度', 0.8)
    windows = {'Q01': agents[:2] + [u for u in agents[2:3] if (u.get('t_start') or 99) <= 15], 'Q02': agents[-3:]}
    for item, name in (('Q01', '开头语'), ('Q02', '结束语')):
        if no_agent:
            items[item] = {'state': 'no_evidence', 'why': no_agent}
            continue
        scope = windows[item]
        live = ''.join(u['text'] for u in scope)
        final = ''.join(_final(u, aligned) for u in scope)
        each = int(rules.threshold(item, '每个服务动作分', 5))
        units = []
        for n, phrase in enumerate(fixed.get(name) or [], 1):
            s_live, s_final = similarity(phrase, live), similarity(phrase, final)
            shown = phrase            # 固定用语文件里写的就是带标点的说法；比对按读音，标点不影响
            unit = {'key': f'{item}.{n}', 'name': shown, 'points': each, 'state': 'done', 'sim': [s_live, s_final]}
            if not (s_live >= strong and s_final >= strong):
                unit['state'] = 'pending'
                heard = max(coverage(phrase, live), coverage(phrase, final))
                judge = ('没有定稿可以对照，只凭一份识别不自动判“做到”' if not final else
                         '两份识别里只有一份清楚对上' if max(s_live, s_final) >= strong else
                         f'识别到一部分（按读音对上约 {round(heard * 10)} 成），多半是说了但识别不清' if heard >= HEARD else '两份识别里都没有找到')
                propose(item, unit['key'], f'{name}：“{shown}”没有清楚识别到', {
                    '标准说法': shown, f"坐席{'开头' if item == 'Q01' else '结尾'}说的（实时转写）": live[:90] if item == 'Q01' else live[-90:],
                    '同一段的定稿': (final[:90] if item == 'Q01' else final[-90:]) or '（没有）', '相似度': f'实时 {s_live} · 定稿 {s_final}（两份都到 {strong} 才自动算做到）',
                    '程序的判断': judge, '说明': '请回听。确认坐席没说，点“属实”；说了，点“不属实”；对方先挂断来不及说，点“不适用”。'}, each, scope[0] if scope else None)
            units.append(unit)
        items[item] = {'state': 'ok', 'units': units}

    # ---- Q03 与话术一致：模型提出，主管确认 ----
    if no_agent:
        items['Q03'] = {'state': 'no_evidence', 'why': no_agent}
    elif summary.get('错误'):
        items['Q03'] = {'state': 'no_evidence', 'why': '挂断后的话术核对没有做成：' + str(summary['错误'])[:60]}
    elif summary.get('simulated'):
        items['Q03'] = {'state': 'no_evidence', 'why': '话术核对用的是录制或模拟的结果，不能拿来评分'}
    elif '话术核对' not in summary:
        items['Q03'] = {'state': 'no_evidence', 'why': '没有话术核对的结果'}
    else:
        clash, beyond = int(rules.threshold('Q03', '确认的冲突每次', 10)), int(rules.threshold('Q03', '确认的超范围陈述每次', 5))
        for n, c in enumerate(checks, 1):
            verdict = str(c.get('结论', ''))
            propose('Q03', f"Q03.{c.get('utt_id') or 'x'}.{han(str(c.get('坐席说法', '')))[:12]}", f"{verdict}：{str(c.get('坐席说法', ''))[:40]}",
                    {k: v for k, v in c.items() if k != 'utt_id'}, clash if verdict == '与话术冲突' else beyond,
                    {'utt_id': c['utt_id']} if c.get('utt_id') else None, source='model')
        items['Q03'] = {'state': 'ok', 'events': len(checks), 'cap': int(rules.threshold('Q03', '上限', 30))}

    # ---- 要看两个人各自说话时间的三项：Q08 等待服务、Q04 应答及时、Q05 不抢话 ----
    timed = _timed(utts)
    if not dual or len(timed) < 2:
        why = '回放的样例没有两个人各自说话的时间，分不出谁在什么时候说话' if call.get('source') != 'live' else '两边的声音没有都录到'
        for item in ('Q04', 'Q05', 'Q08'):
            items[item] = {'state': 'source_na', 'why': why}
    else:
        waits = _waiting(rules, timed, aligned, propose)
        items['Q08'] = {'state': 'ok' if waits['events'] else 'na', 'why': '' if waits['events'] else '这通电话没有让来电人等待的情况', **waits}
        slow = _response(rules, timed, waits['spans'], propose)
        items['Q04'] = {'state': 'ok', **slow, 'cap': int(rules.threshold('Q04', '上限', 10))}
        over = _overlap(rules, timed, propose)
        items['Q05'] = {'state': 'ok', **over, 'cap': int(rules.threshold('Q05', '上限', 10))}

    # ---- Q06 服务用语：禁语词表 ----
    if no_agent:
        items['Q06'] = {'state': 'no_evidence', 'why': no_agent}
    else:
        each, agree_min = int(rules.threshold('Q06', '每次扣', 5)), rules.threshold('Q06', '双文本同句吻合最低', 0.6)
        found = 0
        by_id = {u['utt_id']: u for u in utts}
        chrono = sorted(utts, key=lambda u: (u.get('t_start') if u.get('t_start') is not None else 0, u.get('idx', 0)))
        for u in agents:
            final = _final(u, aligned)
            live_hits, final_hits = match(rules.banned, u['text']), match(rules.banned, final)
            hits = {h.entry.id: h for h in final_hits} | {h.entry.id: h for h in live_hits}
            if not hits:
                continue
            found += 1
            h = sorted(hits.values(), key=lambda h: (not h.entry.strong, h.entry.id))[0]        # 一句话多处命中只算一次，取最重的
            both = h.entry.id in {x.entry.id for x in live_hits} and h.entry.id in {x.entry.id for x in final_hits}
            agree = float((aligned.get(u['utt_id']) or {}).get('吻合') or 0)
            auto = h.entry.strong and both and agree >= agree_min and dual
            k = chrono.index(by_id[u['utt_id']])
            around = [f"{x.get('role') or '未知'}：{x['text']}" for x in chrono[max(0, k - 2):k + 3]]
            propose('Q06', f"Q06.{u['utt_id']}", f"服务用语：坐席说了“{h.words}”（词表 {h.entry.id}）", {
                '时间': mmss(u.get('t_start')), '原话（实时转写）': u['text'], '原话（定稿）': final or '（没有）', '命中': f'{h.entry.id} {h.entry.label}（{h.entry.group}，{h.entry.mode}）',
                '前后的话': around, '词表写的排除情形': h.entry.note,
                '程序的判断': ('两份识别都有这句话，是词表里一听就错的重话，已自动扣分；主管可以撤回' if auto else
                          '只有一份识别里有，或者这句话要看上下文，等主管判断' if not h.entry.strong or not both else '不是真电话的坐席声道，不自动扣分')}, each, u, auto=auto)
        items['Q06'] = {'state': 'ok', 'events': found, 'cap': int(rules.threshold('Q06', '上限', 15))}

    # ---- Q07 情绪安抚：来电人到了“不满”以上才有这一项 ----
    segments = _upset(emotion)
    if not segments:
        items['Q07'] = {'state': 'na', 'why': '来电人没有表达不满' if emotion else '没有情绪记录'}
    elif no_agent:
        items['Q07'] = {'state': 'no_evidence', 'why': no_agent}
    else:
        each, window = int(rules.threshold('Q07', '每段扣', 5)), rules.threshold('Q07', '观察秒', 30)
        turns = int(rules.threshold('Q07', '观察坐席有效回应话轮数', 2))
        by_id = {u['utt_id']: u for u in utts}
        for n, seg in enumerate(segments, 1):
            trigger = by_id.get(seg['utt_id'])
            after = [u for u in _timed(agents) if u['t_start'] >= seg['t']][:turns]
            soothing = [m.group(0) for u in after for m in [SOOTHE.search(u['text'] + _final(u, aligned))] if m]
            propose('Q07', f'Q07.{n}', f"情绪安抚：来电人在 {mmss(seg['t'])} {seg['label']}，请确认坐席有没有承接", {
                '时间': mmss(seg['t']), '来电人的话': trigger['text'] if trigger else '', '触发的说法': '、'.join(e['words'] for e in seg.get('evidence') or []),
                '坐席随后的话': [f"{mmss(u['t_start'])} {u['text']}" for u in after] or ['（之后坐席没有再说话）'],
                '程序看到的承接用语': '、'.join(soothing) if soothing else '没有看到道歉、理解或者马上处理这类说法',
                '说明': f'看坐席在这之后最先有机会回应的 {turns} 句（{int(window)} 秒左右）。承接了问题、说明了怎么办也算安抚；确实有机会却没有承接，点“属实”。'
                      '来电人一直在说、坐席没有机会开口，点“不适用”。'}, each, trigger)
        items['Q07'] = {'state': 'ok', 'events': len(segments), 'cap': int(rules.threshold('Q07', '上限', 10))}

    base = {'版本': rules.version, 'dual': dual, 'items': items, 'counted': call.get('source') == 'live'}
    return base, proposals


def _upset(emotion: dict | None) -> list[dict]:
    """来电人到“不满”以上的每一段，取这一段开始的那一次变档。"""
    out, inside = [], False
    for p in (emotion or {}).get('timeline') or []:
        if p['level'] >= 2 and not inside:
            out.append(p)
        inside = p['level'] >= 2
    return out


def _waiting(rules: Rules, timed: list[dict], aligned: dict, propose) -> dict:
    """等待：坐席去查东西，两边都不说话 8 秒以上。等之前有没有说“请稍等”，回来有没有说“久等了”。"""
    need = rules.threshold('Q08', '等待事件最低内部静默秒', 8)
    p_before, p_back = int(rules.threshold('Q08', '等待前告知分', 2)), int(rules.threshold('Q08', '返回承接分', 3))
    events, spans, heard_end = 0, [], timed[0]['t_end']
    for i in range(1, len(timed)):
        nxt, gap_start = timed[i], heard_end
        heard_end = max(heard_end, nxt['t_end'])
        silence = nxt['t_start'] - gap_start
        if silence < need:
            continue
        before = [u for u in timed[:i] if u['t_end'] >= gap_start - 10][-3:]
        last = max(timed[:i], key=lambda u: u['t_end'])
        back = [u for u in timed[i:] if u['role'] == ROLE_AGENT and u['t_start'] <= nxt['t_start'] + 10][:2] or [u for u in timed[i:] if u['role'] == ROLE_AGENT][:1]
        said_wait = [u for u in before if u['role'] == ROLE_AGENT and WAIT_NOTICE.search(u['text'] + _final(u, aligned))]
        back_text = ''.join(u['text'] + _final(u, aligned) for u in back)
        if not said_wait and not (last['role'] == ROLE_CALLER and (WAIT_BACK.search(back_text) or LOOKED_UP.search(back_text))):
            continue            # 不是去查东西的等待（比如来电人自己在想），交给“应答及时”去看
        events += 1
        spans.append((gap_start, nxt['t_start']))
        evidence = {'时间': f"{mmss(gap_start)} 到 {mmss(nxt['t_start'])}，两边都没有说话 {silence:.0f} 秒",
                    '等之前的话': [f"{u['role']}：{u['text']}" for u in before], '回来后的话': [f"{mmss(u['t_start'])} {u['text']}" for u in back] or ['（之后坐席没有再说话）']}
        if not said_wait:
            propose('Q08', f'Q08.before.{events}', f"等待服务：{mmss(gap_start)} 让来电人等了 {silence:.0f} 秒，之前没有识别到“请稍等”", {
                **evidence, '说明': '确认坐席没有先打招呼就让对方等，点“属实”；说了但没识别到，点“不属实”。'}, p_before, last)
        if back and not WAIT_BACK.search(back_text):
            propose('Q08', f'Q08.back.{events}', f"等待服务：{mmss(nxt['t_start'])} 回来后没有识别到“久等了”这类话", {
                **evidence, '说明': '回来以后应该先致谢或致歉，再说查到的结果。确认没说，点“属实”。'}, p_back, back[0])
    return {'events': events, 'spans': spans, 'points': {'before': p_before, 'back': p_back}}


def _response(rules: Rules, timed: list[dict], waits: list[tuple], propose) -> dict:
    """应答及时：来电人说完到坐席开口超过 8 秒；或者坐席说完以后自己停了 15 秒以上才接着说。"""
    watch_at, slow_at = rules.threshold('Q04', '提示起点秒', 5), rules.threshold('Q04', '应答扣分严格大于秒', 8)
    dead_at, each = rules.threshold('Q04', '内部无解释静默严格大于秒', 15), int(rules.threshold('Q04', '每次扣', 3))
    in_wait = lambda a, b: any(a < e and b > s for s, e in waits)      # noqa: E731
    events, watch, n = 0, [], 0
    i = 0
    while i < len(timed):
        if timed[i]['role'] != ROLE_CALLER:
            i += 1
            continue
        j = i
        while j + 1 < len(timed) and timed[j + 1]['role'] == ROLE_CALLER:       # 来电人接着补充的几句算一个话轮
            j += 1
        turn, reply = timed[i:j + 1], timed[j + 1] if j + 1 < len(timed) else None
        end = max(u['t_end'] for u in turn)
        text = ''.join(u['text'] for u in turn)
        if reply and han_count(text) >= 4 and not is_small_talk(text):
            gap = reply['t_start'] - end
            if gap > slow_at and not in_wait(end, reply['t_start']):
                n += 1
                events += 1
                propose('Q04', f"Q04.slow.{turn[-1]['utt_id']}", f"应答及时：来电人 {mmss(end)} 说完，坐席过了 {gap:.1f} 秒才开口", {
                    '时间': mmss(end), '来电人的话': text[-120:], '坐席接的话': f"{mmss(reply['t_start'])} {reply['text']}", '间隔': f'{gap:.1f} 秒（超过 {slow_at:.0f} 秒才提出）',
                    '说明': '确认这段时间确实该坐席回应、坐席又没有说明在做什么，点“属实”。来电人自己在想、在找东西，或者线路有问题，点“不属实”。'}, each, reply)
            elif gap > watch_at:
                watch.append(f'{mmss(end)} 坐席隔了 {gap:.1f} 秒才接话（没到扣分线，只记下来）')
        i = j + 1
    for a, b in zip(timed, timed[1:]):          # 坐席自己说完又停了很久才接着说
        if a['role'] == ROLE_AGENT and b['role'] == ROLE_AGENT:
            gap = b['t_start'] - a['t_end']
            if gap > dead_at and not in_wait(a['t_end'], b['t_start']) and not QUESTION.search(han(a['text'])) and not WAIT_NOTICE.search(a['text']):
                events += 1
                propose('Q04', f"Q04.dead.{a['utt_id']}", f"应答及时：{mmss(a['t_end'])} 起两边都没有说话 {gap:.0f} 秒，之前坐席没有说明", {
                    '时间': mmss(a['t_end']), '停之前坐席的话': a['text'][-100:], '之后坐席的话': f"{mmss(b['t_start'])} {b['text']}", '间隔': f'{gap:.0f} 秒（超过 {dead_at:.0f} 秒才提出）',
                    '说明': '确认这段空白该坐席负责，点“属实”。是在等来电人回答，点“不属实”。'}, each, b)
    return {'events': events, 'watch': watch}


def _overlap(rules: Rules, timed: list[dict], propose) -> dict:
    """不抢话：来电人还在说，坐席就开始说正事，两个人同时说了 1.5 秒以上。"""
    watch_at, cut_at = rules.threshold('Q05', '最小观察重叠秒', 1.0), rules.threshold('Q05', '自动扣分严格大于秒', 1.5)
    each = int(rules.threshold('Q05', '每次扣', 2))
    events, watch = 0, []
    callers = [u for u in timed if u['role'] == ROLE_CALLER]
    for s in (u for u in timed if u['role'] == ROLE_AGENT):
        for c in callers:
            if not (c['t_start'] < s['t_start'] < c['t_end']):
                continue
            both = min(c['t_end'], s['t_end']) - s['t_start']
            if both > cut_at and han_count(s['text']) >= 4 and not is_small_talk(s['text']):
                events += 1
                propose('Q05', f"Q05.{s['utt_id']}", f"不抢话：{mmss(s['t_start'])} 来电人还没说完，坐席就开始说了，两人同时说了约 {both:.1f} 秒", {
                    '时间': mmss(s['t_start']), '来电人正在说': f"{mmss(c['t_start'])}–{mmss(c['t_end'])} {c['text']}", '坐席插进来说': f"{mmss(s['t_start'])} {s['text']}",
                    '同时说话': f'约 {both:.1f} 秒（超过 {cut_at} 秒才提出；句子的起止时间是识别引擎给的，有零点几秒的出入）',
                    '说明': '请回听。确实是坐席打断，点“属实”；是应声、必要的提醒，或者其实是来电人后开的口，点“不属实”。'}, each, s)
            elif both > watch_at:
                watch.append(f"{mmss(s['t_start'])} 两人同时说了约 {both:.1f} 秒（没到扣分线，只记下来）")
            break
    return {'events': events, 'watch': watch}


# ---------- 算分：底子 + 复核结果 ----------
def _n(x) -> int | float:
    """分值在库里是小数，整的就按整数给，界面上不出现 5.0。"""
    x = float(x or 0)
    return int(x) if x.is_integer() else x


def card(base: dict | None, reviews: list[dict], rules: Rules, drill: bool = False) -> dict:
    """reviews: 这通电话带 item 的复核项。status: open 待定 / confirmed 属实 / dismissed 不属实 / na 不适用。"""
    if not base or not base.get('items'):
        return {'state': 'none', 'rows': [], 'note': '这通电话没有评分'}
    rows = []
    for q in ITEMS:
        b = base['items'].get(q) or {'state': 'no_evidence', 'why': '没有分析结果'}
        full = rules.points(q)
        linked = [r for r in reviews if r.get('item') == q and r.get('status') != 'replaced']
        by_key = {r.get('key'): r for r in linked}
        row = {'id': q, 'name': rules.name(q), 'full': full, 'why': b.get('why', ''), 'watch': b.get('watch') or [],
               'open': [{'id': r['id'], 'title': r['title'], 'points': _n(r.get('points')), 'source': r.get('source')} for r in linked if r['status'] == 'open'],
               'deductions': [], 'units': []}
        confirmed = [r for r in linked if r['status'] == 'confirmed']
        if b['state'] == 'no_evidence':
            row.update(status='no_evidence', applicable=full, score=None, lost=0)
        elif b['state'] in ('na', 'source_na'):
            row.update(status='na', applicable=0, score=None, lost=0)
        else:
            if b.get('units') is not None:                    # 开头语、结束语：一个动作一份分
                applicable = lost = 0
                for u in b['units']:
                    r = by_key.get(u['key'])
                    state = 'done' if u['state'] == 'done' or (r and r['status'] == 'dismissed') else \
                            'missed' if r and r['status'] == 'confirmed' else 'na' if r and r['status'] == 'na' else 'pending'
                    row['units'].append({'name': u['name'], 'points': u['points'], 'state': state})
                    if state == 'missed':       # 主管确认了：对坐席说的是“没有说”，不是“没有识别到”
                        row['deductions'].append({'id': r['id'], 'title': f"没有说“{u['name']}”", 'points': u['points'], 'auto': False, 'utt_id': r.get('utt_id') or '', 'time': ''})
                    if state != 'na':
                        applicable += u['points']
                    if state == 'missed':
                        lost += u['points']
            elif q == 'Q08':                                  # 等待服务：等之前、回来后各一份分，各自封顶
                pts = b.get('points') or {'before': 2, 'back': 3}
                lost = min(pts['before'], sum(r.get('points') or 0 for r in confirmed if '.before.' in (r.get('key') or ''))) \
                    + min(pts['back'], sum(r.get('points') or 0 for r in confirmed if '.back.' in (r.get('key') or '')))
                applicable = full
            else:
                lost = min(b.get('cap', full), sum(r.get('points') or 0 for r in confirmed))
                applicable = full
                if q == 'Q07' and linked and all(r['status'] == 'na' for r in linked):
                    applicable = 0                            # 每一段都确认坐席没有机会开口
            if b.get('units') is None:
                row['deductions'] = [{'id': r['id'], 'title': r['title'], 'points': _n(r.get('points')), 'auto': r.get('decided_by') == 'rule',
                                      'utt_id': r.get('utt_id') or '', 'time': (r.get('detail') or {}).get('时间', '')} for r in confirmed]
            status = 'pending' if row['open'] else 'na' if applicable == 0 else 'done'
            row.update(status=status, applicable=applicable, lost=_n(lost), score=None if status == 'na' else _n(applicable - lost))
        row['label'] = STATUS[row['status']]
        rows.append(row)
    done = [r for r in rows if r['status'] == 'done']
    pending = [r for r in rows if r['status'] == 'pending']
    missing = [r for r in rows if r['status'] == 'no_evidence']
    got, of = _n(sum(r['score'] for r in done)), sum(r['applicable'] for r in done)
    settled = not pending and not missing and of > 0
    return {'state': 'settled' if settled else 'open', 'rows': rows, '版本': base.get('版本', ''), 'dual': base.get('dual', False),
            'counted': bool(base.get('counted')) and not drill, 'drill': drill,
            'percent': round(100 * got / of, 1) if settled else None, 'got': got, 'of': of,
            'lost': _n(sum(r.get('lost') or 0 for r in rows)), 'pending': len(pending), 'missing': len(missing),
            'pending_points': sum(r['applicable'] for r in pending), 'missing_points': sum(r['full'] for r in missing),
            'na': [r['name'] for r in rows if r['status'] == 'na']}


def seat_view(c: dict) -> dict:
    """给坐席本人看的：已经确认的扣分和原因都给；还没确认的只说“有项目待复核”，不给拟扣多少。"""
    rows = [{'id': r['id'], 'name': r['name'], 'full': r['full'], 'status': r['status'], 'label': r['label'], 'applicable': r.get('applicable'),
             'score': r.get('score') if r['status'] == 'done' else None, 'why': r['why'] if r['status'] in ('no_evidence', 'na') else '',
             'pending': len(r['open']), 'deductions': [{'title': d['title'], 'points': d['points'], 'time': d['time']} for d in r['deductions']]}
            for r in c.get('rows') or []]
    return {k: c.get(k) for k in ('state', 'percent', 'got', 'of', 'pending', 'missing', 'counted', 'drill', '版本', 'note')} | {'rows': rows}


def brief(c: dict) -> dict:
    """通话列表里用的一小条。"""
    return {k: c.get(k) for k in ('state', 'percent', 'got', 'of', 'lost', 'pending', 'missing', 'counted', 'drill')}


def day_summary(calls: list[dict]) -> dict:
    """calls: [{'seat_id', 'card': card(), 'emotion': {...}}]。一个坐席一行。只有真电话、没标成演练的才进成绩。"""
    seats: dict[str, dict] = {}
    for c in calls:
        s = seats.setdefault(c['seat_id'] or '—', {'seat_id': c['seat_id'] or '—', 'calls': 0, 'business': 0, 'settled': 0, 'percents': [], 'pending': 0, 'missing': 0,
                                                    'lost': {}, 'applies': {}, 'upset': 0, 'with_emotion': 0, 'drill': 0})
        s['calls'] += 1
        k = c.get('card') or {}
        if k.get('drill'):
            s['drill'] += 1
        emo = c.get('emotion') or {}
        if k.get('counted') and emo.get('peak') is not None:
            s['with_emotion'] += 1
            s['upset'] += emo['peak'] >= 2
        if not k.get('counted') or k.get('state') == 'none':
            continue
        s['business'] += 1
        if k['state'] == 'settled':
            s['settled'] += 1
            s['percents'].append(k['percent'])
        else:
            s['pending'] += bool(k.get('pending'))
            s['missing'] += bool(k.get('missing')) and not k.get('pending')
        for r in k.get('rows') or []:
            if r['status'] in ('done', 'pending'):
                s['applies'][r['name']] = s['applies'].get(r['name'], 0) + 1
            if r.get('lost'):
                s['lost'][r['name']] = s['lost'].get(r['name'], [0, 0])
                s['lost'][r['name']][0] += r['lost']
                s['lost'][r['name']][1] += 1
    rows = []
    for s in seats.values():
        top = sorted(s['lost'].items(), key=lambda kv: -kv[1][0])[:2]
        rows.append({'seat_id': s['seat_id'], 'calls': s['calls'], 'business': s['business'], 'settled': s['settled'], 'drill': s['drill'],
                     'average': round(statistics.mean(s['percents']), 1) if s['percents'] else None, 'pending': s['pending'], 'missing': s['missing'],
                     'top': [{'name': n, 'points': v[0], 'calls': v[1], 'of': s['applies'].get(n, 0)} for n, v in top],
                     'upset': s['upset'], 'with_emotion': s['with_emotion']})
    every = [p for s in seats.values() for p in s['percents']]
    return {'seats': sorted(rows, key=lambda r: r['seat_id']), 'average': round(statistics.mean(every), 1) if every else None, 'settled': len(every),
            'business': sum(r['business'] for r in rows), 'pending': sum(r['pending'] for r in rows), 'missing': sum(r['missing'] for r in rows)}
