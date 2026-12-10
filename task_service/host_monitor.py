"""Observe one local task host and investigate outages independently of its process."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from workflow_runtime.evidence import EvidenceRedactor
from workflow_runtime.inspection import open_inspection_runtime
from workflow_runtime.inspection_events import InspectionReader
from workflow_runtime.ownership import own_directory
from workflow_runtime.sqlite_store import DATABASE


def probe_health(port):
    """Only publish a fixed symptom. Response bodies and exception strings can be private."""
    try:
        with closing(HTTPConnection('127.0.0.1', port, timeout=2)) as connection:
            connection.request('GET', '/health')
            response = connection.getresponse()
            if response.status != 200:
                return f'http_{response.status}'
            body = response.read(1025)
            if len(body) <= 1024 and json.loads(body) == {'status': 'ready'}:
                return 'ready'
            return 'invalid_health'
    except TimeoutError:
        return 'timeout'
    except (OSError, HTTPException):
        return 'unreachable'
    except (ValueError, RecursionError):
        return 'invalid_health'


def read_release(revision_file):
    release = None
    try:
        with revision_file.open('rb') as stream:
            revision = stream.read(128)
        if re.fullmatch(rb'(?:[0-9a-f]{40}|[0-9a-f]{64})\s*', revision) and len(revision) < 128:
            release = revision.strip().decode('ascii')
    except OSError:
        pass

    return release


def read_sample(release, sample_file):
    try:
        with sample_file.open('rb') as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError
        sample = json.loads(raw)
        if (not isinstance(sample, dict) or set(sample) != {'release', 'steps', 'observed', 'expected'}
                or not release or sample['release'] != release
                or not all(isinstance(v, str) and 0 < len(v.strip()) <= 2048 for v in sample.values())):
            raise ValueError
        redactor = EvidenceRedactor(tuple(filter(None, (os.getenv('OPENAI_API_KEY'), os.getenv('TASK_API_TOKEN')))))
        return redactor.value(sample, structured_text=True)
    except (OSError, ValueError, RecursionError):
        raise ValueError('sample is unreadable, invalid or for a different release') from None


def load_history(state_dir):
    path = state_dir / 'outages.json'
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'port': None, 'outages': []}


def observe(state_dir, port, revision_file):
    """Serialize probe and transition together so concurrent probes cannot reorder them."""
    with own_directory(state_dir / 'probe-lock'):
        history = load_history(state_dir)
        if history['port'] not in (None, port):
            raise ValueError('use a separate monitor state directory for each host port')
        history['port'] = port
        symptom = probe_health(port)
        now = datetime.now(timezone.utc).isoformat()
        latest = history['outages'][-1] if history['outages'] else None
        active = latest if latest and latest['recovered_at'] is None else None
        changed = False
        if active and symptom == 'ready':
            active['recovered_at'] = now
            changed = True
        elif not active and symptom != 'ready':
            evidence = [dict(seq=1, kind='host.unavailable', observed_at=now, port=port, symptom=symptom)]
            active = dict(outage_id=uuid4().hex, release=read_release(revision_file), started_at=now,
                          recovered_at=None, evidence=evidence)
            history['outages'].append(active)
            changed = True
        path = state_dir / 'outages.json'
        if changed or not path.exists():
            pending = path.with_suffix('.tmp')
            pending.write_text(json.dumps(history, ensure_ascii=False), encoding='utf-8')
            pending.replace(path)
        return dict(health=symptom, outage_id=active['outage_id'] if active else None, changed=changed)


async def inspect_pending(state_dir, runtime, *, outage_id=None, sample_file=None):
    ledger = InspectionReader(state_dir / 'inspections')
    admitted = {row['trigger']['outage_id']: row for row in await ledger.investigations()}
    created = []
    outages = load_history(state_dir)['outages']
    if outage_id is not None:
        outages = [outage for outage in outages if outage['outage_id'] == outage_id]
        if not outages:
            raise ValueError('unknown outage ID')
    for outage in outages:
        sample = read_sample(outage['release'], sample_file) if sample_file is not None else None
        prior = admitted.get(outage['outage_id'])
        if prior:
            if sample is not None and prior.get('host_reproduction') != sample:
                raise ValueError('outage already has a durable investigation with different evidence')
            continue
        trigger = dict(kind='host.unavailable', seq=1, outage_id=outage['outage_id'], release=outage['release'])
        evidence = list(outage['evidence'])
        metadata = {'trigger': trigger}
        if sample is not None:
            metadata['host_reproduction'] = sample
            evidence.append(dict(seq=2, kind='host.reproduction', sample=sample))
        case = dict(trigger=trigger, evidence=evidence)
        handle = await runtime.submit('inspect-evidence', {'case': case}, admission_metadata=metadata)
        created.append(handle.task_id)
        await runtime.wait(handle.task_id)
    return created


async def report(state_dir):
    history = load_history(state_dir)
    audit = state_dir / 'inspections'
    rows = await InspectionReader(audit).investigations() if (audit / DATABASE).is_file() else []
    by_outage = {row['trigger']['outage_id']: row for row in rows}
    for outage in history['outages']:
        investigation = by_outage.get(outage['outage_id'])
        if investigation and 'host_reproduction' in investigation:
            outage['evidence'].append(dict(seq=2, kind='host.reproduction',
                                           sample=investigation.pop('host_reproduction')))
        outage['investigation'] = investigation
    return history


async def run(args):
    if args.command == 'list':
        print(json.dumps(await report(args.state), ensure_ascii=False, indent=2))
    elif args.command == 'probe':
        while True:
            result = observe(args.state, args.port, args.revision_file)
            if result['changed'] or not args.watch:
                print(json.dumps(result), flush=True)
            if not args.watch:
                break
            await asyncio.sleep(1)
    else:
        async with open_inspection_runtime(args.state / 'inspections', host_outages=True) as runtime:
            while True:
                created = await inspect_pending(args.state, runtime, outage_id=args.outage, sample_file=args.sample)
                if created or not args.watch:
                    print(json.dumps({'investigations': created}), flush=True)
                if not args.watch:
                    break
                await asyncio.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    probe = commands.add_parser('probe', help='record transitions of the local /health endpoint')
    probe.add_argument('--port', type=int, required=True)
    probe.add_argument('--revision-file', type=Path, required=True, help='monitored release REVISION file')
    inspect = commands.add_parser('inspect', help='investigate recorded outages in a dedicated local runtime')
    inspect.add_argument('--outage', help='investigate only this recorded outage ID')
    inspect.add_argument('--sample', type=Path, help='pin a public sample before this outage is admitted')
    for command in (probe, inspect, commands.add_parser('list', help='read outages and their investigations')):
        command.add_argument('--state', type=Path, required=True)
    for command in (probe, inspect):
        command.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    if args.command == 'probe' and not 0 < args.port < 65536:
        parser.error('use a valid port')
    if args.command == 'inspect' and (args.sample and not args.outage or args.watch and args.outage):
        parser.error('attach a sample with a one-shot inspect --outage ID')
    try:
        asyncio.run(run(args))
    except ValueError as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
