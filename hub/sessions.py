"""会话：每通电话一个。收坐席代理送来的文字和事件，做两级话术，发给侧边栏，并把过程记进事件表。

两级话术：
  第一级  本地检索。来电人说话的过程中就查，连续几次结果相同才显示。不调用模型。
  第二级  模型确认。只在来电人说完一句像是提问的话时调用；同一通电话同一时刻最多一个请求在途，
          新的句子来了就排到后面（只保留最新的一句），所以不会堆积，也不会后发先至。
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import prompts
from .emotion import EmotionTracker
from .store import now_iso
from .textutil import caller_number, han_count, is_small_talk, locate_quote, mask_phone, mask_sensitive

log = logging.getLogger('hub.session')

ROLE_AGENT, ROLE_CALLER = '坐席', '来电人'
GENERAL_VENUE = '园区整体'      # 话术增补里泛指整个园区的标签，不算一个具体场馆


class CallSession:
    def __init__(self, hub, seat_id: str, msg: dict):
        self.hub = hub
        self.seat_id = seat_id
        self.id = msg['call_id']
        self.name = msg.get('name', '')
        self.source = msg.get('source', '')
        self.speed = max(0.1, float(msg.get('speed') or 1))
        self.caller = caller_number(msg.get('caller', ''))     # 默认存完整号码（可能要回拨），只进通话记录和界面；开关在 config.toml 的 [privacy]
        self.direction = str(msg.get('direction', ''))[:8]     # in 呼入 / out 呼出；回放没有
        self.t0 = time.monotonic()
        self.utts: dict[str, dict] = {}
        self.order: list[str] = []
        self._partial_top: dict[str, list] = {}      # 这句话说到现在，检索头名是谁、连续出现了几次
        self.shown: list[int] = []                   # 第一级给过的段落号，按出现顺序
        self.confirmed: list[int] = []               # 第二级确认过的段落号
        self.quotes: dict[int, str] = {}             # 确认时模型抄出来、程序核对过的那句原话（取自话术原文），给卡片标重点用
        self.card = {'诉求': '', '类型': '', '要点': []}
        self._pending: dict | None = None
        self._worker: asyncio.Task | None = None
        self.ended = False
        rcfg = hub.cfg.section('retrieval')
        self.k = int(rcfg.get('max_candidates', 3))
        self.min_score = float(rcfg.get('min_score', 6.0))
        self.stable = int(rcfg.get('stable_partials', 2))
        hub.store.create_call({'id': self.id, 'seat_id': seat_id, 'source': self.source, 'name': self.name,
                               'started_at': msg.get('started_at') or now_iso(), 'caller': self.caller,
                               'script_version': hub.scripts.version['id'] if hub.scripts.version else None})
        self.event('call_start', {'source': self.source, 'name': self.name, 'speed': self.speed, 'engine': msg.get('engine', ''),
                                  **({'direction': self.direction, 'caller': mask_phone(self.caller), 'line_talk_id': str(msg.get('line_talk_id', ''))[:80]}
                                     if self.source == 'live' else {})})
        self._first_partial: dict[str, float] = {}     # 每句话第一次出字是通话的第几秒
        self.top: int | None = None                    # 侧边栏最上面那张模型确认的卡
        # 来电人的情绪（emotion.py）。规则没载入或者配置里关了，就不做
        rules = getattr(hub, 'rules', None)
        self.emotion = EmotionTracker(rules) if rules and rules.tiers and hub.cfg.section('emotion').get('enabled', True) else None

    # ---- 小工具 ----
    def now(self) -> float:
        """这通电话的第几秒。回放加速时按倍速折算。"""
        return (time.monotonic() - self.t0) * self.speed

    def event(self, kind: str, payload: dict):
        self.hub.store.add_event(self.id, self.now(), kind, payload)

    async def ui(self, msg: dict):
        msg.setdefault('call_id', self.id)
        msg.setdefault('t', round(self.now(), 2))
        await self.hub.ui_send(self.seat_id, msg)

    def snapshot(self) -> dict:
        """侧边栏中途打开或刷新时，把这通电话到目前为止的内容一次给它。"""
        return {'call_id': self.id, 'name': self.name, 'source': self.source, 'speed': self.speed, 't': round(self.now(), 2),
                'caller': self.caller, 'direction': self.direction,
                'utterances': self._chrono(),
                'candidates': [c for c in (self.hub.scripts.card(i) for i in self.shown) if c],
                'confirmed': [c for c in (self._card(i) for i in self.confirmed) if c], 'top': self.top, 'card': self.card,
                'emotion': self.emotion.state() if self.emotion else None}

    # ---- 句子的先后 ----
    # 两条声道各出各的字：后开口的短句常常比先开口的长句先到，一条声道晚连上时差得更多，能差好几秒。
    # idx 只是“第几个到的”，是句子的编号；凡是要讲先后的地方（界面、给模型的上文、挂断后的文字稿）都按开口时间。
    @staticmethod
    def _when(u: dict) -> tuple:
        start = u.get('start')
        return (start if isinstance(start, (int, float)) else u.get('t_final') or 0, u['idx'])

    def _chrono(self) -> list[dict]:
        return sorted(self.utts.values(), key=self._when)

    def _before(self, utt: dict) -> list[dict]:
        """在这句话之前开口的那些句子（已经出了定稿的），按开口时间排。"""
        mine = self._when(utt)
        return [u for u in self._chrono() if self._when(u) < mine]

    # ---- 坐席代理送来的事件 ----
    async def on_partial(self, m: dict):
        text, utt_id, role = m.get('text', ''), m['utt_id'], m.get('role', '')
        self._first_partial.setdefault(utt_id, round(self.now(), 2))
        await self.ui({'type': 'partial', 'utt_id': utt_id, 'role': role, 'text': text,
                       **({'start': m['start']} if isinstance(m.get('start'), (int, float)) else {})})
        if role != ROLE_CALLER or is_small_talk(text):
            return      # 第一级只对确定是来电人的话生效；双方混在一条声道、说话时还分不清是谁的，等定稿
        cands = self.hub.scripts.search(text, self.k, self.min_score)
        top = cands[0]['id'] if cands else None
        state = self._partial_top.setdefault(utt_id, [None, 0])
        state[1] = state[1] + 1 if (top is not None and top == state[0]) else 1
        state[0] = top
        if top is not None and state[1] >= self.stable:
            await self._emit_candidates(utt_id, text, cands, 'partial')

    async def on_final(self, m: dict):
        utt_id = m['utt_id']
        if utt_id not in self.utts:
            self.order.append(utt_id)
        u = {'utt_id': utt_id, 'idx': self.order.index(utt_id), 'role': m.get('role', ''), 'text': m.get('text', ''),
             'start': m.get('start'), 'end': m.get('end'), 't_final': round(self.now(), 2), 'engine': m.get('engine', '')}
        self.utts[utt_id] = u
        self.hub.store.save_utterance(self.id, u)
        # 识别的时间点：开口后多久出第一个字、说完后多久出定稿（用来比较识别引擎）
        self.event('asr_timing', {'utt_id': utt_id, 'start': u['start'], 'end': u['end'], 'final_t': u['t_final'],
                                  'first_partial_t': self._first_partial.get(utt_id)})
        await self.ui({'type': 'final', **u})
        await self._feel(u, m)
        if u['role'] == ROLE_AGENT or is_small_talk(u['text']):
            return
        cands = self.hub.scripts.search(u['text'], self.k, self.min_score) if u['role'] == ROLE_CALLER else []
        if cands:
            await self._emit_candidates(utt_id, u['text'], cands, 'final')
        if han_count(u['text']) >= 4:
            self._ask(u, cands)

    async def _feel(self, u: dict, m: dict):
        """来电人的情绪和主管预警。坐席那边只换侧边栏色带的颜色和两三个字；预警进管理页，不打扰坐席。"""
        if not self.emotion:
            return
        seen = len(self.emotion.timeline)
        try:
            out = self.emotion.feed({**u, 'emo_tag': m.get('emo_tag'), 'emo_confidence': m.get('emo_confidence')})
        except Exception:
            log.exception('情绪判断出错（通话 %s）', self.id)
            return
        for step in self.emotion.timeline[seen:]:
            self.event('emotion', step)
        if out['changed']:
            await self.ui({'type': 'emotion', **out['state']})
        for a in out['alerts']:
            self.event('alert', {k: a[k] for k in ('id', 'label', 'words', 'urgent', 'utt_id', 't')})
            self.hub.store.add_review(self.id, 'alert', 'rule', f"{'【现场安全】' if a['urgent'] else ''}{a['label']}：来电人说“{a['words']}”", {
                '时间': f"{int(a['t'] // 60):02d}:{int(a['t'] % 60):02d}", '来电人的话': a['text'], '词条': a['id'], '什么情况不算': a['note'],
                '说明': '程序只按字面找到了这句话，是不是真的要处置由主管看。处置完点“已处置”；不是这么回事点“误报”。和打分无关。'},
                utt_id=a['utt_id'], key=f"alert.{a['id']}", priority=2 if a['urgent'] else 1)

    async def on_role_fix(self, m: dict):
        u = self.utts.get(m['utt_id'])
        if u and m.get('role') and u['role'] != m['role']:
            u['role'] = m['role']
            self.hub.store.set_utterance_role(self.id, u['utt_id'], u['role'])
            self.event('role_fix', {'utt_id': u['utt_id'], 'role': u['role']})
            await self.ui({'type': 'role_fix', 'utt_id': u['utt_id'], 'role': u['role']})

    async def on_end(self, m: dict, reason: str = 'hangup'):
        if self.ended:
            return
        self.ended = True
        duration = round(float(m.get('duration') or self.now()), 1)
        self.event('call_end', {'reason': reason, 'duration': duration, **({'asr': m['asr']} if m.get('asr') else {}),
                                **({'audio': m['audio']} if isinstance(m.get('audio'), dict) else {})})
        self.hub.store.update_call(self.id, status='ended', ended_at=now_iso(), duration=duration, card=self.card,
                                   **({'emotion': self.emotion.summary()} if self.emotion else {}))
        await self.ui({'type': 'call_end', 'duration': duration, 'reason': reason})

    # ---- 第一级 ----
    async def _emit_candidates(self, utt_id: str, text: str, cands: list[dict], when: str):
        ids = [c['id'] for c in cands]
        if all(i in self.shown for i in ids) and self.shown[-1:] == ids[:1]:
            return      # 和刚才给的一样，不重复打扰
        for i in ids:
            if i in self.shown:
                self.shown.remove(i)
        self.shown += list(reversed(ids))            # 头名排在最后，界面倒着显示
        self.event('candidates', {'utt_id': utt_id, 'when': when, 'ids': ids, 'scores': [c['score'] for c in cands], 'text': text})
        await self.ui({'type': 'candidates', 'utt_id': utt_id, 'when': when, 'items': cands})

    # ---- 第二级 ----
    def _ask(self, utt: dict, cands: list[dict]):
        self._pending = {'utt': utt, 'cands': cands}
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._confirm_loop())

    async def _confirm_loop(self):
        while self._pending is not None and not self.ended:
            job, self._pending = self._pending, None
            try:
                await self._confirm(job['utt'], job['cands'])
            except Exception:
                log.exception('第二级确认出错（通话 %s）', self.id)

    async def _confirm(self, utt: dict, cands: list[dict]):
        cfg = self.hub.cfg.section('realtime')
        provider = self.hub.realtime
        scripts = self.hub.scripts
        context, found, offered = cfg.get('context', 'full_script'), None, None
        sent = self.now()
        if context == 'candidates':
            # 先用向量检索挑出最接近的几段，模型只看这几段（等第一个字的时间明显缩短）。
            # 这通电话里已经给过的段落也带上，来电人追问时用得着。向量检索没准备好或者这次没成，就退回带整份话术。
            # 发往云端的文字都过 mask_sensitive（默认不打码，原因和开关见 textutil.py）
            query = mask_sensitive(self._query_for(utt))
            found = await scripts.vector_search(query, int(cfg.get('candidates', 8)))
        if found is not None:
            hits, embed_ms = found
            # 向量找“意思像”的，词面找“字面像”的，两边的都带上（各有找不到的时候）
            lexical = [c['id'] for c in scripts.search(utt['text'], 4, 0.0)]
            ids = sorted({pid for pid, _ in hits} | set(lexical) | set((self.confirmed + self.shown)[-4:]))
            offered = ids
            script_text = scripts.sectioned_text(ids, query=query)      # 太长的图片转写按来电人的话挑最相关的几行
            self.event('retrieval', {'utt_id': utt['utt_id'], 'method': 'embedding+lexical', 'ids': [p for p, _ in hits],
                                     'scores': [s for _, s in hits], 'lexical': lexical, 'query': query[:120], 'ms': embed_ms})
        else:
            if context == 'candidates':
                context = 'full_script（向量检索不可用）'
            script_text = scripts.numbered_text()
        n = int(cfg.get('history_sentences', 8))
        before = self._before(utt)[-n:]
        history = [f"{u['role'] or '未知'}：{mask_sensitive(u['text'])}" for u in before if han_count(u['text']) >= 2]
        latest = f"{utt['role'] or '未知'}：{mask_sensitive(utt['text'])}"
        meta = {'call_name': self.name, 'utt_index': utt['idx'], 'speed': self.speed, 'latest_text': utt['text'],
                'top_candidate': cands[0]['id'] if cands else None, 'has_card': bool(self.card['诉求'])}
        # 让模型抄出原话再给段落：只在“只带候选段落”这条主路上用；带整份话术的退路和回放、模拟不要求
        quote_mode = found is not None and bool(cfg.get('require_quote', True)) and not provider.simulated
        res = await provider.complete(system=prompts.realtime_system(script_text, excerpt=found is not None, quote=quote_mode),
                                      user=prompts.realtime_user(self.confirmed, self.card, history, latest),
                                      max_tokens=320 if quote_mode else 200, timeout=float(cfg.get('timeout_seconds', 20)), meta=meta,
                                      # 连不上就马上再发一次；只给候选段落时接口应该很快开口，迟迟不开口多半是连接死了
                                      retries=int(cfg.get('retries', 1)),
                                      first_byte=float(cfg.get('first_byte_seconds', 0)) if found is not None else 0)
        after = round(self.now() - (utt.get('end') or sent), 2)      # 这句话说完后多久出的结果
        self.event('llm_request', {'task': 'realtime', 'utt_id': utt['utt_id'], 'sent_t': round(sent, 2), 'after_speech': after,
                                   'context': context, **res.log_payload()})
        if not res.ok or self.ended:
            return
        data = res.data or {}
        # 只认这一次给它看过的段落。只给候选时，模型报一个候选以外的号就是编的（只查“话术里有没有这一段”是不够的）
        allowed = set(offered) if offered is not None else set(scripts.by_id)
        ids, outside, said_quote = [], [], {}
        for pid, quote in self._answers(data):
            if pid in allowed and pid in scripts.by_id:
                if pid not in ids:
                    ids.append(pid)
                    said_quote[pid] = quote
            else:
                outside.append(pid)
        if outside:
            self.event('confirm_rejected', {'utt_id': utt['utt_id'], 'ids': outside, 'why': '不在这次给模型的候选里'})
        # 核对原话：核对过的才算“模型确认”，核对不过的只当“相关”（good 是 ids 里核对过的那些，顺序不变）
        # 离线演示（录制回放）：样例应答里带了原话的也照样核对，这样不联网也能看到“核对不过的只当相关”是什么样子
        verify = quote_mode or (res.simulated == 'recorded' and any(said_quote.values()))
        good, weak = list(ids), []
        if verify:
            good, ids, weak = self._verify(ids, said_quote, offered or [], utt)
        ask, usable = self._clarify(data, ids, utt) if offered is not None else ('', True)
        if ask:
            # 场馆没说清：这几段只当候选给坐席看，不记成“模型确认”，来电人说清以后模型还可以再确认其中一段
            self.event('clarify', {'utt_id': utt['utt_id'], 'text': ask, 'ids': ids, 'after_speech': after})
            await self.ui({'type': 'clarify', 'utt_id': utt['utt_id'], 'text': ask, 'after_speech': after,
                           'items': [c for c in (scripts.card(i) for i in ids) if c]})
        elif ids and not usable:
            # 模型想追问、但来电人其实已经说了场馆：不显示追问，它列的这几段也不算确认，只当候选
            self.shown += [i for i in ids if i not in self.shown]
            await self.ui({'type': 'candidates', 'utt_id': utt['utt_id'], 'when': 'final', 'items': [c for c in (scripts.card(i) for i in ids) if c]})
        else:
            fresh = [i for i in good if i not in self.confirmed]
            if good and (fresh or good[0] != self.top):
                # 模型给的顺序就是卡片的顺序。答案在已经给过的那一段里时，模型会再给一次：把那张卡重新提到最前面（考题里遇到过：
                # 旧规则不许重复给，模型就换了一段不相干的顶上来）。最前面那张没变、也没有新卡，就不打扰坐席。
                self.confirmed += fresh
                self.top = good[0]
                self.event('confirm', {'utt_id': utt['utt_id'], 'ids': good, 'new': fresh, 'after_speech': after, 'simulated': res.simulated,
                                       **({'quotes': {str(i): self.quotes[i] for i in good if i in self.quotes}} if verify else {})})
                await self.ui({'type': 'confirm', 'utt_id': utt['utt_id'], 'after_speech': after, 'simulated': res.simulated,
                               'again': [i for i in good if i not in fresh], 'items': [c for c in (self._card(i) for i in good) if c]})
            if weak:
                # 模型给了、但没抄出原话或者原话对不上：不标“模型确认”，只当相关的段落给坐席参考。
                # 这一句一段核对过的都没有时，明说“话术里没找到直接答案”，免得坐席把相关的那段当答案念。
                ids_weak = [w['id'] for w in weak]
                self.shown += [i for i in ids_weak if i not in self.shown]
                self.event('unverified', {'utt_id': utt['utt_id'], 'items': weak, 'no_direct': not good, 'after_speech': after})
                await self.ui({'type': 'candidates', 'utt_id': utt['utt_id'], 'when': 'final', 'related': True, 'no_direct': not good,
                               'items': [c for c in (scripts.card(i) for i in ids_weak) if c]})
        if isinstance(data.get('卡'), dict) and self._merge_card(data['卡']):
            self.event('card', {'utt_id': utt['utt_id'], 'card': self.card, 'after_speech': after, 'simulated': res.simulated})
            self.hub.store.update_call(self.id, card=self.card)
            await self.ui({'type': 'card', 'card': self.card, 'simulated': res.simulated})
        if data.get('提醒'):
            # 实时逐句提醒误报太多，不给坐席看，只留痕。
            self.event('model_alert', {'utt_id': utt['utt_id'], 'text': str(data['提醒'])[:60], 'shown': False})

    def _card(self, pid: int) -> dict | None:
        """确认过的那张卡，带上核对过的原话（卡片上标重点用）。"""
        card = self.hub.scripts.card(pid)
        if card and pid in self.quotes:
            card['quote'] = self.quotes[pid]
            # 图片里的字是机器从图上转写的，表格里抄错一格就是错一个价钱：这种原话在界面上标成“请对照原图”，不当成定论
            if card.get('from_image'):
                card['quote_from'] = 'unclear' if '看不清' in card['quote'] else 'image'
        return card

    @staticmethod
    def _answers(data: dict) -> list[tuple[int, str]]:
        """模型给的段落和它抄的原话，最多两个。新写法 "答":[{"原话":"…","段":24}]；也认旧写法 "段":[24]（没有原话）。
        模型偶尔会把格式写歪（"段" 写成列表、"原话" 写成列表、整个 "答" 写成一个对象），这里都认。"""
        out: list[tuple[int, str]] = []

        def add(pid, quote=''):
            for one in (pid if isinstance(pid, (list, tuple)) else [pid]):
                try:
                    one = int(str(one).strip().strip('[]'))
                except (TypeError, ValueError):
                    continue
                text = '……'.join(str(q) for q in quote) if isinstance(quote, (list, tuple)) else str(quote or '')
                if one not in [p for p, _ in out]:
                    out.append((one, text.strip()))
        answers = data.get('答')
        if isinstance(answers, dict):
            answers = [answers]
        for a in answers if isinstance(answers, list) else []:
            if isinstance(a, dict):
                add(a.get('段'), a.get('原话') or a.get('依据') or '')
            else:
                add(a)
        legacy, quotes = data.get('段'), data.get('原话')
        for n, pid in enumerate(legacy if isinstance(legacy, list) else [legacy] if legacy is not None else []):
            add(pid, quotes[n] if isinstance(quotes, list) and n < len(quotes) else quotes if isinstance(quotes, str) and n == 0 else '')
        return out[:2]

    def _verify(self, ids: list[int], said: dict[int, str], offered: list[int], utt: dict) -> tuple[list[int], list[int], list[dict]]:
        """核对模型抄的原话。返回（核对过的段落号，这次涉及的全部段落号，没过的那些和原因）。
        三种不算数：没抄原话；抄的话不在那一段里；来电人这句话点了别的场馆的名。
        模型把段落号写错、原话却明明在另一段候选里（只在那一段里）的，按原话所在的那一段算。"""
        scripts, cfg = self.hub.scripts, self.hub.cfg.section('realtime')
        good, every, weak = [], [], []
        for pid in ids:
            quote = said.get(pid, '')
            found = locate_quote(scripts.by_id[pid]['text'], quote) if quote else None
            if quote and not found:
                elsewhere = [(i, hit) for i in offered if i != pid and i in scripts.by_id and (hit := locate_quote(scripts.by_id[i]['text'], quote))]
                if len(elsewhere) == 1 and elsewhere[0][0] not in every:
                    self.event('confirm_moved', {'utt_id': utt['utt_id'], 'said': pid, 'actual': elsewhere[0][0], 'why': '模型写的段落号里没有这句原话，这句话在另一段候选里'})
                    pid, found = elsewhere[0]
            if pid in every:
                continue
            every.append(pid)
            why = '' if found else ('没有抄出原话' if not quote else '抄的原话不在这一段里')
            if found and cfg.get('venue_check', True):
                why = self._other_venue(pid, utt)
            if why:
                weak.append({'id': pid, 'why': why, 'quote': quote[:60]})
            else:
                good.append(pid)
                self.quotes[pid] = found['shown'][:120]
        return good, every, weak

    def _other_venue(self, pid: int, utt: dict) -> str:
        """来电人这句话点了场馆的名，给的这一段却是别家场馆的（而且最近的话里从没提过这一家）→ 返回说明；没问题返回空。
        这一条是照着考题里的一种错加的（问甲项目的装备，给了乙场馆的尺码表）；加了以后没有见过它误伤正确的确认。"""
        scripts = self.hub.scripts
        general = set(self.hub.cfg.section('realtime').get('general_venues') or [GENERAL_VENUE])
        venues = set((scripts.labels.get(pid) or {}).get('场馆') or [])
        if not venues or venues & general:
            return ''
        named = sorted(w for w in scripts.venue_words if w in utt['text'])
        if not named:
            return ''
        said = ''.join(u['text'] for u in self._before(utt)[-8:]) + utt['text']
        if any(mark in said for v in venues for mark in scripts.venue_marks.get(v, {v})):
            return ''
        return f"来电人这句话说的是别的场馆或项目（{'、'.join(named[:3])}），这一段是{'、'.join(sorted(venues))}的"

    def _clarify(self, data: dict, ids: list[int], utt: dict) -> tuple[str, bool]:
        """要不要提示坐席先追问。返回（给坐席看的那句话，模型给的这几段能不能算确认）。
        只靠提示词让模型自己决定要不要追问，结果是多问的远比该问的多，几乎都是来电人已经说了场馆它还问；
        而真该问的那几次，来电人确实一个场馆都没提。所以这里只按“来电人提没提过场馆”来把关：
          模型说要追问  来电人提过场馆，或者这几段说的是整个园区的事 → 不采纳，这几段也只当候选（模型自己没拿准）。
          模型没说追问  给了两家不同场馆的段落、或者只认了一家具体的场馆，而来电人一个场馆都没提 → 程序替它问一句（兜底）。"""
        if not ids:
            return '', True                 # 没有段落可给：没有答案的时候不该追问
        scripts, cfg = self.hub.scripts, self.hub.cfg.section('realtime')
        general = set(cfg.get('general_venues') or [GENERAL_VENUE])
        groups = [set((scripts.labels.get(i) or {}).get('场馆') or []) for i in ids]
        said = ''.join(u['text'] for u in self._before(utt)[-8:]) + utt['text']
        named = any(mark in said for g in groups for v in g for mark in scripts.venue_marks.get(v, {v})) or any(w in said for w in scripts.venue_words)
        specific = [g for g in groups if g and not (g & general)]
        asked = str(data.get('追问') or '').strip()
        if asked:
            if named or not specific:
                self.event('clarify_rejected', {'utt_id': utt['utt_id'], 'text': asked[:40], 'ids': ids,
                                                'why': '来电人已经提到了场馆或项目' if named else '这几段说的是整个园区的事，不分场馆'})
                return '', False
            return asked[:40], True
        if named or not specific:
            return '', True
        if len(specific) == 2 and not (specific[0] & specific[1]) and not any(a in b or b in a for a in specific[0] for b in specific[1]):
            return ('您问的是' + '还是'.join(sorted(g, key=len)[0] for g in specific) + '？')[:40], True
        # 只认了一家，而且这段话只属于这一家（标了好几家的是跨场馆的通用说明，不用问）
        families = {next((m for m in sorted(scripts.venue_marks, key=len) if v.startswith(m)), v) for g in specific for v in g}
        if cfg.get('ask_when_unanchored', True) and len(specific) == len(groups) and len(families) == 1:
            return f'您问的是{sorted(families)[0]}吗？'[:40], True
        # 考题里有一道（“那边看表演是几点”，确认了同时标着三家场馆的一段）：标了好几家的段落原先当成通用说明不问。
        # 所以改成“来电人没提场馆、段落都只属于具体场馆就先问”：补上了该问没问的情形，也没有因此多问。
        if cfg.get('ask_when_unanchored', True) and len(specific) == len(groups):
            return '您问的是哪一处的？', True
        return '', True

    def _query_for(self, utt: dict) -> str:
        """拿去做向量检索的话：最新一句，加上它前面半分钟内来电人说的最多两句。
        例如：来电人先说“我是本地的”，再问“有什么优惠吗”，只拿后一句去找是找不到本地居民优惠的。"""
        recent = []
        for prev in reversed(self._before(utt)[-6:]):
            if prev['role'] == ROLE_AGENT or han_count(prev['text']) < 4 or is_small_talk(prev['text']):
                continue
            if (utt.get('start') or 0) - (prev.get('end') or 0) > 30:
                break
            recent.append(prev['text'])
            if len(recent) == 2:
                break
        return ' '.join(list(reversed(recent)) + [utt['text']])[-160:]

    def _merge_card(self, new: dict) -> bool:
        changed = False
        for key in ('诉求', '类型'):
            value = str(new.get(key) or '').strip()
            if value and value != self.card[key]:
                self.card[key] = value
                changed = True
        for point in new.get('要点') or []:
            p = str(point).strip()
            # 去重：新要点和已有的互相包含，就算同一条
            if p and not any(p in old or old in p for old in self.card['要点']) and len(self.card['要点']) < 8:
                self.card['要点'].append(p)
                changed = True
        return changed
