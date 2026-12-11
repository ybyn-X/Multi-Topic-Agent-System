"""Verify files from the admitted installation without importing historical code."""
from base64 import urlsafe_b64encode
import csv
from hashlib import file_digest, sha256
from io import StringIO
from pathlib import Path
from site import getsitepackages


def _entries(record, content):
    site_dir = record.parent.parent
    for name, digest, _ in csv.reader(StringIO(content.decode('utf-8'))):
        if not digest and (name.endswith('.pyc') or site_dir / name == record):
            continue
        algorithm, value = digest.split('=', 1)
        if algorithm not in ('sha256', 'sha384', 'sha512'):
            raise ValueError('Unsupported wheel hash')
        yield site_dir / name, algorithm, value


def release_inventory(environment, module_files):
    """Find the project wheel and wheels actually owning the bound modules."""
    records = {}
    package_versions = {}
    pending = set(module_files)
    project = False
    for site in map(Path, getsitepackages([str(environment)])):
        if site.name != 'site-packages' or not site.is_dir():
            continue
        wanted = {path.relative_to(site).as_posix(): path for path in pending if path.is_relative_to(site)}
        for path in site.glob('*.dist-info/RECORD'):
            is_project = path.parent.name.startswith('session_agent_runtime-')
            try:
                content = path.read_bytes()
                members = {name: digest for name, digest, _ in csv.reader(StringIO(content.decode('utf-8'))) if digest}
            except (OSError, ValueError, csv.Error):
                if is_project:
                    return {}, {}
                continue
            owned = wanted.keys() & members.keys()
            if not is_project and not owned:
                continue
            if is_project:
                required = {'task_service/__main__.py', 'workflow_runtime/runtime.py', 'agent_factory/factory.py'}
                if not required <= members.keys():
                    return {}, {}
                project = True
            pending.difference_update(wanted[name] for name in owned)
            records[path.relative_to(environment).as_posix()] = sha256(content).hexdigest()
            # Ignore per-install metadata (e.g. pip's direct_url.json and absolute
            # script shebangs) when computing the portable identity of package code.
            code = sorted((name, digest) for name, digest in members.items()
                          if '..' not in Path(name).parts and '.dist-info/' not in name)
            package_versions[path.parent.name] = sha256(repr(code).encode('utf-8')).hexdigest()
    if not project or pending:
        return {}, {}
    return records, dict(sorted(package_versions.items()))


def release_available(environment, records):
    if not records:
        return False
    try:
        for name, expected in records.items():
            record = (environment / name).resolve()
            if not record.is_relative_to(environment):
                return False
            content = record.read_bytes()
            if sha256(content).hexdigest() != expected:
                return False
            for path, algorithm, digest in _entries(record, content):
                path = path.resolve()
                if not path.is_relative_to(environment):
                    return False
                with path.open('rb') as stream:
                    actual = file_digest(stream, algorithm).digest()
                if urlsafe_b64encode(actual).rstrip(b'=').decode('ascii') != digest:
                    return False
        return True
    except (OSError, ValueError, TypeError, csv.Error):
        return False
