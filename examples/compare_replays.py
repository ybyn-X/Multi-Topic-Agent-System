"""Build good and regressed Git candidates for the authorized S6-02 sample pair."""
import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from task_service.replay_compare import compare
from workflow_runtime import ProgramNode, WorkflowDefinition, open_reader, open_runtime


TOPIC_PATH = 'config/topics/sample-check.toml'
TOPIC = '''topic = "sample-check"
result_node = "check"
edges = []
[input_fields]
text = "str"
[[nodes]]
key = "check"
agent = "reader"
input_bindings = [{name="text", field="text"}]
output_fields = ["sample", "accepted"]
prompt_template = "MODE {text}"
'''


def fixtures(directory):
    checkout = directory / 'fixture'
    checkout.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Replay Example', '-c', 'user.email=replay@example.invalid',
                                        '-c', 'commit.gpgSign=false', '-c', 'core.hooksPath=disabled-hooks',
                                        '-C', str(checkout), *args], text=True).strip()

    git('init', '--quiet')
    definition = checkout / TOPIC_PATH
    definition.parent.mkdir(parents=True)
    revisions = []
    for mode in ('strict', 'fallback', 'always-empty'):
        definition.write_text(TOPIC.replace('MODE', mode), encoding='utf-8')
        git('add', '--', TOPIC_PATH)
        git('commit', '--quiet', '-m', mode)
        revisions.append(git('rev-parse', 'HEAD'))
    bare = directory / 'candidates.git'
    git('clone', '--bare', '--quiet', '--no-local', '.', str(bare))

    samples = Path(__file__).with_name('replay_samples.json')
    criteria = directory / 'criteria.json'
    responses = directory / 'responses.json'
    missing = {'sample': 'unknown', 'accepted': True}
    valid = {'sample': 'amber', 'accepted': True}
    criteria.write_text(json.dumps({'missing-sample': missing, 'valid-sample': valid}), encoding='utf-8')
    fixtures = {}
    for row in json.loads(samples.read_text(encoding='utf-8')):
        text = row['inputs']['text']
        expected = missing if row['case'] == 'missing-sample' else valid
        for mode, answer in [('strict', {} if row['case'] == 'missing-sample' else expected),
                             ('fallback', expected), ('always-empty', missing)]:
            fixtures[f'{mode} {text}'] = json.dumps(answer)
    responses.write_text(json.dumps({'reader': fixtures}), encoding='utf-8')
    return {'repo': bare, 'baseline': revisions[0], 'topic_path': TOPIC_PATH, 'samples': samples,
            'criteria': criteria, 'responses': responses}, revisions[1:]


async def demo(directory):
    args, candidates = fixtures(directory)
    state = directory / 'live-state'
    artifacts = directory / 'live-artifacts'
    artifacts.mkdir()
    external_writes = []

    def write_live():
        external_writes.append('write')
        (artifacts / 'result').write_text('live result', encoding='utf-8')
        return {'saved': True}

    topic = WorkflowDefinition('live', {}, (ProgramNode('save', 'write', (), ('saved',)),),
                               lambda rows: rows['save'], programs={'write': write_live})

    async def production_snapshot():
        async with open_reader(state) as reader:
            page = await reader.list_tasks()
        return {'tasks': [task.task_id for task in page.tasks],
                'artifacts': {path.name: sha256(path.read_bytes()).hexdigest() for path in artifacts.iterdir()},
                'external_writes': len(external_writes)}

    async with open_runtime([topic], state) as live:
        handle = await live.submit('live', {})
        assert (await live.wait(handle.task_id)).status == 'succeeded'
        before = await production_snapshot()
        good, bad = [await compare(candidate=revision, **args) for revision in candidates]
        after = await production_snapshot()
    assert before == after
    assert good['status'] == 'passed', good
    assert bad['status'] == 'rejected' and bad['samples'][1]['regression'], bad
    return {'fixed': good, 'regressed': bad, 'production_before': before, 'production_after': after}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, help='create a new directory and retain the Git fixture and materials')
    directory = parser.parse_args().directory
    if directory is None:
        with TemporaryDirectory(prefix='compare-example-') as tmp:
            receipt = asyncio.run(demo(Path(tmp)))
    else:
        directory = directory.resolve()
        directory.mkdir()
        receipt = asyncio.run(demo(directory))
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
