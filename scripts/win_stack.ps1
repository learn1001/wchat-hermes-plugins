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
    [string]$Profile = "",
    [ValidateSet("", "wxexport", "weflow", "chatlog")]
    [string]$ReadBackend = "",
    [string]$WeFlowExe = "",
    [string]$ChatlogExe = ""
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

function Find-ReadBackendExe([string]$Kind) {
    if ($Kind -eq "weflow") {
        $candidates = @()
        if ($WeFlowExe) { $candidates += $WeFlowExe }
        if ($env:WEFLOW_EXE) { $candidates += $env:WEFLOW_EXE }
        foreach ($cmdName in @("weflow-lite", "weflow")) {
            $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
            if ($cmd) { $candidates += $cmd.Source }
        }
        if ($env:LOCALAPPDATA) {
            $candidates += (Join-Path $env:LOCALAPPDATA "Programs\WeFlow-Lite\WeFlow-Lite.exe")
            $candidates += (Join-Path $env:LOCALAPPDATA "WeFlow-Lite\WeFlow-Lite.exe")
            $candidates += (Join-Path $env:LOCALAPPDATA "Programs\WeFlow\WeFlow-Lite.exe")
            $candidates += (Join-Path $env:LOCALAPPDATA "Programs\WeFlow\WeFlow.exe")
            $candidates += (Join-Path $env:LOCALAPPDATA "WeFlow\WeFlow.exe")
        }
        if ($env:ProgramFiles) {
            $candidates += (Join-Path $env:ProgramFiles "WeFlow-Lite\WeFlow-Lite.exe")
            $candidates += (Join-Path $env:ProgramFiles "WeFlow\WeFlow.exe")
        }
        foreach ($c in $candidates) {
            if ($c -and (Test-Path $c)) { return $c }
        }
        return ""
    }
    $candidates = @()
    if ($ChatlogExe) { $candidates += $ChatlogExe }
    if ($env:CHATLOG_EXE) { $candidates += $env:CHATLOG_EXE }
    $cmd = Get-Command "chatlog" -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
    $candidates += (Join-Path $BuildDir "tools\chatlog.exe")
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return ""
}

