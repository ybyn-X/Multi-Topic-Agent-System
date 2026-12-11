"""The same read-only Git/fixture boundary used by the CLI handles failures and regressions."""
import asyncio
from hashlib import sha256
import json
import subprocess
import sys
import tomllib

import pytest

from examples.compare_replays import TOPIC, TOPIC_PATH, demo, fixtures
from task_service.replay_compare import compare


def test_dual_sample_replay_preserves_production(tmp_path):
    receipt = asyncio.run(demo(tmp_path))
    assert receipt['production_before'] == receipt['production_after']
    good, bad = receipt['fixed'], receipt['regressed']
    assert good['comparison_id'] != bad['comparison_id']
    for report in good, bad:
        assert all(row['reproduced'] for row in report['samples'])
        assert report['samples'][0]['baseline']['failure']['code'] == 'NODE_FAILED'
        assert all(row[side]['artifacts'] for row in report['samples'] for side in ('baseline', 'candidate'))
    assert good['samples'][1]['candidate']['passed']
    assert bad['samples'][1]['candidate']['status'] == 'succeeded'
    assert bad['samples'][1]['regression']


def test_new_criteria_and_unreproduced_baseline(tmp_path):
    args, (good, _) = fixtures(tmp_path)
    original = asyncio.run(compare(**args, candidate=good))
    expected = json.loads(args['criteria'].read_bytes())
    expected['missing-sample']['accepted'] = 1  # JSON boolean true differs from 1.
    args['criteria'].write_text(json.dumps(expected))
    changed = asyncio.run(compare(**args, candidate=good))
    assert changed['status'] == 'rejected'
    assert changed['comparison_id'] != original['comparison_id']
    wrong_base = asyncio.run(compare(**{**args, 'baseline': good}, candidate=good))
    assert wrong_base['reason'] == 'baseline_not_reproduced'


def test_missing_or_unisolatable_input(tmp_path):
    args, (good, _) = fixtures(tmp_path)
    missing = asyncio.run(compare(**{**args, 'samples': tmp_path / 'missing.json'}, candidate=good))
    assert missing['reason'] == 'sample_unavailable'
    args['responses'].write_text('{"reader": {}}')
    report = asyncio.run(compare(**args, candidate=good))
    assert report['reason'] == 'recorded_response_unavailable'


@pytest.mark.parametrize(('extra_file', 'reason'), [
    ('module.py', 'change_outside_isolated_topic'), (TOPIC_PATH, 'history_fixture_unavailable'),
])
def test_unsupported_change_is_unverifiable(tmp_path, extra_file, reason):
    args, _ = fixtures(tmp_path)
    checkout = tmp_path / 'fixture'
    if extra_file == TOPIC_PATH:
        source = TOPIC.replace('MODE', 'fallback').replace('text = "str"', 'text = "str"\nhistory = "list"')
        source = source.replace('field="text"}]', 'field="text"}, {name="history", field="history"}]\nhistory_binding="history"')
    else:
        source = 'raise AssertionError("candidate module must never be imported")'
    (checkout / extra_file).write_text(source, encoding='utf-8')
    subprocess.run(['git', '-C', str(checkout), 'add', '--', extra_file], check=True)
    subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                    '-c', 'commit.gpgSign=false', '-c', 'core.hooksPath=disabled-hooks',
                    '-C', str(checkout), 'commit', '--quiet', '-m', 'out of scope'], check=True)
    report = asyncio.run(compare(**{**args, 'repo': checkout}, candidate='HEAD'))
    assert report['reason'] == reason and report['status'] == 'unverifiable'


def test_private_archive_requires_matching_revision_and_topic_blob(tmp_path):
    args, (good, _) = fixtures(tmp_path)
    rows = json.loads(args['samples'].read_bytes())
    raw = tomllib.loads(TOPIC.replace('MODE', 'strict'))
    definition = {'format': 2, 'topic': 'sample-check', 'revision': args['baseline'],
                  'source': {'kind': 'toml', 'ref': TOPIC_PATH}, 'files': {TOPIC_PATH: raw}}
    version = sha256(json.dumps(definition, separators=(',', ':')).encode()).hexdigest()
    archive = {'replayable': True, 'topic': rows[0].pop('topic'), 'inputs': rows[0].pop('inputs'),
               'code': {'revision': args['baseline']}, 'definition': definition, 'execution_version': version}
    rows[0]['archive'] = archive
    rows[0]['baseline_failure'] = {'code': 'NODE_FAILED', 'node_key': 'check', 'stage': 'output'}
    args['samples'] = tmp_path / 'archived.json'
    args['samples'].write_text(json.dumps(rows))
    report = asyncio.run(compare(**args, candidate=good))
    assert report['status'] == 'passed', report
    rows[0]['baseline_failure']['node_key'] = 'unrelated'
    args['samples'].write_text(json.dumps(rows))
    assert asyncio.run(compare(**args, candidate=good))['reason'] == 'baseline_not_reproduced'
    raw['result_node'] = 'different'
    args['samples'].write_text(json.dumps(rows))
    assert asyncio.run(compare(**args, candidate=good))['reason'] == 'archive_baseline_mismatch'
    archive['replayable'] = False
    args['samples'].write_text(json.dumps(rows))
    assert asyncio.run(compare(**args, candidate=good))['reason'] == 'archived_sample_unavailable'


