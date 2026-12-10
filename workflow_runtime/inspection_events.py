"""Committed, task-scoped inputs to a read-only inspection workflow."""
import asyncio
import json
import re

from .contracts import WorkflowError
from .evaluation_receipt import public_receipt
from .evidence import PUBLIC_LOCATOR_FIELDS, EvidenceRedactor
from .journal import Event, RunContext, prepare_event_write
from .sqlite_store import WorkflowReader


CASE_PAGE_SIZE = 64


def _public_text(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 2048


async def reject_quality(runtime, task_id, *, request_id, origin, criterion, observation, evidence_seqs):
    """Record an explicit rejection once, in the same database as its evidence."""
    if (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', request_id)
            or origin not in ('human', 'validator') or not all(map(_public_text, (criterion, observation)))
            or type(evidence_seqs) is not list or not 1 <= len(evidence_seqs) <= 16
            or any(type(seq) is not int or not 0 < seq < 2**63 for seq in evidence_seqs)):
        raise WorkflowError('INVALID_REJECTION')
    redactor = EvidenceRedactor(runtime.policies.sensitive_values)
    try:
        payload = dict(request_id=redactor.call_ref(request_id), origin=origin, criterion=public_receipt(criterion, redactor),
                       observation=public_receipt(observation, redactor), evidence_seqs=sorted(set(evidence_seqs)))
    except (RecursionError, ValueError) as exc:
        raise WorkflowError('INVALID_REJECTION') from exc

    def commit(db):
        status = db.execute('SELECT status FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        if status is None:
            raise WorkflowError('TASK_NOT_FOUND')
        if status[0] != 'succeeded':
            raise WorkflowError('TASK_NOT_SUCCEEDED')
        prior = db.execute("""SELECT seq,payload FROM events WHERE task_id=? AND kind='quality.rejected'
                              AND json_extract(payload,'$.request_id')=?""", (task_id, payload['request_id'])).fetchone()
        if prior:
            if json.loads(prior[1]) != payload:
                raise WorkflowError('REJECTION_CONFLICT')
            return prior[0]
        refs = payload['evidence_seqs']
        markers = ','.join('?' for _ in refs)
        count, = db.execute(f'SELECT COUNT(*) FROM events WHERE task_id=? AND program=1 AND seq IN ({markers})',
                            (task_id, *refs)).fetchone()
        if count != len(refs):
            raise WorkflowError('EVIDENCE_NOT_FOUND')
        return prepare_event_write(RunContext(task_id), Event('quality.rejected', payload, layer='quality'))(db)

    return await runtime.journal.store.write(commit)


_PUBLIC_FIELDS = {
    'quality.rejected': ('criterion', 'observation', 'origin'),
    'node.diagnostic': ('failure_locator',),
    'task.failed': ('code', 'reason', 'stage', 'node_key', 'node_run_id', 'input_name', 'field', 'source_node'),
    'tool.error': ('tool_name', 'reason_code', 'error_type'),
    'tool.result': ('tool_name', 'result_type', 'line_count'),
    'model.error': ('error_type',),
    'workflow.edge_error': ('source', 'target', 'reason_code'),
    'evaluation.error': ('code',),
}


class InspectionReader(WorkflowReader):
    """Read business triggers or linked inspector admissions from a single snapshot."""

    def _cases(self, after):
        with self._snapshot() as db:
            rows = db.execute("""SELECT e.rowid AS position,e.task_id,e.seq,e.kind,e.node_run_id,e.payload,
                                t.topic,t.status,n.node_key,json_extract(a.payload,'$.snapshot_id') AS snapshot_id
                                FROM events e JOIN tasks t ON t.task_id=e.task_id
                                JOIN events a ON a.task_id=e.task_id AND a.seq=1
                                LEFT JOIN node_runs n ON n.task_id=e.task_id AND n.node_run_id=e.node_run_id
                                WHERE e.rowid>? AND e.kind IN ('node.failed','quality.rejected')
                                AND NOT (t.topic='inspect-evidence'
                                         AND COALESCE(json_type(a.payload,'$.trigger'),'')='object')
                                ORDER BY e.rowid LIMIT ?""", (after, CASE_PAGE_SIZE)).fetchall()
            cases = []
            for row in rows:
                trigger = {key: row[key] for key in ('task_id', 'topic', 'snapshot_id', 'node_key', 'node_run_id',
                                                    'seq', 'kind')}
                payload = json.loads(row['payload'])
                refs = [row['seq']]
                if row['kind'] == 'quality.rejected':
                    refs.extend(payload['evidence_seqs'])
                else:
                    diagnostic = db.execute("""SELECT seq FROM events WHERE task_id=? AND node_run_id=?
                                           AND kind='node.diagnostic' AND seq<?
                                           AND json_type(payload,'$.failure_locator.human_reason')='text'
                                           ORDER BY seq DESC LIMIT 1""",
                                            (row['task_id'], row['node_run_id'], row['seq'])).fetchone()
                    if not diagnostic and row['status'] in ('accepted', 'running'):
                        # Node and task terminal events commit separately. Revisit this
                        # node after the task can identify its actual failing branch.
                        cases.append((row['position'], None))
                        continue
                    if diagnostic:
                        refs.append(diagnostic[0])
                    failure = db.execute("""SELECT seq FROM events WHERE task_id=? AND kind='task.failed'
                                            AND json_extract(payload,'$.node_run_id')=? LIMIT 1""",
                                         (row['task_id'], row['node_run_id'])).fetchone()
                    if failure:
                        refs.append(failure[0])
                markers = ','.join('?' for _ in refs)
                events = db.execute(f"""SELECT seq,kind,node_run_id,payload FROM events WHERE task_id=?
                                        AND seq IN ({markers}) ORDER BY seq""", (row['task_id'], *refs))
                evidence = []
                for event in events:
                    facts = {key: event[key] for key in ('seq', 'kind', 'node_run_id')}
                    if keys := _PUBLIC_FIELDS.get(event['kind']):
                        details = json.loads(event['payload'])
                        facts.update({key: details[key] for key in keys if key in details})
                        if 'failure_locator' in facts:
                            locator = facts['failure_locator']
                            facts['failure_locator'] = ({key: locator[key] for key in PUBLIC_LOCATOR_FIELDS if key in locator}
                                                        if isinstance(locator, dict) else None)
                    if event['kind'] == 'evaluation.succeeded':
                        receipt, = db.execute('SELECT evaluation_receipt FROM tasks WHERE task_id=?',
                                              (row['task_id'],)).fetchone()
                        facts['receipt'] = json.loads(receipt) if receipt else None
                    evidence.append(facts)
                cases.append((row['position'], {'trigger': trigger, 'evidence': evidence}))
            # Advance over ordinary events as well. Idle polling should not rescan
            # every successful workflow recorded since the last failure.
            if len(rows) == CASE_PAGE_SIZE:
                scanned_to = rows[-1]['position']
            else:
                scanned_to, = db.execute('SELECT COALESCE(MAX(rowid),0) FROM events').fetchone()
            return cases, scanned_to

    async def cases_after(self, after):
        return await asyncio.to_thread(self._cases, after)

    def _check_ledger(self, host_outages):
        identity = '$.trigger.outage_id' if host_outages else '$.trigger.task_id'
        with self._snapshot() as db:
            business_task = db.execute("""SELECT 1 FROM tasks t LEFT JOIN events e
                       ON e.task_id=t.task_id AND e.seq=1 WHERE t.topic!='inspect-evidence'
                       OR COALESCE(json_type(e.payload,?),'')!='text'
                       OR COALESCE(json_type(e.payload,'$.trigger.seq'),'')!='integer' LIMIT 1""",
                                       (identity,)).fetchone()
            if business_task:
                raise ValueError('inspection state contains business tasks')

    async def check_ledger(self, *, host_outages=False):
        await asyncio.to_thread(self._check_ledger, host_outages)

    def _admissions(self, source_task_id):
        with self._snapshot() as db:
            query = """SELECT e.task_id,e.payload,t.status,t.result,t.failure FROM events e
                       JOIN tasks t ON t.task_id=e.task_id WHERE e.seq=1 AND t.topic='inspect-evidence'"""
            args = ()
            if source_task_id is not None:
                query += " AND json_extract(e.payload,'$.trigger.task_id')=?"
                args = (source_task_id,)
            entries = []
            for row in db.execute(query + ' ORDER BY t.accepted_at,e.task_id', args):
                admission = json.loads(row['payload'])
                entry = {'investigation_id': row['task_id'], 'trigger': admission['trigger'], 'status': row['status'],
                         'conclusion': json.loads(row['result']) if row['result'] else None,
                         'failure': json.loads(row['failure']) if row['failure'] else None}
                if 'host_reproduction' in admission:
                    entry['host_reproduction'] = admission['host_reproduction']
                entries.append(entry)
            return entries

    async def investigations(self, source_task_id=None):
        return await asyncio.to_thread(self._admissions, source_task_id)
