"""Verify the admitted production dependency closure without importing historical code."""
from base64 import urlsafe_b64encode
from collections import deque
import csv
from email.parser import BytesHeaderParser
from hashlib import file_digest, new as new_hash, sha256
from io import StringIO
from pathlib import Path
from site import getsitepackages

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


def _encoded(digest):
    return urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def _algorithm(digest):
    algorithm, value = digest.split('=', 1)
    if algorithm not in ('sha256', 'sha384', 'sha512'):
        raise ValueError('Unsupported wheel hash')
    return algorithm, value


def release_inventory(environment, module_files):
    """Record the installed project, component owners and their active dependencies."""
    pending = set(module_files)
    wheels = {}
    roots = [Requirement('session-agent-runtime[production]')]
    for site in map(Path, getsitepackages([str(environment)])):
        if site.name != 'site-packages' or not site.is_dir():
            continue
        wanted = {path.relative_to(site).as_posix(): path for path in pending if path.is_relative_to(site)}
        for record in site.glob('*.dist-info/RECORD'):
            content = record.read_bytes()
            members = {name: digest for name, digest, _ in csv.reader(StringIO(content.decode('utf-8'))) if digest}
            # Wheel dist-info names escape hyphens in the distribution name.
            name = canonicalize_name(record.parent.name.split('-', 1)[0])
            if name in wheels:
                raise ValueError('Ambiguous installed distribution')
            wheels[name] = (record, content, members)
            owned = wanted.keys() & members.keys()
            if owned:
                roots.append(Requirement(name))
                pending.difference_update(wanted[path] for path in owned)
    if pending:
        raise ValueError('Missing component distribution')

    records, fingerprints = {}, {}
    metadata_by_name = {}
    expanded = set()
    queue = deque(roots)
    while queue:
        required = queue.popleft()
        name = canonicalize_name(required.name)
        if name not in wheels or required.url:
            raise ValueError('Unavailable distribution requirement')
        record, content, members = wheels[name]
        if name not in metadata_by_name:
            metadata_bytes = (record.parent / 'METADATA').read_bytes()
            algorithm, expected = _algorithm(members.get(record.parent.name + '/METADATA', ''))
            if _encoded(new_hash(algorithm, metadata_bytes).digest()) != expected:
                raise ValueError('Changed distribution metadata')
            metadata = BytesHeaderParser().parsebytes(metadata_bytes)
            if canonicalize_name(metadata.get('Name', '')) != name:
                raise ValueError('Invalid distribution name')
            if name == 'session-agent-runtime':
                entries = {'task_service/__main__.py', 'workflow_runtime/runtime.py', 'agent_factory/factory.py'}
                if not entries <= members.keys():
                    raise ValueError('Missing project files')
            metadata_by_name[name] = metadata
            records[record.relative_to(environment).as_posix()] = sha256(content).hexdigest()
            # Script shebangs and pip installation metadata depend on the absolute
            # target. The wheel's own METADATA and module/data hashes are portable.
            code = sorted((path, digest) for path, digest in members.items()
                          if not path.startswith('../') and '.dist-info/' not in path)
            fingerprints[record.parent.name] = sha256(metadata_bytes + repr(code).encode('utf-8')).hexdigest()
        metadata = metadata_by_name[name]
        extras = {canonicalize_name(extra) for extra in required.extras}
        available_extras = {canonicalize_name(extra) for extra in metadata.get_all('Provides-Extra', ())}
        if Version(metadata.get('Version', '')) not in required.specifier or not extras <= available_extras:
            raise ValueError('Incompatible distribution requirement')
        for extra in {''} | extras:
            if (name, extra) in expanded:
                continue
            expanded.add((name, extra))
            for raw in metadata.get_all('Requires-Dist', ()):
                dependency = Requirement(raw)
                if dependency.marker is None or dependency.marker.evaluate({'extra': extra}):
                    queue.append(dependency)
    return dict(sorted(records.items())), dict(sorted(fingerprints.items()))


def release_available(environment, records):
    if not records:
        return False
    # Wheels contain thousands of sibling files. Resolve each shared parent once
    # per query while still checking the current contents of every hashed member.
    directories = {}
    try:
        for name, expected in records.items():
            record = (environment / name).resolve()
            if not record.is_relative_to(environment):
                return False
            content = record.read_bytes()
            if sha256(content).hexdigest() != expected:
                return False
            site = record.parent.parent
            for member, digest, size in csv.reader(StringIO(content.decode('utf-8'))):
                path = site / member
                if not digest and (path.suffix == '.pyc' or path == record):
                    continue
                algorithm, value = _algorithm(digest)
                parent = path.parent
                if parent not in directories:
                    directories[parent] = parent.resolve(strict=True)
                if not directories[parent].is_relative_to(environment) or path.is_symlink():
                    return False
                with path.open('rb') as stream:
                    if size and int(size) < 262144:
                        data = stream.read(int(size) + 1)
                        if len(data) != int(size):
                            return False
                        actual = new_hash(algorithm, data).digest()
                    else:
                        actual = file_digest(stream, algorithm).digest()
                if _encoded(actual) != value:
                    return False
        return True
    except (OSError, ValueError, TypeError, csv.Error):
        return False
