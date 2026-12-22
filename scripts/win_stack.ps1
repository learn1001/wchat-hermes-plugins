<#
.SYNOPSIS
Windows WeChat Bridge + Hermes operational helper script.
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
            [Environment]::SetEnvironmentVariable($parts[0].Trim(), $parts[1].Trim(), "Process")
        }
    }
}

function Cmd-Doctor {
    Write-Host "=== Windows Stack Doctor ==="
    $py = Get-VenvPython
    Write-Host "[INFO] Python: $py"
    $wc = Get-Process -Name "WeChat", "Weixin" -ErrorAction SilentlyContinue
    if ($wc) { Write-Host "[OK] WeChat process running" } else { Write-Host "[WARN] WeChat process not detected" }
    if (Test-Path (Join-Path $WchatRoot ".env")) { Write-Host "[OK] wchat .env exists" } else { Write-Host "[WARN] wchat .env missing" }
    if (Test-Path (Join-Path $WchatRoot "config\bridge.windows.yaml")) { Write-Host "[OK] bridge.windows.yaml present" }

    try {
        & $py -c "import httpx, yaml, dotenv, uiautomation" 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Host "[OK] Python deps importable (httpx, yaml, dotenv, uiautomation)"
        } else {
            Write-Host "[WARN] Missing Windows deps. Run: uv venv .venv; uv pip install --python .venv\Scripts\python.exe -e `".[windows]`""
        }
    } catch {
        Write-Host "[WARN] Python dependency probe failed: $_"
    }

    $ports = @(
        @{ Port = 5030; Label = "chatlog HTTP read backend" },
        @{ Port = 5031; Label = "WeFlow HTTP read backend" },
        @{ Port = 5032; Label = "WeFlow WS read push" },
        @{ Port = 5034; Label = "windows_sender UIA write service" },
        @{ Port = 18790; Label = "Bridge Core" }
    )
    $readUp = $false
    foreach ($p in $ports) {
        $listening = $false
        try {
            $listening = [bool](Get-NetTCPConnection -LocalPort $p.Port -State Listen -ErrorAction SilentlyContinue)
        } catch {
            $listening = $false
        }
        $tag = if ($listening) { "[OK] listening" } else { "[INFO] not listening" }
        Write-Host ("    port {0,-5} ({1}): {2}" -f $p.Port, $p.Label, $tag)
        if ($listening -and ($p.Port -in 5030, 5031, 5032)) { $readUp = $true }
    }
    if (-not $readUp) {
        Write-Host "[WARN] No read backend listening on 5030 (chatlog) or 5031/5032 (WeFlow). Official WeChat alone only supports sending; start WeFlow or chatlog to receive messages."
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
        [Environment]::SetEnvironmentVariable("WCHAT_BRIDGE_CONFIG", (Join-Path $WchatRoot "config\bridge.windows.yaml"), "Process")
        Start-Bg "windows_sender" @("-m", "windows_sender")
        Start-Bg "bridge_core" @("-m", "bridge_core")
        Start-Sleep -Seconds 2
        Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/health" | ConvertTo-Json -Compress
    }
    "stop" {
        Stop-Bg "bridge_core"
        Stop-Bg "windows_sender"
    }
    "status" {
        foreach ($url in @("http://127.0.0.1:5034/health", "http://127.0.0.1:18790/v1/health")) {
            try {
                $r = Invoke-RestMethod -Uri $url -TimeoutSec 3
                Write-Host "$url => $($r | ConvertTo-Json -Compress)"
            } catch {
                Write-Host "$url => unreachable"
            }
        }
    }
    "discover-groups" {
        Import-DotEnv (Join-Path $WchatRoot ".env")
        $headers = @{ "X-Bridge-Token" = $env:BRIDGE_API_TOKEN }
        $res = Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/sessions?limit=100" -Headers $headers
        $res.sessions | Where-Object { $_.chat_type -eq "group" -and ($Arg1 -eq "" -or $_.display_name -like "*$Arg1*") } | Format-Table session_id, display_name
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
