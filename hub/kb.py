"""话术更新：上传一份新话术 → 和现行版逐段对比 → 主管逐条确认 → 发布成新版本 → 告诉坐席这次改了哪几处。

拆段、对比、把主管的决定变成入库的行，用的是 kb_pipeline.py。
这里只做接进中枢的那一半：存上传的文件、记住“等主管确认”的那份对比、发布、通知。

几条规矩：
  · 段落号是稳定编号：改了几个字还是原来的号，新增的才有新号。通话记录、复核项都按段落号指向话术。
  · 新文档里没有的段落默认“保留不动”（可能是真的作废了，也可能是这次给的文档不全），主管点了“作废”才作废，作废的行还留着。
  · 有坐席正在通话时不发布（通话中不换版本）；挂断后再点。
  · 发布以后旧通话回看的还是当时那一版的原文（scripts.card_at）。
这一版没有做的：新增段落的场馆标注（AI 清洗）和新图片的转写。改过的段落沿用原来的标注；新增的段落先没有场馆标签。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timedelta

from . import kb_pipeline
from .store import now_iso

log = logging.getLogger('hub.kb')
MAX_BYTES = 80 * 1024 * 1024
KIND_NAME = {'changed': '改了', 'added': '新增', 'removed': '新文档里没有'}
ORDER = {'changed': 0, 'added': 1, 'removed': 2}


def _title(text: str, limit: int = 30) -> str:
    first = (text or '').strip().split('\n', 1)[0].strip()
    return first if len(first) <= limit else first[:limit] + '…'


def _baseline(hub) -> tuple[dict | None, list[dict]]:
    """现行版本的全部文字段落（包括已经作废的行，对比时要靠它们认出“又出现了”）。图片当成的段落不在库里，不参与。"""
    version = hub.store.active_script_version()
    rows = hub.store.passages(version['id']) if version else []
    return version, [{'id': r['id'], 'section': r.get('section') or '', 'text': r['text'], 'state': r.get('state') or 'active'} for r in rows]


def start(hub, name: str, data: bytes) -> tuple[dict | None, str]:
    """收到一份上传的 docx：存下来、拆段、和现行版对比。返回（给页面看的对比，出错说明）。"""
    if not data:
        return None, '文件是空的'
    if len(data) > MAX_BYTES:
        return None, '文件太大（超过 80MB）'
    if data[:2] != b'PK':
        return None, '只认 Word 的 .docx 文件（老的 .doc 请先在 Word 里另存为 .docx）'
    version, base = _baseline(hub)
    if not version:
        return None, '话术库是空的，没有可以对比的现行版本'
    folder = hub.cfg.data_dir / 'script-uploads'
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|\s]+', '_', name or '话术.docx')[-80:]
    path = folder / f'{datetime.now():%Y%m%d-%H%M%S}-{safe}'
    path.write_bytes(data)
    try:
        parsed = kb_pipeline.parse_docx(path)
        diff = kb_pipeline.diff_versions(base, parsed['passages'])
    except Exception as e:                                  # 文件坏了、不是话术文档
        log.warning('上传的话术没读成：%s：%s', type(e).__name__, str(e)[:200])
        return None, f'这份文件没读成：{str(e)[:120] or type(e).__name__}'
    if not parsed['passages']:
        return None, '这份文件里没有读到话术段落'
    pending = {'id': uuid.uuid4().hex[:12], 'file': name or path.name, 'saved_as': path.name, 'uploaded_at': now_iso(), 'base_version': version['id'],
               'base_label': version.get('label') or '', 'diff': diff, 'new_passages': len(parsed['passages']), 'images': len(parsed.get('images') or []),
               'skipped_gray': parsed.get('skipped_gray') or 0}
    hub.pending_script = pending
    (folder / 'pending.json').write_text(json.dumps(pending, ensure_ascii=False), encoding='utf-8')
    log.info('上传了一份话术 %s：%s', path.name, diff.get('summary'))
    return view(pending), ''


def restore(hub):
    """中枢重启后，把上次没确认完的那份对比找回来（它对着的版本还是现行版才有用）。"""
    path = hub.cfg.data_dir / 'script-uploads' / 'pending.json'
    hub.pending_script = None
    try:
        pending = json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
    except (OSError, ValueError):
        pending = None
    version = hub.store.active_script_version()
    if pending and version and pending.get('base_version') == version['id']:
        hub.pending_script = pending


def view(pending: dict | None) -> dict | None:
    """给管理页看的：只带有变化的段落。数字变了的排最前，只改了标点的排最后；每条带一个默认决定。"""
    if not pending:
        return None
    items = []
    for it in pending['diff']['items']:
        if it['kind'] == 'same' and not it.get('moved'):
            continue
        if it['kind'] == 'same':                            # 只是换了位置：不用主管判，页面上提一句就行
            continue
        items.append({'id': it['id'], 'kind': it['kind'], 'kind_name': KIND_NAME.get(it['kind'], it['kind']), 'trivial': bool(it.get('trivial')), 'moved': bool(it.get('moved')),
                      'section': it.get('new_section') or it.get('old_section') or it.get('section') or '', 'old_text': it.get('old_text') or '', 'new_text': it.get('new_text') or '',
                      'spans': it.get('spans') or [], 'numbers_changed': it.get('numbers_changed') or [], 'similarity': it.get('similarity'),
                      # 默认：改了的、新增的接受；新文档里没有的保留不动
                      'decision': 'reject' if it['kind'] == 'removed' else 'accept'})
    items.sort(key=lambda x: (x['trivial'], not (x['numbers_changed'] and x['kind'] == 'changed'), ORDER.get(x['kind'], 9), x['id']))
    summary = pending['diff'].get('summary') or {}
    return {'id': pending['id'], 'file': pending['file'], 'uploaded_at': pending['uploaded_at'], 'base_version': pending['base_version'], 'base_label': pending.get('base_label', ''),
            'new_passages': pending['new_passages'], 'images': pending['images'], 'skipped_gray': pending['skipped_gray'], 'summary': summary,
            'moved': sum(1 for it in pending['diff']['items'] if it['kind'] == 'same' and it.get('moved')), 'items': items}


def discard(hub):
    hub.pending_script = None
    try:
        (hub.cfg.data_dir / 'script-uploads' / 'pending.json').unlink(missing_ok=True)
    except OSError:
        pass


def publish(hub, pending_id: str, decisions: dict, label: str = '') -> tuple[dict | None, str]:
    """主管确认后发布成新版本。decisions：{段落号: 'accept' | 'reject'}，没给的按页面上的默认。返回（结果，出错说明）。"""
    pending = getattr(hub, 'pending_script', None)
    if not pending or pending['id'] != pending_id:
        return None, '这份对比已经不在了，请重新上传'
    version = hub.store.active_script_version()
    if not version or version['id'] != pending['base_version']:
        discard(hub)
        return None, '现行版本已经变了，这份对比作废，请重新上传'
    if any(not s.ended for s in hub.current.values()):
        return None, '有坐席正在通话，通话中不换话术。等挂断以后再发布'
    shown = {it['id']: it for it in view(pending)['items']}
    final = {pid: it['decision'] for pid, it in shown.items()}
    for key, value in (decisions or {}).items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            return None, f'段落号不对：{key}'
        if pid not in shown or value not in ('accept', 'reject'):
            return None, f'第 {key} 段的决定不对'
        final[pid] = value
    accepted = [shown[pid] for pid, v in final.items() if v == 'accept']
    if not accepted:
        return None, '没有要发布的改动（每一条都选了不采纳）'
    try:
        rows = kb_pipeline.to_rows(pending['diff'], final)
    except ValueError as e:
        return None, str(e)[:160]
    label = (label or '').strip()[:60] or f"{pending['file']}（{datetime.now():%m-%d %H:%M} 发布）"
    vid = hub.store.create_script_version(label, f"upload:{pending['saved_as']}", rows, activate=True)
    changes = [{'id': it['id'], 'kind': it['kind'], 'kind_name': '作废' if it['kind'] == 'removed' else it['kind_name'], 'title': _title(it['new_text'] or it['old_text']),
                'section': it['section'], 'old_text': it['old_text'], 'new_text': it['new_text'], 'numbers_changed': it['numbers_changed'], 'trivial': it['trivial']} for it in accepted]
    changes.sort(key=lambda c: (c['trivial'], ORDER.get(c['kind'], 9), c['id']))
    news = {'version': vid, 'label': label, 'published_at': now_iso(), 'from_version': pending['base_version'], 'file': pending['file'], 'changes': changes,
            'kept': sum(1 for v in final.values() if v == 'reject')}
    hub.store.set_meta(f'script_news_{vid}', json.dumps(news, ensure_ascii=False))
    discard(hub)
    hub.scripts.reload()
    log.info('话术发布了第 %s 版（%s）：采纳 %s 处，没采纳 %s 处', vid, label, len(changes), news['kept'])
    return news, ''


def news_of(hub, version_id: int | None) -> dict | None:
    if not version_id:
        return None
    raw = hub.store.get_meta(f'script_news_{version_id}')
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def seat_news(hub, hours: float = 72) -> dict | None:
    """给侧边栏的“话术更新了几处”：现行版本是最近三天内发布的才提示；只带标题和新旧原文，不带整份对比。"""
    version = hub.store.active_script_version()
    news = news_of(hub, version['id']) if version else None
    if not news:
        return None
    try:
        fresh = datetime.now().astimezone() - datetime.fromisoformat(news['published_at']) <= timedelta(hours=hours)
    except (KeyError, ValueError):
        fresh = False
    if not fresh:
        return None
    return {'version': news['version'], 'label': news['label'], 'published_at': news['published_at'],
            'changes': [{k: c[k] for k in ('id', 'kind', 'kind_name', 'title', 'section', 'old_text', 'new_text', 'numbers_changed')} for c in news['changes'] if not c.get('trivial')][:30],
            'trivial': sum(1 for c in news['changes'] if c.get('trivial'))}
