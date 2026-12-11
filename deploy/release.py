"""Prepare a review from local Git evidence and deliver the protected main branch to a host."""
import argparse
import asyncio
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from time import sleep
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request, HTTPRedirectHandler

from task_service.release import (
    ReleaseError, git_bytes, locked_record, object_id, public_receipt, read_record, save_json,
)
from task_service.repair import check_scope, digest, prepare as investigation_request
from task_service.replay_compare import compare, digest as replay_digest


async def prepare(args):
    repo = args.repo.resolve(strict=True)
    repair = json.loads(args.repair.read_bytes())
    base, head = repair['baseline'], repair['candidate']
    if repair['status'] != 'candidate' or not all(isinstance(ref, str) and
            re.fullmatch('(?:[a-f0-9]{40}|[a-f0-9]{64})', ref) for ref in (base, head)):
        raise ReleaseError('invalid_repair_candidate')
    if git_bytes(repo, 'rev-list', '--parents', '-1', head).decode().split() != [head, base]:
        raise ReleaseError('candidate_parent_mismatch')
    changes = git_bytes(repo, 'diff', '--no-renames', '--ignore-submodules=none', '--name-only', '-z', base, head, '--')
    paths = [entry.decode() for entry in changes.split(b'\0') if entry]
    if not paths or sorted(paths) != sorted(repair['changed_paths']) or not set(paths) <= set(repair['allowed_paths']):
        raise ReleaseError('unexpected_candidate_changes')
    release_id = digest([str(repo), head])
    record = dict(release_id=release_id, repo=str(repo), baseline=base, candidate=head,
                  candidate_tree=object_id(repo, head + '^{tree}'), investigation_id=repair['investigation_id'],
                  trigger=repair['trigger'], evidence_seqs=repair['evidence_seqs'],
                  execution_version=repair['execution_version'], paths=paths)
    topic_path = paths[0]
    check_scope(paths)
    single_topic = len(paths) == 1 and PurePosixPath(topic_path).parent.name == 'topics'
    if single_topic and args.topic_path and args.topic_path != topic_path:
        raise ReleaseError('topic_path_mismatch')
    if (not single_topic
            or not topic_path.endswith('.toml') or not repair.get('execution_version')
            or any(not git_bytes(repo, 'ls-tree', revision, '--', topic_path).startswith(b'100644 blob ')
                   for revision in (base, head))):
        record.update(status='upgrade_required', reason='use_versioned_installer_or_restart')
    else:
        if not all((args.samples, args.investigation, args.criteria, args.responses)):
            raise ReleaseError('investigation_and_replay_materials_required')
        rows = json.loads(args.samples.read_bytes())
        trigger = repair['trigger']
        # Only an admitted, authorized failure from this investigation can establish the repair.
        originals = [row['archive'] for row in rows if
                     row.get('baseline_passed', row['baseline_status'] == 'succeeded') is False
                     and row.get('archive', {}).get('task_id') == trigger['task_id']]
        if len(originals) != 1:
            raise ReleaseError('investigated_sample_required')
        archive = originals[0]
        request, definition = investigation_request(json.loads(args.investigation.read_bytes()), archive)
        if (request['investigation_id'] != repair['investigation_id'] or request['conclusion']['trigger'] != trigger
                or request['conclusion']['evidence_seqs'] != repair['evidence_seqs']
                or request['baseline'] != base or request['execution_version'] != record['execution_version']
                or request['sample_ref'] != repair['sample_ref']):
            raise ReleaseError('investigation_material_mismatch')
        relative = PurePosixPath(definition['source']['ref']).relative_to(definition['config_dir'])
        mapped = definition.get('git_topic_path', (PurePosixPath('config') / relative).as_posix())
        if (definition['source']['kind'] != 'toml' or len(relative.parts) != 2 or relative.parts[0] != 'topics'
                or mapped != topic_path
                or PurePosixPath(mapped).parts[-2:] != relative.parts):
            raise ReleaseError('topic_path_mismatch')
        record['conclusion'] = {k: request['conclusion'][k] for k in ('reason', 'expected_behavior')}
        result = await compare(repo=repo, baseline=base, candidate=head, topic_path=topic_path,
                               samples=args.samples, criteria=args.criteria, responses=args.responses)
        reviewed_samples = result.get('references', {}).get('samples')
        if reviewed_samples is not None and reviewed_samples != replay_digest(rows, sort_keys=False):
            raise ReleaseError('sample_material_changed')
        record.update(topic_path=topic_path, topic=trigger['topic'], replay=result,
                      comparison_id=result.get('comparison_id'), status='awaiting_merge')
        if result['status'] != 'passed':
            record.update(status='replay_failed', reason=result.get('reason', 'candidate_rejected'))
    with locked_record(args.state_dir, release_id, create=True) as path:
        if path.exists():
            prior = read_record(path)
            binding = ('investigation_id', 'conclusion', 'trigger', 'evidence_seqs', 'execution_version', 'comparison_id')
            if any(prior.get(key) != record.get(key) for key in binding):
                raise ReleaseError('review_material_changed')
            return public_receipt(prior)
        if object_id(repo, 'refs/heads/main^{commit}') != base:
            raise ReleaseError('review_baseline_changed')
        save_json(path, record)
    return public_receipt(record)


