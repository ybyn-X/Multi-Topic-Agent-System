"""Independent Git ownership, bounded attempts and matching inspection/replay materials."""
import json
import os
from pathlib import Path
import subprocess
import threading

import pytest

from task_service.repair import check_scope, digest, dispatch, git, prepare
from task_service.repair_pi import RepairStopped, edit_with_pi
from workflow_runtime.contracts import WorkflowError


@pytest.fixture
def repair(tmp_path):
    repo = tmp_path / 'source'
    repo.mkdir()
    git(repo, 'init', '--template=')
    folder = repo / 'config' / 'topics'
    folder.mkdir(parents=True)
    name = 'config/topics/sample.toml'
    (repo / name).write_bytes(b'value = "old"\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'baseline')
    base = git(repo, 'rev-parse', 'HEAD').decode().strip()
    trigger = dict(task_id='original', topic='sample', seq=2, kind='node.failed', snapshot_id='snapshot')
    investigation = dict(investigation_id='inspection', status='succeeded', trigger=trigger,
                         conclusion=dict(trigger=trigger, decision='repairable', expected_behavior='new',
                                         reason='old', evidence_seqs=[2]))
    definition = dict(topic='sample', revision=base, config_dir='.', source={'kind': 'toml', 'ref': 'topics/sample.toml'},
                      files={'topics/sample.toml': {'value': 'old'}})
    replay = dict(replayable=True, task_id='original', topic='sample', execution_version='accepted',
                  code={'revision': base}, definition=definition, inputs={'text': 'authorized sample'})
    request, _ = prepare(investigation, replay)
    return repo, name, request, definition, investigation, replay


def test_dedup_pins_one_parented_candidate_and_sample(repair, tmp_path):
    repo, name, request, definition, *_ = repair
    calls = []

    def editor(workspace, paths, prompt):
        calls.append(prompt)
        assert paths == [name] and 'authorized sample' in prompt
        assert not (workspace / '.git').exists() and workspace != repo
        (workspace / name).write_bytes(b'value = "new"\n')

    args = (tmp_path / 'state', repo, request, definition, [name], 2, editor, 'config')
    record = dispatch(*args)
    assert record == dispatch(*args)
    assert record['attempts'] == len(calls) == 1 and record['changed_paths'] == [name]
    candidate = Path(record['repository'])
    assert git(candidate, 'rev-parse', 'HEAD^').decode().strip() == request['baseline']
    assert git(candidate, 'rev-parse', 'HEAD').decode().strip() == record['candidate']
    assert b'new' in git(candidate, 'show', 'HEAD:' + name) and 'value = "new"' in record['diff']
    assert digest(json.loads(Path(record['sample_file']).read_text(encoding='utf-8'))) == record['sample_ref']
    assert not git(repo, 'status', '--porcelain') and git(repo, 'branch', '--list', 'candidate') == b''
    with pytest.raises(ValueError, match='different materials'):
        dispatch(*args[:2], {**request, 'sample': 'changed'}, *args[3:])


@pytest.mark.parametrize(('error', 'attempts'), [('harness_failed', 2), ('timeout', 1), ('scope_violation', 1),
                                                 ('no_changes', 2)])
def test_stops_with_durable_reason_and_unchanged_production(repair, tmp_path, error, attempts):
    repo, name, request, definition, *_ = repair
    calls = []

    def fail(workspace, paths, prompt):
        calls.append(workspace)
        if error == 'scope_violation':
            (workspace / 'outside-scope').write_bytes(b'wrong')
        elif error != 'no_changes':
            raise RepairStopped(error)

    args = (tmp_path / 'state', repo, request, definition, [name], 2, fail, 'config')
    record = dispatch(*args)
    assert record['status'] == 'manual' and record['reason'] == error
    assert dispatch(*args) == record and record['attempts'] == len(calls) == attempts
    assert all(not path.exists() for path in calls)
    assert not git(repo, 'status', '--porcelain') and git(repo, 'rev-parse', 'HEAD').decode().strip() == request['baseline']


def test_archive_root_and_scope_must_match_admitted_files(repair, tmp_path):
    repo, name, request, definition, *_ = repair
    def never(*args):
        pytest.fail('the editor received a mismatched baseline')

    for label, prefix, expected in [('missing', '.', 'baseline_content_unavailable'),
                                    ('drifted', 'config', 'baseline_content_mismatch')]:
        definition['files']['topics/sample.toml']['value'] = 'hot-reloaded'
        result = dispatch(tmp_path / label, repo, request, definition, [name], 1, never, prefix)
        assert result['reason'] == expected
    for invalid in ('../elsewhere', '/root', '.git/config', 'file:stream', 'CON', 'folder\\name', 'a/./b'):
        with pytest.raises(ValueError):
            check_scope([invalid])
    with pytest.raises(ValueError, match='separate'):
        dispatch(repo / 'state', repo, request, definition, [name], 1, never)


def test_rejects_crossed_materials_before_editing(repair):
    _, _, _, _, investigation, replay = repair
    for changes in [{'replayable': False}, {'task_id': 'other'}, {'topic': 'other'}]:
        with pytest.raises(ValueError):
            prepare(investigation, {**replay, **changes})
    for decision in ('needs_input', 'transient'):
        with pytest.raises(ValueError):
            prepare({**investigation, 'conclusion': {**investigation['conclusion'], 'decision': decision}}, replay)
    release = replay['code']['revision']
    trigger = dict(kind='host.unavailable', release=release, outage_id='outage', seq=1)
    host = {**investigation, 'trigger': trigger, 'conclusion': {**investigation['conclusion'], 'trigger': trigger},
            'host_reproduction': dict(release=release, steps='start', observed='fails', expected='ready')}
    request, _ = prepare(host, None)
    assert request['baseline'] == release and 'task_id' not in request['conclusion']['trigger']
    with pytest.raises(ValueError):
        prepare(host, replay)
    host['host_reproduction']['release'] = 'different'
    with pytest.raises(ValueError):
        prepare(host, None)


def test_concurrent_dispatch_has_one_edit_owner(repair, tmp_path):
    repo, name, request, definition, *_ = repair
    entered, release = threading.Event(), threading.Event()
    def editor(workspace, paths, prompt):
        entered.set()
        assert release.wait(15)
        (workspace / name).write_bytes(b'fixed\n')
    args = (tmp_path / 'state', repo, request, definition, [name], 1, editor, 'config')
    results = []
    worker = threading.Thread(target=lambda: results.append(dispatch(*args)))
    worker.start()
    try:
        assert entered.wait(15)
        with pytest.raises(WorkflowError, match='STORE_IN_USE'):
            dispatch(*args)
    finally:
        release.set()
        worker.join(15)
    assert len(results) == 1 and dispatch(*args) == results[0]


def test_pi_process_has_only_repair_binding_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv('TASK_API_TOKEN', 'production-secret')
    monkeypatch.setenv('REPAIR_MODEL_API_KEY', 'separate-test-key')
    monkeypatch.setattr('task_service.repair_pi.shutil.which', lambda name: '/node')
    cli = tmp_path / 'cli.js'
    cli.touch()
    def blocked(command, *, cwd, env, input, stdout, stderr, timeout):
        assert 'TASK_API_TOKEN' not in env and env['REPAIR_MODEL_API_KEY'] == 'separate-test-key'
        assert json.loads(env['REPAIR_PATHS']) == ['one.txt']
        assert '--no-builtin-tools' in command and '--no-mcp' in command and 'repair_edit' in command
        assert env['HOME'] != str(tmp_path) and timeout == 3
        raise subprocess.TimeoutExpired(command, timeout)
    monkeypatch.setattr('task_service.repair_pi.subprocess.run', blocked)
    with pytest.raises(RepairStopped, match='timeout'):
        edit_with_pi(tmp_path, ['one.txt'], 'neutral', cli=cli, model='test', endpoint='http://localhost/v1', timeout=3)


def test_git_link_never_becomes_an_editable_file(repair, tmp_path):
    repo, name, request, _, *_ = repair
    blob = git(repo, 'hash-object', '-w', '--stdin', data=b'../production').decode().strip()
    git(repo, 'update-index', '--cacheinfo', '120000', blob, name)
    tree = git(repo, 'write-tree').decode().strip()
    request['baseline'] = git(repo, 'commit-tree', tree, '-p', request['baseline'], '-m', 'link fixture').decode().strip()
    outcome = dispatch(tmp_path / 'state', repo, request, None, [name], 1, lambda *args: pytest.fail('editor launched'))
    assert outcome['status'] == 'manual' and outcome['reason'] == 'scope_file_unavailable'


def test_interruption_requires_manual_review_without_redispatch(repair, tmp_path):
    repo, name, request, definition, *_ = repair
    def interrupt(*args):
        raise KeyboardInterrupt
    args = (tmp_path / 'state', repo, request, definition, [name], 3, interrupt, 'config')
    with pytest.raises(KeyboardInterrupt):
        dispatch(*args)
    record = dispatch(*args)
    assert record['status'] == 'manual' and record['reason'] == 'interrupted' and record['attempts'] == 1


def test_actual_host_monitor_report_hands_off_its_pinned_reproduction(repair, tmp_path, monkeypatch):
    import asyncio
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from examples.inspect_failures import SampleModel
    from task_service import host_monitor
    from workflow_runtime import RuntimePolicies
    from workflow_runtime.inspection import open_inspection_runtime

    repo, name, original, *_ = repair
    sample = dict(release=original['baseline'], steps='Start.', observed='Bad value.', expected='Set value to new.')

    class HostInspector(SampleModel):
        def _generate(self, messages, **kwargs):
            case = json.loads(messages[-1].content)
            answer = dict(decision='repairable', reason='Bad sample configuration.', expected_behavior=sample['expected'],
                          evidence_seqs=[fact['seq'] for fact in case['evidence']])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(answer)))])

    async def investigate():
        monitor = tmp_path / 'monitor'
        revision = tmp_path / 'REVISION'
        revision.write_text(sample['release'], encoding='ascii')
        monkeypatch.setattr(host_monitor, 'probe_health', lambda port: 'unreachable')
        outage = host_monitor.observe(monitor, 8765, revision)['outage_id']
        sample_file = tmp_path / 'reproduction.json'
        sample_file.write_text(json.dumps(sample), encoding='utf-8')
        policies = RuntimePolicies(model_factory=lambda _: HostInspector())
        async with open_inspection_runtime(monitor / 'inspections', host_outages=True, policies=policies) as runtime:
            await host_monitor.inspect_pending(monitor, runtime, outage_id=outage, sample_file=sample_file)
        revision.write_text('c' * 40, encoding='ascii')
        host_monitor.observe(monitor, 8765, revision)
        row, = (await host_monitor.report(monitor))['outages']
        assert row['release'] != sample['release']
        return row

    row = asyncio.run(investigate())
    request, definition = prepare(row, None)
    assert request['baseline'] == sample['release'] and request['sample'] == sample
    assert 'task_id' not in request['conclusion']['trigger']
    result = dispatch(tmp_path / 'repairs', repo, request, definition, [name], 1,
                      lambda workspace, paths, prompt: (workspace / name).write_bytes(b'value="new"\n'))
    assert result['status'] == 'candidate' and result['trigger']['outage_id'] == row['outage_id']


