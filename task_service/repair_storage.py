"""Owner-private repair state and atomic JSON receipts on POSIX and Windows."""
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import NamedTemporaryFile


# Windows PowerShell ships with supported Windows hosts. Directory.CreateDirectory
# applies the protected DACL at creation, including on early Python 3.12 builds.
_WINDOWS_BOUNDARY = r"""
$ErrorActionPreference = 'Stop'
$spec = ConvertFrom-Json $env:REPAIR_STORAGE_PATHS
$user = [Security.Principal.WindowsIdentity]::GetCurrent().User
$sidType = [Security.Principal.SecurityIdentifier]
$trusted = @($user.Value, 'S-1-5-18', 'S-1-5-32-544')
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($user)
$acl.SetAccessRuleProtection($true, $false)
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    $user, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
foreach ($path in @($spec.directories) + @($spec.files)) {
    $directory = $spec.directories -contains $path
    if ($directory) { [void][IO.Directory]::CreateDirectory($path, $acl) }
    elseif (-not [IO.File]::Exists($path) -and -not [IO.Directory]::Exists($path)) { continue }
    $attributes = [IO.File]::GetAttributes($path)
    if ([bool]($attributes -band [IO.FileAttributes]::Directory) -ne $directory -or
        ($attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'unexpected object in repair state'
    }
    $security = if ($directory) { [IO.Directory]::GetAccessControl($path) } else { [IO.File]::GetAccessControl($path) }
    $rules = $security.GetAccessRules($true, $true, $sidType)
    if ($trusted -notcontains $security.GetOwner($sidType).Value -or $rules.Count -eq 0) {
        throw 'unverified owner or DACL'
    }
    if ($directory -and -not ($rules | Where-Object {
        $_.AccessControlType -eq 'Allow' -and ($_.InheritanceFlags -band 'ObjectInherit') -and
        ($_.InheritanceFlags -band 'ContainerInherit')
    })) { throw 'private DACL must be inherited by children' }
    foreach ($rule in $rules) {
        if ($rule.AccessControlType -eq 'Allow' -and $trusted -notcontains $rule.IdentityReference.Value -and
            $rule.IdentityReference.Value -ne 'S-1-3-4') { throw 'repair state grants another identity access' }
    }
}
"""


def protect(directories, files=()):
    """Check the boundary from the outside in, before accessing any existing private state."""
    if os.name == 'nt':
        powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        paths = json.dumps({'directories': list(map(str, directories)), 'files': list(map(str, files))})
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', _WINDOWS_BOUNDARY],
                                env={**os.environ, 'REPAIR_STORAGE_PATHS': paths}, capture_output=True, timeout=30)
        if result.returncode:
            raise ValueError('repair storage requires private directories and files with owner-only access')
        return
    for directory in directories:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_posix(directory, directory=True)
    for path in files:
        try:
            _check_posix(path, directory=False)
        except FileNotFoundError:
            pass


def _check_posix(path, *, directory):
    value = path.lstat()
    expected = stat.S_ISDIR(value.st_mode) if directory else stat.S_ISREG(value.st_mode) and value.st_nlink == 1
    if not expected or value.st_uid != os.geteuid() or value.st_mode & 0o077:
        raise ValueError('repair storage requires private directories and files with owner-only access')


def save_json(path, value):
    # NamedTemporaryFile creates the file exclusively with 0600 on POSIX;
    # Windows files inherit the checked, owner-private directory ACL.
    stream = NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False)
    pending = Path(stream.name)
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return value
