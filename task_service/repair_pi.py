"""Run the installed pi harness with one scoped editing tool and a dedicated model binding."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


class RepairStopped(Exception):
    """A stable reason that is safe to put into a repair receipt."""


def edit_with_pi(workspace, files, prompt, *, cli, model, endpoint, timeout):
    with TemporaryDirectory(dir=workspace.parent, prefix='pi-') as directory:
        private = Path(directory)
        denied = private / 'denied'
        # The optional key belongs exclusively to the repair model. Never copy the host environment.
        env = {name: os.environ[name] for name in ('PATH', 'SystemRoot', 'WINDIR') if name in os.environ}
        env.update(HOME=directory, USERPROFILE=directory, APPDATA=directory, LOCALAPPDATA=directory,
                   TEMP=directory, TMP=directory, TMPDIR=directory, PI_OFFLINE='1',
                   REPAIR_PATHS=json.dumps(files), REPAIR_DENIED=str(denied),
                   REPAIR_MODEL_API_KEY=os.environ.get('REPAIR_MODEL_API_KEY', 'local-repair'))
        models = {'providers': {'repair': {'baseUrl': endpoint, 'api': 'openai-completions',
                  'apiKey': '$REPAIR_MODEL_API_KEY', 'models': [{'id': model}]}}}
        (private / 'models.json').write_text(json.dumps(models), encoding='utf-8')
        node = shutil.which('node')
        if not node or not cli.is_file():
            raise RepairStopped('harness_unavailable')
        command = [node, str(cli), '--agent-dir', directory, '--offline', '--no-approve',
                   '--no-extensions', '--no-mcp', '--no-skills', '--no-prompt-templates', '--no-context-files',
                   '--no-themes', '--no-session', '--extension', str(Path(__file__).with_suffix('.mjs')),
                   '--no-builtin-tools', '--tools', 'repair_edit', '--model', 'repair/' + model, '--print']
        try:
            result = subprocess.run(command, cwd=workspace, env=env, input=prompt.encode('utf-8'),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RepairStopped('timeout') from None
        if denied.exists():
            raise RepairStopped('scope_violation')
        if result.returncode:
            raise RepairStopped('harness_failed')
