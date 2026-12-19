"""Windows desktop listener. Register explicitly, run only for an active MCP host."""
import os
from pathlib import Path
import subprocess
import sys


# Only the numeric process ID is supplied to Run. Program, paths and port are
# fixed when registered. All values are passed as data, never shell source.
_COMMAND = r"""
$ErrorActionPreference = 'Stop'
$service = New-Object -ComObject Schedule.Service
$service.Connect()
$folder = $service.GetFolder('\')
$name = $env:NAI_LISTENER_NAME
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$label = 'NaiConsoles on-demand workspace viewer'
$existing = $null
try { $existing = $folder.GetTask($name) }
catch { if ($_.Exception.HResult -ne -2147024894) { throw } }
if ($existing) {
    $def = $existing.Definition
    $action = $def.Actions.Item(1)
    $owner = $def.Principal.UserId
    if ($owner -notmatch '^S-1-') {
        $owner = ([Security.Principal.NTAccount]::new($owner)).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($def.RegistrationInfo.Description -ne $label -or
        $def.Actions.Count -ne 1 -or $action.Type -ne 0 -or $def.Triggers.Count -ne 0 -or
        $def.Principal.RunLevel -ne 0 -or $def.Principal.LogonType -ne 3 -or
        $owner -ne $user.User.Value -or
        $action.Path -ne $env:NAI_LISTENER_EXE -or $action.Arguments -cne $env:NAI_LISTENER_ARGS -or
        $action.WorkingDirectory -ne $env:NAI_LISTENER_DIR) {
        throw 'Existing task differs from this workspace'
    }
}
switch ($env:NAI_LISTENER_ACTION) {
    'register' {
        if (!$existing) {
            $def = $service.NewTask(0)
            $def.RegistrationInfo.Description = $label
            $def.Principal.UserId = $user.Name
            $def.Principal.LogonType = 3
            $def.Principal.RunLevel = 0
            $def.Settings.AllowDemandStart = $true
            $def.Settings.DisallowStartIfOnBatteries = $false
            $def.Settings.StopIfGoingOnBatteries = $false
            $def.Settings.MultipleInstances = 2
            $def.Settings.ExecutionTimeLimit = 'PT0S'
            $def.Settings.StartWhenAvailable = $false
            $a = $def.Actions.Create(0)
            $a.Path = $env:NAI_LISTENER_EXE
            $a.WorkingDirectory = $env:NAI_LISTENER_DIR
            $a.Arguments = $env:NAI_LISTENER_ARGS
            $null = $folder.RegisterTaskDefinition($name,$def,2,$user.Name,$null,3)
        }
    }
    'run' {
        if (!$existing -or !$existing.Enabled -or $env:NAI_LISTENER_PID -notmatch '^[1-9][0-9]*$') {
            throw 'No enabled task or valid host'
        }
        $null = $existing.Run($env:NAI_LISTENER_PID)
    }
    'remove' {
        if ($existing) { $folder.DeleteTask($name,0) }
    }
    default { throw 'Unexpected action' }
}
"""


def task(action, identity, port, root, args, pid):
    if os.name != "nt":
        raise OSError("Windows Task Scheduler is required")
    exe = Path(sys.executable).with_name("pythonw.exe").resolve(strict=True)
    if action not in ("register", "run", "remove") or not isinstance(pid, int) or pid <= 0:
        raise ValueError("Invalid listener action")
    if args[-1] != "$(Arg0)" or any("$(" in arg for arg in args[:-1]):
        raise ValueError("Unexpected parameter reference")
    name = f"NaiConsoles-Workspace-{identity[:16]}-{port}"
    system = os.environ.get("SystemRoot")
    if not system or not Path(system).is_absolute():
        raise OSError("Windows system directory is unavailable")
    shell = Path(system) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, NAI_LISTENER_NAME=name, NAI_LISTENER_DIR=str(root),
               NAI_LISTENER_EXE=str(exe), NAI_LISTENER_ARGS=subprocess.list2cmdline(args),
               NAI_LISTENER_ACTION=action, NAI_LISTENER_PID=str(pid))
    subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _COMMAND],
                   env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL if action == "run" else None,
                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=7, check=True)
