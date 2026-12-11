"""Immutable, host-private replay materials referenced by committed admissions."""
import csv
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
import tomllib
from urllib.parse import urlsplit
from uuid import uuid4

from workflow_runtime import NodeSpec
from workflow_runtime.cpu_tools import CPUKernelTool
from workflow_runtime.evidence import EvidenceRedactor
from .replay_release import release_available, release_inventory


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def _git(directory, *arguments):
    return subprocess.run(['git', '-C', str(directory), *arguments], check=True,
                          capture_output=True, timeout=10).stdout.strip()


def deployment_code():
    """The installer retains a versioned environment. Source runs need a clean Git code baseline."""
    root = Path(__file__).resolve().parents[1]
    environment = Path(sys.prefix).resolve()
    try:
        if root.is_relative_to(environment):
            release = environment.parent
            revision = (release / 'REVISION').read_text(encoding='ascii').strip()
            if re.fullmatch('[a-f0-9]{40,64}', revision):
                return {'kind': 'release', 'root': str(release), 'revision': revision}
        elif (root / '.git').exists():
            revision = _git(root, 'rev-parse', 'HEAD').decode('ascii')
            changes = _git(root, 'status', '--porcelain', '--untracked-files=all', '--',
                           '*.py', 'constraints.txt', 'pyproject.toml')
            if not changes:
                return {'kind': 'git', 'root': str(root), 'revision': revision}
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return None


def _public_agent_config(data):
    # Extra plugin kwargs and arbitrary metadata can carry opaque credentials
    # under ordinary names. Only persist the supported declarative options.
    if data.get('metadata'):
        return False
    model = data.get('model', {})
    if model.keys() - {'ref', 'model', 'temperature', 'max_tokens'}:
        return False
    if 'model' in model and not re.fullmatch(r'[\w./:-]+', str(model['model'])):
        return False
    if any(type(value) not in (float, int) for key, value in model.items()
           if key in ('temperature', 'max_tokens')):
        return False
    for spec in data.get('tools', {}).values():
        if isinstance(spec, dict) and spec.keys() - {'ref', 'kind', 'kernel'}:
            return False
    return all(not entry.keys() - {'ref', 'id', 'disabled', 'deferred_names'}
               for entry in data.get('middleware', []))


def _code_available(code):
    root, revision = Path(code['root']), code['revision']
    try:
        if code['kind'] == 'release':
            python = root / 'venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
            return (python.is_file() and (root / 'REVISION').read_text(encoding='ascii').strip() == revision
                    and release_available(root / 'venv', code.get('production_records')))
        _git(root, 'cat-file', '-e', revision + '^{commit}')
        return True
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False


def _callbacks(workflow, source):
    if source['kind'] == 'module':
        module, _, name = source['ref'].partition(':')
        export = getattr(sys.modules[module], name)
        if callable(export):
            yield ['factory'], export
    yield ['final_output'], workflow.final_output
    if workflow.evaluator is not None:
        yield ['evaluator'], workflow.evaluator
    for node in workflow.nodes:
        if isinstance(node, NodeSpec):
            yield ['input', node.node_key], node.input_adapter
            yield ['output', node.node_key], node.output_adapter
        for field, rule in node.merge_rules.items():
            yield ['merge', node.node_key, field], rule
    for edge in workflow.edges:
        if edge.condition is not None:
            yield ['edge', edge.source, edge.target], edge.condition


def _function_identity(function, declarative):
    if not inspect.isfunction(function):
        return None
    module = sys.modules.get(function.__module__)
    path = getattr(module, '__file__', None)
    code = function.__code__
    if not path or Path(code.co_filename).resolve() != Path(path).resolve():
        return None
    # The TOML compiler's captures (templates, fields and result key) are
    # recoverable from the archived declaration. Opaque Python captures are not.
    if not declarative and (function.__closure__ or function.__defaults__ or function.__kwdefaults__):
        return None
    # Distinct lambdas on the same source line have distinct column spans.
    column = next((start for _, _, start, end in code.co_positions()
                   if start is not None and end is not None and end > start), None)
    return {'ref': f'{module.__name__}:{code.co_qualname}', 'line': code.co_firstlineno, 'column': column}


