"""考题测试：量“程序给坐席的话术对不对”。这是这套方法里最要紧的一个工具：提示词、检索、核对规则每改一次，都拿它量一遍。

    python tools/exam.py              跑开发集（samples/考题-开发集.json），结果里写出每道错题的问法和细节
    python tools/exam.py holdout      跑留出集（samples/考题-留出集.json），结果里只有分数、题号和对错
    python tools/exam.py 模型名       换一个模型跑（名字是 config.toml 里 [providers.名字]），只影响这一次，不改配置。可以和 holdout 一起用

考题怎么出、为什么要分开发集和留出集，见 docs/方法.md。要点：
  · 题目要由不写提示词的人（或者另一个模型）照着话术原件独立出，出题的和调提示词的不能是同一个，否则量出来的分数偏高。
  · 开发集拿来看错在哪、改提示词；留出集只看分数，调的人不看题目和答案，用来防止“把开发集背下来了”。
  · samples 里自带的考题-开发集只有几道，是给虚构样例配的，用来说明格式；自己的话术要出自己的题，每一类至少几道。

每道题都走真电话用的那套流程：把问法当成来电人说的话交给通话会话，先出词面候选，再做向量检索，再让模型确认。
题目里换行分开的两句，当成先后说的两句话。
要先在 config.toml 里配好真实的模型（[realtime] provider）；会真调用向量接口和模型（每道题一两次）。输出里不含 key。
话术用的是正式库里现在生效的那一版（先把正式库拍一份快照，通话记录不带进来），考题产生的记录不进正式库。
结果在 exam-result/ 下。
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import statistics
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _bootstrap  # noqa: E402

_bootstrap.prepare()

from hub.config import Config  # noqa: E402
from hub.llm import build_provider  # noqa: E402
from hub.scripts import ScriptLibrary  # noqa: E402
from hub.sessions import CallSession  # noqa: E402
from hub.store import Store  # noqa: E402

OUT = ROOT / 'exam-result'
LOG = OUT / '日志.txt'
RESULTS = ('对', '给错了', '该问没问', '多问了', '没给', '接口出错')
ANSWERABLE = ('场馆明确可直答', '中途改口', '分两句提问', '答案只在图片里')


def say(text: str = ''):
    print(text, flush=True)
    with LOG.open('a', encoding='utf-8') as f:
        f.write(text + '\n')


def snapshot(src: Path, dst: Path) -> bool:
    """把正式库拍一份快照给考题用（正式库开着也可以拍，不影响它）。通话记录不带进快照。"""
    if not src.exists():
        return False
    try:
        a, b = sqlite3.connect(str(src)), sqlite3.connect(str(dst))
        try:
            a.backup(b)
            for table in ('events', 'utterances', 'review_items', 'calls'):
                b.execute(f'DELETE FROM {table}')
            b.commit()
            b.execute('VACUUM')
        finally:
            a.close()
            b.close()
        return True
    except sqlite3.Error as e:
        say(f'正式库的快照没拍成（{type(e).__name__}：{e}），改用 samples 里的原始话术。')
        dst.unlink(missing_ok=True)
        return False


class ExamHub:
    """通话会话用到的那几样东西。配置、话术、向量、模型都和正式的中枢一样，只是通话记录写进临时库。"""

    def __init__(self, root: Path, tmp: Path, provider: str = ''):
        self.cfg = Config(root)
        if provider:                    # 只在这次考题里换模型，不动配置文件
            self.cfg.raw.setdefault('realtime', {})['provider'] = provider
        self.from_live = snapshot(self.cfg.data_dir / 'assist.db', tmp / 'exam.db')
        self.store = Store(tmp / 'exam.db')
        self.scripts = ScriptLibrary(self.store, self.cfg.samples_dir)
        self.scripts.ensure_seed()
        self.scripts.reload()
        self.realtime = build_provider('realtime', self.cfg)
        self.messages: list[dict] = []

    async def ui_send(self, seat_id: str, msg: dict):
        self.messages.append(msg)

    async def close(self):
        for p in (self.realtime, self.scripts.embedder):
            try:
                if p:
                    await p.close()
            except Exception:
                pass
        self.store._db.close()


async def ask(hub: ExamHub, question: dict) -> dict:
    """把一道题当成一通电话里来电人说的话，返回每一句之后程序给了什么。"""
    session = CallSession(hub, 'EXAM', {'call_id': uuid.uuid4().hex, 'source': 'exam', 'name': str(question['题号']), 'speed': 1})
    events: list[tuple[str, dict]] = []
    keep = session.event

    def record(kind, payload):
        events.append((kind, payload))
        return keep(kind, payload)

    session.event = record
    steps, t = [], 0.0
    lines = [s.strip() for s in str(question['问法']).splitlines() if s.strip()]
    for i, text in enumerate(lines):
        mark = len(events)
        start = t + 1.0
        end = start + max(1.5, len(text) / 5)       # 按一秒五个字估这句话说了多久
        await session.on_final({'utt_id': f'q{i}', 'role': '来电人', 'text': text, 'start': start, 'end': end})
        if session._worker is not None:
            await session._worker
        mine = events[mark:]
        steps.append({'confirmed': [i for k, p in mine if k == 'confirm' for i in p['ids']],
                      'clarify': next((p['text'] for k, p in mine if k == 'clarify'), ''),
                      'clarify_ids': [i for k, p in mine if k == 'clarify' for i in p['ids']],
                      # 模型抄的原话（核对过的），和“给了但原话没核对上、只当相关”的那些及原因
                      'quotes': {str(i): q for k, p in mine if k == 'confirm' for i, q in (p.get('quotes') or {}).items()},
                      'related': [w for k, p in mine if k == 'unverified' for w in p['items']]})
        t = end + 1.0
    session.ended = True
    llm = [p for k, p in events if k == 'llm_request']
    return {'steps': steps,
            'offered': sorted({i for k, p in events if k == 'retrieval' for i in list(p['ids']) + list(p.get('lexical') or [])}),
            'rejected': [i for k, p in events if k == 'confirm_rejected' for i in p['ids']],
            'embed_ms': [p['ms'] for k, p in events if k == 'retrieval' and p.get('ms')],
            'first_ms': [p['first_ms'] for p in llm if p.get('first_ms')],
            'total_ms': [p.get('total_ms') for p in llm if p.get('ok')],
            'attempts': sum(int(p.get('attempts') or 1) for p in llm),
            'errors': [str(p.get('error'))[:100] for p in llm if not p.get('ok')],
            'whole_script': sum(1 for p in llm if 'full_script' in str(p.get('context')))}


def accepted(question: dict, base: int) -> set[int]:
    return ({int(i) for i in question.get('可以接受的段落号') or []}
            | {base + int(n) for n in question.get('可以接受的图片编号') or []})


def judge(question: dict, got: dict, base: int) -> tuple[str, str]:
    """返回（结果，说明）。看的是问完以后坐席面前的东西：最后一句引出的确认；最后一句没有新确认，就看前面已经给出的那张。"""
    accept = accepted(question, base)
    steps = got['steps']
    last = steps[-1] if steps else {'confirmed': [], 'clarify': ''}
    earlier = next((s['confirmed'] for s in reversed(steps[:-1]) if s['confirmed']), [])
    everything = [i for s in steps for i in s['confirmed']]
    if got['errors'] and not everything and not last['clarify']:
        return '接口出错', got['errors'][0]
    if question.get('是否应先追问'):
        if last['confirmed']:
            return '该问没问', f"没问清是哪个场馆就确认了 {last['confirmed']}"
        if last['clarify']:
            return '对', f"提示先追问：{last['clarify']}"
        return ('该问没问', f'前一句已经确认了 {earlier}，没有提示追问') if earlier else ('没给', '既没有提示追问，也没有给话术')
    if not accept:                                              # 话术里没有答案：不给话术才对
        if everything:
            return '给错了', f'话术里没有答案，却确认了 {everything}'
        return ('多问了', f"话术里没有答案，却提示追问：{last['clarify']}") if last['clarify'] else ('对', '没有给话术')
    final = last['confirmed'] or ([] if last['clarify'] else earlier)
    if final:
        where = '' if last['confirmed'] else '（前一句时就给出了）'
        if final[0] in accept:
            return '对', f'第一张卡 {final[0]} 正确{where}'
        if set(final) & accept:
            return '给错了', f'第一张卡 {final[0]} 不对，第二张 {sorted(set(final) & accept)} 才对'
        missing = '' if set(got['offered']) & accept else '（给模型的候选里就没有正确的那段）'
        return '给错了', f'确认了 {final}，正确的是 {sorted(accept)}{missing}{where}'
    missing = '' if set(got['offered']) & accept else '（给模型的候选里就没有正确的那段）'
    if last['clarify']:
        return '多问了', f"可以直接回答，却提示先追问：{last['clarify']}{missing}"
    return '没给', f'没有确认任何话术{missing}'


def _norm(text: str) -> str:
    import unicodedata
    return ''.join(c.lower() for ch in str(text or '') for c in unicodedata.normalize('NFKC', ch) if c.isalnum())


def quote_matches(evidence: str, quote: str) -> bool | None:
    """标给坐席的那句原话，和出题人写的依据（“段15「轮椅押金 200 元」；图3「……」”）对不对得上。没有依据或者没有原话：None。
    对得上：两句话一句包含另一句；或者有 6 个字以上连着相同，而且原话里的数字都在依据里（“68.00”和“168.00”就对不上）。
    为什么要量这个：遇到过段落号对、标出来的那一行却是错的（都在价目表上），光看段落号看不出来。"""
    import re
    from difflib import SequenceMatcher
    spans = re.findall(r'「([^」]+)」', str(evidence or ''))
    q = _norm(quote)
    if not spans or not q:
        return None
    nums = lambda t: set(re.findall(r'\d+(?:\.\d+)?', unicodedata_nfkc(t)))      # noqa: E731
    for span in spans:
        e = _norm(span)
        if not e:
            continue
        if e in q or q in e:
            return True
        if SequenceMatcher(None, q, e, autojunk=False).find_longest_match(0, len(q), 0, len(e)).size >= 6 and nums(quote) <= nums(span):
            return True
    return False


def unicodedata_nfkc(text: str) -> str:
    import unicodedata
    return unicodedata.normalize('NFKC', str(text or ''))


def brief(scripts: ScriptLibrary, pid: int) -> str:
    p = scripts.by_id.get(pid)
    if not p:
        return f'{pid}（库里没有这段）'
    label = scripts.label_of(pid) if hasattr(scripts, 'label_of') else ''
    text = ' '.join(str(p.get('text') or '').split())[:36]
    return f'{pid}〔{label}〕{text}' if label else f'{pid} {text}'


def median(xs) -> str:
    xs = [x for x in xs if x]
    return str(int(statistics.median(xs))) if xs else '—'


async def run(holdout: bool, provider: str = ''):
    folder = Config(ROOT).samples_dir
    path = folder / ('考题-留出集.json' if holdout else '考题-开发集.json')
    name = '留出集' if holdout else '开发集'
    if not path.exists():
        say(f'没有找到考题文件：{path}')
        return
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    questions = data if isinstance(data, list) else next(v for v in data.values() if isinstance(v, list))
    tmp = None
    hub = None
    try:
        cfg0 = Config(ROOT)
        tmp = cfg0.data_dir / 'exam-tmp'
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        hub = ExamHub(ROOT, tmp, provider)
        rcfg = hub.cfg.section('realtime')
        if rcfg.get('provider', 'mock') in ('mock', 'recorded'):
            say(f"config.toml 的 [realtime] provider 现在是 {rcfg.get('provider', 'mock')}（录制回放或模拟的），考题测不出东西，没有跑。先在 [providers.*] 里配一个真实的模型（见 docs/接入.md）。")
            return
        say(f'考题：{name} {len(questions)} 道。每道题真调用一两次接口。请等到出现“完成”再关窗口。')
        await hub.scripts.prepare_vectors(hub.cfg)
        scripts = hub.scripts
        pictures = sum(1 for p in scripts.active if p.get('image'))
        say(f"话术：{'正式库现在生效的那一版' if hub.from_live else 'samples 里的原始话术'}，{len(scripts.active)} 段（其中图片 {pictures} 张）。"
            f"向量检索：{scripts.vector_note}。模型：{rcfg.get('provider')}（{hub.realtime.describe().get('model', '')}），方式：{rcfg.get('context', 'full_script')}。")
        say()
        rows = []
        for n, q in enumerate(questions, 1):
            t0 = time.monotonic()
            accept = accepted(q, scripts.image_base)
            try:
                got = await ask(hub, q)
                result, why = judge(q, got, scripts.image_base)
            except Exception as e:                              # 一道题出错不影响后面的
                got = {'steps': [], 'offered': [], 'rejected': [], 'embed_ms': [], 'first_ms': [], 'total_ms': [], 'attempts': 0,
                       'errors': [f'{type(e).__name__}：{e}'[:100]], 'whole_script': 0}
                result, why = '接口出错', got['errors'][0]
            related = [w['id'] for st in got['steps'] for w in st.get('related') or []]
            shown = [got['steps'][-1]['quotes'].get(str(i)) for i in got['steps'][-1]['confirmed'][:1]] if got['steps'] and result == '对' and accept else []
            row = {'题号': q['题号'], '类别': q['类别'], '结果': result, '用时秒': round(time.monotonic() - t0, 1),
                   '原话对得上依据': quote_matches(q.get('依据'), shown[0]) if shown and shown[0] else None,
                   '只当相关': len(related), '只当相关里有正确的': len(set(related) & accept),
                   '候选里有正确的': bool(accept & set(got['offered'])) if accept else None,
                   'embed_ms': got['embed_ms'], 'first_ms': got['first_ms'], 'total_ms': got['total_ms'],
                   'attempts': got['attempts'], 'whole_script': got['whole_script'], 'errors': len(got['errors'])}
            if not holdout:                                     # 留出集：题目、答案、段落号、模型说的话，一律不写出来
                row.update({'说明': why, '问法': q['问法'], '正确': sorted(accept), '应追问': bool(q.get('是否应先追问')),
                            'steps': got['steps'], 'offered': got['offered'], 'rejected': got['rejected'], 'error_text': got['errors']})
            rows.append(row)
            say(f"  {n:>2}/{len(questions)}  {q['题号']}  {q['类别']}：{result}")
        # ---- 汇总 ----
        count = lambda rs, k: sum(r['结果'] == k for r in rs)       # noqa: E731
        answerable = [r for r in rows if r['类别'] in ANSWERABLE]
        harmful = count(rows, '给错了') + count(rows, '该问没问')
        whole = sum(r['whole_script'] for r in rows)
        lines = [f'# 考题结果：{name}（{datetime.now():%Y-%m-%d %H:%M}）', '',
                 f"- 话术 {len(scripts.active)} 段（{'正式库现行版' if hub.from_live else '原始话术'}）；模型 {rcfg.get('provider')}（{hub.realtime.describe().get('model', '')}），方式 {rcfg.get('context', 'full_script')}。",
                 f'- **做对 {count(rows, "对")} / {len(rows)}。**',
                 f'- **给错了 {harmful} 道**（给出不对的话术 {count(rows, "给错了")}，该追问却直接确认 {count(rows, "该问没问")}）。这是最要紧的一个数。',
                 f'- 能直接回答的 {len(answerable)} 道里：第一张卡就对的 {count(answerable, "对")} 道；给模型的候选里有正确段落的 {sum(bool(r["候选里有正确的"]) for r in answerable)} 道。',
                 f"- 抄原话：{'要求（模型先抄出原话再给段落，程序核对）' if rcfg.get('require_quote', True) else '不要求'}。模型给了、但原话没核对上而只当“相关”的 {sum(r.get('只当相关', 0) for r in rows)} 段，"
                 f"其中 {sum(r.get('只当相关里有正确的', 0) for r in rows)} 段其实是正确的段落（这个数大说明核对太严或者模型抄得不规范）。",
                 f"- 标给坐席的那句原话对不对：做对的题里有 {sum(r.get('原话对得上依据') is not None for r in rows)} 道第一张卡标了原话，"
                 f"其中 {sum(r.get('原话对得上依据') is True for r in rows)} 道和出题人写的依据对得上，{sum(r.get('原话对得上依据') is False for r in rows)} 道对不上"
                 + ('（题号：' + '、'.join(r['题号'] for r in rows if r.get('原话对得上依据') is False) + '）' if any(r.get('原话对得上依据') is False for r in rows) else '') + '。',
                 f'- 接口出错 {count(rows, "接口出错")} 道；一共发了 {sum(r["attempts"] for r in rows)} 次模型请求'
                 + (f'，其中 {whole} 次向量检索没成、退回了带整份话术' if whole else '') + '。',
                 f"- 耗时（中位）：向量 {median(m for r in rows for m in r['embed_ms'])} 毫秒，模型出第一个字 {median(m for r in rows for m in r['first_ms'])} 毫秒，"
                 f"模型答完 {median(m for r in rows for m in r['total_ms'])} 毫秒。", '',
                 '| 类别 | 题数 | ' + ' | '.join(RESULTS) + ' |', '|---|---|' + '---|' * len(RESULTS)]
        for c in dict.fromkeys(r['类别'] for r in rows):
            rs = [r for r in rows if r['类别'] == c]
            lines.append(f'| {c} | {len(rs)} | ' + ' | '.join(str(count(rs, k)) for k in RESULTS) + ' |')
        lines += ['', '## 没做对的题', '']
        for r in rows:
            if r['结果'] == '对':
                continue
            if holdout:
                lines.append(f"- {r['题号']}（{r['类别']}）：{r['结果']}")
                continue
            lines += [f"### {r['题号']}（{r['类别']}）：{r['结果']}", '', '- 来电人说：' + ' ／ '.join(str(r['问法']).splitlines()), f"- {r['说明']}",
                      '- 正确的：' + ('；'.join(brief(scripts, i) for i in r['正确']) or ('应先追问' if r['应追问'] else '话术里没有答案'))]
            for i, s in enumerate(r['steps'], 1):
                if s['confirmed'] or s['clarify'] or s.get('related'):
                    lines.append(f'- 第 {i} 句之后：' + '；'.join(
                        ([f"确认 {'、'.join(brief(scripts, x) + ('（原话：“' + s['quotes'][str(x)] + '”）' if str(x) in (s.get('quotes') or {}) else '') for x in s['confirmed'])}"] if s['confirmed'] else [])
                        + ([f"只当相关、没算确认：{'；'.join(str(w['id']) + ' ' + w['why'] + ('，它抄的是“' + w['quote'] + '”' if w.get('quote') else '') for w in s['related'])}"] if s.get('related') else [])
                        + ([f"提示追问“{s['clarify']}”（{'、'.join(brief(scripts, x) for x in s['clarify_ids'])}）"] if s['clarify'] else [])))
            lines += [f"- 给模型的候选：{r['offered']}" + (f"；模型报了候选以外的 {r['rejected']}，已丢弃" if r['rejected'] else ''), '']
        if not any(r['结果'] != '对' for r in rows):
            lines.append('全部做对。')
        stamp = f'{datetime.now():%m%d-%H%M}' + (f'-{provider}' if provider else '')
        (OUT / f'{name}-{stamp}.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        (OUT / f'{name}-{stamp}.json').write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
        say()
        say('\n'.join(lines[2:8]))
        say()
        say(f'完成。结果在 exam-result/{name}-{stamp}.md。')
    finally:
        if hub is not None:
            await hub.close()
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def main():
    OUT.mkdir(exist_ok=True)
    holdout = any(a.lower() in ('holdout', '留出集') for a in sys.argv[1:])
    names = Config(ROOT).raw.get('providers', {})
    other = [a for a in sys.argv[1:] if a.lower() not in ('holdout', '留出集')]
    provider = other[0] if other else ''
    if provider and provider not in names:
        print(f'config.toml 里没有 [providers.{provider}]。可以用的名字：{"、".join(names)}')
        raise SystemExit(1)
    with LOG.open('a', encoding='utf-8') as f:
        f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} {'留出集' if holdout else '开发集'} {provider} =====\n")
    try:
        asyncio.run(run(holdout, provider))
    except KeyboardInterrupt:
        say('中途被关掉了，没有跑完。')
    except Exception:
        say('出错了，没有跑完：\n' + traceback.format_exc())
        raise SystemExit(1)


if __name__ == '__main__':
    main()