def test_nested_toml_types_and_portable_unicode_paths(repair, tmp_path):
    repo, _, request, definition, *_ = repair
    archive_name = 'topics/中性 样本.toml'
    git_name = 'config/' + archive_name
    (repo / git_name).write_text('[[limits]]\nvalues = [true, 2, 3.0]\n', encoding='utf-8')
    (repo / 'config/参考 说明.md').write_text('public instructions', encoding='utf-8')
    git(repo, 'add', 'config')
    git(repo, 'commit', '-m', 'Unicode topic and nested typed values')
    request['baseline'] = git(repo, 'rev-parse', 'HEAD').decode().strip()
    definition['source']['ref'] = archive_name
    definition['files'] = {'参考 说明.md': 'public instructions', archive_name: {}}
    for label, values in [('bool-to-int', [1, 2, 3.0]), ('int-to-float', [True, 2.0, 3.0]),
                          ('float-to-int', [True, 2, 3])]:
        definition['files'][archive_name] = {'limits': [{'values': values}]}
        outcome = dispatch(tmp_path / label, repo, request, definition, [git_name], 1,
                           lambda *args: pytest.fail('typed baseline drift reached editor'), 'config')
        assert outcome['status'] == 'manual' and outcome['reason'] == 'baseline_content_mismatch'

    definition['files'][archive_name] = {'limits': [{'values': [True, 2, 3.0]}]}
    def edit(workspace, paths, prompt):
        assert paths == [git_name] and not (workspace / 'config/参考 说明.md').exists()
        (workspace / git_name).write_bytes(b'fixed = true\n')
    result = dispatch(tmp_path / 'matched', repo, request, definition, [git_name], 1, edit, 'config')
    assert result['changed_paths'] == [git_name]
    assert git(Path(result['repository']), 'show', result['candidate'] + ':' + git_name) == b'fixed = true\n'
    for bad in (r'C:\source\a', '//server/share', '正常/../escape', '.GiT/config', 'git~1/config', 'a//b', '尾部.',
                '尾部 ', 'CON.txt', 'COM1', 'NUL', 'x:y', 'bad?/file', 'control\x01', 'wild*'):
        with pytest.raises(ValueError):
            check_scope([bad])