def model_service(model, redactor):
    """Use the constructed SDK clients. Never copy credentials or arbitrary endpoint paths."""
    provider = getattr(sys.modules.get('langchain_openai'), 'ChatOpenAI', None)
    if provider is None or not isinstance(model, provider):
        return {}
    clients = (getattr(model, 'root_client', None), getattr(model, 'root_async_client', None))
    urls = {str(getattr(client, 'base_url', '')) for client in clients}
    if len(urls) != 1:
        return None
    url, = urls
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or parsed.path not in ('', '/', '/v1', '/v1/') or redactor.text(url) != url):
            return None
        return {'base_url': url}
    except ValueError:
        return None


class ReplayArchive:
    def __init__(self, directory, settings, sensitive_values):
        self.release_config_root = settings.release_config_root
        self.directory = directory
        self.redactor = EvidenceRedactor(sensitive_values)
        self.startup_code = deployment_code()
        self.code = self.startup_code
        self.tracked = set()
        self.dependencies = set()
        if self.code and self.code['kind'] == 'git':
            root, revision = Path(self.code['root']), self.code['revision']
            self.tracked = set(os.fsdecode(_git(root, 'ls-tree', '-rz', '--name-only', revision)).split('\0'))
            self.dependencies = set(_git(root, 'show', revision + ':constraints.txt').decode().lower().splitlines())
        self.limits = {name: getattr(settings, name) for name in (
            'io_active_limit', 'io_queue_limit', 'task_timeout_seconds', 'node_timeout_seconds',
            'recursion_limit', 'max_tokens')}

    def reload_code(self):
        # Imported Python remains bound to the startup deployment until a restart.
        self.code = self.startup_code if deployment_code() == self.startup_code else None

    def _module_pinned(self, name):
        file = getattr(sys.modules.get(name), '__file__', None)
        if not file:
            return False
        path = Path(file).resolve()
        root = Path(self.code['root'])
        if self.code['kind'] == 'release':
            return path.is_relative_to(root / 'venv')
        if path.is_relative_to(root) and path.relative_to(root).as_posix() in self.tracked:
            return True
        # Source deployments reproduce installed providers with constraints.txt.
        # A local module shadowing a pinned distribution has a different path.
        try:
            package = distribution(name.partition('.')[0].replace('_', '-'))
        except PackageNotFoundError:
            return False
        pin = f"{package.metadata['Name']}=={package.version}".lower()
        if pin not in self.dependencies:
            return False
        return any(Path(package.locate_file(entry)).resolve() == path for entry in package.files or ())

    def _store(self, kind, value):
        raw = _json(value)
        digest = sha256(raw).hexdigest()
        directory = self.directory / kind
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = directory / digest
        if not target.is_file():
            stream = NamedTemporaryFile(dir=directory, delete=False)
            temp = Path(stream.name)
            try:
                with stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        return digest

    def _read(self, kind, ref):
        if not isinstance(ref, str) or not re.fullmatch('[a-f0-9]{64}', ref):
            return None
        try:
            raw = (self.directory / kind / ref).read_bytes()
            return json.loads(raw) if sha256(raw).hexdigest() == ref else None
        except (OSError, UnicodeError, ValueError, RecursionError):
            return None

    def version(self, *, config, files, source, workflow, services, config_revision=None):
        """Read only the validated private copy, scoped to the selected workflow and its agents."""
        if self.code is None:
            return {'version_reason': 'deployment_unversioned'}
        # A configuration can be identifiable even when it cannot be safely archived.
        # Keep the complete definition out of storage if any part is private.
        private_version = {
            'revision': self.code['revision'], 'source': source, 'topic': workflow.topic, 'limits': self.limits,
            'config_dir': config, 'model_services': services,
            'files': {name: sha256(path.read_bytes()).hexdigest() for name, path in sorted(files.items())}}
        unavailable = {'execution_version': sha256(_json(private_version)).hexdigest(),
                       'version_reason': 'private_definition'}
        if any(service is None for service in services.values()):
            return {'version_reason': 'model_binding_unavailable'}
        material = {}
        modules = set()
        if source['kind'] == 'module':
            modules.add(source['ref'].partition(':')[0])
        callbacks = []
        for role, function in _callbacks(workflow, source):
            identity = _function_identity(function, source['kind'] == 'toml')
            if identity is None or not self._module_pinned(function.__module__):
                return {'version_reason': 'callback_unversioned'}
            modules.add(function.__module__)
            callbacks.append({'role': role, **identity})
        registrations = {}
        for name, program in workflow.programs.items():
            if isinstance(program, CPUKernelTool):
                ref = program.kernel
            else:
                identity = _function_identity(program, False)
                if identity is None:
                    return {'version_reason': 'program_unversioned'}
                ref = identity['ref']
                callbacks.append({'role': ['program', name], **identity})
            registrations[name] = ref
            modules.add(ref.partition(':')[0])
        for name, path in sorted(files.items()):
            body = path.read_bytes().decode('utf-8-sig')
            agent_config = (name == (Path(config) / 'defaults.toml').as_posix()
                            or path.name == 'config.toml' and name.startswith((Path(config) / 'agents').as_posix() + '/'))
            if agent_config or source == {'kind': 'toml', 'ref': name}:
                body = tomllib.loads(body)
                if agent_config:
                    if not _public_agent_config(body):
                        return unavailable
                    components = [body.get('model', {}), *body.get('middleware', []), *body.get('tools', {}).values()]
                    for spec in components:
                        refs = (spec,) if isinstance(spec, str) else (spec.get('ref'), spec.get('kernel'))
                        modules.update(ref.partition(':')[0] for ref in refs if isinstance(ref, str))
            material[name] = body
        # A trusted workflow can import a plugin outside the recorded distribution.
        # Such a mutable external module cannot be located using this baseline.
        if not all(self._module_pinned(module) for module in modules):
            return {'version_reason': 'component_unversioned'}
        code = self.code
        package_versions = {}
        if code['kind'] == 'release':
            paths = {Path(sys.modules[name].__file__).resolve() for name in modules}
            try:
                records, package_versions = release_inventory(Path(code['root']) / 'venv', paths)
            except (OSError, ValueError, csv.Error):
                records = {}
            if not records:
                return {'version_reason': 'deployment_unavailable'}
            code = {**code, 'production_records': records}
        definition = {'format': 2, 'callbacks': callbacks, 'model_services': services,
                      'topic': workflow.topic, 'source': source, 'files': material, 'config_dir': config,
                      'revision': code['revision'], 'packages': package_versions, 'limits': self.limits, 'programs': registrations}
        if config_revision:
            definition['config_revision'] = config_revision
        if source['kind'] == 'toml':
            relative = PurePosixPath(source['ref']).relative_to(config)
            definition['git_topic_path'] = (PurePosixPath(self.release_config_root) / relative).as_posix()
        try:
            if self.redactor.value(definition, structured_text=True) != definition:
                return unavailable
        except (TypeError, ValueError, RecursionError):
            return unavailable
        # Physical release/checkout locations do not contribute to the stable version.
        return {'execution_version': self._store('versions', definition),
                'code_ref': self._store('code', code)}

    def prepare_sample(self, inputs, *, authorized, uses_workspace):
        if not authorized:
            return {'sample_reason': 'input_not_authorized'}, None
        if uses_workspace:
            return {'sample_reason': 'workspace_not_captured'}, None
        if self.redactor.value(inputs, structured_text=True) != inputs:
            return {'sample_reason': 'private_input'}, None
        # Salt keeps public references from disclosing low-entropy input by dictionary lookup.
        sample = {'nonce': uuid4().hex, 'inputs': inputs}
        return {'sample_ref': sha256(_json(sample)).hexdigest()}, sample

    def save_sample(self, sample):
        self._store('samples', sample)

    def retrieve(self, task_id, topic, metadata):
        version = metadata.get('execution_version')
        response = {'task_id': task_id, 'topic': topic, 'execution_version': version, 'replayable': False}
        reason = metadata.get('version_reason')
        if reason or not version:
            return {**response, 'reason': reason or 'legacy_admission'}
        definition = self._read('versions', version)
        code = self._read('code', metadata.get('code_ref'))
        if not definition or definition['topic'] != topic:
            return {**response, 'reason': 'definition_unavailable'}
        if definition.get('format') != 2:
            return {**response, 'reason': 'legacy_definition'}
        if not code or code['revision'] != definition['revision'] or not _code_available(code):
            return {**response, 'reason': 'deployment_unavailable'}
        response.update(definition=definition, code={key: code[key] for key in ('kind', 'root', 'revision')})
        if reason := metadata.get('sample_reason'):
            return {**response, 'reason': reason}
        sample = self._read('samples', metadata.get('sample_ref'))
        if not sample:
            return {**response, 'reason': 'sample_unavailable'}
        return {**response, 'replayable': True, 'inputs': sample['inputs']}
