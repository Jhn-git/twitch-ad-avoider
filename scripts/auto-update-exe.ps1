# Background desktop EXE refresh, started by the .githooks/post-commit hook.
#
# Builds the app, then installs it into the desktop folder once the app is
# closed, so it never kills a stream that's playing. A newer commit replaces
# this run: each run writes a fresh token and exits as soon as it sees a
# newer one. Output goes to temp/auto-update-exe.log.

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$TempDir = Join-Path $ProjectRoot "temp"
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
$TokenFile = Join-Path $TempDir "auto-update-exe.token"
$LogFile = Join-Path $TempDir "auto-update-exe.log"
$UpdateScript = Join-Path $PSScriptRoot "update-daily-exe.ps1"
$TargetExe = Join-Path $env:USERPROFILE "Desktop\Jhn Apps\jhn-twitch-viewer\twitchadavoider.exe"

# Give up waiting for the app to close after this long; the next app-code
# commit (or a manual update-daily-exe.ps1 run) picks it up from there.
$MaxWait = New-TimeSpan -Hours 24

$Token = [guid]::NewGuid().ToString()
Set-Content -LiteralPath $TokenFile -Value $Token

function Write-Log([string]$Message) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
}

function Test-Superseded {
    $current = Get-Content -LiteralPath $TokenFile -ErrorAction SilentlyContinue
    return $current -ne $Token
}

function Test-AppRunning {
    [bool](Get-Process -ErrorAction SilentlyContinue | Where-Object {
        try { $_.Path -eq $TargetExe } catch { $false }
    })
}

function Invoke-Update([string[]]$Switches) {
    # Separate process so the update script's own exit codes come back cleanly.
    $psArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $UpdateScript) + $Switches
    & powershell.exe @psArgs 2>&1 | Out-File -LiteralPath $LogFile -Append -Encoding UTF8
    return $LASTEXITCODE
}

# Short pause so a quick run of commits (amend, fixup) builds only once.
Start-Sleep -Seconds 15
if (Test-Superseded) { exit 0 }

# One build at a time: an older run may still be writing dist/.
$buildLock = New-Object System.Threading.Mutex($false, "TwitchViewerAutoUpdateBuild")
try { [void]$buildLock.WaitOne() } catch [System.Threading.AbandonedMutexException] { }
try {
    if (Test-Superseded) { exit 0 }
    $commit = (git log -1 --format="%h %s") 2>$null
    Write-Log "Commit $commit - building..."
    $code = Invoke-Update @("-BuildOnly")
}
finally {
    $buildLock.ReleaseMutex()
}
if ($code -ne 0) {
    Write-Log "Build failed (exit $code). Desktop copy not changed."
    exit 1
}
if (Test-Superseded) {
    Write-Log "A newer commit took over; stopping."
    exit 0
}

$deadline = (Get-Date) + $MaxWait
$announced = $false
while ($true) {
    if (Test-Superseded) {
        Write-Log "A newer commit took over; stopping."
        exit 0
    }
    if (-not (Test-AppRunning)) {
        $code = Invoke-Update @("-InstallOnly", "-NoStop", "-NoRelaunch")
        if ($code -eq 0) {
            Write-Log "Installed. The next app launch runs $commit."
            exit 0
        }
        if ($code -ne 3) {
            Write-Log "Install failed (exit $code)."
            exit 1
        }
        # Exit 3: the app was reopened in the meantime; keep waiting.
    }
    if (-not $announced) {
        Write-Log "Build ready; waiting for the app to close before installing."
        $announced = $true
    }
    if ((Get-Date) -gt $deadline) {
        Write-Log "App stayed open for 24h; giving up. Run scripts/update-daily-exe.ps1 to install now."
        exit 0
    }
    Start-Sleep -Seconds 20
}
