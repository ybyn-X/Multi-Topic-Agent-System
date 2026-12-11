"""Local publisher records and activation of a reviewed declarative Topic."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile

from workflow_runtime import WorkflowError
from workflow_runtime.ownership import own_directory
from .repair import git
from .repair_storage import protect, save_json


class ReleaseError(ValueError):
    """A public reason code with no paths, configuration or private samples."""


@contextmanager
def locked_record(state, release_id, *, create=False):
    if not isinstance(release_id, str) or not re.fullmatch('[0-9a-f]{64}', release_id):
        raise ReleaseError('invalid_release_id')
    root = Path(state) / 'releases'
    directory = root / release_id
    path = directory / 'receipt.json'
    if not create and not path.is_file():
        raise ReleaseError('unknown_release')
    protect([root, directory], [path])
    try:
        with own_directory(directory):
            yield path
    except WorkflowError as exc:
        if exc.code == 'STORE_IN_USE':
            raise ReleaseError('release_busy') from exc
        raise


def read_record(path):
    if not path.is_file():
        raise ReleaseError('unknown_release')
    return json.loads(path.read_bytes())


def git_bytes(repo, *args):
    try:
        return git(repo, '--no-replace-objects', *args)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError('git_evidence_unavailable') from exc


def object_id(repo, expression):
    return git_bytes(repo, 'rev-parse', '--verify', '--end-of-options', expression).decode('ascii').strip()


def merged_revision(record):
    repo, base = record['repo'], record['baseline']
    tip = object_id(repo, 'refs/heads/main^{commit}')
    if tip == base or record.get('pull_request') and not record.get('confirmed_merge'):
        raise ReleaseError('awaiting_merge')
    if record.get('confirmed_merge', tip) != tip:
        raise ReleaseError('review_merge_is_not_main_tip')
    if (git_bytes(repo, 'merge-base', base, tip).decode().strip() != base
            or object_id(repo, tip + '^{tree}') != record['candidate_tree']):
        raise ReleaseError('main_content_mismatch')
    return tip


def public_receipt(record):
    keys = ('release_id', 'investigation_id', 'baseline', 'candidate', 'status', 'reason',
            'comparison_id', 'merged_revision', 'execution_version', 'activated_version', 'pull_request')
    return {key: record[key] for key in keys if key in record}


def activate(path, record, *, snapshot, settings, runtime, build):
    if record['status'] in ('active', 'rejected', 'upgrade_required', 'replay_failed'):
        return snapshot
    tip = merged_revision(record)
    record.pop('reason', None)
    record.update(merged_revision=tip, status='merged')
    save_json(path, record)
    topic = record['topic']
    version = snapshot.replay_versions.get(topic, {}).get('execution_version')
    if settings.config_dir is None:
        raise ReleaseError('external_config_required')
    target = settings.config_dir / 'topics' / Path(record['topic_path']).name
    # Package data belongs to the installed release. A managed Topic lives in a
    # separate instance directory, outside any source or deployment checkout.
    if (target.resolve(strict=True) != target or not target.is_file()
            or target.is_relative_to(Path(__file__).resolve().parents[1])
            or any((parent / '.git').exists() for parent in target.parents)):
        raise ReleaseError('external_config_required')
    original = target.read_bytes()
    topic_path = record['topic_path']
    content = git_bytes(record['repo'], 'cat-file', 'blob', tip + ':' + topic_path)
    old = git_bytes(record['repo'], 'cat-file', 'blob', record['baseline'] + ':' + topic_path)
    if version and version == record.get('prepared_version') and original == content:
        # The process may have stopped after publishing but before saving its receipt.
        candidate = snapshot
    else:
        if version != record['execution_version'] or original != old:
            raise ReleaseError('production_baseline_changed')
        candidate = build((target, content, snapshot.config_fingerprint))
        version = candidate.replay_versions.get(topic, {}).get('execution_version')
        if not version or version == record['execution_version']:
            raise ReleaseError('candidate_version_unavailable')
        record['prepared_version'] = version
        save_json(path, record)
        stream = NamedTemporaryFile(dir=target.parent, prefix='.release-', delete=False)
        staged = Path(stream.name)
        try:
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            staged.chmod(stat.S_IMODE(target.stat().st_mode))

            def persist():
                if target.read_bytes() != original or merged_revision(record) != tip:
                    raise ReleaseError('production_baseline_changed')
                staged.replace(target)

            runtime.sync_topics(candidate.workflows, config_dir=candidate.config_dir, before_publish=persist)
        finally:
            staged.unlink(missing_ok=True)
    record.update(status='active', activated_version=version)
    record.pop('reason', None)
    return candidate
