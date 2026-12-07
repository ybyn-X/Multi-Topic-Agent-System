"""Read stable task pages without opening writer ownership or migrating SQLite."""
import asyncio
import base64
from contextlib import closing
import json
import sqlite3

import pytest

from workflow_runtime import open_reader, WorkflowError
from workflow_runtime.sqlite_store import DATABASE, SQLiteStore


def test_readonly_task_pages_filters_ties_and_concurrent_insert(tmp_path):
    async def scenario():
        store = SQLiteStore(tmp_path)
        await store.open()
        try:
            def insert(db):
                db.executemany("""INSERT INTO tasks(task_id,topic,owner_epoch,status,accepted_at)
                                  VALUES (?,?,'test',?,?)""", [
                    ('a', 'shipping', 'succeeded', '2026-12-07T00:00:00+00:00'),
                    ('b', 'shipping', 'succeeded', '2026-12-07T00:00:00+00:00'),
                    ('c', 'shipping', 'succeeded', '2026-12-07T00:00:00+00:00'),
                    ('d', 'general', 'running', '2026-12-07T00:00:01+00:00'),
                    ('e', 'general', 'accepted', '2026-12-07T00:00:02+00:00'),
                    ('f', 'general', 'failed', '2026-12-07T00:00:03+00:00'),
                    ('g', 'shipping', 'interrupted', '2026-12-07T00:00:04+00:00'),
                ])
            await store.write(insert)
            async with open_reader(tmp_path) as reader:
                assert await reader.active_task_count() == 2
                first = await reader.list_tasks(limit=2)
                assert [t.task_id for t in first.tasks] == ['g', 'f']
                assert first.next_cursor
                for field in ('task_id', 'accepted_at'):
                    boundary = json.loads(base64.urlsafe_b64decode(first.next_cursor))
                    boundary[field] = '\ud800'
                    invalid_cursor = base64.urlsafe_b64encode(json.dumps(boundary).encode()).decode()
                    with pytest.raises(WorkflowError, match='INVALID_PAGE'):
                        await reader.list_tasks(cursor=invalid_cursor)
                await store.write(lambda db: db.execute("""INSERT INTO tasks
                    (task_id,topic,owner_epoch,status,accepted_at) VALUES ('new','shipping','test','succeeded',
                    '2026-12-07T00:00:05+00:00')"""))
                tasks = list(first.tasks)
                cursor = first.next_cursor
                while cursor:
                    page = await reader.list_tasks(limit=2, cursor=cursor)
                    tasks.extend(page.tasks)
                    cursor = page.next_cursor
                assert [t.task_id for t in tasks] == ['g', 'f', 'e', 'd', 'c', 'b', 'a']
                filtered = await reader.list_tasks(topic='shipping', status='succeeded', limit=2)
                assert [t.task_id for t in filtered.tasks] == ['new', 'c']
                rest = await reader.list_tasks(topic='shipping', status='succeeded',
                                               limit=200, cursor=filtered.next_cursor)
                assert [t.task_id for t in rest.tasks] == ['b', 'a'] and rest.next_cursor is None
                assert not hasattr(rest.tasks[0], 'result')
                for changed in ({'topic': 'shipping'}, {'status': 'succeeded'}, {}):
                    with pytest.raises(WorkflowError, match='INVALID_PAGE'):
                        await reader.list_tasks(cursor=filtered.next_cursor, **changed)
                empty = await reader.list_tasks(topic='not-registered')
                assert empty.tasks == () and empty.next_cursor is None
                for state in ('accepted', 'running', 'failed', 'interrupted'):
                    assert len((await reader.list_tasks(status=state)).tasks) == 1
        finally:
            await store.close()
        async with open_reader(tmp_path) as reader:
            assert len((await reader.list_tasks()).tasks) == 8
            assert (await reader.get('e')).status == 'accepted'
        with closing(sqlite3.connect(tmp_path / DATABASE)) as db:
            assert db.execute('PRAGMA user_version').fetchone() == (1,)

    asyncio.run(scenario())


@pytest.mark.parametrize('arguments', [
    {'limit': value} for value in (0, -1, 201, 1.5, True, '2')
] + [
    {'status': value} for value in ('unknown', '', [], True)
] + [
    {'topic': value} for value in ('', '  ', [], True, '\ud800')
] + [
    {'cursor': value} for value in ('', 'not-base64!', 'e30=', 1, 'x' * 4097, 'WzFd')
])
def test_invalid_task_page_arguments_fail_before_storage(tmp_path, arguments):
    async def scenario():
        async with open_reader(tmp_path) as reader:
            with pytest.raises(WorkflowError, match='INVALID_PAGE'):
                await reader.list_tasks(**arguments)
    asyncio.run(scenario())