function Find-WxExportReader {
    $py = Get-VenvPython
    try {
        & $py -c "import wxexport, wxexport_reader" 2>$null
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

    $wxExportOk = Find-WxExportReader
    if ($wxExportOk) {
        Write-Host "[OK] wxexport_reader ready (python -m wxexport_reader)"
    } else {
        Write-Host "[INFO] wxexport not installed in venv yet (install via: uv pip install --python .venv\Scripts\python.exe -e `".[windows-wxexport]`")"
    }
    $wfExe = Find-ReadBackendExe "weflow"
    $clExe = Find-ReadBackendExe "chatlog"
    if ($wfExe) { Write-Host "[OK] WeFlow / WeFlow-Lite executable found: $wfExe" } else { Write-Host "[INFO] WeFlow-Lite.exe / WeFlow.exe not auto-detected (download WeFlow-Lite-<ver>-x64-Setup.exe from https://github.com/hicccc77/WeFlow/releases or set WEFLOW_EXE / -WeFlowExe)" }
    if ($clExe) { Write-Host "[OK] chatlog executable found: $clExe" } else { Write-Host "[INFO] chatlog.exe not auto-detected (optional; set CHATLOG_EXE or -ChatlogExe if using chatlog)" }

    $ports = @(
        @{ Port = 5035; Label = "wxexport_reader HTTP read backend" },
        @{ Port = 5030; Label = "chatlog HTTP read backend" },
        @{ Port = 5031; Label = "WeFlow HTTP read backend" },
        @{ Port = 5032; Label = "WeFlow WS read push" },
        @{ Port = 5034; Label = "windows_sender UIA write service" },
        @{ Port = 18790; Label = "Bridge Core" }
    )
    $readUp = $false
    foreach ($p in $ports) {
        $listening = Test-PortListening $p.Port
        $tag = if ($listening) { "[OK] listening" } else { "[INFO] not listening" }
        Write-Host ("    port {0,-5} ({1}): {2}" -f $p.Port, $p.Label, $tag)
        if ($listening -and ($p.Port -in 5035, 5030, 5031, 5032)) { $readUp = $true }
    }
    if (-not $readUp) {
        Write-Host "[WARN] No read backend listening on 5035 (wxexport_reader), 5031/5032 (WeFlow), or 5030 (chatlog). Official WeChat alone only supports sending."
        Write-Host "       Next step Option A (wxexport_reader, recommended for WeChat 4.2.x):"
        Write-Host "         pip install wxexport, then run: .\scripts\win_stack.ps1 start -ReadBackend wxexport"
        Write-Host "       Next step Option B (WeFlow-Lite, standalone Windows installer — not a pip/npm package):"
        Write-Host "         Download WeFlow-Lite-<version>-x64-Setup.exe from https://github.com/hicccc77/WeFlow/releases, install & open it, decrypt DB, enable Settings -> API Service (port 5031)."
        Write-Host "       Next step Option C (chatlog, if you already have chatlog.exe): Run 'chatlog key && chatlog decrypt && chatlog server' (port 5030), then start with '-ReadBackend chatlog'."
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
        $effectiveBackend = if ($ReadBackend) { $ReadBackend } elseif ($env:WCHAT_WINDOWS_READ_BACKEND) { $env:WCHAT_WINDOWS_READ_BACKEND } else { "weflow" }
        if ($ReadBackend) {
            [Environment]::SetEnvironmentVariable("WCHAT_WINDOWS_READ_BACKEND", $ReadBackend, "Process")
        }

        if ($effectiveBackend -eq "wxexport" -and -not (Test-PortListening 5035)) {
            if (Find-WxExportReader) {
                Start-Bg "wxexport_reader" @("-m", "wxexport_reader")
                Start-Sleep -Seconds 2
            } else {
                Write-Host "[WARN] wxexport mode selected but wxexport is not installed in venv. Run: uv pip install --python .venv\Scripts\python.exe -e `".[windows-wxexport]`""
            }
        } elseif ($effectiveBackend -eq "chatlog" -and -not (Test-PortListening 5030)) {
            $clExe = Find-ReadBackendExe "chatlog"
            if ($clExe) {
                $clPidFile = Join-Path $PidDir "chatlog.pid"
                $clOut = Join-Path $LogDir "chatlog.out.log"
                $clErr = Join-Path $LogDir "chatlog.err.log"
                $clProc = Start-Process -FilePath $clExe -ArgumentList @("server") -WorkingDirectory $WchatRoot -RedirectStandardOutput $clOut -RedirectStandardError $clErr -PassThru -WindowStyle Hidden
                Set-Content -Path $clPidFile -Value $clProc.Id
                Write-Host "[chatlog] started server (pid $($clProc.Id))"
            } else {
                Write-Host "[WARN] chatlog mode selected but port 5030 is not listening and chatlog.exe was not found."
            }
        } elseif ($effectiveBackend -eq "weflow" -and -not (Test-PortListening 5031)) {
            $wfExe = Find-ReadBackendExe "weflow"
            if ($wfExe) {
                Write-Host "[INFO] Launching WeFlow-Lite ($wfExe) — ensure Settings -> API Service is enabled on port 5031."
                Start-Process -FilePath $wfExe | Out-Null
                Start-Sleep -Seconds 2
            } else {
                Write-Host "[WARN] WeFlow HTTP (5031) is not listening and WeFlow-Lite.exe was not found. Download WeFlow-Lite-<version>-x64-Setup.exe from https://github.com/hicccc77/WeFlow/releases and enable API Service, or switch to -ReadBackend chatlog."
            }
        }

        Start-Bg "windows_sender" @("-m", "windows_sender")
        Start-Bg "bridge_core" @("-m", "bridge_core")
        Start-Sleep -Seconds 2
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:18790/v1/health"
        $health | ConvertTo-Json -Compress
        if (-not $health.online) {
            Write-Host "[WARN] Bridge Core and windows_sender are running, but read backend ($effectiveBackend) is NOT online (online=false). Check wxexport_reader (5035/health), WeFlow (5031/5032), or chatlog (5030)."
        }
    }
    "stop" {
        Stop-Bg "bridge_core"
        Stop-Bg "windows_sender"
        Stop-Bg "wxexport_reader"
        Stop-Bg "chatlog"
    }
    "status" {
        foreach ($url in @("http://127.0.0.1:5035/health", "http://127.0.0.1:5030/api/v1/session?limit=1&format=json", "http://127.0.0.1:5031/health", "http://127.0.0.1:5034/health", "http://127.0.0.1:18790/v1/health")) {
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
