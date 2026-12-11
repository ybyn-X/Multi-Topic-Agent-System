"""Local publisher records and activation of a reviewed declarative Topic."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile

from workflow_runtime import WorkflowError
from workflow_runtime.ownership import own_directory
from .repair import check_scope, git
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
            'comparison_id', 'merged_revision', 'execution_version', 'activated_version', 'pull_request',
            'observed_merge')
    return {key: record[key] for key in keys if key in record}


def config_revision(settings, code):
    """Resolve the write-ahead marker against the file that made the revision effective."""
    path = settings.state_dir / 'releases/config-source.json'
    if not path.exists() or settings.config_dir is None or not code:
        return None
    protect([path.parent], [path])
    marker = read_record(path)
    if (marker['config_dir'] != str(settings.config_dir) or marker['root'] != settings.release_config_root
            or marker['code'] != code['revision']):
        return None
    target = settings.config_dir / marker['file']
    if target.is_file() and sha256(target.read_bytes()).hexdigest() == marker['digest']:
        return marker['revision']
    return marker['previous']


def activate(path, record, *, snapshot, settings, runtime, build):
    if record['status'] not in ('awaiting_merge', 'merged'):
        return snapshot
    topic = record['topic']
    version = snapshot.replay_versions.get(topic, {}).get('execution_version')
    if settings.config_dir is None:
        raise ReleaseError('external_config_required')
    topic_path = record['topic_path']
    try:
        check_scope([topic_path])
    except ValueError as exc:
        raise ReleaseError('topic_path_mismatch') from exc
    source = PurePosixPath(topic_path)
    if not source.is_relative_to(settings.release_config_root):
        raise ReleaseError('topic_path_mismatch')
    relative = source.relative_to(settings.release_config_root)
    if len(relative.parts) != 2 or relative.parts[0] != 'topics' or relative.suffix != '.toml':
        raise ReleaseError('topic_path_mismatch')
    target = settings.config_dir / relative
    # Package data belongs to the installed release. A managed Topic lives in a
    # separate instance directory, outside any source or deployment checkout.
    if (target.resolve(strict=True) != target or not target.is_file()
            or target.is_relative_to(Path(__file__).resolve().parents[1])
            or any((parent / '.git').exists() for parent in target.parents)):
        raise ReleaseError('external_config_required')
    original = target.read_bytes()
    if version and version == record.get('prepared_version') and record.get('merged_revision'):
        accepted = git_bytes(record['repo'], 'cat-file', 'blob', record['merged_revision'] + ':' + topic_path)
        if original == accepted:
            record.update(status='active', activated_version=version)
            record.pop('reason', None)
            return snapshot
    tip = merged_revision(record)
    record.update(merged_revision=tip, status='merged')
    record.pop('reason', None)
    save_json(path, record)
    old = git_bytes(record['repo'], 'cat-file', 'blob', record['baseline'] + ':' + topic_path)
    if version != record['execution_version'] or original != old:
        raise ReleaseError('production_baseline_changed')
    content = git_bytes(record['repo'], 'cat-file', 'blob', tip + ':' + topic_path)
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
            save_json(path.parent.parent / 'config-source.json', dict(
                config_dir=str(settings.config_dir), root=settings.release_config_root, code=candidate.code_revision,
                file=relative.as_posix(), digest=sha256(content).hexdigest(),
                previous=snapshot.config_revision, revision=tip))
            staged.replace(target)

        runtime.sync_topics(candidate.workflows, config_dir=candidate.config_dir, before_publish=persist)
    finally:
        staged.unlink(missing_ok=True)
    record.update(status='active', activated_version=version)
    record.pop('reason', None)
    return candidate
