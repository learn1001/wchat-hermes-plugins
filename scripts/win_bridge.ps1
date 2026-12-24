<#
.SYNOPSIS
Independent Windows service controller for Bridge Core (127.0.0.1:18790).
Bridge Core hosts both embedded wxexport reader and Win32/UIA sender in ONE process
and automatically waits for WeChat (Weixin.exe) whenever WeChat is not yet running or restarts.

.EXAMPLE
.\scripts\win_bridge.ps1 start
.\scripts\win_bridge.ps1 stop
.\scripts\win_bridge.ps1 restart
.\scripts\win_bridge.ps1 status
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "stop", "restart", "status")]
    [string]$Action = "status"
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WchatRoot = Split-Path -Parent $ScriptDir
$BuildDir = Join-Path $WchatRoot ".build"
$PidDir = Join-Path $BuildDir "pids"
$LogDir = Join-Path $WchatRoot "logs\stack"
$ServiceName = "bridge_core"
$BridgePort = 18790
$HealthUrl = "http://127.0.0.1:$BridgePort/v1/health"
New-Item -ItemType Directory -Force -Path $PidDir, $LogDir | Out-Null

function Get-VenvPython {
    $cand = Join-Path $WchatRoot ".venv\Scripts\python.exe"
    if (Test-Path $cand) { return $cand }
    return "python"
}

function Import-DotEnv([string]$Path) {
    if (-not (Test-Path $Path)) { return }
    Get-Content $Path | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $parts = $line.Split("=", 2)
            $key = $parts[0].Trim()
            $val = $parts[1].Trim()
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                if ($val.Length -ge 2) { $val = $val.Substring(1, $val.Length - 2) }
            }
            if ($key) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

function Test-PortListening([int]$Port) {
    try {
        return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    } catch {
        return $false
    }
}

function Stop-ProcessTree([int]$TargetPid) {
    if ($TargetPid -le 0) { return }
    try {
        & taskkill /PID $TargetPid /T /F 2>$null | Out-Null
    } catch {
        # Fallback below
    }
    Stop-Process -Id $TargetPid -Force -ErrorAction SilentlyContinue
}

function Start-Bg([string]$Name, [string[]]$PythonArgs) {
    $pidFile = Join-Path $PidDir "$Name.pid"
    if (Test-Path $pidFile) {
        $oldPidRaw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPidRaw -and ($oldPidRaw -match '^\d+$')) {
            $oldPid = [int]$oldPidRaw
            if (Get-Process -Id $oldPid -ErrorAction SilentlyContinue) {
                Write-Host "[$Name] already running (pid $oldPid)"
                return
            }
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    }
    $py = Get-VenvPython
    $outLog = Join-Path $LogDir "$Name.out.log"
    $errLog = Join-Path $LogDir "$Name.err.log"
    $proc = Start-Process -FilePath $py -ArgumentList $PythonArgs -WorkingDirectory $WchatRoot -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru -WindowStyle Hidden
    Set-Content -Path $pidFile -Value $proc.Id
    Write-Host "[$Name] started (pid $($proc.Id))"
}

function Stop-Bg([string]$Name) {
    $pidFile = Join-Path $PidDir "$Name.pid"
    if (Test-Path $pidFile) {
        $pidRaw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($pidRaw -and ($pidRaw -match '^\d+$')) {
            $pidVal = [int]$pidRaw
            Stop-ProcessTree $pidVal
            for ($i = 0; $i -lt 20; $i++) {
                if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Milliseconds 200
            }
            Write-Host "[$Name] stopped (pid $pidVal)"
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    } else {
        Write-Host "[$Name] not running"
    }
}

function Stop-OrphanBridgeIfMatched {
    try {
        $conns = Get-NetTCPConnection -LocalPort $BridgePort -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            $ownerPid = [int]$c.OwningProcess
            if ($ownerPid -le 0) { continue }
            $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerPid" -ErrorAction SilentlyContinue
            if ($cim -and $cim.CommandLine -and ($cim.CommandLine -match "bridge_core")) {
                Write-Host "[$ServiceName] stopping untracked bridge_core listener (pid $ownerPid)"
                Stop-ProcessTree $ownerPid
            }
        }
    } catch {
        # Ignore environments where CIM / NetTCPConnection is restricted
    }
}

function Start-BridgeCore {
    Import-DotEnv (Join-Path $WchatRoot ".env")
    if (-not $env:BRIDGE_API_TOKEN -and ($env:WCHAT_ALLOW_INSECURE_NO_AUTH -notin @("1", "true", "yes"))) {
        throw "BRIDGE_API_TOKEN must be configured in .env before starting Bridge Core in Windows mode."
    }
    [Environment]::SetEnvironmentVariable("WCHAT_BRIDGE_CONFIG", (Join-Path $WchatRoot "config\bridge.windows.yaml"), "Process")

    # Clean up any legacy separate reader/sender pids from older multi-process runs
    foreach ($legacy in @("wxexport_reader", "windows_sender", "chatlog")) {
        if (Test-Path (Join-Path $PidDir "$legacy.pid")) { Stop-Bg $legacy }
    }

    Start-Bg $ServiceName @("-m", "bridge_core")

    $health = $null
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $health = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 20
            break
        } catch {
            # Bridge Core still initializing
        }
    }
    if (-not $health) {
        $errLog = Join-Path $LogDir "$ServiceName.err.log"
        if (Test-Path $errLog) {
            Write-Host "[$ServiceName] recent stderr:"
            Get-Content $errLog -Tail 20 | ForEach-Object { Write-Host "  $_" }
        }
        throw "Bridge Core did not become healthy on 127.0.0.1:$BridgePort; check logs\stack\bridge_core.err.log"
    }
    Write-Host "[$ServiceName] health => $($health | ConvertTo-Json -Compress)"
    if (-not $health.online) {
        Write-Host "[INFO] Bridge Core is running (state=$($health.state)) - waiting automatically for WeChat (Weixin.exe) to start and log in."
    }
}

function Stop-BridgeCore {
    Stop-Bg $ServiceName
    # Also stop any legacy helper processes if left behind
    foreach ($legacy in @("windows_sender", "wxexport_reader", "chatlog")) {
        if (Test-Path (Join-Path $PidDir "$legacy.pid")) { Stop-Bg $legacy }
    }
    if (Test-PortListening $BridgePort) {
        Stop-OrphanBridgeIfMatched
        for ($i = 0; $i -lt 15; $i++) {
            if (-not (Test-PortListening $BridgePort)) { break }
            Start-Sleep -Milliseconds 200
        }
    }
}

function Show-BridgeCoreStatus {
    $pidFile = Join-Path $PidDir "$ServiceName.pid"
    $pidText = "none"
    if (Test-Path $pidFile) {
        $p = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($p -and ($p -match '^\d+$') -and (Get-Process -Id ([int]$p) -ErrorAction SilentlyContinue)) {
            $pidText = "$p (alive)"
        } elseif ($p) {
            $pidText = "$p (stale)"
        }
    }
    try {
        $r = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 5
        Write-Host "[$ServiceName] pid=$pidText | $HealthUrl => $($r | ConvertTo-Json -Compress)"
    } catch {
        Write-Host "[$ServiceName] pid=$pidText | $HealthUrl => unreachable"
    }
}

switch ($Action) {
    "start" { Start-BridgeCore }
    "stop" { Stop-BridgeCore }
    "restart" {
        Stop-BridgeCore
        Start-BridgeCore
    }
    "status" { Show-BridgeCoreStatus }
}
