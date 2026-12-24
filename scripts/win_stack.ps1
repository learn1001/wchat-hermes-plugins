<#
.SYNOPSIS
Windows WeChat Bridge + Hermes one-click orchestrator script.
Delegates service lifecycle to dedicated per-process scripts:
  - scripts\win_bridge.ps1 : Bridge Core (127.0.0.1:18790, embedded wxexport reader + Win32/UIA sender)
  - scripts\win_hermes.ps1 : Hermes Gateway (hermes gateway run)

.EXAMPLE
.\scripts\win_stack.ps1 start                  # Start ALL (bridge -> hermes)
.\scripts\win_stack.ps1 stop                   # Stop ALL (hermes -> bridge)
.\scripts\win_stack.ps1 restart                # Restart ALL
.\scripts\win_stack.ps1 restart bridge         # Restart Bridge Core only
.\scripts\win_stack.ps1 restart hermes         # Restart Hermes Gateway only
.\scripts\win_stack.ps1 restart hermes -Profile work
.\scripts\win_stack.ps1 status                 # Show status of all services
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("doctor", "start", "stop", "restart", "status", "discover-groups", "test-send", "install-hermes-plugin")]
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
$BridgeScript = Join-Path $ScriptDir "win_bridge.ps1"
$HermesScript = Join-Path $ScriptDir "win_hermes.ps1"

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

function Resolve-Target([string]$RawTarget) {
    $t = if ($RawTarget) { $RawTarget.Trim().ToLowerInvariant() } else { "all" }
    switch ($t) {
        "all" { return "all" }
        "bridge" { return "bridge" }
        "bridge_core" { return "bridge" }
        "hermes" { return "hermes" }
        "hermes_gateway" { return "hermes" }
        "gateway" { return "hermes" }
        default { throw "Unknown service target '$RawTarget'. Use: all, bridge, or hermes." }
    }
}

function Invoke-Bridge([string]$Action) {
    & $BridgeScript -Action $Action
}

function Invoke-Hermes([string]$Action) {
    if ($Profile) {
        & $HermesScript -Action $Action -Profile $Profile
    } else {
        & $HermesScript -Action $Action
    }
}

function Cmd-Doctor {
    Write-Host "=== Windows Stack Doctor (Bridge Core + Hermes Gateway) ==="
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
            Write-Host "[WARN] BRIDGE_API_TOKEN is empty in .env - Bridge Core will refuse to start in Windows mode (fail-closed)"
        } elseif ($env:BRIDGE_API_TOKEN -eq "change_me_to_random_hex") {
            Write-Host "[WARN] BRIDGE_API_TOKEN is still placeholder 'change_me_to_random_hex' - replace with a random hex secret"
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

    $hermesCmd = Get-Command "hermes" -ErrorAction SilentlyContinue
    if ($hermesCmd) {
        Write-Host "[OK] Hermes CLI found: $($hermesCmd.Source)"
    } else {
        Write-Host "[INFO] 'hermes' not on PATH (set HERMES_CMD or HERMES_PYTHON/HERMES_PYTHONPATH in .env if using custom checkout)"
    }

    $listening = Test-PortListening 18790
    $tag = if ($listening) { "[OK] listening" } else { "[INFO] not listening" }
    Write-Host ("    port {0,-5} (Bridge Core - embedded reader + sender): {1}" -f 18790, $tag)
    if (-not $listening) {
        Write-Host "[INFO] Start all Windows services with: .\scripts\win_stack.ps1 start (or double-click scripts\win_control.bat)"
    }
}

switch ($Command) {
    "doctor" { Cmd-Doctor }
    "start" {
        $target = Resolve-Target $Arg1
        if ($target -eq "all" -or $target -eq "bridge") { Invoke-Bridge "start" }
        if ($target -eq "all" -or $target -eq "hermes") { Invoke-Hermes "start" }
    }
    "stop" {
        $target = Resolve-Target $Arg1
        # Stop Hermes first, then Bridge Core
        if ($target -eq "all" -or $target -eq "hermes") { Invoke-Hermes "stop" }
        if ($target -eq "all" -or $target -eq "bridge") { Invoke-Bridge "stop" }
    }
    "restart" {
        $target = Resolve-Target $Arg1
        if ($target -eq "all") {
            Invoke-Hermes "stop"
            Invoke-Bridge "stop"
            Invoke-Bridge "start"
            Invoke-Hermes "start"
        } elseif ($target -eq "bridge") {
            Invoke-Bridge "restart"
        } elseif ($target -eq "hermes") {
            Invoke-Hermes "restart"
        }
    }
    "status" {
        $target = Resolve-Target $Arg1
        if ($target -eq "all" -or $target -eq "bridge") { Invoke-Bridge "status" }
        if ($target -eq "all" -or $target -eq "hermes") { Invoke-Hermes "status" }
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
