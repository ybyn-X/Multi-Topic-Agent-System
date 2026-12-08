"""One serialized writer independent of business work; read-only snapshot queries."""
import asyncio
import base64
import binascii
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from .contracts import (
    EventPage, EventRecord, NodeRecord, StoreUnavailable, TaskActivity, TaskPage, TaskRecord, TaskSummary,
    WorkflowError, classify_failure,
)

DATABASE = 'workflows.sqlite3'
TASK_STATUSES = ('accepted', 'running', 'succeeded', 'failed', 'interrupted', 'cancelled')
SCHEMA = '''
BEGIN;
CREATE TABLE tasks (
 task_id TEXT PRIMARY KEY, topic TEXT NOT NULL, owner_epoch TEXT NOT NULL, status TEXT NOT NULL,
 accepted_at TEXT NOT NULL, started_at TEXT, ended_at TEXT, result TEXT, failure TEXT,
 evaluation_status TEXT NOT NULL DEFAULT 'not_configured', evaluation_receipt TEXT,
 next_seq INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE node_runs (
 task_id TEXT NOT NULL REFERENCES tasks(task_id), node_run_id TEXT NOT NULL, node_key TEXT NOT NULL,
 parent_run_ids TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, output TEXT,
 PRIMARY KEY(task_id,node_run_id), UNIQUE(task_id,node_key)
);
CREATE TABLE events (
 task_id TEXT NOT NULL REFERENCES tasks(task_id), seq INTEGER NOT NULL, node_run_id TEXT,
 round_id INTEGER, work_id TEXT, call_ref TEXT, source TEXT NOT NULL, layer TEXT NOT NULL,
 program INTEGER NOT NULL, model INTEGER NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(task_id,seq), FOREIGN KEY(task_id,node_run_id) REFERENCES node_runs(task_id,node_run_id)
);
CREATE INDEX node_round ON events(task_id,node_run_id,round_id);
CREATE INDEX tool_call ON events(task_id,call_ref);
PRAGMA user_version=1;
COMMIT;
'''


class SQLiteStore:
    def __init__(self, directory: Path):
        self.path = directory / DATABASE
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='workflow-journal')
        self._db: sqlite3.Connection | None = None

    async def _call(self, fn, *args):
        try:
            return await asyncio.get_running_loop().run_in_executor(self._writer, fn, *args)
        except (sqlite3.Error, OSError) as exc:
            raise StoreUnavailable() from exc

    def _open(self):
        self._db = db = sqlite3.connect(self.path)
        version, = db.execute('PRAGMA user_version').fetchone()
        if version not in (0, 1) or (version == 0 and db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()):
            raise WorkflowError('UNSUPPORTED_STORE_VERSION')
        mode, = db.execute('PRAGMA journal_mode=WAL').fetchone()
        if mode != 'wal':
            raise StoreUnavailable()
        db.execute('PRAGMA foreign_keys=ON')
        if version == 0:
            db.executescript(SCHEMA)

    async def open(self):
        await self._call(self._open)

    def _commit(self, db: sqlite3.Connection):
        db.commit()

    def _transaction(self, operation):
        db = self._db
        assert db is not None
        try:
            db.execute('BEGIN IMMEDIATE')
            result = operation(db)
            self._commit(db)
            return result
        except BaseException:
            db.rollback()
            raise

    async def write(self, operation: Callable):
        return await self._call(self._transaction, operation)

    async def close(self):
        try:
            if self._db is not None:
                await self._call(self._db.close)
        finally:
            self._writer.shutdown()


def _decoded(row, *keys):
    values = dict(row)
    for key in keys:
        if values[key] is not None:
            values[key] = json.loads(values[key])
    return values