def review_text(record):
    trigger = record['trigger']
    source_id = trigger.get('task_id') or trigger.get('outage_id')
    rows = [f"## 调查 {record['investigation_id']}", '',
            f"触发事件 `{trigger['kind']}`，来源 `{source_id}`，证据序号 {record['evidence_seqs']}。",
            f"基线 `{record['baseline']}`，候选 `{record['candidate']}`。",
            f"发布回执 `{record['release_id']}`。", '']
    if 'conclusion' in record:
        rows += [record['conclusion']['reason'], record['conclusion']['expected_behavior'], '']
    if 'replay' in record:
        rows += [f"对照回放 `{record['comparison_id']}`，结论 `{record['replay']['status']}`。", '']
        for sample in record['replay']['samples']:
            if 'baseline' in sample and 'candidate' in sample:
                before, after = ('通过' if sample[side]['passed'] else '未通过' for side in ('baseline', 'candidate'))
                rows.append(f"- {sample['case']}　{before} → {after}")
    else:
        rows.append('此候选交给安装与重启流程。')
    diff = git_bytes(record['repo'], 'diff', '--no-ext-diff', '--no-textconv', record['baseline'], record['candidate'])
    return '\n'.join([*rows, '', '```diff', diff.decode('utf-8'), '```'])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def deliver(port, release_id):
    if not re.fullmatch('[a-f0-9]{64}', release_id) or not 1 <= port <= 65535:
        raise ReleaseError('invalid_release_target')
    request = Request(f'http://127.0.0.1:{port}/admin/releases/{release_id}/apply', method='POST',
                      headers={'Authorization': 'Bearer ' + os.environ['TASK_API_TOKEN']})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        response = opener.open(request, timeout=120)
    except HTTPError as exc:
        response = exc
    with response:
        return json.load(response)


def github_origin(repo):
    url = git_bytes(repo, 'config', '--get', 'remote.origin.url').decode().strip().rstrip('/')
    match = re.fullmatch(r'(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)',
                         url, re.IGNORECASE)
    if not match:
        raise ReleaseError('expected_github_origin')
    return match[1].removesuffix('.git').casefold()


