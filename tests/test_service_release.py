"""A merge, a passing replay and a matching live baseline are independently required."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import tomllib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from deploy import release as publisher
from deploy.release import prepare
from examples.compare_replays import fixtures, TOPIC, TOPIC_PATH
from task_service.__main__ import application, RUNTIME
from task_service.release import activate, locked_record, merged_revision, read_record, ReleaseError, save_json
from task_service.repair import digest, git
from tests.test_service_replay import admit, instance, receipt
from tests.test_service_topics import AUTH


def put(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


@pytest.fixture
def publication(tmp_path):
    data, (candidate, _) = fixtures(tmp_path)
    base, repo = data['baseline'], data['repo']
    git(repo, 'update-ref', 'refs/heads/main', base)
    rows = json.loads(data['samples'].read_bytes())
    definition = {'format': 2, 'topic': 'sample-check', 'revision': base, 'config_dir': 'config',
                  'source': {'kind': 'toml', 'ref': TOPIC_PATH},
                  'files': {TOPIC_PATH: tomllib.loads(TOPIC.replace('MODE', 'strict'))}}
    version = sha256(json.dumps(definition, separators=(',', ':')).encode()).hexdigest()
    inputs = rows[0].pop('inputs')
    rows[0]['archive'] = dict(replayable=True, inputs=inputs, task_id='original', topic=rows[0].pop('topic'),
                              definition=definition, code={'revision': base}, execution_version=version)
    trigger = dict(kind='node.failed', task_id='original', seq=3, topic='sample-check', snapshot_id='snapshot')
    conclusion = dict(decision='repairable', trigger=trigger, evidence_seqs=[3],
                      reason='Missing sample.', expected_behavior='Use fallback.')
    investigation = dict(investigation_id='case', trigger=trigger, conclusion=conclusion, status='succeeded')
    repair = dict(status='candidate', baseline=base, candidate=candidate, changed_paths=[TOPIC_PATH],
                  allowed_paths=[TOPIC_PATH], trigger=trigger, evidence_seqs=[3], investigation_id='case',
                  sample_ref=digest(inputs), execution_version=version)
    data.update(investigation=put(tmp_path / 'inspection.json', investigation), state_dir=tmp_path / 'state',
                samples=put(tmp_path / 'archives.json', rows), repair=put(tmp_path / 'repair.json', repair))
    data['state_dir'].mkdir()
    return SimpleNamespace(**data)


def test_review_is_bound_to_investigation_and_replay(publication):
    args = publication
    args.topic_path = 'fixtures/topics/sample-check.toml'
    with pytest.raises(ReleaseError, match='topic_path_mismatch'):
        asyncio.run(prepare(args))
    args.topic_path = ''
    first = asyncio.run(prepare(args))
    assert first['status'] == 'awaiting_merge'
    assert asyncio.run(prepare(args)) == first
    rows = json.loads(args.samples.read_bytes())
    rows[0]['archive']['task_id'] = 'unrelated'
    put(args.samples, rows)
    with pytest.raises(ReleaseError, match='investigated_sample_required'):
        asyncio.run(prepare(args))
    rows[0]['archive']['task_id'] = 'original'
    put(args.samples, rows)
    criteria = json.loads(args.criteria.read_bytes())
    criteria['missing-sample']['accepted'] = False
    put(args.criteria, criteria)
    with pytest.raises(ReleaseError, match='review_material_changed'):
        asyncio.run(prepare(args))


def test_refused_or_stale_releases_do_not_publish(publication, tmp_path):
    args = publication
    result = asyncio.run(prepare(args))
    with locked_record(args.state_dir, result['release_id']) as path:
        record = read_record(path)
        snapshot = SimpleNamespace(replay_versions={'sample-check': {'execution_version': record['execution_version']}})
        settings = SimpleNamespace(config_dir=tmp_path / 'production', release_config_root='config')
        target = settings.config_dir / 'topics/sample-check.toml'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'locally changed')
        def apply(value):
            return activate(path, value, snapshot=snapshot, settings=settings, runtime=None, build=None)
        with pytest.raises(ReleaseError, match='awaiting_merge'):
            apply(record)
        wrong = git(args.repo, 'commit-tree', record['baseline'] + '^{tree}', '-p', record['baseline'],
                    '-m', 'Different main content').decode().strip()
        git(args.repo, 'update-ref', 'refs/heads/main', wrong)
        with pytest.raises(ReleaseError, match='main_content_mismatch'):
            apply(record)
        git(args.repo, 'update-ref', 'refs/heads/main', record['candidate'])
        assert merged_revision(record) == record['candidate']
        for status in ('rejected', 'replay_failed', 'upgrade_required'):
            assert apply({**record, 'status': status}) is snapshot
        with pytest.raises(ReleaseError, match='production_baseline_changed'):
            apply(record)
        assert read_record(path)['status'] == 'merged'
        assert target.read_bytes() == b'locally changed'


def test_failed_replay_and_package_handoff(publication):
    args = publication
    criteria = json.loads(args.criteria.read_bytes())
    criteria['missing-sample']['accepted'] = False
    put(args.criteria, criteria)
    assert asyncio.run(prepare(args))['status'] == 'replay_failed'
    fixture = args.repo.parent / 'upgrade'
    git(args.repo, 'clone', '--no-local', '--branch', 'main', '.', str(fixture))
    (fixture / 'service.toml').write_text('port=8000\n', encoding='utf-8')
    git(fixture, 'add', 'service.toml')
    git(fixture, 'commit', '-m', 'Change startup-only port')
    head = git(fixture, 'rev-parse', 'HEAD').decode().strip()
    git(args.repo, 'fetch', str(fixture), head)
    receipt = json.loads(args.repair.read_bytes())
    receipt.update(candidate=head, allowed_paths=['service.toml'], changed_paths=['service.toml'])
    put(args.repair, receipt)
    assert asyncio.run(prepare(args))['status'] == 'upgrade_required'


def test_publish_rejects_another_git_config_root(publication):
    args = publication
    rows = json.loads(args.samples.read_bytes())
    archive = rows[0]['archive']
    archive['definition']['git_topic_path'] = 'stage/topics/sample-check.toml'
    archive['execution_version'] = sha256(json.dumps(archive['definition'], separators=(',', ':')).encode()).hexdigest()
    repair = json.loads(args.repair.read_bytes())
    repair['execution_version'] = archive['execution_version']
    put(args.samples, rows)
    put(args.repair, repair)
    with pytest.raises(ReleaseError, match='topic_path_mismatch'):
        asyncio.run(prepare(args))


def test_http_publish_io_failure_and_lost_acknowledgement(instance, tmp_path, monkeypatch):
    config, settings = instance
    target = config / 'topics/draft-review.toml'
    repo = tmp_path / 'protected'
    repo.mkdir()
    git(repo, 'init', '-b', 'main')
    name = 'config/topics/draft-review.toml'
    tracked = repo / name
    tracked.parent.mkdir(parents=True)
    old = target.read_bytes()
    tracked.write_bytes(old)
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'Old topic')
    base = git(repo, 'rev-parse', 'HEAD').decode().strip()
    tracked.write_bytes(old.replace(b'draft:{text}', b'fixed:{text}'))
    git(repo, 'commit', '-am', 'Reviewed topic')
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    release_id = digest([str(repo), head])
    state = tmp_path / 'state'
    route = '/admin/releases/' + release_id + '/apply'
    body = {'text': 'amber', 'retain_replay_input': True}

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            initial = await receipt(client, await admit(client, body))
            record = dict(status='awaiting_merge', topic='draft-review', topic_path=name, repo=str(repo),
                          execution_version=initial['execution_version'], baseline=base, candidate=head,
                          release_id=release_id, candidate_tree=git(repo, 'rev-parse', 'HEAD^{tree}').decode().strip())
            with locked_record(state, release_id, create=True) as path:
                save_json(path, record)
            assert (await client.post(route, headers={'Origin': str(client.make_url(''))})).status == 403
            with locked_record(state, release_id) as path:
                save_json(path, {**record, 'topic_path': 'stage/topics/draft-review.toml'})
            assert (await (await client.post(route, headers=AUTH)).json())['reason'] == 'topic_path_mismatch'
            with locked_record(state, release_id) as path:
                save_json(path, record)
            text = settings.read_text(encoding='utf-8')
            shutil.copytree(config, tmp_path / 'next-config')
            settings.write_text(text.replace('config_dir="config"', 'config_dir="next-config"'), encoding='utf-8')
            assert 'config_dir' in (await (await client.post('/admin/reload', headers=AUTH)).json())['restart_required']
            assert (await (await client.post(route, headers=AUTH)).json())['reason'] == 'service_restart_required'
            assert target.read_bytes() == (tmp_path / 'next-config/topics/draft-review.toml').read_bytes() == old
            settings.write_text(text, encoding='utf-8')
            assert (await (await client.post('/admin/reload', headers=AUTH)).json())['reloaded']
            def bad_factory(*_):
                raise RuntimeError('private factory diagnostics')
            with monkeypatch.context() as patch:
                patch.setattr('task_service.registry._load_workflow_definitions', bad_factory)
                response = await client.post(route, headers=AUTH)
                assert response.status == 409 and (await response.json())['reason'] == 'reload_failed'
                with locked_record(state, release_id) as path:
                    assert read_record(path)['reason'] == 'reload_failed'
            replace = Path.replace

            def fail_commit(staged, destination):
                if destination == target:
                    raise OSError('simulated file sharing violation')
                return replace(staged, destination)

            with monkeypatch.context() as patch:
                patch.setattr(Path, 'replace', fail_commit)
                response = await client.post(route, headers=AUTH)
                failed = await response.json()
                assert response.status == 409 and failed['status'] == 'merged' and failed['reason'] == 'reload_failed'
            assert target.read_bytes() == old
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            task = await admit(client, body)
            assert (await receipt(client, task))['execution_version'] == initial['execution_version']
            assert (await app[RUNTIME].wait(task)).result == {'answer': 'review:draft:amber'}
            with locked_record(state, release_id) as path:
                intent = read_record(path)
            active = await (await client.post(route, headers=AUTH)).json()
            assert active['status'] == 'active'
            # Re-create the durable state after a crash between file replacement and saving the receipt.
            with locked_record(state, release_id) as path:
                save_json(path, intent)
            git(repo, 'commit', '--allow-empty', '-m', 'Subsequent main update')
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            assert await (await client.post(route, headers=AUTH)).json() == active
            assert (await (await client.get('/topics', headers=AUTH)).json())['revision'] == 1
            new_task = await admit(client, body)
            assert (await app[RUNTIME].wait(new_task)).result == {'answer': 'review:fixed:amber'}
            restored = await receipt(client, new_task)
            assert restored['definition']['config_revision'] == head
            assert restored['code']['revision'] == initial['code']['revision']
    asyncio.run(scenario())


@pytest.mark.parametrize('decision', ['MERGED', 'CLOSED', 'AMENDED', 'ADVANCED'])
def test_follow_exact_pr_to_decision(publication, monkeypatch, decision):
    args = publication
    prepared = asyncio.run(prepare(args))
    args.id, args.pr, args.port = prepared['release_id'], 'https://github.com/example/topic/pull/1', 8765
    candidate = prepared['candidate']
    remote = args.repo.parent / 'upstream.git'
    git(args.repo, 'clone', '--bare', '--no-local', '.', str(remote))
    git(remote, 'update-ref', 'refs/heads/main', candidate)
    git(args.repo, 'remote', 'set-url', 'origin', 'git@github.com:example/topic.git')
    if decision == 'ADVANCED':
        later = git(remote, 'commit-tree', candidate + '^{tree}', '-p', candidate, '-m', 'Next merge').decode().strip()
        git(remote, 'update-ref', 'refs/heads/main', later)
    states = iter(['OPEN', decision])
    real_run = subprocess.run

    def local_github(command, **kwargs):
        if command[:4] == ['git', '-C', str(args.repo), 'fetch']:
            command = [str(remote) if token == 'origin' else token for token in command]
        if command[0] != 'gh':
            return real_run(command, **kwargs)
        assert command[1:4] == ['pr', 'view', args.pr]
        event = next(states)
        state = {'AMENDED': 'OPEN', 'ADVANCED': 'MERGED'}.get(event, event)
        return SimpleNamespace(stdout=json.dumps(dict(url=args.pr, state=state, baseRefName='main',
                                                      headRefOid='a'*40 if event == 'AMENDED' else candidate,
                                                      mergeCommit={'oid': candidate})))

    def wait_for_decision(_):
        with locked_record(args.state_dir, args.id) as path:
            record = read_record(path)
            assert record['pull_request'] == args.pr
            with pytest.raises(ReleaseError, match='awaiting_merge'):
                merged_revision(record)

    def deliver(port, release_id):
        assert port == args.port and release_id == args.id
        with locked_record(args.state_dir, args.id) as path:
            record = read_record(path)
            assert merged_revision(record) == record['confirmed_merge'] == candidate
        return {'status': 'delivered'}

    monkeypatch.setattr(subprocess, 'run', local_github)
    monkeypatch.setattr(publisher, 'sleep', wait_for_decision)
    monkeypatch.setattr(publisher, 'deliver', deliver)
    args.pr = 'https://github.com/different/topic/pull/1'
    with pytest.raises(ReleaseError, match='review_repository_mismatch'):
        publisher.follow(args)
    args.pr = 'https://github.com/example/topic/pull/1'
    result = publisher.follow(args)
    assert result['status'] == {'MERGED': 'delivered', 'CLOSED': 'rejected'}.get(decision, 'stale')
    if result['status'] == 'stale':
        with locked_record(args.state_dir, args.id) as path:
            assert read_record(path)['reason'] == result['reason']
        if decision == 'ADVANCED':
            assert result['observed_merge'] == candidate
