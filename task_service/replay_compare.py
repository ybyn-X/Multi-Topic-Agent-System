"""Compare two fixed Git versions of a declarative Topic under recorded offline responses."""
import argparse
import asyncio
from hashlib import sha256
from importlib.metadata import distributions
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import subprocess
from tempfile import TemporaryDirectory
import tomllib

from langsmith import tracing_context

from workflow_runtime import RuntimePolicies, WorkflowError, open_runtime
from .registry import load_topic_declaration
from .replay_environment import FixtureModel, environment_sources


class Unverifiable(ValueError):
    """An expected failure to obtain or isolate replay material."""


def digest(value, *, sort_keys=True):
    data = json.dumps(value, sort_keys=sort_keys, separators=(',', ':'), allow_nan=False).encode()
    return sha256(data).hexdigest()


def _git(repo, *args):
    # Older Git versions ignore GIT_NO_LAZY_FETCH. Deny all transports as well.
    env = {**os.environ, 'GIT_NO_LAZY_FETCH': '1', 'GIT_ALLOW_PROTOCOL': ''}
    try:
        return subprocess.run(['git', '--no-replace-objects', '-C', str(repo), *args],
                              env=env, check=True, capture_output=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unverifiable('revision_or_blob_unavailable') from exc


def _commit(repo, revision):
    return _git(repo, 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode('ascii').strip()


def _read_topic(repo, revision, path):
    entry = _git(repo, '--literal-pathspecs', 'ls-tree', '-z', revision, '--', path)
    match = re.fullmatch(rb'100(?:644|755) blob ([0-9a-f]+)\t' + re.escape(path.encode()) + rb'\x00', entry)
    if not match:
        raise Unverifiable('topic_blob_unavailable')
    body = _git(repo, 'cat-file', 'blob', match[1].decode('ascii'))
    try:
        raw = tomllib.loads(body.decode('utf-8-sig'))
        topic = load_topic_declaration(PurePosixPath(path).stem, raw)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Unverifiable('invalid_topic_declaration') from exc
    if any('history_binding' in node for node in raw['nodes']):
        raise Unverifiable('history_fixture_unavailable')
    return topic, raw


def _read_json(path, label):
    try:
        def reject_constant(name):
            raise ValueError(name)
        return json.loads(Path(path).read_bytes(), parse_constant=reject_constant)
    except (ValueError, OSError) as exc:
        raise Unverifiable(label + '_unavailable') from exc


def _resolve_sample(row, baseline, topic_path, declaration):
    """Bind an optional private GET /tasks/{id}/replay export to the exact declaration under test."""
    if not isinstance(row, dict) or 'archive' not in row:
        return row
    archive = row['archive']
    if not isinstance(archive, dict) or archive.get('replayable') is not True:
        raise Unverifiable('archived_sample_unavailable')
    try:
        definition = archive['definition']
        source = definition['source']
        encoded = json.dumps(definition, ensure_ascii=True, separators=(',', ':')).encode('ascii')
        if (definition['format'] != 2 or sha256(encoded).hexdigest() != archive['execution_version']
                or archive['code']['revision'] != definition['revision']
                or definition.get('config_revision', definition['revision']) != baseline
                or definition.get('git_topic_path', topic_path) != topic_path
                or definition['topic'] != archive['topic'] or source['kind'] != 'toml'
                or digest(definition['files'][source['ref']]) != digest(declaration)):
            raise Unverifiable('archive_baseline_mismatch')
        if 'inputs' in row or 'topic' in row:
            raise Unverifiable('ambiguous_archived_sample')
        return {**row, 'inputs': archive['inputs'], 'topic': archive['topic']}
    except (KeyError, TypeError) as exc:
        raise Unverifiable('archived_sample_unavailable') from exc


def _validate(samples, criteria, responses):
    if not isinstance(samples, list) or not samples:
        raise Unverifiable('sample_unavailable')
    cases = {}
    for row in samples:
        if (not isinstance(row, dict) or not isinstance(row.get('inputs'), dict)
                or not isinstance(row.get('topic'), str) or not isinstance(row.get('case'), str)
                or not row['case'] or row['case'] in cases or row.get('baseline_status') not in ('failed', 'succeeded')
                or type(row.get('baseline_passed', True)) is not bool
                or not isinstance(row.get('baseline_failure', {}), dict)
                or row.get('baseline_failure', {}).keys() - {'code', 'node_key', 'stage', 'reason'}):
            raise Unverifiable('invalid_sample')
        cases[row['case']] = row.get('baseline_passed', row['baseline_status'] == 'succeeded')
    if set(cases.values()) != {True, False}:
        raise Unverifiable('need_original_failure_and_control')
    if not isinstance(criteria, dict) or criteria.keys() != cases.keys():
        raise Unverifiable('criteria_do_not_cover_samples')
    if not isinstance(responses, dict) or not responses or any(
        not isinstance(table, dict) or not all(isinstance(answer, str) for answer in table.values())
        for table in responses.values()
    ):
        raise Unverifiable('invalid_response_fixture')


async def _run_case(topic, sample, expected, responses, directory):
    if topic.topic != sample['topic']:
        raise Unverifiable('sample_topic_mismatch')
    artifacts, config = directory / 'artifacts', directory / 'config'
    artifacts.mkdir(parents=True)
    models = {}
    for agent in {node.agent_name for node in topic.nodes}:
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', agent) or agent not in responses:
            raise Unverifiable('agent_fixture_unavailable')
        if Path(agent).is_reserved():
            raise Unverifiable('unsupported_agent_name')
        target = config / 'agents' / agent
        if target.exists():
            raise Unverifiable('ambiguous_agent_directory')
        target.mkdir(parents=True)
        (target / 'SOUL.md').write_text('Return the recorded fixture result.', encoding='utf-8')
        (target / 'config.toml').write_text(
            '[model]\nref="task_service.replay_environment:FixtureModel"\n'
            '[tools]\nrecord_response="task_service.replay_environment:record_response"\n', encoding='utf-8')
        models[agent] = FixtureModel(responses=responses[agent])
    policies = RuntimePolicies(config_dir=config, model_factory=models.__getitem__)
    try:
        async with open_runtime([topic], directory / 'state', policies=policies) as runtime:
            try:
                handle = await runtime.submit(topic.topic, sample['inputs'], workspace_root=artifacts)
            except WorkflowError as exc:
                if exc.code != 'INVALID_INPUT':
                    raise
                return {'task_id': None, 'status': 'rejected', 'output_digest': None, 'passed': False,
                        'failure': {'stage': 'admission', 'code': exc.code}, 'nodes': [], 'artifacts': []}
            record = await runtime.wait(handle.task_id)
    except (WorkflowError, ValueError, TypeError, KeyError) as exc:
        raise Unverifiable('invalid_workflow_or_sample') from exc
    if any(model.missing for model in models.values()):
        raise Unverifiable('recorded_response_unavailable')
    failure = record.failure or {}
    if failure.get('stage') == 'agent' or failure.get('code') in {'STORE_UNAVAILABLE', 'WORKFLOW_FAILED'}:
        raise Unverifiable('replay_execution_failed')
    # The reference compares JSON values including their types (False != 0).
    actual = digest(record.result)
    return {'task_id': record.task_id, 'status': record.status, 'output_digest': actual,
            'passed': record.status == 'succeeded' and actual == digest(expected),
            'failure': {key: failure[key] for key in ('code', 'node_key', 'stage', 'reason') if key in failure},
            'nodes': [{'key': node.node_key, 'status': node.status} for node in record.nodes],
            'artifacts': sorted(sha256(file.read_bytes()).hexdigest() for file in artifacts.iterdir())}


async def compare(*, repo, baseline, candidate, topic_path, samples, criteria, responses):
    """Read inputs once. Each sample/version execution owns a fresh state and artifact directory."""
    receipt = {'format': 1, 'status': 'unverifiable', 'samples': []}
    try:
        before, after = _commit(repo, baseline), _commit(repo, candidate)
        refs = {'baseline': before, 'candidate': after, 'topic_path': topic_path}
        receipt['references'] = refs
        changes = _git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--ignore-submodules=none',
                       '--name-only', '-z', before, after, '--').split(b'\0')
        if any(path and path != topic_path.encode() for path in changes):
            raise Unverifiable('change_outside_isolated_topic')
        versions = [_read_topic(repo, rev, topic_path) for rev in (before, after)]
        samples = _read_json(samples, 'sample')
        criteria = _read_json(criteria, 'criteria')
        responses = _read_json(responses, 'responses')
        if not isinstance(samples, list):
            raise Unverifiable('sample_unavailable')
        # Dict bindings retain insertion order when formatted in a production prompt.
        samples_ref = digest(samples, sort_keys=False)
        samples = [_resolve_sample(row, before, topic_path, versions[0][1]) for row in samples]
        _validate(samples, criteria, responses)
        environment = {'adapter': 'declarative-topic-recorded-responses-v1',
                       'code': environment_sources(), 'python': platform.python_version(),
                       'platform': platform.platform(),
                       'packages': digest(sorted((dist.metadata['Name'], dist.version) for dist in distributions())),
                       'responses': digest(responses)}
        refs.update(samples=samples_ref, criteria=digest(criteria), environment=environment)
        receipt['comparison_id'] = digest(refs)
        with TemporaryDirectory(prefix='topic-replay-') as tmp, tracing_context(enabled=False):
            for index, sample in enumerate(samples):
                case = sample['case']
                expected = criteria[case]
                row = {'case': case, 'sample_digest': digest(sample, sort_keys=False), 'expected_digest': digest(expected)}
                receipt['samples'].append(row)
                for side, (topic, _) in zip(('baseline', 'candidate'), versions, strict=True):
                    row[side] = await _run_case(topic, sample, expected, responses, Path(tmp) / str(index) / side)
                observed = row['baseline']
                baseline_passed = sample.get('baseline_passed', sample['baseline_status'] == 'succeeded')
                row['reproduced'] = (observed['status'] == sample['baseline_status'] and observed['passed'] == baseline_passed
                                     and all(observed['failure'].get(key) == value
                                             for key, value in sample.get('baseline_failure', {}).items()))
                row['regression'] = observed['passed'] and not row['candidate']['passed']
        if not all(row['reproduced'] for row in receipt['samples']):
            raise Unverifiable('baseline_not_reproduced')
        receipt['status'] = ('passed' if all(row['candidate']['passed'] for row in receipt['samples']) else 'rejected')
    except Unverifiable as exc:
        receipt['reason'] = str(exc)
    except (OSError, RecursionError, UnicodeError, OverflowError, ValueError):
        receipt['reason'] = 'replay_material_or_environment_unavailable'
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('repo', 'baseline', 'candidate', 'topic-path', 'samples', 'criteria', 'responses'):
        parser.add_argument('--' + field, required=True)
    receipt = asyncio.run(compare(**vars(parser.parse_args())))
    print(json.dumps(receipt, ensure_ascii=True, indent=2))
    return {'passed': 0, 'rejected': 1, 'unverifiable': 2}[receipt['status']]


if __name__ == '__main__':
    raise SystemExit(main())
