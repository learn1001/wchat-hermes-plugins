<#
.SYNOPSIS
Independent Windows service controller for Hermes Gateway (hermes gateway run).
Keeps Hermes profile environment isolated from wchat/.env bridge secrets while supporting
optional launcher overrides (HERMES_PROFILE, HERMES_HOME, HERMES_RUNTIME_DIR, HERMES_CMD,
HERMES_PYTHON, HERMES_PYTHONPATH).

.EXAMPLE
.\scripts\win_hermes.ps1 start
.\scripts\win_hermes.ps1 stop
.\scripts\win_hermes.ps1 restart
.\scripts\win_hermes.ps1 restart -Profile work
.\scripts\win_hermes.ps1 status
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "stop", "restart", "status")]
    [string]$Action = "status",
    [string]$Profile = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WchatRoot = Split-Path -Parent $ScriptDir
$BuildDir = Join-Path $WchatRoot ".build"
$PidDir = Join-Path $BuildDir "pids"
$LogDir = Join-Path $WchatRoot "logs\stack"
$ServiceName = "hermes_gateway"
New-Item -ItemType Directory -Force -Path $PidDir, $LogDir | Out-Null

function Read-DotEnvKeys([string]$Path, [string[]]$AllowedKeys) {
    $result = @{}
    if (-not (Test-Path $Path)) { return $result }
    Get-Content $Path | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $parts = $line.Split("=", 2)
            $key = $parts[0].Trim()
            $val = $parts[1].Trim()
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                if ($val.Length -ge 2) { $val = $val.Substring(1, $val.Length - 2) }
            }
            if ($key -and ($AllowedKeys -contains $key) -and $val) {
                $result[$key] = $val
            }
        }
    }
    return $result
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

function Resolve-HermesCommand([hashtable]$LauncherCfg, [string]$EffectiveProfile) {
    $baseArgs = @()
    if ($EffectiveProfile) {
        $baseArgs += @("-p", $EffectiveProfile)
    }
    $baseArgs += @("gateway", "run")

    # 1. Explicit HERMES_CMD override
    $cmdOverride = if ($env:HERMES_CMD) { $env:HERMES_CMD } elseif ($LauncherCfg.ContainsKey("HERMES_CMD")) { $LauncherCfg["HERMES_CMD"] } else { "" }
    if ($cmdOverride) {
        return @{ FilePath = $cmdOverride; ArgumentList = $baseArgs }
    }

    # 2. Installed `hermes` CLI on PATH
    $hermesBin = Get-Command "hermes" -ErrorAction SilentlyContinue
    if ($hermesBin) {
        return @{ FilePath = $hermesBin.Source; ArgumentList = $baseArgs }
    }

    # 3. Fallback: HERMES_PYTHON or sibling ..\hermes-agent checkout
    $pyOverride = if ($env:HERMES_PYTHON) { $env:HERMES_PYTHON } elseif ($LauncherCfg.ContainsKey("HERMES_PYTHON")) { $LauncherCfg["HERMES_PYTHON"] } else { "" }
    $siblingRepo = Join-Path (Split-Path -Parent $WchatRoot) "hermes-agent"
    if (-not $pyOverride -and (Test-Path (Join-Path $siblingRepo ".venv\Scripts\python.exe"))) {
        $pyOverride = Join-Path $siblingRepo ".venv\Scripts\python.exe"
    }
    if (-not $pyOverride -and (Test-Path (Join-Path $siblingRepo "hermes_cli\main.py"))) {
        $pyOverride = "python"
    }
    if ($pyOverride) {
        $pyPath = if ($env:HERMES_PYTHONPATH) { $env:HERMES_PYTHONPATH } elseif ($LauncherCfg.ContainsKey("HERMES_PYTHONPATH")) { $LauncherCfg["HERMES_PYTHONPATH"] } elseif (Test-Path (Join-Path $siblingRepo "hermes_cli\main.py")) { $siblingRepo } else { "" }
        if ($pyPath -and -not $env:PYTHONPATH) {
            [Environment]::SetEnvironmentVariable("PYTHONPATH", $pyPath, "Process")
        }
        return @{ FilePath = $pyOverride; ArgumentList = (@("-m", "hermes_cli.main") + $baseArgs) }
    }

    throw "Hermes CLI not found. Ensure 'hermes' is on PATH, or set HERMES_CMD / HERMES_PYTHON in .env."
}

