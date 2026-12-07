"""存储。所有 SQL 都在这个文件里，别的模块只调用这里的方法，以后换数据库只改这一处。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 1
JSON_FIELDS = ('card', 'summary', 'score', 'emotion')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS seats(
  id TEXT PRIMARY KEY, name TEXT, created_at TEXT, last_seen TEXT);

-- 一通电话
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, seat_id TEXT, source TEXT, name TEXT,
  started_at TEXT, ended_at TEXT, duration REAL, caller TEXT,
  recording TEXT, script_version INTEGER,
  status TEXT,            -- live 通话中 / ended 已挂断 / processed 挂断后处理完
  card TEXT,              -- 诉求卡（JSON）
  summary TEXT,           -- 挂断后的整理结果（JSON）
  created_at TEXT);

-- 一句话的定稿
CREATE TABLE IF NOT EXISTS utterances(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, utt_id TEXT, idx INTEGER,
  role TEXT, text TEXT, t_start REAL, t_end REAL, t_final REAL, engine TEXT,
  UNIQUE(call_id, utt_id));

-- 通话中系统做过的每一件事，只追加不修改：给了哪些候选、模型答了什么、花了多久、坐席点开了哪一段
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, t REAL, kind TEXT, payload TEXT, created_at TEXT);
CREATE INDEX IF NOT EXISTS events_call ON events(call_id, id);

-- 提请复核：程序规则或模型提出，人确认后才算数
CREATE TABLE IF NOT EXISTS review_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, utt_id TEXT,
  kind TEXT, source TEXT,  -- source: rule 程序规则 / model 模型
  title TEXT, detail TEXT,
  status TEXT DEFAULT 'open',  -- open 待复核 / confirmed 属实 / dismissed 不属实
  decided_by TEXT, decided_at TEXT, created_at TEXT);

-- 工单：挂断后把模型起草的工单留成一张单子，人核对、修改、流转。不接外部工单系统
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  call_id TEXT,             -- 从哪通电话来的；手工新建、和电话无关的是空
  seat_id TEXT,
  source TEXT,              -- auto 挂断后自动留的 / manual 主管在管理页建的
  status TEXT DEFAULT 'draft',   -- draft 草稿（还没有人看过）/ open 待处理 / doing 处理中 / done 已办结 / void 作废
  kind TEXT,                -- 咨询 / 投诉 / 求助 / 建议
  title TEXT,               -- 一句话：来电人要办的事
  caller TEXT,              -- 线路带来的来电号码（完整，可能要回拨）
  contact TEXT,             -- 来电人自己报的联系号码（可能和来电号码不是同一个）
  fields TEXT,              -- 工单要素（JSON，{要素: 内容}），人可以改
  note TEXT,                -- 处理记录
  draft TEXT,               -- 模型起草时的原样（JSON），留底不改
  history TEXT,             -- 谁在什么时候做了什么（JSON 数组）
  created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS tickets_call ON tickets(call_id);

-- 话术：版本、稳定编号的段落、每个版本里段落的内容和状态
CREATE TABLE IF NOT EXISTS script_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, source TEXT, imported_at TEXT, active INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS passages(
  id INTEGER PRIMARY KEY, created_version INTEGER);
CREATE TABLE IF NOT EXISTS passage_revisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, passage_id INTEGER, version_id INTEGER,
  section TEXT, text TEXT, hash TEXT,
  state TEXT,              -- active 现行 / suspect_void 疑似作废 / suspect_expired 待确认是否过期 / void 作废 / deleted 已删除
  UNIQUE(passage_id, version_id));
'''


# 加打分和情绪时加的列（老的数据库启动时自动补上）
ADDED_COLUMNS = [
    ('calls', 'score', 'TEXT'),                 # 挂断后打分的底子（JSON）。分数不存，用它加复核结果现算
    ('calls', 'emotion', 'TEXT'),               # 来电人情绪：最高到过哪一档、每次变档（JSON）
    ('calls', 'drill', 'INTEGER DEFAULT 0'),    # 1 = 主管标成了演练或测试，不进坐席的成绩
    ('review_items', 'item', "TEXT DEFAULT ''"),        # 关联到打分的哪一项（Q01…Q08）；空 = 和打分无关
    ('review_items', 'points', 'REAL DEFAULT 0'),       # 确认属实的话扣几分
    ('review_items', 'key', "TEXT DEFAULT ''"),         # 这件事在这通电话里的稳定编号，重做分析时靠它认出是同一件事
    ('review_items', 'priority', 'INTEGER DEFAULT 0'),  # 主管预警：2 = 现场安全，优先处置；1 = 一般
]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


class Store:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute('PRAGMA journal_mode=WAL')
            self._db.execute('PRAGMA synchronous=NORMAL')
            self._db.executescript(SCHEMA)
            for table, column, kind in ADDED_COLUMNS:       # 后来加的列：老库打开时补上，已有的数据不动
                if column not in {r['name'] for r in self._db.execute(f'PRAGMA table_info({table})')}:
                    self._db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
            self._db.execute('CREATE INDEX IF NOT EXISTS review_key ON review_items(call_id, key)')
            self._db.execute('INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)', ('schema_version', str(SCHEMA_VERSION)))
            self._db.commit()

    # ---- 基础 ----
    def _run(self, sql: str, args=()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _all(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql: str, args=()) -> dict | None:
        rows = self._all(sql, args)
        return rows[0] if rows else None

    @staticmethod
    def _loads(row: dict | None, *fields: str) -> dict | None:
        if row:
            for f in fields:
                if row.get(f):
                    try:
                        row[f] = json.loads(row[f])
                    except ValueError:
                        pass
        return row

    # ---- 零散的小记录（按键存取）----
    def get_meta(self, key: str) -> str | None:
        row = self._one('SELECT value FROM meta WHERE key=?', (key,))
        return row['value'] if row else None

    def set_meta(self, key: str, value: str):
        self._run('INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))

    # ---- 坐席 ----
    def touch_seat(self, seat_id: str, name: str):
        self._run('INSERT INTO seats(id, name, created_at, last_seen) VALUES(?,?,?,?) '
                  'ON CONFLICT(id) DO UPDATE SET name=excluded.name, last_seen=excluded.last_seen',
                  (seat_id, name, now_iso(), now_iso()))

    # ---- 通话 ----
    def create_call(self, call: dict):
        self._run('INSERT OR REPLACE INTO calls(id, seat_id, source, name, started_at, caller, script_version, status, created_at) '
                  'VALUES(?,?,?,?,?,?,?,?,?)',
                  (call['id'], call['seat_id'], call.get('source', ''), call.get('name', ''), call.get('started_at') or now_iso(),
                   call.get('caller', ''), call.get('script_version'), 'live', now_iso()))

    def update_call(self, call_id: str, **fields):
        if not fields:
            return
        for k in JSON_FIELDS:
            if k in fields and fields[k] is not None and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ', '.join(f'{k}=?' for k in fields)
        self._run(f'UPDATE calls SET {cols} WHERE id=?', (*fields.values(), call_id))

    def get_call(self, call_id: str) -> dict | None:
        return self._loads(self._one('SELECT * FROM calls WHERE id=?', (call_id,)), *JSON_FIELDS)

    def list_calls(self, limit: int = 100) -> list[dict]:
        rows = self._all(
            'SELECT c.*, (SELECT COUNT(*) FROM review_items r WHERE r.call_id=c.id AND r.status=\'open\' AND r.kind!=\'alert\') AS open_reviews, '
            '(SELECT COUNT(*) FROM utterances u WHERE u.call_id=c.id) AS sentences '
            'FROM calls c ORDER BY c.created_at DESC, c.rowid DESC LIMIT ?', (limit,))
        return [self._loads(r, *JSON_FIELDS) for r in rows]

    def calls_on(self, day: str) -> list[dict]:
        """某一天（YYYY-MM-DD）开始的通话。"""
        return [self._loads(r, *JSON_FIELDS) for r in self._all('SELECT * FROM calls WHERE substr(started_at, 1, 10)=? ORDER BY created_at', (day,))]

    def calls_between(self, first_day: str, last_day: str) -> list[dict]:
        """开始时间在这两天之间（含）的通话，按时间先后。日期是 YYYY-MM-DD，按本地时间（started_at 存的就是带时区的本地时间）。"""
        return [self._loads(r, *JSON_FIELDS) for r in self._all(
            'SELECT * FROM calls WHERE substr(started_at, 1, 10) BETWEEN ? AND ? ORDER BY started_at, rowid', (first_day, last_day))]

    def reviews_of(self, call_ids: list[str]) -> dict[str, list[dict]]:
        """一批通话各自的全部复核项和预警（报表用）。"""
        out: dict[str, list[dict]] = {c: [] for c in call_ids}
        for start in range(0, len(call_ids), 400):
            part = call_ids[start:start + 400]
            for r in self._all(f"SELECT * FROM review_items WHERE status!='replaced' AND call_id IN ({','.join('?' * len(part))}) ORDER BY id", part):
                out[r['call_id']].append(self._loads(r, 'detail'))
        return out

    def calls_without_score(self, limit: int = 200) -> list[dict]:
        return [self._loads(r, *JSON_FIELDS) for r in self._all(
            "SELECT * FROM calls WHERE status='processed' AND score IS NULL ORDER BY created_at DESC LIMIT ?", (limit,))]

    def close_stale_calls(self):
        """上次没有正常结束的通话（例如中枢被关掉），标成已挂断。"""
        self._run("UPDATE calls SET status='ended' WHERE status='live'")

    # ---- 句子 ----
    def save_utterance(self, call_id: str, u: dict):
        self._run('INSERT INTO utterances(call_id, utt_id, idx, role, text, t_start, t_end, t_final, engine) VALUES(?,?,?,?,?,?,?,?,?) '
                  'ON CONFLICT(call_id, utt_id) DO UPDATE SET role=excluded.role, text=excluded.text, t_start=excluded.t_start, '
                  't_end=excluded.t_end, t_final=excluded.t_final, engine=excluded.engine',
                  (call_id, u['utt_id'], u['idx'], u.get('role', ''), u.get('text', ''), u.get('start'), u.get('end'), u.get('t_final'), u.get('engine', '')))

    def set_utterance_role(self, call_id: str, utt_id: str, role: str):
        self._run('UPDATE utterances SET role=? WHERE call_id=? AND utt_id=?', (role, call_id, utt_id))

    def utterances(self, call_id: str) -> list[dict]:
        return self._all('SELECT utt_id, idx, role, text, t_start, t_end, t_final, engine FROM utterances WHERE call_id=? '
                         'ORDER BY COALESCE(t_start, t_final, 0), idx', (call_id,))     # 按开口时间；idx 只是到达的先后

    # ---- 事件 ----
    def add_event(self, call_id: str, t: float, kind: str, payload: dict):
        self._run('INSERT INTO events(call_id, t, kind, payload, created_at) VALUES(?,?,?,?,?)',
                  (call_id, round(t, 3), kind, json.dumps(payload, ensure_ascii=False), now_iso()))

    def events(self, call_id: str) -> list[dict]:
        return [self._loads(r, 'payload') for r in self._all('SELECT id, t, kind, payload FROM events WHERE call_id=? ORDER BY id', (call_id,))]

    # ---- 提请复核 ----
    def add_review(self, call_id: str, kind: str, source: str, title: str, detail: dict, utt_id: str = '',
                   item: str = '', points: float = 0, key: str = '', priority: int = 0, auto: bool = False) -> int:
        """提请复核。带 key 的：这通电话里已经有同一件事就不再新建——还没人判的，把内容更新成最新的；判过的，保持原判。
        auto=True：程序按规则直接定了属实（主管可以撤回）。返回这条复核项的编号。"""
        body = json.dumps(detail, ensure_ascii=False)
        with self._lock:
            old = self._db.execute('SELECT id, status FROM review_items WHERE call_id=? AND key=? AND key!=\'\'', (call_id, key)).fetchone() if key else None
            if old:
                if old['status'] == 'open':
                    self._db.execute('UPDATE review_items SET title=?, detail=?, points=?, utt_id=?, source=?, item=?, kind=? WHERE id=?',
                                     (title, body, points, utt_id, source, item, kind, old['id']))
                elif old['status'] == 'replaced':
                    self._db.execute("UPDATE review_items SET status='open', title=?, detail=?, points=?, utt_id=?, decided_by=NULL, decided_at=NULL WHERE id=?",
                                     (title, body, points, utt_id, old['id']))
                self._db.commit()
                return old['id']
            cur = self._db.execute(
                'INSERT INTO review_items(call_id, utt_id, kind, source, title, detail, created_at, item, points, key, priority, status, decided_by, decided_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (call_id, utt_id, kind, source, title, body, now_iso(), item, points, key, priority,
                 'confirmed' if auto else 'open', 'rule' if auto else None, now_iso() if auto else None))
            self._db.commit()
            return cur.lastrowid

    def retire_reviews(self, call_id: str, keep_keys: set[str], kinds: tuple[str, ...] = ('score',)):
        """重做分析以后，这次没有再提出来的、还没人判的旧事项，标成“已被新的分析替换”，不再出现在队列里。"""
        rows = self._all(f"SELECT id, key FROM review_items WHERE call_id=? AND status='open' AND kind IN ({','.join('?' * len(kinds))})", (call_id, *kinds))
        for r in rows:
            if r['key'] not in keep_keys:
                self._run("UPDATE review_items SET status='replaced', decided_by='system', decided_at=? WHERE id=?", (now_iso(), r['id']))

    def reviews(self, call_id: str | None = None, status: str | None = None, limit: int = 300, kind: str | None = None, scored: bool = False) -> list[dict]:
        where, args = ["r.status!='replaced'"], []
        if call_id:
            where.append('r.call_id=?')
            args.append(call_id)
        if status:
            where.append('r.status=?')
            args.append(status)
        if kind:
            where.append('r.kind=?')
            args.append(kind)
        if scored:
            where.append("r.item!=''")
        sql = ('SELECT r.*, c.name AS call_name, c.seat_id, c.started_at, c.source AS call_source FROM review_items r LEFT JOIN calls c ON c.id=r.call_id '
               'WHERE ' + ' AND '.join(where) + ' ORDER BY r.priority DESC, r.id DESC LIMIT ?')
        return [self._loads(r, 'detail') for r in self._all(sql, (*args, limit))]

    def scored_reviews(self, call_ids: list[str]) -> dict[str, list[dict]]:
        """一批通话各自和打分有关的复核项。"""
        out: dict[str, list[dict]] = {c: [] for c in call_ids}
        for start in range(0, len(call_ids), 400):
            part = call_ids[start:start + 400]
            for r in self._all(f"SELECT * FROM review_items WHERE item!='' AND status!='replaced' AND call_id IN ({','.join('?' * len(part))}) ORDER BY id", part):
                out[r['call_id']].append(self._loads(r, 'detail'))
        return out

    def adopt_review(self, review_id: int, item: str, points: float, key: str):
        """给以前没有编号的复核项补上“属于打分的哪一项、扣几分、稳定编号”。已经判过的结果不动。"""
        self._run('UPDATE review_items SET item=?, points=?, key=? WHERE id=?', (item, points, key, review_id))

    def get_review(self, review_id: int) -> dict | None:
        return self._loads(self._one('SELECT * FROM review_items WHERE id=?', (review_id,)), 'detail')

    def decide_review(self, review_id: int, status: str, who: str) -> bool:
        cur = self._run('UPDATE review_items SET status=?, decided_by=?, decided_at=? WHERE id=?', (status, who, now_iso(), review_id))
        return cur.rowcount > 0

    # ---- 工单 ----
    TICKET_JSON = ('fields', 'draft', 'history')

    def create_ticket(self, t: dict) -> int:
        dumps = lambda v: json.dumps(v, ensure_ascii=False)     # noqa: E731
        cur = self._run('INSERT INTO tickets(call_id, seat_id, source, status, kind, title, caller, contact, fields, note, draft, history, created_at, updated_at) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (t.get('call_id') or '', t.get('seat_id') or '', t.get('source') or 'manual', t.get('status') or 'draft', t.get('kind') or '',
                         t.get('title') or '', t.get('caller') or '', t.get('contact') or '', dumps(t.get('fields') or {}), t.get('note') or '',
                         dumps(t.get('draft') or {}), dumps(t.get('history') or []), now_iso(), now_iso()))
        return cur.lastrowid

    def get_ticket(self, ticket_id: int) -> dict | None:
        return self._loads(self._one('SELECT * FROM tickets WHERE id=?', (ticket_id,)), *self.TICKET_JSON)

    def update_ticket(self, ticket_id: int, **fields):
        if not fields:
            return
        for k in self.TICKET_JSON:
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        fields['updated_at'] = now_iso()
        cols = ', '.join(f'{k}=?' for k in fields)
        self._run(f'UPDATE tickets SET {cols} WHERE id=?', (*fields.values(), ticket_id))

    def tickets(self, call_id: str | None = None, status: str | None = None, limit: int = 300) -> list[dict]:
        sql, args = 'SELECT * FROM tickets WHERE 1=1', []
        if call_id:
            sql += ' AND call_id=?'
            args.append(call_id)
        if status:
            sql += ' AND status=?'
            args.append(status)
        rows = self._all(sql + ' ORDER BY id DESC LIMIT ?', (*args, limit))
        return [self._loads(r, *self.TICKET_JSON) for r in rows]

    def ticket_counts(self) -> dict:
        return {r['status']: r['n'] for r in self._all('SELECT status, COUNT(*) AS n FROM tickets GROUP BY status')}

    def tickets_between(self, first_day: str, last_day: str) -> list[dict]:
        """建单日期在这两天之间（含）的工单。日期是 YYYY-MM-DD，按本地时间。"""
        rows = self._all('SELECT * FROM tickets WHERE substr(created_at, 1, 10) BETWEEN ? AND ? ORDER BY id', (first_day, last_day))
        return [self._loads(r, *self.TICKET_JSON) for r in rows]

    # ---- 话术 ----
    def active_script_version(self) -> dict | None:
        return self._one('SELECT * FROM script_versions WHERE active=1 ORDER BY id DESC LIMIT 1')

    def script_versions(self) -> list[dict]:
        return self._all('SELECT v.*, (SELECT COUNT(*) FROM passage_revisions p WHERE p.version_id=v.id) AS passages '
                         'FROM script_versions v ORDER BY v.id DESC')

    def create_script_version(self, label: str, source: str, passages: list[dict], activate: bool = True) -> int:
        """passages: [{id, section, text, hash, state}]。id 是稳定编号，由调用方给出。"""
        with self._lock:
            cur = self._db.execute('INSERT INTO script_versions(label, source, imported_at, active) VALUES(?,?,?,0)', (label, source, now_iso()))
            version_id = cur.lastrowid
            for p in passages:
                self._db.execute('INSERT OR IGNORE INTO passages(id, created_version) VALUES(?,?)', (p['id'], version_id))
                self._db.execute('INSERT INTO passage_revisions(passage_id, version_id, section, text, hash, state) VALUES(?,?,?,?,?,?)',
                                 (p['id'], version_id, p.get('section', ''), p['text'], p.get('hash', ''), p.get('state', 'active')))
            if activate:
                self._db.execute('UPDATE script_versions SET active=0')
                self._db.execute('UPDATE script_versions SET active=1 WHERE id=?', (version_id,))
            self._db.commit()
            return version_id

    def passages(self, version_id: int, states: tuple[str, ...] | None = None) -> list[dict]:
        sql = 'SELECT passage_id AS id, section, text, state FROM passage_revisions WHERE version_id=?'
        args: list = [version_id]
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args += list(states)
        return self._all(sql + ' ORDER BY passage_id', args)
