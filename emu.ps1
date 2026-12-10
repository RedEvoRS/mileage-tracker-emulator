# Run from PowerShell. The compiler remains a Windows process; all simulation
# and ingest processes run in WSL. Remaining arguments go to run.py unchanged.
param(
    [string]$Distro = "Ubuntu",
    [string]$TrackerDir = $env:TRACKER_DIR,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$RunnerArgs
)
$ErrorActionPreference = "Stop"
$runner = Join-Path $PSScriptRoot "esp-emu/run.py"
$linuxRunner = (& wsl.exe -d $Distro --exec wslpath -u ($runner.Replace('\', '/')))
if ($LASTEXITCODE -ne 0) { throw "Could not translate the runner path in WSL" }
$linuxRunner = $linuxRunner.Trim()
$forward = @()
if ($TrackerDir) {
    $linuxTracker = (& wsl.exe -d $Distro --exec wslpath -u ($TrackerDir.Replace('\', '/')))
    if ($LASTEXITCODE -ne 0) { throw "Could not translate TRACKER_DIR in WSL" }
    $linuxTracker = $linuxTracker.Trim()
    $forward += @("--tracker-dir", $linuxTracker)
}
& wsl.exe -d $Distro --exec python3 $linuxRunner @forward @RunnerArgs
exit $LASTEXITCODE
