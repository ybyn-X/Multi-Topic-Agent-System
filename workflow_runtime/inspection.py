"""Consume committed failures and quality rejections with a separate read-only Agent."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from agent_factory import AgentFactory
from agent_factory.factory import DEFAULT_CONFIG_DIR

from .definition import NodeSpec, RuntimePolicies, WorkflowDefinition
from .dispatch import RuntimeLimits
from .evaluation_receipt import public_receipt
from .evidence import EvidenceRedactor
from .inspection_events import CASE_PAGE_SIZE, InspectionReader
from .runtime import open_runtime
from .sqlite_store import DATABASE


def inspection_definition(redactor):
    def prepare(inputs):
        source = inputs['case']
        # Keep opaque correlation fields in their admitted form. Project the
        # payload of every fact, including records produced by older hosts.
        evidence = [
            {field: redactor.value(value, structured_text=field not in ('seq', 'kind', 'node_run_id'))
             for field, value in fact.items()}
            for fact in source['evidence']
        ]
        case = {'trigger': redactor.value(source['trigger']), 'evidence': evidence}
        return {'case': case, 'messages': [('user', json.dumps(case, ensure_ascii=False))]}

    def conclude(state):
        case = state['case']
        answer = json.loads(state['messages'][-1].content)
        if not isinstance(answer, dict) or answer.keys() != {'decision', 'reason', 'expected_behavior', 'evidence_seqs'}:
            raise ValueError('invalid inspection response')
        decision = answer['decision']
        if decision not in ('repairable', 'transient', 'needs_input'):
            raise ValueError('unknown inspection decision')
        reason, expected = answer['reason'], answer['expected_behavior']
        if (not isinstance(reason, str) or not 0 < len(reason.strip()) <= 2048
                or not isinstance(expected, str) or len(expected) > 2048
                or decision == 'repairable' and not expected.strip()):
            raise ValueError('invalid inspection explanation')
        cited = answer['evidence_seqs']
        supplied = {item['seq'] for item in case['evidence']}
        if (type(cited) is not list or not 1 <= len(cited) <= len(supplied)
                or any(type(seq) is not int or seq not in supplied for seq in cited)):
            raise ValueError('invalid evidence citation')
        host_outage = case['trigger']['kind'] == 'host.unavailable'
        baseline = case['trigger']['release'] if host_outage else case['trigger']['snapshot_id']
        if decision == 'repairable' and (not isinstance(baseline, str) or not baseline.strip()):
            decision = 'needs_input'
            reason = ('Supply the host release baseline.' if host_outage else
                      'The accepted snapshot is missing. Supply the execution baseline.')
        if decision == 'repairable' and host_outage:
            kinds = {item['kind'] for item in case['evidence'] if item['seq'] in cited}
            if case['trigger']['seq'] not in cited or not {'host.unavailable', 'host.reproduction'} <= kinds:
                decision, reason = 'needs_input', 'Cite the outage probe and its public reproduction sample.'
        if decision == 'repairable' and case['trigger']['kind'] == 'node.failed':
            if not any(item.get('failure_locator') or item.get('code') for item in case['evidence']):
                decision, reason = 'needs_input', 'Supply a diagnostic or attributed failure for this node.'
        return {'decision': decision, 'reason': public_receipt(reason, redactor),
                'expected_behavior': public_receipt(expected, redactor),
                'evidence_seqs': sorted(set(cited)), 'trigger': case['trigger']}

    node = NodeSpec('inspect', 'inspector', prepare, conclude)
    return WorkflowDefinition('inspect-evidence', {'case': dict}, (node,), lambda outputs: outputs['inspect'])


class InspectionConsumer:
    def __init__(self, source, runtime, admissions):
        self.source = source
        self.runtime = runtime
        self.seen = {(entry['trigger']['task_id'], entry['trigger']['seq']) for entry in admissions}
        # This cursor is local to this reader lifetime. Reconnect scans the committed
        # log from the beginning and deduplicates by durable (source task, event seq).
        self.position = 0
        self.lock = asyncio.Lock()

    async def consume(self):
        """Drain currently committed triggers. Return new inspection task IDs."""
        async with self.lock:
            created = []
            cursor = self.position
            retry_after = None
            while True:
                page, scanned_to = await self.source.cases_after(cursor)
                for position, case in page:
                    if case is None:
                        if retry_after is None:
                            retry_after = cursor
                        cursor = position
                        continue
                    trigger = case['trigger']
                    key = trigger['task_id'], trigger['seq']
                    if key not in self.seen:
                        # Complete the durable admission even if this consumer disconnects.
                        admit = asyncio.create_task(self.runtime.submit('inspect-evidence', {'case': case},
                                                    admission_metadata={'trigger': trigger}))
                        try:
                            handle = await asyncio.shield(admit)
                        except asyncio.CancelledError:
                            await admit
                            self.seen.add(key)
                            raise
                        self.seen.add(key)
                        created.append(handle.task_id)
                        await self.runtime.wait(handle.task_id)
                    cursor = position
                if len(page) < CASE_PAGE_SIZE:
                    break
            self.position = retry_after if retry_after is not None else scanned_to
            return created


def _pin_inspector(source, snapshot):
    """Validate the same private configuration files that every admission will use."""
    agent = Path('agents', 'inspector')
    (snapshot / agent).mkdir(parents=True)
    for filename in ('config.toml', 'SOUL.md'):
        copyfile(source / agent / filename, snapshot / agent / filename)
    if (source / 'defaults.toml').is_file():
        copyfile(source / 'defaults.toml', snapshot / 'defaults.toml')
    inspector = AgentFactory(config_dir=snapshot).describe('inspector')
    if inspector.tools or inspector.middleware or inspector.skills:
        raise ValueError('inspector must use only its model and prompt')


@asynccontextmanager
async def open_inspector(source_dir, state_dir, *, policies=None):
    """Own one inspection ledger. The source runtime may be online or stopped."""
    source_path, state_path = Path(source_dir).resolve(), Path(state_dir).resolve()
    source_db, state_db = source_path / DATABASE, state_path / DATABASE
    if not source_db.is_file():
        raise ValueError('source workflow database does not exist')
    if state_db.exists() and state_db.samefile(source_db):
        raise ValueError('inspection state must be separate from the source')
    async with open_inspection_runtime(state_path, policies=policies) as runtime:
        admissions = await InspectionReader(state_path).investigations()
        yield InspectionConsumer(InspectionReader(source_path), runtime, admissions)


@asynccontextmanager
async def open_inspection_runtime(state_dir, *, host_outages=False, policies=None):
    """Run the shared read-only evidence workflow against a dedicated investigation ledger."""
    state_path = Path(state_dir)
    if (state_path / DATABASE).exists():
        await InspectionReader(state_path).check_ledger(host_outages=host_outages)
    policies = policies or RuntimePolicies(task_timeout_seconds=60, recursion_limit=3,
                                          sensitive_values=tuple(filter(None, [os.getenv('OPENAI_API_KEY')])))
    definition = inspection_definition(EvidenceRedactor(policies.sensitive_values))
    with TemporaryDirectory(prefix='inspector-config-') as temporary:
        snapshot = Path(temporary)
        _pin_inspector(policies.config_dir or DEFAULT_CONFIG_DIR / 'inspection', snapshot)
        async with open_runtime([definition], state_path, RuntimeLimits(1, 1),
                                replace(policies, config_dir=snapshot)) as runtime:
            yield runtime


async def _run(args):
    if args.command == 'list':
        entries = await InspectionReader(args.state).investigations(args.task)
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return
    async with open_inspector(args.source, args.state) as consumer:
        while True:
            created = await consumer.consume()
            if created or not args.watch:
                print(json.dumps({'investigations': created}), flush=True)
            if not args.watch:
                return
            await asyncio.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('consume')
    run.add_argument('--source', type=Path, required=True)
    run.add_argument('--state', type=Path, required=True)
    run.add_argument('--watch', action='store_true')
    records = commands.add_parser('list')
    records.add_argument('--state', type=Path, required=True)
    records.add_argument('--task', required=True)
    asyncio.run(_run(parser.parse_args()))


if __name__ == '__main__':
    main()
