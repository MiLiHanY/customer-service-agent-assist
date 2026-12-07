"""通话中的情绪：只看来电人，四档——平稳、着急、不满、激动。给坐席的是侧边栏上一条色带加两三个字。

规则在 rules\\情绪词表.json 里（“状态机”那一节），这里照着做：
  升档  来电人的一句话命中了词表。一个话轮最多升一档，两次升档至少隔 3 秒，中间要有坐席说话或者来电人停了 2 秒以上。
        词条的档位是“这条证据最多支持升到哪”。所以第一次骂人也只到黄色，显示“留意语气”，再有证据才往上。
  续档  又出现同档或更高档的证据，重新计时。
  降档  距上次升档、续档、降档满 45 秒，这段时间里来电人至少有两句平和的话，而且没有新的负面说法，降一档。
  声音  语速只当旁证记下来，不单独升档（逐句音量现在没有）。识别引擎如果给了“负面”的语气标签（实验），
        连续两句才最多升到黄色。
主管预警和情绪分开：受伤、报警、投诉、找领导这些词，平稳的时候也报；第一次到“激动”也报一次。
没有验证过的地方：没有带情绪的真实来电录音，词表认得准不准、漏不漏，都还不知道。页面上标着“演示规则”。
"""
from __future__ import annotations

import statistics
from collections import deque

from .rules import Rules, match
from .textutil import coverage, han_count, is_small_talk, strip_fillers

ROLE_CALLER, ROLE_AGENT = '来电人', '坐席'
COLORS = {None: 'grey', 0: 'blue', 1: 'yellow', 2: 'orange', 3: 'red'}
DEFAULT_LABELS = {0: '平稳', 1: '有些着急', 2: '表达不满', 3: '情绪强烈'}
WATCH = '留意语气'           # 只有一句重话、还分不清是着急还是不满时显示这个
NO_SIGNAL = '信号不足'
UP_GAP = 3.0                # 两次升档至少隔几秒
PAUSE = 2.0                 # 没有坐席插话时，来电人自己停了这么久也算换了一个话轮
COOL_SECONDS = 45.0
COOL_TURNS = 2
REPEAT_WINDOW = 90.0
TONE_CONFIDENCE = 0.6


