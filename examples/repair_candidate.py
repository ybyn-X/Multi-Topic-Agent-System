"""Exercise a real pi editing process with neutral task and host investigations in a fresh repository."""
import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import tomllib

from task_service.repair import git, run


async def demonstrate(directory, cli, endpoint, model):
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError('choose a new or empty demonstration directory')
    source = directory / 'source'
    source.mkdir()
    git(source, 'init', '--template=')
    topic_file, host_file = 'config/topics/sample-check.toml', 'service.toml'
    topic = '''topic = "sample-check"
result_node = "check"
edges = []
[input_fields]
text = "str"
[[nodes]]
key = "check"
agent = "reader"
input_bindings = [{name="text", field="text"}]
output_fields = ["sample", "accepted"]
prompt_template = "strict {text}"
'''
    (source / topic_file).parent.mkdir(parents=True)
    (source / topic_file).write_text(topic, encoding='utf-8')
    (source / host_file).write_text('port = 99999\n', encoding='utf-8')
    git(source, 'add', '.')
    git(source, 'commit', '-m', 'Neutral broken topic and host configuration')
    baseline = git(source, 'rev-parse', 'HEAD').decode().strip()
    for case, name in [('topic', topic_file), ('host', host_file)]:
        if case == 'topic':
            trigger = dict(kind='node.failed', seq=7, task_id='sample-task', topic='sample-check', snapshot_id='sample-snapshot')
            expected = 'Use the fallback mode for absent samples. Change prompt_template from strict {text} to fallback {text}.'
            reproduction = {}
            replay = dict(task_id='sample-task', topic='sample-check', execution_version='sample-version', replayable=True,
                          inputs={'text': '{}'}, definition=dict(topic='sample-check', revision=baseline,
                          config_dir='.', source={'kind': 'toml', 'ref': 'topics/sample-check.toml'},
                          files={'topics/sample-check.toml': tomllib.loads(topic)}), code=dict(kind='git', revision=baseline))
        else:
            trigger = dict(kind='host.unavailable', seq=1, outage_id='sample-outage', release=baseline)
            expected = 'Set the service port to the test port 8787.'
            reproduction = dict(host_reproduction=dict(release=baseline, steps='Start the sample service.',
                                observed='Invalid port 99999.', expected=expected))
            replay = None
        conclusion = dict(trigger=trigger, reason='Invalid sample configuration.', decision='repairable',
                          expected_behavior=expected, evidence_seqs=[1, 2] if case == 'host' else [7])
        investigation = dict(investigation_id=case + '-investigation', trigger=trigger, status='succeeded',
                             conclusion=conclusion, failure=None, **reproduction)
        path = directory / (case + '.json')
        path.write_text(json.dumps(investigation), encoding='utf-8')
        replay_path = directory / 'authorized-replay.json'
        if replay:
            replay_path.write_text(json.dumps(replay), encoding='utf-8')
        args = SimpleNamespace(investigation=path, replay=replay_path if replay else None, repo=source,
                               state=directory / 'repair-state', pi_cli=cli, model=model, endpoint=endpoint,
                               timeout=120, max_attempts=1, allow=[name], archive_prefix='config')
        receipt = await run(args)
        print(json.dumps(receipt, ensure_ascii=False), flush=True)
        assert receipt['status'] == 'candidate' and receipt['changed_paths'] == [name]
        repo = Path(receipt['repository'])
        updated = tomllib.loads(git(repo, 'show', receipt['candidate'] + ':' + name).decode())
        if case == 'topic':
            assert updated['nodes'][0]['prompt_template'] == 'fallback {text}'
        else:
            assert updated['port'] == 8787
        assert await run(args) == receipt
        assert git(source, 'rev-parse', 'HEAD').decode().strip() == baseline and not git(source, 'status', '--porcelain')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--pi-cli', type=Path, required=True)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--model', required=True)
    args = parser.parse_args()
    asyncio.run(demonstrate(args.directory, args.pi_cli, args.endpoint, args.model))
