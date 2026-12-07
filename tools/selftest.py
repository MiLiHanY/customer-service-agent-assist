"""自测：起中枢和坐席代理，回放样本，核对侧边栏收到的消息、数据库和管理接口。

用法：python tools/selftest.py [倍速，默认 8] [样本名，默认自带的两通都跑]
不联网：模型用 samples 里写好的应答。只在一个临时的数据目录里折腾，不碰正式的 data 目录。
结果打印在屏幕上，全部通过时退出码为 0。后面几项检查是照着自带的两通虚构样例写的，换了自己的样例要跟着改。
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _bootstrap  # noqa: E402

_bootstrap.prepare()
import httpx  # noqa: E402
import websockets  # noqa: E402

SPEED = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0
ONLY = sys.argv[2:] or ['通话1', '通话2']
PORT = 18787
failures: list[str] = []


def check(ok: bool, what: str):
    print(('  通过  ' if ok else '  失败  ') + what)
    if not ok:
        failures.append(what)


async def replay_one(ws, name: str) -> dict:
    await ws.send(json.dumps({'type': 'dev_start_replay', 'name': name, 'speed': SPEED}))
    got = {'partial': 0, 'final': 0, 'candidates': [], 'confirm': [], 'related': [], 'quotes': {}, 'card': None, 'postcall': None, 'call_id': None, 'notice': []}
    deadline = time.monotonic() + 400 / SPEED + 60
    while time.monotonic() < deadline:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=deadline - time.monotonic()))
        kind = m.get('type')
        if kind == 'call_start':
            got['call_id'] = m['call_id']
        elif kind in ('partial', 'final'):
            got[kind] += 1
        elif kind == 'candidates':
            got['related' if m.get('related') else 'candidates'].append([i['id'] for i in m['items']])
        elif kind == 'confirm':
            got['confirm'].append([i['id'] for i in m['items']])
            got['quotes'].update({i['id']: i.get('quote', '') for i in m['items']})
        elif kind == 'card':
            got['card'] = m['card']
        elif kind == 'notice':
            got['notice'].append(m['text'])
        elif kind == 'postcall':
            got['postcall'] = m
            break
    return got


async def main():
    tmp = Path(tempfile.mkdtemp(prefix='assist-selftest-'))
    work = tmp / 'app'
    work.mkdir(parents=True)
    for item in ('hub', 'seat', 'web', 'samples', 'rules', '_bootstrap.py', 'run_hub.py', 'run_seat.py', 'config.toml'):
        src = ROOT / item
        if src.is_dir():
            shutil.copytree(src, work / item, ignore=shutil.ignore_patterns('__pycache__'))
        else:
            shutil.copy(src, work / item)
    cfg = (work / 'config.toml').read_text(encoding='utf-8').replace('port = 8787', f'port = {PORT}').replace('127.0.0.1:8787', f'127.0.0.1:{PORT}')
    # 自测不联网：实时和挂断后的模型都用录制回放，挂断后的整段识别不做
    # 不管 config.toml 里现在配的是哪个模型，都改成录制回放；实时那一步也改回“带整份话术”，这样不会去连向量接口。线路不连。
    import re
    cfg, n1 = re.subn(r'(\[realtime\][^\[]*?\nprovider = )"[^"]*"', r'\1"recorded"', cfg, count=1, flags=re.S)
    cfg, n2 = re.subn(r'(\[postcall\][^\[]*?\nprovider = )"[^"]*"', r'\1"recorded"', cfg, count=1, flags=re.S)
    cfg, n3 = re.subn(r'(\[postcall_asr\][^\[]*?\nprovider = )"[^"]*"', r'\1"none"', cfg, count=1, flags=re.S)
    cfg = re.sub(r'\ncontext = "[^"]*"', '\ncontext = "full_script"', cfg, count=1)
    cfg = re.sub(r'(\[line\][^\[]*?\nenabled = )true', r'\1false', cfg, count=1, flags=re.S)
    assert n1 == n2 == n3 == 1, '自测脚本没能把模型改成录制回放，config.toml 的写法变了'
    (work / 'config.toml').write_text(cfg, encoding='utf-8')
    env = {**os.environ, 'PYTHONUTF8': '1', 'ASSIST_NO_BROWSER': '1'}
    procs = [subprocess.Popen([sys.executable, str(work / script)], cwd=work, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
             for script in ('run_hub.py', 'run_seat.py')]
    base = f'http://127.0.0.1:{PORT}'
    try:
        async with httpx.AsyncClient(base_url=base, timeout=10) as http:
            for _ in range(60):
                try:
                    status = (await http.get('/api/status')).json()
                    if status['seats']:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
            else:
                raise SystemExit('中枢或坐席代理 30 秒内没有起来，看临时目录里的日志：' + str(work / 'data' / 'logs'))
            print(f'中枢 {status["version"]}，话术版本 {status["script"]["version"]}（现行 {status["script"]["active"]} 段），'
                  f'实时模型 {status["providers"]["realtime"]["name"]}，挂断后模型 {status["providers"]["postcall"]["name"]}，回放 {SPEED:g} 倍速')
            # 现行段落 = samples/段落.json 里的文字段落 + 话术增补里当作话术的图片
            seed = len(json.loads((work / 'samples' / '段落.json').read_text(encoding='utf-8-sig')))
            check(status['script']['active'] >= seed > 0, f"话术载入 {seed} 段文字（连图片共 {status['script']['active']} 段）")
            check((await http.get('/api/calls')).status_code == 401, '没登录时管理接口拒绝访问')
            check((await http.post('/api/login', json={'password': 'wrong'})).status_code == 403, '错误密码登录不了')
            import tomllib
            password = tomllib.loads((work / 'keys.toml').read_text(encoding='utf-8'))['admin_password']
            check((await http.post('/api/login', json={'password': password})).status_code == 200, '正确密码能登录')

            async with websockets.connect(f'ws://127.0.0.1:{PORT}/ws/seat-ui?seat=A-01') as ws:
                hello = json.loads(await ws.recv())
                check(hello['type'] == 'hello' and hello['agent_online'], '侧边栏连上中枢，坐席代理在线')
                await ws.send(json.dumps({'type': 'search', 'q': '优待票'}))
                found = json.loads(await ws.recv())
                check(found['type'] == 'search_result' and any('优待票' in i['text'] for i in found['items']), '手动搜索“优待票”能找到段落')
                for name in ONLY:
                    print(f'\n回放 {name} …')
                    got = await replay_one(ws, name)
                    sample = json.loads((work / 'samples' / f'{name}.json').read_text(encoding='utf-8'))
                    check(got['final'] == len(sample['sentences']), f'{name}：定稿 {got["final"]} 句，和样本的 {len(sample["sentences"])} 句一致')
                    check(got['partial'] > 0, f'{name}：收到边说边出的字 {got["partial"]} 次')
                    check(got['postcall'] is not None, f'{name}：挂断后处理完成')
                    print(f'        第一级候选 {got["candidates"]}\n        第二级确认 {got["confirm"]}\n        诉求卡 {json.dumps(got["card"], ensure_ascii=False)}')
                    await asyncio.sleep(1.0)        # 等录音上传
                    detail = (await http.get(f'/api/calls/{got["call_id"]}')).json()
                    call = detail['call']
                    check(call['status'] == 'processed' and len(detail['utterances']) == got['final'], f'{name}：数据库里状态为已处理，句子数一致')
                    if any((work / 'samples' / f'{name}{ext}').exists() for ext in ('.wav', '.mp3')):      # 自带的样例只有文字，没有录音
                        check(bool(call.get('recording')) and (await http.get(f'/api/calls/{got["call_id"]}/recording')).status_code == 200, f'{name}：录音已上传并能取回')
                    else:
                        check(not call.get('recording'), f'{name}：这通样例没有配录音，通话记录里也没有录音')
                    kinds = {}
                    for e in detail['events']:
                        kinds[e['kind']] = kinds.get(e['kind'], 0) + 1
                    print(f'        事件 {kinds}')
                    print('        模型确认出现在来电人说完后几秒', [e['payload'].get('after_speech') for e in detail['events'] if e['kind'] == 'confirm'])
                    print(f'        复核项 {[r["title"] for r in detail["reviews"]]}')
                    sc = detail.get('score') or {}
                    rows = {r['id']: r['status'] for r in sc.get('rows') or []}
                    print(f"        评分 {sc.get('state')}：已评 {sc.get('got')}/{sc.get('of')}，待确认 {sc.get('pending')} 项，资料不足 {sc.get('missing')} 项；各项 {rows}")
                    check(len(rows) == 8 and sc.get('state') in ('open', 'settled'), f'{name}：挂断后出了八项评分')
                    check(all(rows.get(q) == 'na' for q in ('Q04', 'Q05', 'Q08')) and sc.get('counted') is False, f'{name}：回放的录音，应答及时、不抢话、等待服务不适用，不计入成绩')
                    emo = call.get('emotion') or {}
                    print(f"        来电人情绪：最高 {emo.get('peak')}，变化 {[(x['t'], x['label']) for x in emo.get('timeline') or []]}")
                    check(isinstance(emo.get('timeline'), list), f'{name}：有来电人情绪记录')
                    # ---- 下面是照着自带的两通虚构样例写的 ----
                    if name == '通话1':
                        confirmed = [i for ids in got['confirm'] for i in ids]
                        check(confirmed == [1, 6, 12], f'{name}：模型确认了开放时间、游船收费、萤火虫馆收费三段（{confirmed}）')
                        check('60 元' in got['quotes'].get(6, ''), f"{name}：卡片上标出了核对过的原话（“{got['quotes'].get(6, '')}”）")
                        check([13] in got['related'] and 13 not in confirmed and kinds.get('unverified') == 1,
                              f'{name}：“灯光秀”那一句，样例应答抄的原话不在话术里，只当相关、没有算确认')
                        check(any(c.get('结论') == '与话术冲突' for c in (call.get('summary') or {}).get('话术核对') or []), f'{name}：挂断后的话术核对指出了押金说错')
                    if name == '通话2':
                        check((emo.get('peak') or 0) >= 2, f"{name}：来电人情绪升到了“表达不满”或更高（最高 {emo.get('peak')} 档）")
                        check(any(r['kind'] == 'alert' and '投诉' in r['title'] for r in detail['reviews']), f'{name}：来电人说要投诉，进了主管预警')
                        check(any('全额退款' in json.dumps(r, ensure_ascii=False) for r in detail['reviews'] if r['kind'] == 'score'),
                              f'{name}：坐席说“保证给您全额退款”，按禁语词表提请主管确认')
                        check(len(detail.get('tickets') or []) == 1, f'{name}：投诉类来电自动留了一张工单草稿')
            calls = (await http.get('/api/calls')).json()['calls']
            check(len(calls) == len(ONLY), f'通话列表里有 {len(calls)} 通')
            reviews = (await http.get('/api/reviews?status=open')).json()['reviews']
            if reviews:
                rid = reviews[0]['id']
                check((await http.post(f'/api/reviews/{rid}', json={'status': 'confirmed'})).json().get('ok') is True, '复核项可以确认')
            ov = (await http.get('/api/overview')).json()
            check(ov.get('calls') == len(ONLY) and isinstance(ov.get('seats'), list) and 'alerts' in ov, f"管理页首页的概览能取到（今天 {ov.get('calls')} 通，规则：{ov.get('rules_version')}）")
            st = (await http.get('/api/seat/score?seat=A-01')).json()
            check(isinstance(st.get('today'), dict), f"坐席能看到今天的汇总：{st.get('today')}")
            check(len((await http.get('/api/script')).json()['passages']) == seed, f'话术接口返回 {seed} 段')
            # 话术更新：这里只看上传的入口在不在、不是 Word 文档的会不会被挡回去；真的上传和发布要在管理页上做
            wrong = await http.post('/api/script/upload', params={'name': '不是文档.docx'}, content=b'not a docx')
            check(wrong.status_code == 400 and 'docx' in wrong.json().get('error', '') and (await http.get('/api/script')).json().get('pending') is None, '话术更新：不是 Word 文档的会被挡回去')
            # 日报周报：自测回放的都不是真电话，应该一通都不进统计，只记在“没有计入”里
            rep = (await http.get('/api/report')).json()
            check(rep.get('total', {}).get('calls') == 0 and rep['skipped']['replay'] == len(ONLY) and len(rep['days']) == 1, f"日报：回放的 {len(ONLY)} 通没有进统计")
            out = await http.get('/api/report.csv', params={'which': 'days'})
            check(out.status_code == 200 and out.content[:3] == b'\xef\xbb\xbf' and '合计' in out.content.decode('utf-8-sig'), '日报：能导出按天汇总')
            # 工单留底：拿刚才回放的一通手工建一张，改内容、转状态，再取回来看
            first = (await http.get('/api/calls')).json()['calls'][-1]['id']
            made = (await http.post('/api/tickets/new', json={'call_id': first})).json()
            tid = (made.get('ticket') or {}).get('id')
            check(bool(tid) and made['ticket']['status'] == 'draft' and made['ticket']['call_id'] == first, '工单：能从一通电话手工建一张草稿')
            if tid:
                saved = (await http.post(f'/api/tickets/{tid}/update', json={'note': '自测', 'fields': {'自测': '是'}, 'status': 'open'})).json()
                back = (await http.get(f'/api/tickets/{tid}')).json()['ticket']
                check(saved.get('ok') and back['status'] == 'open' and back['fields'] == {'自测': '是'} and len(back['history']) == 2, '工单：改内容、转待处理，留了痕')
                check(tid in [t['id'] for t in (await http.get(f'/api/calls/{first}')).json()['tickets']], '工单：通话详情里能找到这张工单')
            for page in ('/seat', '/admin', '/static/common.css'):
                check((await http.get(page)).status_code == 200, f'页面 {page} 能打开')
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        logs = work / 'data' / 'logs'
        errors = [line for f in logs.glob('*.log') for line in f.read_text(encoding='utf-8').splitlines() if ' ERROR ' in line or 'Traceback' in line] if logs.exists() else []
        check(not errors, '中枢和坐席代理的日志里没有报错' + (f'（{errors[:3]}）' if errors else ''))
        if failures:
            print(f'\n临时目录保留在 {tmp}，可以看里面的日志')
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print('\n' + ('全部通过' if not failures else f'有 {len(failures)} 项失败：' + '；'.join(failures)))
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    asyncio.run(main())
