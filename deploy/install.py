"""Install an exact Git revision into a new release directory outside the checkout."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import venv
from zipfile import ZipFile


def install(repository, revision, target):
    if sys.version_info < (3, 12):
        raise ValueError("Use Python 3.12 or newer to create the release")
    target = target.resolve()
    if target.is_relative_to(repository):
        raise ValueError("Choose a release directory outside the source checkout")
    commit = subprocess.check_output(
        ["git", "-C", str(repository), "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        text=True,
    ).strip()
    target.mkdir(parents=True, exist_ok=False)
    env_dir = target / "venv"
    venv.EnvBuilder(with_pip=True).create(env_dir)
    python = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    with TemporaryDirectory(dir=target) as build:
        archive = Path(build) / "source.zip"
        source = Path(build) / "source"
        subprocess.run(["git", "-C", str(repository), "archive", "--format=zip", "-o", str(archive), commit], check=True)
        with ZipFile(archive) as bundle:
            bundle.extractall(source)
        subprocess.run([str(python), "-Im", "pip", "install", "--disable-pip-version-check",
                        "-c", "constraints.txt", ".[production]"], cwd=source, check=True)
        shutil.copyfile(source / "deploy" / "service.example.toml", target / "service.example.toml")
        shutil.copyfile(source / "deploy" / "agent-workflow.service", target / "agent-workflow.service")
        launcher = source / "deploy" / "start.py"
        if launcher.is_file():  # Earlier service releases support foreground deployment.
            shutil.copyfile(launcher, target / "start.py")
    (target / "REVISION").write_text(commit + "\n", encoding="ascii")
    print(f"Installed {commit} in {target}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True, help="Git commit or tag")
    parser.add_argument("--target", required=True, type=Path, help="New external release directory")
    args = parser.parse_args()
    install(Path(__file__).resolve().parents[1], args.revision, args.target)