def follow(args):
    """Run on the publisher. Only the developer's decision on this PR may advance delivery."""
    identity = re.fullmatch(r'https://github\.com/([\w.-]+/[\w.-]+)/pull/[1-9][0-9]*', args.pr)
    if not identity:
        raise ReleaseError('expected_github_pr_url')
    while True:
        with locked_record(args.state_dir, args.id) as path:
            record = read_record(path)
            if record.get('pull_request', args.pr) != args.pr:
                raise ReleaseError('different_review_pr')
            if github_origin(record['repo']) != identity[1].casefold():
                raise ReleaseError('review_repository_mismatch')
            if record['status'] not in ('awaiting_merge', 'merged'):
                return public_receipt(record)
        view = subprocess.run(['gh', 'pr', 'view', args.pr, '--json', 'url,state,headRefOid,baseRefName,mergeCommit'],
                              check=True, capture_output=True, timeout=30)
        pr = json.loads(view.stdout)
        if pr['url'].casefold() != args.pr.casefold():
            raise ReleaseError('review_repository_mismatch')
        with locked_record(args.state_dir, args.id) as path:
            record = read_record(path)
            if record.get('pull_request', args.pr) != args.pr:
                raise ReleaseError('different_review_pr')
            if record['status'] not in ('awaiting_merge', 'merged'):
                return public_receipt(record)
            if 'pull_request' not in record:
                record['pull_request'] = args.pr
                save_json(path, record)
            if pr['state'] == 'CLOSED':
                record.update(status='rejected', reason='developer_declined')
                save_json(path, record)
                return public_receipt(record)
            if pr['headRefOid'] != record['candidate'] or pr['baseRefName'] != 'main':
                record.update(status='stale', reason='review_pr_changed')
                if pr.get('mergeCommit'):
                    record['observed_merge'] = pr['mergeCommit']['oid']
                save_json(path, record)
                return public_receipt(record)
        if pr['state'] == 'MERGED':
            subprocess.run(['git', '-C', record['repo'], 'fetch', '--no-tags', '--no-recurse-submodules',
                            'origin', 'refs/heads/main:refs/heads/main'], check=True, capture_output=True, timeout=120)
            with locked_record(args.state_dir, args.id) as path:
                record = read_record(path)
                if record['status'] not in ('awaiting_merge', 'merged'):
                    return public_receipt(record)
                merge = pr['mergeCommit']['oid']
                record['observed_merge'] = merge
                if object_id(record['repo'], 'refs/heads/main^{commit}') != merge:
                    record['reason'] = 'review_merge_is_not_main_tip'
                    if not record.get('prepared_version'):
                        record['status'] = 'stale'
                        save_json(path, record)
                        return public_receipt(record)
                else:
                    record['confirmed_merge'] = merge
                save_json(path, record)
            return deliver(args.port, args.id)
        if pr['state'] != 'OPEN':
            raise ReleaseError('unknown_review_state')
        sleep(15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_cmd = commands.add_parser('prepare')
    for arg in ('repo', 'repair', 'investigation', 'samples', 'criteria', 'responses'):
        prepare_cmd.add_argument('--' + arg, type=Path, required=arg in ('repo', 'repair'))
    prepare_cmd.add_argument('--topic-path', default='')
    review_cmd = commands.add_parser('review')
    review_cmd.add_argument('--output', type=Path, help='write the PR body as UTF-8')
    for cmd in (prepare_cmd, review_cmd, commands.add_parser('status'), commands.add_parser('reject')):
        cmd.add_argument('--state-dir', required=True, type=Path)
        if cmd is not prepare_cmd:
            cmd.add_argument('--id', required=True)
    follow_cmd = commands.add_parser('follow')
    follow_cmd.add_argument('--pr', required=True)
    follow_cmd.add_argument('--state-dir', required=True, type=Path)
    for cmd in (commands.add_parser('apply'), follow_cmd):
        cmd.add_argument('--port', type=int, required=True)
        cmd.add_argument('--id', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'prepare':
            output = asyncio.run(prepare(args))
        elif args.command == 'apply':
            output = deliver(args.port, args.id)
        elif args.command == 'follow':
            output = follow(args)
        else:
            with locked_record(args.state_dir, args.id) as path:
                record = read_record(path)
                if args.command == 'review':
                    body = review_text(record)
                    if args.output:
                        args.output.write_text(body + '\n', encoding='utf-8')
                    else:
                        print(body)
                    return 0
                if args.command == 'reject':
                    if record['status'] not in ('awaiting_merge', 'rejected'):
                        raise ReleaseError('decision_already_recorded')
                    record.update(status='rejected', reason='developer_declined')
                    save_json(path, record)
                output = public_receipt(record)
        print(json.dumps(output, indent=2))
        if args.command in ('apply', 'follow'):
            return 0 if output.get('status') == 'active' else 1
        return int(args.command == 'prepare' and output['status'] == 'replay_failed')
    except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(2, (str(exc) if isinstance(exc, ReleaseError) else 'release materials or local service unavailable') + '\n')


if __name__ == '__main__':
    raise SystemExit(main())
