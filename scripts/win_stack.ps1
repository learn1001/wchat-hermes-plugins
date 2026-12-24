<#
.SYNOPSIS
Windows WeChat Bridge + Hermes single-process operational helper script.
Bridge Core hosts both embedded wxexport reader and Win32/UIA sender in ONE process (127.0.0.1:18790)
and automatically waits for WeChat (Weixin.exe) whenever WeChat is not yet running or restarts.
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("doctor", "start", "stop", "status", "discover-groups", "test-send", "install-hermes-plugin")]
    [string]$Command = "doctor",
    [Parameter(Position = 1)]
    [string]$Arg1 = "",
    [Parameter(Position = 2)]
    [string]$Arg2 = "",
    [string]$Profile = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WchatRoot = Split-Path -Parent $ScriptDir
$BuildDir = Join-Path $WchatRoot ".build"
$PidDir = Join-Path $BuildDir "pids"
$LogDir = Join-Path $WchatRoot "logs\stack"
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

function Find-WxExport {
    $py = Get-VenvPython
    try {
        & $py -c "import wxexport, wxexport_reader, windows_sender" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Test-PortListening([int]$Port) {
    try {
        return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    } catch {
        return $false
    }
}

function Cmd-Doctor {
    Write-Host "=== Windows Stack Doctor (Single-Process Bridge Core) ==="
    $py = Get-VenvPython
    Write-Host "[INFO] Python: $py"
    $wc = Get-Process -Name "WeChat", "Weixin" -ErrorAction SilentlyContinue
    if ($wc) {
        Write-Host "[OK] WeChat process running"
    } else {
        Write-Host "[INFO] WeChat process not detected (Bridge Core can still start and will wait automatically until WeChat logs in)"
    }
    if (Test-Path (Join-Path $WchatRoot ".env")) {
        Write-Host "[OK] wchat .env exists"
        Import-DotEnv (Join-Path $WchatRoot ".env")
        if (-not $env:BRIDGE_API_TOKEN) {
            Write-Host "[WARN] BRIDGE_API_TOKEN is empty in .env — Bridge Core will refuse to start in Windows mode (fail-closed)"
        } elseif ($env:BRIDGE_API_TOKEN -eq "change_me_to_random_hex") {
            Write-Host "[WARN] BRIDGE_API_TOKEN is still placeholder 'change_me_to_random_hex' — replace with a random hex secret"
        }
    } else {
        Write-Host "[WARN] wchat .env missing (copy .env.example -> .env and set BRIDGE_API_TOKEN)"
    }
    if (Test-Path (Join-Path $WchatRoot "config\bridge.windows.yaml")) { Write-Host "[OK] bridge.windows.yaml present" }

    try {
        & $py -c "import httpx, yaml, dotenv, uiautomation" 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] Python deps importable (httpx, yaml, dotenv, uiautomation)"
        } else {
            Write-Host "[WARN] Missing Windows deps. Run: uv venv .venv; uv pip install --python .venv\Scripts\python.exe -e `".[windows-wxexport]`""
        }
    } catch {
        Write-Host "[WARN] Python dependency probe failed: $_"
    }

    if (Find-WxExport) {
        Write-Host "[OK] Embedded wxexport + Win32/UIA modules ready (single-process Bridge Core)"
    } else {
        Write-Host "[WARN] wxexport not installed in venv yet (install via: uv pip install --python .venv\Scripts\python.exe -e `".[windows-wxexport]`")"
    }

    $listening = Test-PortListening 18790
    $tag = if ($listening) { "[OK] listening" } else { "[INFO] not listening" }
    Write-Host ("    port {0,-5} (Bridge Core — embedded reader + sender): {1}" -f 18790, $tag)
    if (-not $listening) {
        Write-Host "[INFO] Start the single-process Windows Bridge Core with: .\scripts\win_stack.ps1 start"
    }
}

function Start-Bg([string]$Name, [string[]]$PythonArgs) {
    $pidFile = Join-Path $PidDir "$Name.pid"
    if (Test-Path $pidFile) {
        $oldPid = Get-Content $pidFile
        if (Get-Process -Id $oldPid -ErrorAction SilentlyContinue) {
            Write-Host "[$Name] already running (pid $oldPid)"
            return
        }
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
        $pidVal = Get-Content $pidFile
        Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        Write-Host "[$Name] stopped (pid $pidVal)"
    } else {
        Write-Host "[$Name] not running"
    }
}

