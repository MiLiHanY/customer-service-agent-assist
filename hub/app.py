"""中枢服务入口：网页、接口、坐席代理和侧边栏的长连接。"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import secrets
import time
import webbrowser
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import PROTOCOL, VERSION, kb, postcall, quality, report, scoring, tickets
from .config import Config
from .asr import build_file_asr
from .llm import build_provider
from .rules import Rules
from .scripts import STATE_NAMES, ScriptLibrary
from .sessions import CallSession
from .store import Store
from . import textutil
from .launcher import open_ui
from .textutil import mask_phone

log = logging.getLogger('hub')
COOKIE = 'assist_admin'
LOGIN_HOURS = 12


class Hub:
    def __init__(self, root: Path):
        self.root = root
        self.cfg = Config(root)
        textutil.MASK_SPOKEN = bool(self.cfg.section('privacy').get('mask_spoken_numbers', False))
        textutil.MASK_CALLER = bool(self.cfg.section('privacy').get('mask_caller_number', False))
        self.store = Store(self.cfg.data_dir / 'assist.db')
        self.scripts = ScriptLibrary(self.store, self.cfg.samples_dir)
        # 打分规则、禁语词表、情绪词表（rules\ 下）。读不了就不打分、不判情绪，别的照常
        self.rules = Rules((root / str(self.cfg.section('scoring').get('rules_dir', 'rules'))).resolve())
        self.realtime = build_provider('realtime', self.cfg)
        self.postcall = build_provider('postcall', self.cfg)
        self.file_asr = build_file_asr(self.cfg)         # 挂断后的整段识别；没配就是 None
        self.agents: dict[str, WebSocket] = {}
        self.agent_info: dict[str, dict] = {}
        self.line: dict[str, dict] = {}                # 每个坐席的线路状态（坐席代理报上来的，号码是完整的）
        self.uis: dict[str, set[WebSocket]] = {}
        self.sessions: dict[str, CallSession] = {}       # 进行中的通话，按 call_id
        self.redoing: set[str] = set()                   # 正在重做挂断后处理的通话
        self.pending_script: dict | None = None          # 上传了、等主管确认的那份话术对比（kb.py）
        kb.restore(self)
        self.current: dict[str, CallSession] = {}        # 每个坐席当前的通话
        self._tasks: set[asyncio.Task] = set()
        secret_file = self.cfg.data_dir / 'cookie.secret'
        if not secret_file.exists():
            secret_file.write_text(secrets.token_hex(32), encoding='utf-8')
        self._secret = secret_file.read_text(encoding='utf-8').strip().encode()

    def start(self):
        self.store.close_stale_calls()
        self.scripts.ensure_seed()
        self.scripts.reload()
        if self.cfg.section('realtime').get('context') == 'candidates':
            self.spawn(self.scripts.prepare_vectors(self.cfg))      # 在后台准备，不耽误启动
        try:
            quality.backfill(self)          # 以前的通话没有评分的，用本地已有的文字补上（不调用云端）
        except Exception:
            log.exception('给以前的通话补评分时出错')

    async def warm_up(self):
        """一通电话开始时，先把到模型和向量接口的连接建好。"""
        jobs = [p.warm() for p in (self.realtime,) if hasattr(p, 'warm')]
        if self.scripts.vectors is not None:
            jobs.append(self.scripts.vector_search('开放时间', 1))
        await asyncio.gather(*jobs, return_exceptions=True)

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- 发消息 ----
    async def ui_send(self, seat_id: str, msg: dict):
        for ws in list(self.uis.get(seat_id, ())):
            try:
                await ws.send_text(json.dumps(msg, ensure_ascii=False))
            except Exception:
                self.uis.get(seat_id, set()).discard(ws)

    async def agent_send(self, seat_id: str, msg: dict) -> bool:
        ws = self.agents.get(seat_id)
        if not ws:
            return False
        try:
            await ws.send_text(json.dumps(msg, ensure_ascii=False))
            return True
        except Exception:
            return False

    # ---- 登录 ----
    def make_cookie(self) -> str:
        expires = str(int(time.time()) + LOGIN_HOURS * 3600)
        return expires + '.' + hmac.new(self._secret, expires.encode(), hashlib.sha256).hexdigest()

    def cookie_ok(self, value: str | None) -> bool:
        try:
            expires, sig = (value or '').split('.', 1)
            good = hmac.new(self._secret, expires.encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, good) and int(expires) > time.time()
        except ValueError:
            return False

    def status(self) -> dict:
        v = self.scripts.version
        return {'version': VERSION, 'protocol': PROTOCOL,
                'script': {'version': v['id'] if v else None, 'label': v['label'] if v else '', 'active': len(self.scripts.active), 'news': kb.seat_news(self)},
                'providers': {'realtime': self.realtime.describe(), 'postcall': self.postcall.describe(),
                              'postcall_asr': self.file_asr.describe() if self.file_asr else {'name': 'none'}},
                'retrieval': self.cfg.section('retrieval').get('method', 'lexical'),
                'realtime_context': self.cfg.section('realtime').get('context', 'full_script'), 'vectors': self.scripts.vector_note,
                'seats': [{'id': s, 'agent_online': True, 'engine': self.agent_info.get(s, {}).get('engine', ''),
                           'in_call': s in self.current,
                           'emotion': self.current[s].emotion.state() if s in self.current and self.current[s].emotion else None} for s in self.agents],
                'rules': {'version': self.rules.version, 'items': len(self.rules.items), 'banned': len(self.rules.banned),
                          'emotion': len(self.rules.emotion) + len(self.rules.neutral), 'alerts': len(self.rules.alerts), 'problems': self.rules.problems,
                          'scoring': quality.enabled(self)},
                'samples': sorted(p.stem for p in self.cfg.samples_dir.glob('通话*.json')),
                'sample_audio': sorted(p.stem for p in self.cfg.samples_dir.glob('通话*.mp3')),      # 哪些样例配了录音（开发面板回放时放出来）
                # 开发面板里“识别”的选项。录制回放排第一（不联网，离线演示用它）；后面是使用方自己配的实时识别档位，
                # 选了它，回放就变成“把同名的 WAV 录音按真实速度送去识别”，和真电话走同一条路。
                'asr_profiles': [{'id': 'recorded', 'label': '录制回放（不联网，可调倍速）'}]
                                + sorted(({'id': k, 'label': v.get('label', k)} for k, v in
                                          (self.cfg.raw.get('asr_realtime', {}).get('profiles') or {}).items()),
                                         key=lambda p: p['id'] != str(self.cfg.section('line').get('asr_profile', '')))}


def create_app(root: Path) -> Starlette:
    hub = Hub(root)
    web = root / 'web'

    def admin_only(handler):
        async def wrapped(request: Request):
            if not hub.cookie_ok(request.cookies.get(COOKIE)):
                return JSONResponse({'error': '请先登录'}, status_code=401)
            return await handler(request)
        return wrapped

    # ---- 页面 ----
    async def index(request: Request):
        return RedirectResponse('/seat')

    async def seat_page(request: Request):
        return FileResponse(web / 'seat.html', headers={'Cache-Control': 'no-store'})

    async def admin_page(request: Request):
        return FileResponse(web / 'admin.html', headers={'Cache-Control': 'no-store'})

    # ---- 管理接口 ----
    async def login(request: Request):
        body = await request.json()
        password = hub.cfg.admin_password
        if not password or not hmac.compare_digest(str(body.get('password', '')).encode(), password.encode()):
            await asyncio.sleep(0.8)
            return JSONResponse({'error': '密码不对'}, status_code=403)
        resp = JSONResponse({'ok': True})
        resp.set_cookie(COOKIE, hub.make_cookie(), max_age=LOGIN_HOURS * 3600, httponly=True, samesite='lax')
        return resp

    async def logout(request: Request):
        resp = JSONResponse({'ok': True})
        resp.delete_cookie(COOKIE)
        return resp

    async def api_status(request: Request):
        return JSONResponse({**hub.status(), 'logged_in': hub.cookie_ok(request.cookies.get(COOKIE))})

    async def api_calls(request: Request):
        calls = hub.store.list_calls(int(request.query_params.get('limit', 100)))
        reviews = hub.store.scored_reviews([c['id'] for c in calls])
        for c in calls:         # 列表里每通只带一小条评分和情绪，底子不往外发
            c['score'] = scoring.brief(quality.card_of(hub, c, reviews[c['id']]))
            c['emotion'] = {k: (c.get('emotion') or {}).get(k) for k in ('peak', 'final', 'label')} if isinstance(c.get('emotion'), dict) else None
        return JSONResponse({'calls': calls})

    async def api_overview(request: Request):
        """首页：当天的均分和待办、按坐席一行、正在通话的坐席现在的情绪、还没处置的主管预警。"""
        alerts = hub.store.reviews(status='open', kind='alert', limit=50)
        live = [{'seat_id': s, 'call_id': x.id, 'name': x.name, 'source': x.source, 't': round(x.now()),
                 'emotion': x.emotion.state() if x.emotion else None} for s, x in hub.current.items() if not x.ended]
        open_score = len(hub.store.reviews(status='open', scored=True, limit=1000))
        return JSONResponse({**quality.overview(hub, request.query_params.get('day') or None), 'alerts': alerts, 'live': live, 'open_score': open_score,
                             'tickets': hub.store.ticket_counts()})

    async def api_call(request: Request):
        call = hub.store.get_call(request.path_params['call_id'])
        if not call:
            return JSONResponse({'error': '没有这通电话'}, status_code=404)
        events = hub.store.events(call['id'])
        ids = {i for e in events if e['kind'] in ('candidates', 'confirm', 'clarify') for i in (e['payload'].get('ids') or [])} | {w['id'] for e in events if e['kind'] == 'unverified' for w in e['payload'].get('items') or []}
        reviews = hub.store.reviews(call_id=call['id'], limit=500)
        score = quality.card_of(hub, call, [r for r in reviews if r.get('item')])
        call.pop('score', None)
        return JSONResponse({'call': call, 'utterances': hub.store.utterances(call['id']), 'events': events,
                             'reviews': reviews, 'score': score, 'tickets': [tickets.brief(t) for t in hub.store.tickets(call_id=call['id'])],
                             'passages': {str(i): c for i in ids if (c := hub.scripts.card_at(i, call.get('script_version')))},
                             'script_now': hub.scripts.version['id'] if hub.scripts.version else None})

    async def api_recording(request: Request):
        call = hub.store.get_call(request.path_params['call_id'])
        path = hub.cfg.data_dir / 'recordings' / (call or {}).get('recording', '') if call and call.get('recording') else None
        if not path or not path.exists():
            return JSONResponse({'error': '这通电话没有录音'}, status_code=404)
        return FileResponse(path)

    async def api_reviews(request: Request):
        return JSONResponse({'reviews': hub.store.reviews(status=request.query_params.get('status') or None)})

    async def api_review_decide(request: Request):
        """主管判一条。confirmed 属实（预警：已处置）/ dismissed 不属实（预警：误报）/ na 这通电话不适用 / open 撤回重判。
        和打分有关的，判完分数就按最新结果重算，并告诉那个坐席的侧边栏。"""
        body = await request.json()
        if body.get('status') not in ('confirmed', 'dismissed', 'na', 'open'):
            return JSONResponse({'error': 'status 只能是 confirmed、dismissed、na、open'}, status_code=400)
        review = hub.store.get_review(int(request.path_params['review_id']))
        if not review or (body['status'] == 'na' and not review.get('item')):
            return JSONResponse({'ok': False}, status_code=404 if not review else 400)
        ok = hub.store.decide_review(review['id'], body['status'], 'admin')
        if ok and review.get('item'):
            await quality.push_score(hub, review['call_id'])
        return JSONResponse({'ok': ok}, status_code=200 if ok else 404)

    async def api_call_drill(request: Request):
        """把一通电话标成演练或测试（不进坐席的成绩），或者改回来。"""
        call = hub.store.get_call(request.path_params['call_id'])
        if not call:
            return JSONResponse({'error': '没有这通电话'}, status_code=404)
        hub.store.update_call(call['id'], drill=1 if (await request.json()).get('drill') else 0)
        await quality.push_score(hub, call['id'])
        return JSONResponse({'ok': True})

    async def api_call_redo(request: Request):
        """重做挂断后处理（小结当时没做成、或者想重新核对一遍）。mode=score 只重算评分，不调用云端。"""
        call = hub.store.get_call(request.path_params['call_id'])
        if not call:
            return JSONResponse({'error': '没有这通电话'}, status_code=404)
        if call['id'] in hub.sessions or call.get('status') == 'live':
            return JSONResponse({'error': '这通电话还没挂断'}, status_code=409)
        if (await request.json()).get('mode') == 'score':
            quality.rescore(hub, call['id'])
            await quality.push_score(hub, call['id'])
            return JSONResponse({'ok': True, 'mode': 'score'})
        if call['id'] in hub.redoing:
            return JSONResponse({'error': '正在重做，稍等'}, status_code=409)
        hub.redoing.add(call['id'])

        async def job():
            try:
                await postcall.run(hub, postcall.StoredCall(call), redo=True)
            finally:
                hub.redoing.discard(call['id'])
        hub.spawn(job())
        return JSONResponse({'ok': True, 'mode': 'full'})

    # ---- 工单 ----
    async def api_tickets(request: Request):
        rows = hub.store.tickets(status=request.query_params.get('status') or None, call_id=request.query_params.get('call_id') or None)
        return JSONResponse({'tickets': rows, 'counts': hub.store.ticket_counts(), 'status_names': tickets.STATUS, 'kinds': tickets.KINDS})

    async def api_ticket_create(request: Request):
        """主管手工建一张。带 call_id：从那通电话的小结带入；不带：空白的。"""
        body = await request.json()
        t = tickets.create_manual(hub, str(body.get('call_id') or ''))
        return JSONResponse({'ok': True, 'ticket': t}) if t else JSONResponse({'error': '没有这通电话'}, status_code=404)

    async def api_ticket(request: Request):
        t = hub.store.get_ticket(int(request.path_params['ticket_id']))
        if not t:
            return JSONResponse({'error': '没有这张工单'}, status_code=404)
        call = hub.store.get_call(t['call_id']) if t.get('call_id') else None
        return JSONResponse({'ticket': t, 'status_names': tickets.STATUS, 'kinds': tickets.KINDS,
                             'call': {k: call.get(k) for k in ('id', 'seat_id', 'source', 'started_at', 'duration', 'caller', 'recording')} if call else None})

    async def api_ticket_update(request: Request):
        """改内容或者改状态。改完告诉那个坐席的侧边栏（它在显示这通电话的话，工单那一行跟着变）。"""
        t, error = tickets.update(hub, int(request.path_params['ticket_id']), await request.json())
        if error:
            return JSONResponse({'error': error}, status_code=404 if t is None and error == '没有这张工单' else 400)
        if t.get('call_id') and t.get('seat_id'):
            await hub.ui_send(t['seat_id'], {'type': 'ticket', 'call_id': t['call_id'], 'ticket': tickets.brief(t)})
        return JSONResponse({'ok': True, 'ticket': t})

    # ---- 日报、周报、导出 ----
    async def api_report(request: Request):
        span = report.parse_range(request.query_params.get('from'), request.query_params.get('to'))
        if isinstance(span, str):
            return JSONResponse({'error': span}, status_code=400)
        return JSONResponse(report.build(hub, *span))

    async def api_report_csv(request: Request):
        which = request.query_params.get('which') or 'days'
        span = report.parse_range(request.query_params.get('from'), request.query_params.get('to'))
        if isinstance(span, str) or which not in ('days', 'calls', 'tickets'):
            return JSONResponse({'error': span if isinstance(span, str) else 'which 只能是 days、calls、tickets'}, status_code=400)
        name = f"report-{which}-{span[0]}" + (f"_{span[1]}" if span[1] != span[0] else '') + '.csv'
        return Response(report.to_csv(report.build(hub, *span), which).encode('utf-8'), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})

    async def seat_score(request: Request):
        """坐席本人看的：某一通的评分（只含已确认的扣分），和今天的汇总。"""
        seat_id = request.query_params.get('seat') or str(hub.cfg.section('seat').get('seat_id', 'A-01'))
        call = hub.store.get_call(request.query_params.get('call_id', '')) if request.query_params.get('call_id') else None
        if call and call.get('seat_id') != seat_id:
            call = None
        return JSONResponse({'score': scoring.seat_view(quality.card_of(hub, call)) if call else None,
                             'today': quality.today(hub, seat_id) if quality.enabled(hub) else None})

    async def api_script(request: Request):
        v = hub.scripts.version
        rows = hub.store.passages(v['id']) if v else []
        return JSONResponse({'versions': hub.store.script_versions(), 'active_version': v, 'state_names': STATE_NAMES,
                             'passages': rows, 'fixed_phrases': hub.scripts.fixed_phrases,
                             'pending': kb.view(hub.pending_script), 'news': kb.news_of(hub, v['id']) if v else None,
                             'pictures': sum(1 for p in hub.scripts.active if p.get('image'))})

    # ---- 话术更新：上传 → 对比 → 主管确认 → 发布 ----
    async def api_script_upload(request: Request):
        """请求体就是 docx 文件本身，文件名放在 ?name= 里。"""
        data = await request.body()
        result, error = kb.start(hub, request.query_params.get('name') or '话术.docx', data)
        return JSONResponse({'ok': True, 'pending': result}) if result else JSONResponse({'error': error}, status_code=400)

    async def api_script_discard(request: Request):
        kb.discard(hub)
        return JSONResponse({'ok': True})

    async def api_script_publish(request: Request):
        body = await request.json()
        news, error = kb.publish(hub, str(body.get('id') or ''), body.get('decisions') or {}, str(body.get('label') or ''))
        if error:
            return JSONResponse({'error': error}, status_code=409 if '正在通话' in error else 400)
        if hub.cfg.section('realtime').get('context') == 'candidates':
            hub.spawn(hub.scripts.prepare_vectors(hub.cfg))          # 改过的、新增的段落要重新算向量（有缓存，只算变了的）
        tell = {'type': 'script_update', 'script': hub.status()['script']}
        for seat_id in list(hub.uis):                               # 告诉每个开着的侧边栏：话术更新了，改了哪几处
            await hub.ui_send(seat_id, tell)
        return JSONResponse({'ok': True, 'news': news})

    async def script_image(request: Request):
        """话术原件里的图。卡片上的“看原图”用。只按图号取，文件名来自话术增补，不接受路径。"""
        try:
            pic = hub.scripts.pictures.get(int(request.path_params['n']))
        except ValueError:
            pic = None
        folder = (hub.root / str(hub.cfg.section('scripts').get('image_dir', 'samples/原图'))).resolve()
        path = folder / Path(pic['文件']).name if pic else None
        if not path or not path.is_file():
            return Response('没有这张图', status_code=404)
        return FileResponse(path, headers={'Cache-Control': 'max-age=3600'})

    async def api_search(request: Request):
        return JSONResponse({'items': hub.scripts.find(request.query_params.get('q', ''), 20)})

    # ---- 坐席代理上传录音 ----
    async def agent_recording(request: Request):
        if not hmac.compare_digest(request.query_params.get('token', '').encode(), hub.cfg.seat_token.encode()):
            return JSONResponse({'error': '口令不对'}, status_code=403)
        call_id = request.query_params.get('call_id', '')
        call = hub.store.get_call(call_id)
        if not call:
            return JSONResponse({'error': '没有这通电话'}, status_code=404)
        ext = {'audio/mpeg': '.mp3', 'audio/wav': '.wav', 'audio/ogg': '.ogg', 'audio/flac': '.flac'}.get(request.headers.get('content-type', ''), '.bin')
        name = f"{call['created_at'][:10]}_{call_id}{ext}"
        data = await request.body()
        (hub.cfg.data_dir / 'recordings' / name).write_bytes(data)
        hub.store.update_call(call_id, recording=name)
        hub.store.add_event(call_id, call.get('duration') or 0, 'recording_uploaded', {'bytes': len(data), 'file': name})
        return JSONResponse({'ok': True, 'bytes': len(data)})

    # ---- 开发用：回放样本的声音 ----
    async def dev_audio(request: Request):
        path = hub.cfg.samples_dir / (Path(request.path_params['name']).stem + '.mp3')
        return FileResponse(path) if path.exists() else JSONResponse({'error': '没有这个样本'}, status_code=404)

    # ---- 长连接：坐席代理 ----
    async def ws_agent(ws: WebSocket):
        seat_id = ws.query_params.get('seat', '')
        if not seat_id or not hmac.compare_digest(ws.query_params.get('token', '').encode(), hub.cfg.seat_token.encode()):
            await ws.close(code=4403)
            return
        await ws.accept()
        old = hub.agents.get(seat_id)
        hub.agents[seat_id] = ws
        if old:
            with contextlib.suppress(Exception):
                await old.close(code=4000)
        log.info('坐席代理已连接：%s', seat_id)
        await hub.ui_send(seat_id, {'type': 'agent', 'online': True})
        try:
            while True:
                m = json.loads(await ws.receive_text())
                kind = m.get('type')
                if kind == 'hello':
                    hub.agent_info[seat_id] = {'engine': m.get('engine', ''), 'agent_version': m.get('agent_version', '')}
                    hub.store.touch_seat(seat_id, m.get('seat_name') or seat_id)
                    await hub.agent_send(seat_id, {'type': 'welcome', 'protocol': PROTOCOL, 'hub_version': VERSION})
                elif kind == 'call_start':
                    previous = hub.current.get(seat_id)
                    if previous and not previous.ended:
                        await end_call(previous, {}, 'replaced')
                    session = CallSession(hub, seat_id, m)
                    hub.sessions[session.id] = hub.current[seat_id] = session
                    await session.ui({'type': 'call_start', 'name': session.name, 'source': session.source, 'speed': session.speed,
                                      'engine': m.get('engine', ''), 'caller': session.caller, 'direction': session.direction})
                    log.info('通话开始：%s %s（%s）', seat_id, session.id[:8], session.name or session.source)
                    hub.spawn(hub.warm_up())
                elif kind in ('partial', 'final', 'role_fix', 'call_end'):
                    session = hub.sessions.get(m.get('call_id', ''))
                    if not session:
                        continue
                    if kind == 'partial':
                        await session.on_partial(m)
                    elif kind == 'final':
                        await session.on_final(m)
                    elif kind == 'role_fix':
                        await session.on_role_fix(m)
                    else:
                        await end_call(session, m, 'hangup')
                elif kind == 'notice':
                    await hub.ui_send(seat_id, {'type': 'notice', 'text': str(m.get('text', ''))[:200]})
                elif kind == 'line':     # 线路状态（号码完整，给侧边栏显示；写日志时打码）
                    line = {'link': bool(m.get('link')), 'device': str(m.get('device', ''))[:40], 'state': str(m.get('state', ''))[:20],
                            'number': textutil.caller_number(m.get('number', '')), 'direction': str(m.get('direction', ''))[:8]}
                    if line != hub.line.get(seat_id):
                        if line['state'] != (hub.line.get(seat_id) or {}).get('state'):
                            log.info('线路状态：%s %s %s', seat_id, line['state'] or '—', mask_phone(line['number']))
                        hub.line[seat_id] = line
                        await hub.ui_send(seat_id, {'type': 'line', **line})
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception('坐席代理连接出错：%s', seat_id)
        finally:
            if hub.agents.get(seat_id) is ws:
                hub.agents.pop(seat_id, None)
                session = hub.current.get(seat_id)
                if session and not session.ended:
                    await end_call(session, {}, 'agent_disconnected')
                hub.line.pop(seat_id, None)
                await hub.ui_send(seat_id, {'type': 'agent', 'online': False})
                log.info('坐席代理已断开：%s', seat_id)

    async def end_call(session: CallSession, m: dict, reason: str):
        await session.on_end(m, reason)
        hub.sessions.pop(session.id, None)
        if hub.current.get(session.seat_id) is session:
            hub.current.pop(session.seat_id, None)
        hub.spawn(postcall.run(hub, session))
        log.info('通话结束：%s %s（%s）', session.seat_id, session.id[:8], reason)

    # ---- 长连接：侧边栏 ----
    async def ws_seat_ui(ws: WebSocket):
        seat_id = ws.query_params.get('seat', '') or hub.cfg.section('seat').get('seat_id', 'A-01')
        await ws.accept()
        hub.uis.setdefault(seat_id, set()).add(ws)
        session = hub.current.get(seat_id)
        await ws.send_text(json.dumps({'type': 'hello', 'seat_id': seat_id, 'agent_online': seat_id in hub.agents, **hub.status(),
                                       'dev_tools': bool(hub.cfg.section('hub').get('dev_tools', False)),
                                       'today': quality.today(hub, seat_id) if quality.enabled(hub) else None,
                                       'line': hub.line.get(seat_id), 'call': session.snapshot() if session else None}, ensure_ascii=False))
        try:
            while True:
                m = json.loads(await ws.receive_text())
                kind = m.get('type')
                session = hub.current.get(seat_id)
                if kind == 'search':
                    q = str(m.get('q', ''))[:40]
                    items = hub.scripts.find(q, 12)
                    if session and q.strip():
                        session.event('search', {'q': q, 'ids': [i['id'] for i in items[:5]]})
                    await ws.send_text(json.dumps({'type': 'search_result', 'q': q, 'items': items}, ensure_ascii=False))
                elif kind == 'open_passage':
                    if session:      # 留痕：坐席点开看了哪一段（复盘时用来判断提示有没有被用上）
                        session.event('passage_opened', {'id': m.get('id'), 'from': m.get('from', '')})
                elif kind in ('dev_start_replay', 'dev_stop'):
                    cmd = {'type': 'command', 'cmd': 'start_replay' if kind == 'dev_start_replay' else 'stop',
                           'name': m.get('name', ''), 'speed': m.get('speed', 1), 'engine': m.get('engine', 'recorded')}
                    if not await hub.agent_send(seat_id, cmd):
                        await ws.send_text(json.dumps({'type': 'notice', 'text': '坐席代理没有连接，回放开始不了。请确认“坐席代理”那个窗口还开着。'}, ensure_ascii=False))
                elif kind in ('line_answer', 'line_hangup'):
                    if session:
                        session.event(kind, {})
                    log.info('坐席点了%s：%s', '接听' if kind == 'line_answer' else '挂断', seat_id)
                    if not await hub.agent_send(seat_id, {'type': 'command', 'cmd': kind}):
                        await ws.send_text(json.dumps({'type': 'notice', 'text': '坐席代理没有连接，命令没有发出去。'}, ensure_ascii=False))
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception('侧边栏连接出错：%s', seat_id)
        finally:
            hub.uis.get(seat_id, set()).discard(ws)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        hub.start()
        hcfg = hub.cfg.section('hub')
        if hcfg.get('open_browser', False) and not os.environ.get('ASSIST_NO_BROWSER'):
            url = f"http://127.0.0.1:{int(hcfg.get('port', 8787))}/seat"
            seat_id = str(hub.cfg.section('seat').get('seat_id', 'A-01'))
            asyncio.get_running_loop().call_later(2.5, lambda: open_ui(url, hcfg, hub.cfg.data_dir, hub.root, seat_id))
        yield
        for provider in (hub.realtime, hub.postcall, hub.file_asr, hub.scripts.embedder):
            if provider:
                await provider.close()

    routes = [
        Route('/', index), Route('/seat', seat_page), Route('/admin', admin_page),
        Route('/favicon.ico', lambda request: Response(status_code=204)),
        Route('/api/login', login, methods=['POST']), Route('/api/logout', logout, methods=['POST']),
        Route('/api/status', api_status),
        Route('/api/calls', admin_only(api_calls)), Route('/api/calls/{call_id}', admin_only(api_call)),
        Route('/api/overview', admin_only(api_overview)),
        Route('/api/calls/{call_id}/drill', admin_only(api_call_drill), methods=['POST']),
        Route('/api/calls/{call_id}/redo', admin_only(api_call_redo), methods=['POST']),
        Route('/api/seat/score', seat_score),
        Route('/api/report', admin_only(api_report)), Route('/api/report.csv', admin_only(api_report_csv)),
        Route('/api/tickets', admin_only(api_tickets)), Route('/api/tickets/new', admin_only(api_ticket_create), methods=['POST']),
        Route('/api/tickets/{ticket_id:int}', admin_only(api_ticket)),
        Route('/api/tickets/{ticket_id:int}/update', admin_only(api_ticket_update), methods=['POST']),
        Route('/api/calls/{call_id}/recording', admin_only(api_recording)),
        Route('/api/reviews', admin_only(api_reviews)),
        Route('/api/reviews/{review_id}', admin_only(api_review_decide), methods=['POST']),
        Route('/api/script', admin_only(api_script)), Route('/api/search', api_search),
        Route('/api/script/upload', admin_only(api_script_upload), methods=['POST']),
        Route('/api/script/discard', admin_only(api_script_discard), methods=['POST']),
        Route('/api/script/publish', admin_only(api_script_publish), methods=['POST']),
        Route('/script-image/{n}', script_image),
        Route('/api/agent/recording', agent_recording, methods=['POST']),
        Route('/dev/audio/{name}', dev_audio),
        WebSocketRoute('/ws/agent', ws_agent), WebSocketRoute('/ws/seat-ui', ws_seat_ui),
        Mount('/static', StaticFiles(directory=web), name='static'),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.hub = hub
    return app


def setup_logging(log_dir: Path, name: str):
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(name)s  %(message)s', '%H:%M:%S')
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    file = logging.handlers.RotatingFileHandler(log_dir / f'{name}.log', maxBytes=2_000_000, backupCount=5, encoding='utf-8')
    file.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s  %(message)s'))
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.handlers[:] = [file, console]
    logging.getLogger('httpx').setLevel(logging.WARNING)      # httpx 会把请求地址打进日志，关掉


def main(root: Path):
    import uvicorn
    app = create_app(root)
    hub: Hub = app.state.hub
    setup_logging(hub.cfg.data_dir / 'logs', 'hub')
    host, port = hub.cfg.section('hub').get('host', '127.0.0.1'), int(hub.cfg.section('hub').get('port', 8787))
    shown = '127.0.0.1' if host in ('0.0.0.0', '') else host
    log.info('中枢服务启动，版本 %s', VERSION)
    log.info('%s', hub.cfg.describe_system_proxy())
    print(f'\n  侧边栏      http://{shown}:{port}/seat\n  开发面板    http://{shown}:{port}/seat?dev=1  （在这里回放样例）\n  管理页面    http://{shown}:{port}/admin\n  管理密码在 keys.toml 的 admin_password 一栏'
          + ('（keys.toml 刚刚生成）' if hub.cfg.keys_created else '') + '\n  关掉这个窗口就是停止中枢服务。\n', flush=True)
    uvicorn.run(app, host=host, port=port, log_level='warning')