def expose(path):
    if os.name == 'nt':
        rights = '(OI)(CI)RX' if path.is_dir() else 'R'
        subprocess.run(['icacls', str(path), '/grant', '*S-1-1-0:' + rights], check=True, capture_output=True)
    else:
        path.chmod(0o1777 if path.is_dir() else 0o644)


def public_access(path):
    if os.name != 'nt':
        return bool(path.stat().st_mode & 0o077)
    command = r"""
$p = $env:ACL_TEST_PATH
$s = if ([IO.Directory]::Exists($p)) { [IO.Directory]::GetAccessControl($p) } else { [IO.File]::GetAccessControl($p) }
foreach ($ace in $s.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
    if ($ace.AccessControlType -eq 'Allow') { $ace.IdentityReference.Value }
}
"""
    sids = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                   env={**os.environ, 'ACL_TEST_PATH': str(path)}, text=True).splitlines()
    assert sids
    return bool({'S-1-1-0', 'S-1-5-11', 'S-1-5-32-545'}.intersection(sids))


def test_shared_parent_does_not_expose_repair_state_or_atomic_materials(repair, tmp_path):
    repo, name, request, definition, *_ = repair
    parent = tmp_path / 'shared'
    parent.mkdir()
    expose(parent)
    assert public_access(parent)
    state = parent / 'repair-state'
    original_mask = os.umask(0o022)
    try:
        result = dispatch(state, repo, request, definition, [name], 1,
                          lambda work, paths, prompt: (work / name).write_bytes(b'updated\n'), 'config')
    finally:
        os.umask(original_mask)
    sample = Path(result['sample_file'])
    for private in (state, sample.parent, sample, sample.parent / 'receipt.json'):
        assert not public_access(private), private