class WorkflowReader:
    def __init__(self, data_dir):
        self._uri = (Path(data_dir) / DATABASE).resolve().as_uri() + '?mode=ro'

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self._uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN')
                yield db
        except sqlite3.Error as exc:
            raise StoreUnavailable() from exc

    def _get(self, task_id):
        with self._snapshot() as db:
            task = db.execute('''SELECT task_id,topic,status,accepted_at,started_at,ended_at,
              result,failure,evaluation_status,evaluation_receipt FROM tasks WHERE task_id=?''', (task_id,)).fetchone()
            if task is None:
                raise WorkflowError('TASK_NOT_FOUND')
            rows = db.execute('SELECT * FROM node_runs WHERE task_id=? ORDER BY started_at,node_key', (task_id,))
            nodes = tuple(NodeRecord(**_decoded(row, 'parent_run_ids', 'output')) for row in rows)
            return TaskRecord(**_decoded(task, 'result', 'failure', 'evaluation_receipt'), nodes=nodes)

    async def get(self, task_id: str) -> TaskRecord:
        return await asyncio.to_thread(self._get, task_id)

    def _list_tasks(self, status, topic, limit, cursor):
        if (status is not None and status not in TASK_STATUSES
                or topic is not None and (not isinstance(topic, str) or not topic.strip())
                or type(limit) is not int or not 1 <= limit <= 200):
            raise WorkflowError('INVALID_PAGE')
        if topic is not None:
            try:
                topic.encode('utf-8')
            except UnicodeError as exc:
                raise WorkflowError('INVALID_PAGE') from exc
        filters = hashlib.sha256(json.dumps([status, topic], separators=(',', ':')).encode()).hexdigest()
        boundary = None
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
                    raise ValueError
                boundary = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
                if (not isinstance(boundary, dict)
                        or boundary.keys() != {'v', 'accepted_at', 'task_id', 'filters'}
                        or type(boundary['v']) is not int or boundary['v'] != 1
                        or boundary['filters'] != filters
                        or any(not isinstance(boundary[key], str) or not boundary[key]
                               for key in ('accepted_at', 'task_id'))):
                    raise ValueError
                boundary['accepted_at'].encode('utf-8')
                boundary['task_id'].encode('utf-8')
            except (ValueError, TypeError, binascii.Error, UnicodeError, RecursionError) as exc:
                raise WorkflowError('INVALID_PAGE') from exc
        clauses, parameters = [], []
        if status is not None:
            clauses.append('status=?')
            parameters.append(status)
        if topic is not None:
            clauses.append('topic=?')
            parameters.append(topic)
        if boundary is not None:
            clauses.append('(accepted_at,task_id) < (?,?)')
            parameters.extend((boundary['accepted_at'], boundary['task_id']))
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with self._snapshot() as db:
            rows = db.execute('SELECT task_id,topic,status,accepted_at,started_at,ended_at,evaluation_status'
                              ' FROM tasks' + where + ' ORDER BY accepted_at DESC,task_id DESC LIMIT ?',
                              (*parameters, limit + 1)).fetchall()
        tasks = tuple(TaskSummary(**dict(row)) for row in rows[:limit])
        next_cursor = None
        if len(rows) > limit:
            last = tasks[-1]
            next_cursor = base64.urlsafe_b64encode(json.dumps({
                'v': 1, 'accepted_at': last.accepted_at, 'task_id': last.task_id,
                'filters': filters,
            }, separators=(',', ':')).encode()).decode('ascii')
        return TaskPage(tasks, next_cursor)

    async def list_tasks(self, *, status=None, topic=None, limit=50, cursor=None) -> TaskPage:
        """Read a descending keyset page; cursors are bound to the selected filters."""
        return await asyncio.to_thread(self._list_tasks, status, topic, limit, cursor)

    def _active_task_count(self):
        with self._snapshot() as db:
            return db.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('accepted','running')").fetchone()[0]

    async def active_task_count(self) -> int:
        """Count committed nonterminal tasks without acquiring writer ownership."""
        return await asyncio.to_thread(self._active_task_count)

    def _topic_status_counts(self) -> dict[str, dict[str, int]]:
        with self._snapshot() as db:
            rows = db.execute('SELECT topic, status, COUNT(*) AS count FROM tasks GROUP BY topic, status').fetchall()
        counts: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket = counts.setdefault(row['topic'], {status: 0 for status in TASK_STATUSES})
            if row['status'] in bucket:
                bucket[row['status']] = row['count']
        return counts

    async def topic_status_counts(self) -> dict[str, dict[str, int]]:
        """Count committed tasks by topic and status in one read-only snapshot."""
        return await asyncio.to_thread(self._topic_status_counts)

    def _task_activities(self, tracked_ids: tuple[str, ...], since_accepted_at: str | None):
        clauses = ["status IN ('accepted','running')"]
        parameters: list[str] = []
        if tracked_ids:
            placeholders = ','.join('?' for _ in tracked_ids)
            clauses.append(f'task_id IN ({placeholders})')
            parameters.extend(tracked_ids)
        if since_accepted_at is not None:
            clauses.append('accepted_at>=?')
            parameters.append(since_accepted_at)
        where = ' OR '.join(clauses)
        with self._snapshot() as db:
            active_count = db.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('accepted','running')").fetchone()[0]
            latest = db.execute('SELECT MAX(accepted_at) FROM tasks').fetchone()[0]
            boundary_ids = (
                frozenset(row[0] for row in db.execute('SELECT task_id FROM tasks WHERE accepted_at=?', (latest,)))
                if latest is not None else frozenset()
            )
            rows = db.execute(
                'SELECT task_id,topic,status,accepted_at,started_at,ended_at,failure,evaluation_status'
                f' FROM tasks WHERE {where} ORDER BY accepted_at DESC,task_id DESC',
                parameters,
            ).fetchall()
            task_ids = [row['task_id'] for row in rows]
            running_nodes: dict[str, list[str]] = {}
            node_times: dict[str, list[str]] = {}
            for start in range(0, len(task_ids), 500):
                chunk = task_ids[start:start + 500]
                placeholders = ','.join('?' for _ in chunk)
                node_rows = db.execute(
                    f'SELECT task_id,node_key,status,started_at,ended_at FROM node_runs WHERE task_id IN ({placeholders})'
                    ' ORDER BY node_key',
                    chunk,
                ).fetchall()
                for node_row in node_rows:
                    tid = node_row['task_id']
                    if node_row['status'] == 'running':
                        running_nodes.setdefault(tid, []).append(node_row['node_key'])
                    for ts in (node_row['started_at'], node_row['ended_at']):
                        if ts is not None:
                            node_times.setdefault(tid, []).append(ts)
        activities = []
        for row in rows:
            tid = row['task_id']
            failure = json.loads(row['failure']) if row['failure'] is not None else None
            code = failure.get('code') if isinstance(failure, dict) else None
            category = classify_failure(code, status=row['status'])
            timestamps = [ts for ts in (row['accepted_at'], row['started_at'], row['ended_at'], *node_times.get(tid, ())) if ts]
            activities.append(TaskActivity(
                task_id=tid,
                topic=row['topic'],
                status=row['status'],
                accepted_at=row['accepted_at'],
                active_node_keys=tuple(running_nodes.get(tid, ())),
                failure_code=code,
                failure_category=category,
                updated_at=max(timestamps),
            ))
        return active_count, latest, boundary_ids, tuple(activities)

    async def task_activities(
        self,
        *,
        tracked_ids: tuple[str, ...] = (),
        since_accepted_at: str | None = None,
    ) -> tuple[int, str | None, frozenset[str], tuple[TaskActivity, ...]]:
        """Read lightweight task activity summaries for global observation streams."""
        return await asyncio.to_thread(self._task_activities, tuple(tracked_ids), since_accepted_at)

    def _events(self, task_id, view, after_seq, limit):
        if view not in ('program', 'model') or type(limit) is not int or not 1 <= limit <= 500:
            raise WorkflowError('INVALID_PAGE')
        if type(after_seq) is not int or not 0 <= after_seq < 2**63:
            raise WorkflowError('INVALID_PAGE')
        with self._snapshot() as db:
            if not db.execute('SELECT 1 FROM tasks WHERE task_id=?', (task_id,)).fetchone():
                raise WorkflowError('TASK_NOT_FOUND')
            rows = db.execute(f'''SELECT * FROM events WHERE task_id=? AND {view}=1
                                AND seq>? ORDER BY seq LIMIT ?''', (task_id, after_seq, limit))
            events = []
            for row in rows:
                fields = _decoded(row, 'payload')
                for flag in ('program', 'model'):
                    fields[flag] = bool(fields[flag])
                events.append(EventRecord(**fields))
            return EventPage(tuple(events), events[-1].seq if events else after_seq)

    async def events(self, task_id: str, *, view: str, after_seq: int = 0, limit: int = 100) -> EventPage:
        return await asyncio.to_thread(self._events, task_id, view, after_seq, limit)


    def _step_events(self, task_id, node_run_id, step_index, after_seq, limit):
        if (type(limit) is not int or not 1 <= limit <= 500
                or type(after_seq) is not int or not 0 <= after_seq < 2**63
                or step_index is not None and (type(step_index) is not int or not 1 <= step_index < 2**63)):
            raise WorkflowError('INVALID_PAGE')
        with self._snapshot() as db:
            if not db.execute('SELECT 1 FROM tasks WHERE task_id=?', (task_id,)).fetchone():
                raise WorkflowError('TASK_NOT_FOUND')
            if not db.execute('SELECT 1 FROM node_runs WHERE task_id=? AND node_run_id=?',
                              (task_id, node_run_id)).fetchone():
                raise WorkflowError('NODE_NOT_FOUND')
            condition = ' AND round_id=?' if step_index is not None else ''
            values = [task_id, node_run_id, after_seq]
            if step_index is not None:
                values.append(step_index)
            values.append(limit)
            rows = db.execute('SELECT * FROM events WHERE task_id=? AND node_run_id=? AND seq>?'
                              + condition + ' ORDER BY seq LIMIT ?', values)
            events = []
            for row in rows:
                fields = _decoded(row, 'payload')
                for flag in ('program', 'model'):
                    fields[flag] = bool(fields[flag])
                events.append(EventRecord(**fields))
            return EventPage(tuple(events), events[-1].seq if events else after_seq)

    async def step_events(self, task_id: str, node_run_id: str, *, step_index: int | None = None,
                          after_seq: int = 0, limit: int = 100) -> EventPage:
        """Read a node's explicit, redacted whitebox evidence using the existing round index."""
        return await asyncio.to_thread(self._step_events, task_id, node_run_id, step_index, after_seq, limit)


@asynccontextmanager
async def open_reader(data_dir: Path | str) -> AsyncIterator[WorkflowReader]:
    yield WorkflowReader(data_dir)
