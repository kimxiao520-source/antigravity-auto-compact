$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyScript = Join-Path $ScriptDir 'agy_auto_compact.py'

function Resolve-PythonExe {
    $candidates = @()
    foreach ($name in @('python', 'python3', 'py')) {
        $cmds = Get-Command $name -All -ErrorAction SilentlyContinue
        foreach ($c in $cmds) {
            if ($c.Source -and ($c.Source -notlike '*\Microsoft\WindowsApps\*')) {
                $candidates += $c.Source
            }
        }
    }
    foreach ($glob in @('C:\Python3*\python.exe', "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "$env:ProgramFiles\Python3*\python.exe")) {
        foreach ($hit in (Get-Item $glob -ErrorAction SilentlyContinue)) {
            $candidates += $hit.FullName
        }
    }

    foreach ($exe in ($candidates | Select-Object -Unique)) {
        try {
            $ver = & $exe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver) {
                $parts = $ver.Trim().Split('.')
                if ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10)) {
                    return $exe
                }
            }
        } catch {}
    }
    throw 'Python 3.10+ not found (WindowsApps store stub ignored). Install Python 3.10+ first.'
}

$PythonExe = Resolve-PythonExe
& $PythonExe $PyScript install @args
exit $LASTEXITCODE