def commit_topic(checkout, source):
    (checkout / TOPIC_PATH).write_text(source, encoding='utf-8')
    subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                    '-c', 'commit.gpgSign=false', '-c', 'core.hooksPath=disabled-hooks',
                    'commit', '--quiet', '-am', 'update topic'], check=True)
    return subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()


def test_mapping_input_order_binds_both_receipt_ids(tmp_path):
    args, _ = fixtures(tmp_path)
    args['repo'] = tmp_path / 'fixture'
    topic = TOPIC.replace('text = "str"', 'text = "dict"')
    args['baseline'] = commit_topic(args['repo'], topic.replace('MODE', 'strict'))
    candidate = commit_topic(args['repo'], topic.replace('MODE', 'fallback'))
    rows = json.loads(args['samples'].read_bytes())
    rows[0]['inputs']['text'] = {'first': 1, 'second': 2}
    rows[1]['inputs']['text'] = {'control': 3}
    reversed_text = {'second': 2, 'first': 1}
    expected = json.loads(args['criteria'].read_bytes())
    table = {}
    for text in (rows[0]['inputs']['text'], reversed_text, rows[1]['inputs']['text']):
        control = 'control' in text
        table[f'strict {text}'] = json.dumps(expected['valid-sample'] if control else {})
        wanted = 'valid-sample' if control or next(iter(text)) == 'second' else 'missing-sample'
        table[f'fallback {text}'] = json.dumps(expected[wanted])
    args['responses'].write_text(json.dumps({'reader': table}))
    args['samples'] = tmp_path / 'ordered.json'
    args['samples'].write_text(json.dumps(rows))
    first = asyncio.run(compare(**args, candidate=candidate))
    rows[0]['inputs']['text'] = reversed_text
    args['samples'].write_text(json.dumps(rows))
    second = asyncio.run(compare(**args, candidate=candidate))
    assert (first['status'], second['status']) == ('passed', 'rejected')
    assert first['comparison_id'] != second['comparison_id']
    assert first['samples'][0]['sample_digest'] != second['samples'][0]['sample_digest']


def test_candidate_input_rejection_records_each_sample(tmp_path):
    args, _ = fixtures(tmp_path)
    args['repo'] = tmp_path / 'fixture'
    topic = TOPIC.replace('MODE', 'fallback').replace('text = "str"', 'text = "str"\nlocale = "str"')
    candidate = commit_topic(args['repo'], topic)
    rows = json.loads(args['samples'].read_bytes())
    args['samples'] = tmp_path / 'control-first.json'
    args['samples'].write_text(json.dumps(list(reversed(rows))))
    report = asyncio.run(compare(**args, candidate=candidate))
    assert report['status'] == 'rejected', report
    assert [row['case'] for row in report['samples']] == ['valid-sample', 'missing-sample']
    assert [row['regression'] for row in report['samples']] == [True, False]
    for row in report['samples']:
        assert row['reproduced']
        observation = row['candidate']
        assert observation['status'] == 'rejected' and not observation['passed']
        assert observation['failure'] == {'code': 'INVALID_INPUT', 'stage': 'admission'}
        assert observation['task_id'] is None and observation['nodes'] == observation['artifacts'] == []
    wrong_baseline = asyncio.run(compare(**{**args, 'baseline': candidate}, candidate=candidate))
    assert wrong_baseline['status'] == 'unverifiable'


def test_partial_clone_requires_local_objects(tmp_path):
    args, (good, _) = fixtures(tmp_path)
    source = args['repo']
    subprocess.run(['git', '-C', str(source), 'config', 'uploadpack.allowFilter', 'true'], check=True)
    partial = tmp_path / 'partial.git'
    subprocess.run(['git', 'clone', '--bare', '--filter=blob:none', source.as_uri(), str(partial)], check=True)
    before = subprocess.check_output(['git', '-C', str(partial), 'rev-list', '--objects', '--all', '--missing=print'])
    assert any(line.startswith(b'?') for line in before.splitlines())
    report = asyncio.run(compare(**{**args, 'repo': partial}, candidate=good))
    after = subprocess.check_output(['git', '-C', str(partial), 'rev-list', '--objects', '--all', '--missing=print'])
    assert report['status'] == 'unverifiable' and report['reason'] == 'revision_or_blob_unavailable'
    assert before == after


def test_cli_reports_malformed_material(tmp_path):
    args, (good, _) = fixtures(tmp_path)
    args['criteria'].write_text('NaN')
    argv = [sys.executable, '-m', 'task_service.replay_compare']
    for key, value in {**args, 'candidate': good}.items():
        argv.extend(['--' + key.replace('_', '-'), str(value)])
    result = subprocess.run(argv, capture_output=True)
    assert result.returncode == 2 and json.loads(result.stdout)['reason'] == 'criteria_unavailable'