@pytest.mark.parametrize('exposed', ['root', 'case', 'sample', 'receipt'])
def test_reuse_rejects_nonprivate_state_before_accessing_materials(repair, tmp_path, exposed):
    from task_service.repair_storage import protect
    repo, name, request, definition, *_ = repair
    state = tmp_path / 'repair-state'
    case = state / digest(request['investigation_id'])
    protect([state, case])
    target = {'root': state, 'case': case, 'sample': case / 'sample.json', 'receipt': case / 'receipt.json'}[exposed]
    if exposed in ('sample', 'receipt'):
        target.write_text('existing data', encoding='utf-8')
    expose(target)
    with pytest.raises(ValueError, match='private'):
        dispatch(state, repo, request, definition, [name], 1, lambda *a: pytest.fail('editor launched'), 'config')
    if exposed in ('sample', 'receipt'):
        assert target.read_text(encoding='utf-8') == 'existing data'
    assert not (case / 'workflows.lock').exists()


def test_atomic_private_json_preserves_prior_file_on_serialization_failure(tmp_path):
    from task_service.repair_storage import protect, save_json
    private = tmp_path / 'private'
    protect([private])
    sample = private / 'sample.json'
    assert save_json(sample, {'value': 'old'}) == {'value': 'old'}
    with pytest.raises(TypeError):
        save_json(sample, {'partial': 1, 'invalid': object()})
    assert sample.read_text(encoding='utf-8') == '{"value": "old"}'
    assert list(private.iterdir()) == [sample]


def test_workflow_refuses_public_state_before_creating_runtime(repair, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from task_service.repair import run

    repo, _, _, _, investigation, replay = repair
    case_file, replay_file = tmp_path / 'investigation.json', tmp_path / 'authorized.json'
    case_file.write_text(json.dumps(investigation), encoding='utf-8')
    replay_file.write_text(json.dumps(replay), encoding='utf-8')
    state = tmp_path / 'public-state'
    state.mkdir()
    expose(state)
    args = SimpleNamespace(state=state, repo=repo, investigation=case_file, replay=replay_file, timeout=1)
    with pytest.raises(ValueError, match='private'):
        asyncio.run(run(args))
    assert list(state.iterdir()) == []