class EmotionTracker:
    def __init__(self, rules: Rules):
        self.rules = rules
        self.labels = {**DEFAULT_LABELS, **{t['级']: t['显示'] for t in rules.tiers if t.get('显示')}}
        self.level: int | None = None       # None = 还没有来电人的话
        self.label = NO_SIGNAL
        self.peak = 0
        self.anchor = 0.0                   # 上次升档、续档、降档是通话的第几秒
        self.last_up: float | None = None
        self.calm: list[float] = []         # anchor 之后来电人平和的话，各是第几秒
        self.agent_since_up = True          # 上次升档之后坐席说过话没有
        self.last_caller_end: float | None = None      # 来电人上一句话是第几秒说完的
        self.timeline: list[dict] = []      # 每次变档
        self.alerted: set[str] = set()
        self.alerts: list[dict] = []
        self._rates: deque[tuple[float, float]] = deque(maxlen=5)    # 来电人最近几句的（语速，时长）
        self._questions: list[dict] = []    # 来电人最近问过的话，查“同一个问题问了三遍”
        self._tone_run = 0                  # 连续几句被识别引擎标成负面语气
        self._seen: set[str] = set()

    # ---- 给界面的 ----
    def state(self) -> dict:
        return {'level': self.level, 'label': self.label, 'color': COLORS.get(self.level, 'grey')}

    def summary(self) -> dict:
        return {'peak': self.peak if self.level is not None else None, 'final': self.level, 'label': self.label,
                'timeline': self.timeline, 'alerts': len(self.alerts)}

    # ---- 一句话的定稿 ----
    def feed(self, utt: dict) -> dict:
        """返回 {'changed': 变没变, 'state': 现在的档, 'alerts': 这句话新触发的主管预警}。"""
        out = {'changed': False, 'state': self.state(), 'alerts': []}
        utt_id, role, text = utt.get('utt_id', ''), utt.get('role', ''), utt.get('text', '')
        start = utt.get('start') if isinstance(utt.get('start'), (int, float)) else (utt.get('t_final') or 0.0)
        end = utt.get('end') if isinstance(utt.get('end'), (int, float)) else start
        if utt_id in self._seen:            # 同一句的修订不算第二次
            return out
        self._seen.add(utt_id)
        if role == ROLE_AGENT:
            self.agent_since_up = True
            for q in self._questions:
                q['answered'] = True
            return out
        if role != ROLE_CALLER or han_count(text) < 1:
            return out

        evidence: list[dict] = []
        cap = 0
        for h in match(self.rules.emotion, text):
            evidence.append({'id': h.entry.id, 'words': h.words, 'level': h.entry.level})
            cap = max(cap, h.entry.level)
        if self._repeated(text, start):
            evidence.append({'id': 'R01', 'words': '同一个问题问了第三遍', 'level': 1})
            cap = max(cap, 1)
        fast = self._fast(text, start, end)
        tone = utt.get('emo_tag') == 'negative' and float(utt.get('emo_confidence') or 0) >= TONE_CONFIDENCE
        self._tone_run = self._tone_run + 1 if tone else 0
        if self._tone_run >= 2:
            evidence.append({'id': 'T01', 'words': '识别引擎连续两句标为负面语气', 'level': 1})
            cap = max(cap, 1)
        notes = (['语速明显加快'] if fast else []) + (['识别引擎标为负面语气'] if tone else [])

        warned = match(self.rules.alerts, text)          # 说了要投诉、有人受伤这类话：不算平和的话
        before = (self.level, self.label)
        if self.level is None:
            self._set(0, self.labels[0], start, utt_id, [], '来电人开口')
        if cap > self.level:
            new_turn = self.agent_since_up or self.last_caller_end is None or start - self.last_caller_end >= PAUSE
            if (self.last_up is None or start - self.last_up >= UP_GAP) and new_turn:
                level = min(self.level + 1, cap)
                # 一句重话把档位从平稳带到黄色：还分不清是着急还是不满，不替来电人定性
                label = WATCH if level == 1 and not any(e['id'][0] in 'UR' for e in evidence) else self.labels[level]
                self._set(level, label, start, utt_id, evidence, '；'.join(notes))
                self.last_up, self.agent_since_up = start, False
            self.calm = []
        elif cap == self.level and cap > 0:
            self.anchor, self.calm = start, []                      # 续档
            if self.label == WATCH and any(e['id'][0] in 'UR' for e in evidence):
                self.label = self.labels[1]
        elif cap > 0:
            self.calm = []                                          # 低档的线索不续高档，但这一回也不降
        elif self.level > 0:
            if warned:
                self.calm = []
            elif (match(self.rules.neutral, text) and han_count(text) >= 2) or (han_count(text) >= 6 and not is_small_talk(text)):
                self.calm.append(start)
            if start - self.anchor >= COOL_SECONDS and len(self.calm) >= COOL_TURNS:
                level = self.level - 1
                self._set(level, self.labels[level], start, utt_id, [], '来电人连续两句语气平和')
        self.last_caller_end = max(end, self.last_caller_end or 0.0)

        # 主管预警：和档位无关
        for h in warned:
            if h.entry.id in self.alerted:
                continue
            self.alerted.add(h.entry.id)
            out['alerts'].append({'id': h.entry.id, 'label': h.entry.label, 'words': h.words, 'urgent': h.entry.id in self.rules.urgent,
                                  'note': h.entry.note, 'utt_id': utt_id, 't': round(start, 1), 'text': text})
        if self.level == 3 and before[0] != 3 and 'E03' not in self.alerted:
            self.alerted.add('E03')
            out['alerts'].append({'id': 'E03', 'label': '来电人情绪强烈', 'words': '、'.join(e['words'] for e in evidence), 'urgent': False,
                                  'note': '第一次升到“情绪强烈”', 'utt_id': utt_id, 't': round(start, 1), 'text': text})
        self.alerts += out['alerts']
        out['changed'] = (self.level, self.label) != before
        out['state'] = self.state()
        return out

    def _set(self, level: int, label: str, t: float, utt_id: str, evidence: list[dict], note: str):
        direction = 'up' if self.level is None or level > self.level else 'down'
        self.level, self.label, self.anchor, self.calm = level, label, t, []
        self.peak = max(self.peak, level)
        self.timeline.append({'t': round(t, 1), 'level': level, 'label': label, 'dir': direction, 'utt_id': utt_id,
                              'evidence': evidence, **({'note': note} if note else {})})

    # ---- 旁证 ----
    def _fast(self, text: str, start: float, end: float) -> bool:
        """这句话是不是比来电人自己平时快得多。只当旁证。"""
        chars, seconds = han_count(text), end - start
        if chars < 6 or seconds < 1.2:
            return False
        rate = chars / seconds
        base = list(self._rates)
        self._rates.append((rate, seconds))
        if len(base) < 3 or sum(s for _, s in base) < 8:
            return False
        usual = statistics.median(r for r, _ in base)
        return rate >= 4.5 and rate >= 1.4 * usual

    def _repeated(self, text: str, t: float) -> bool:
        """90 秒里同一个问题问了第三遍，而且每两遍之间坐席都答过话。同一组只报一次。"""
        core = strip_fillers(text)
        if han_count(core) < 4 or not any(k in text for k in ('吗', '呢', '什么', '多少', '怎么', '几', '哪', '能不能', '是不是', '?', '？')):
            return False
        self._questions = [q for q in self._questions if t - q['t'] <= REPEAT_WINDOW]
        same = [q for q in self._questions if q['answered'] and coverage(core, q['core']) >= 0.8 and coverage(q['core'], core) >= 0.8]
        fired = any(q.get('fired') for q in same)
        self._questions.append({'t': t, 'core': core, 'answered': False, 'fired': len(same) >= 2 or fired})
        return len(same) >= 2 and not fired


def replay(rules: Rules, utts: list[dict]) -> EmotionTracker:
    """把一通已经结束的电话按开口时间重新过一遍（给以前的通话补情绪记录、挂断后核对用）。"""
    tracker = EmotionTracker(rules)
    for u in sorted(utts, key=lambda u: (u.get('t_start') if u.get('t_start') is not None else (u.get('t_final') or 0), u.get('idx', 0))):
        tracker.feed({'utt_id': u['utt_id'], 'role': u.get('role', ''), 'text': u.get('text', ''), 'start': u.get('t_start'), 'end': u.get('t_end'),
                      't_final': u.get('t_final')})
    return tracker