function Start-HermesGateway {
    $pidFile = Join-Path $PidDir "$ServiceName.pid"
    if (Test-Path $pidFile) {
        $oldPidRaw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPidRaw -and ($oldPidRaw -match '^\d+$')) {
            $oldPid = [int]$oldPidRaw
            if (Get-Process -Id $oldPid -ErrorAction SilentlyContinue) {
                Write-Host "[$ServiceName] already running (pid $oldPid)"
                return
            }
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    }

    # Read ONLY Hermes launcher settings from wchat/.env so profile-scoped plugin credentials stay isolated
    $launcherKeys = @("HERMES_HOME", "HERMES_RUNTIME_DIR", "HERMES_PROFILE", "HERMES_CMD", "HERMES_PYTHON", "HERMES_PYTHONPATH")
    $cfg = Read-DotEnvKeys (Join-Path $WchatRoot ".env") $launcherKeys

    foreach ($envKey in @("HERMES_HOME", "HERMES_RUNTIME_DIR")) {
        if (-not [Environment]::GetEnvironmentVariable($envKey, "Process") -and $cfg.ContainsKey($envKey)) {
            [Environment]::SetEnvironmentVariable($envKey, $cfg[$envKey], "Process")
        }
    }

    $effectiveProfile = if ($Profile) {
        $Profile
    } elseif ($env:HERMES_PROFILE) {
        $env:HERMES_PROFILE
    } elseif ($cfg.ContainsKey("HERMES_PROFILE")) {
        $cfg["HERMES_PROFILE"]
    } else {
        ""
    }

    $resolved = Resolve-HermesCommand $cfg $effectiveProfile
    $outLog = Join-Path $LogDir "$ServiceName.out.log"
    $errLog = Join-Path $LogDir "$ServiceName.err.log"

    $proc = Start-Process -FilePath $resolved.FilePath -ArgumentList $resolved.ArgumentList -WorkingDirectory $WchatRoot -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru -WindowStyle Hidden
    Set-Content -Path $pidFile -Value $proc.Id

    # Short liveness probe to catch immediate startup errors
    Start-Sleep -Milliseconds 1500
    if (-not (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) {
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        Write-Host "[$ServiceName] exited immediately after launch. Recent logs:"
        if (Test-Path $errLog) { Get-Content $errLog -Tail 20 | ForEach-Object { Write-Host "  [err] $_" } }
        if (Test-Path $outLog) { Get-Content $outLog -Tail 10 | ForEach-Object { Write-Host "  [out] $_" } }
        throw "Hermes Gateway failed to start; check logs\stack\hermes_gateway.err.log"
    }

    $profileLabel = if ($effectiveProfile) { " profile=$effectiveProfile" } else { "" }
    Write-Host "[$ServiceName] started (pid $($proc.Id)$profileLabel)"
}

function Stop-HermesGateway {
    $pidFile = Join-Path $PidDir "$ServiceName.pid"
    if (Test-Path $pidFile) {
        $pidRaw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($pidRaw -and ($pidRaw -match '^\d+$')) {
            $pidVal = [int]$pidRaw
            Stop-ProcessTree $pidVal
            for ($i = 0; $i -lt 20; $i++) {
                if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Milliseconds 200
            }
            Write-Host "[$ServiceName] stopped (pid $pidVal)"
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    } else {
        Write-Host "[$ServiceName] not running"
    }
}

function Show-HermesGatewayStatus {
    $pidFile = Join-Path $PidDir "$ServiceName.pid"
    $outLog = Join-Path $LogDir "$ServiceName.out.log"
    if (Test-Path $pidFile) {
        $pidRaw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($pidRaw -and ($pidRaw -match '^\d+$') -and (Get-Process -Id ([int]$pidRaw) -ErrorAction SilentlyContinue)) {
            Write-Host "[$ServiceName] running (pid $pidRaw) | log=$outLog"
            return
        }
        Write-Host "[$ServiceName] stopped (stale pid $pidRaw)"
        return
    }
    Write-Host "[$ServiceName] stopped"
}

switch ($Action) {
    "start" { Start-HermesGateway }
    "stop" { Stop-HermesGateway }
    "restart" {
        Stop-HermesGateway
        Start-HermesGateway
    }
    "status" { Show-HermesGatewayStatus }
}