switch ($Command) {
    "doctor" { Cmd-Doctor }
    "start" {
        Import-DotEnv (Join-Path $WchatRoot ".env")
        if (-not $env:BRIDGE_API_TOKEN -and ($env:WCHAT_ALLOW_INSECURE_NO_AUTH -notin @("1", "true", "yes"))) {
            throw "BRIDGE_API_TOKEN must be configured in .env before starting Bridge Core in Windows mode."
        }
        [Environment]::SetEnvironmentVariable("WCHAT_BRIDGE_CONFIG", (Join-Path $WchatRoot "config\bridge.windows.yaml"), "Process")

        # Clean up any legacy separate reader/sender pids from older multi-process runs
        foreach ($legacy in @("wxexport_reader", "windows_sender", "chatlog")) {
            $legacyPid = Join-Path $PidDir "$legacy.pid"
            if (Test-Path $legacyPid) { Stop-Bg $legacy }
        }

        Start-Bg "bridge_core" @("-m", "bridge_core")
        $health = $null
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Milliseconds 500
            try {
                $health = Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/health" -TimeoutSec 20
                break
            } catch {
                # Bridge Core still initializing
            }
        }
        if (-not $health) {
            throw "Bridge Core did not become healthy on 127.0.0.1:18790; check logs\stack\bridge_core.err.log"
        }
        $health | ConvertTo-Json -Compress
        if (-not $health.online) {
            Write-Host "[INFO] Bridge Core is running (state=$($health.state)) — waiting automatically for WeChat (Weixin.exe) to start and log in."
        }
    }
    "stop" {
        Stop-Bg "bridge_core"
        # Also stop any legacy helper processes if left behind
        foreach ($legacy in @("windows_sender", "wxexport_reader", "chatlog")) {
            if (Test-Path (Join-Path $PidDir "$legacy.pid")) { Stop-Bg $legacy }
        }
    }
    "status" {
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/health" -TimeoutSec 5
            Write-Host "http://127.0.0.1:18790/v1/health => $($r | ConvertTo-Json -Compress)"
        } catch {
            Write-Host "http://127.0.0.1:18790/v1/health => unreachable"
        }
    }
    "discover-groups" {
        Import-DotEnv (Join-Path $WchatRoot ".env")
        $headers = @{}
        if ($env:BRIDGE_API_TOKEN) { $headers["X-Bridge-Token"] = $env:BRIDGE_API_TOKEN }
        $res = Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/admin/discover-sessions?limit=200" -Headers $headers -TimeoutSec 20
        $items = if ($res.sessions) { $res.sessions } else { @() }
        $items |
            Where-Object {
                ($_.username -like "*@chatroom") -and
                ($Arg1 -eq "" -or $_.username -like "*$Arg1*" -or $_.displayName -like "*$Arg1*")
            } |
            Select-Object @{ Name = "session_id"; Expression = { $_.username } }, @{ Name = "display_name"; Expression = { $_.displayName } } |
            Format-Table -AutoSize
    }
    "test-send" {
        if (-not $Arg1 -or -not $Arg2) { throw "Usage: .\win_stack.ps1 test-send <session_id> <text>" }
        Import-DotEnv (Join-Path $WchatRoot ".env")
        $headers = @{ "X-Bridge-Token" = $env:BRIDGE_API_TOKEN; "Content-Type" = "application/json" }
        $body = @{ session_id = $Arg1; text = $Arg2; idempotency_key = "win_manual_$([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())" } | ConvertTo-Json
        Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:18790/v1/messages/send-text" -Headers $headers -Body $body | ConvertTo-Json
    }
    "install-hermes-plugin" {
        $hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $env:USERPROFILE ".hermes" }
        $pluginRoot = if ($Profile) { Join-Path $hermesHome "profiles\$Profile\plugins" } else { Join-Path $hermesHome "plugins" }
        $target = Join-Path $pluginRoot "weixin-bridge"
        $src = Join-Path $WchatRoot "hermes_plugin\weixin_bridge"
        New-Item -ItemType Directory -Force -Path $pluginRoot | Out-Null
        if (Test-Path $target) { Remove-Item $target -Recurse -Force }
        Copy-Item -Recurse -Force $src $target
        Write-Host "Copied weixin-bridge plugin to $target"
    }
}
