# KERN Local Agent - Windows thin bootstrap (decision cv/397).
#
# Downloads the signed, self-contained kern-agent binary for this architecture,
# verifies it, registers it as a per-user scheduled task, self-tests, and reports
# the install outcome. No Python, no pip, no compiler, no Ollama, no NSSM on the
# client -- all of that is resolved once in CI. Fails fast: it will NOT register
# the task or report success if any step fails.
#
# Usage (paste into PowerShell -- admin NOT required):
#   & ([scriptblock]::Create((irm https://app.kernai.org/local-agent/windows.ps1))) -Token kern_xxxx

param(
    [Parameter(Mandatory = $true)][string]$Token,
    [string]$ApiUrl    = "https://app.kernai.org",
    [string]$IngestUrl = "https://ingest.kernai.org/v1/ingest",
    [string]$BaseUrl   = "https://app.kernai.org/local-agent"
)

$ErrorActionPreference = "Stop"

$Arch    = if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "arm64" } else { "x64" }
$Version = "unknown"

# No native win-arm64 build exists yet -- cryptography has no prebuilt wheel for
# native ARM64 Windows Python and falls back to a Rust/OpenSSL source build that
# fails on GitHub's windows-11-arm runner (hit live 2026-07-20, cv/427). Windows
# 11 on ARM ships with transparent x64 emulation, so ARM64 hosts download and run
# the working x64 binary instead of 404ing. Telemetry still reports the real
# host arch ($Arch); only the download target changes.
$DownloadArch = if ($Arch -eq "arm64") { "x64" } else { $Arch }

function Report([string]$status, [string]$detail) {
    # Best-effort install telemetry (P1d endpoint). Never fails the install.
    try {
        $body = @{ status = $status; detail = $detail; arch = $Arch; version = $Version } | ConvertTo-Json
        Invoke-RestMethod -Method Post -Uri "$ApiUrl/api/v1/local-agent/install-report" `
            -Headers @{ "x-kern-key" = $Token } -ContentType "application/json" -Body $body -TimeoutSec 10 | Out-Null
    } catch { }
}

# -- 1. Architecture ---------------------------------------------------------
if ($DownloadArch -ne $Arch) {
    Write-Host "[install] architecture: win-$Arch (no native build yet -- using win-$DownloadArch via x64 emulation)"
} else {
    Write-Host "[install] architecture: win-$Arch"
}
$InstallDir = Join-Path $env:LOCALAPPDATA "KERN"
$BinPath    = Join-Path $InstallDir "kern-agent.exe"
$BinUrl     = "$BaseUrl/kern-agent-win-$DownloadArch.exe"
$ShaUrl     = "$BaseUrl/kern-agent-win-$DownloadArch.sha256"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

# Stop any prior install before overwriting the binary -- a re-run (retry,
# upgrade, troubleshooting) otherwise fails to download because a running
# Scheduled Task still holds kern-agent.exe open. Best-effort: a fresh
# machine has neither, both no-op.
$TaskName = "KERNLocalAgent"
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Get-Process -Name "kern-agent" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2

# -- 2. Download to a fresh temp path, then swap into place ------------------
# Downloading straight to $BinPath still hit "being used by another process"
# twice live tonight even with the stop-task/process step above -- most
# likely Windows Defender's real-time scan grabbing a transient lock on a
# freshly-written .exe, a known race that isn't fully solved by stopping
# processes alone. A temp path + retry loop handles this regardless of
# exact cause (AV scan window, slow process teardown, indexing service).
Write-Host "[install] downloading $BinUrl"
$TempBinPath = Join-Path $InstallDir "kern-agent.exe.download"
$maxAttempts = 5
for ($i = 1; $i -le $maxAttempts; $i++) {
    try {
        if (Test-Path $TempBinPath) { Remove-Item $TempBinPath -Force -ErrorAction SilentlyContinue }
        Invoke-WebRequest -Uri $BinUrl -OutFile $TempBinPath
        Move-Item -Path $TempBinPath -Destination $BinPath -Force
        break
    } catch {
        if ($i -eq $maxAttempts) { Report "failed" "download/swap failed after $maxAttempts attempts: $_"; throw }
        Write-Host "[install] download/swap attempt $i failed ($_), retrying in $($i)s..."
        Start-Sleep -Seconds $i
    }
}
$expected = ((Invoke-WebRequest -Uri $ShaUrl -UseBasicParsing).Content -split '\s+')[0].ToLower()
$actual   = (Get-FileHash $BinPath -Algorithm SHA256).Hash.ToLower()
if ($expected -and $actual -ne $expected) {
    Report "failed" "sha256 mismatch"
    throw "SHA256 mismatch: expected $expected got $actual"
}
Write-Host "[install] hash verified"

# -- 3. Verify Authenticode signature (warn until signing cert exists) -------
$sig = Get-AuthenticodeSignature $BinPath
if ($sig.Status -ne "Valid") {
    Write-Warning "[install] binary is not code-signed yet (status: $($sig.Status)). Proceeding; signing lands with the Authenticode cert (Phase 0)."
}

$Version = (& $BinPath version) 2>&1
Write-Host "[install] installed kern-agent $Version to $BinPath"

# -- 4. Configure token (non-interactive) ------------------------------------
& $BinPath set-token --token $Token --api-url $ApiUrl --ingest-url $IngestUrl
if ($LASTEXITCODE -ne 0) { Report "failed" "set-token failed"; throw "set-token failed" }

# -- 5. Register per-user scheduled task (AtLogOn, restart on failure) --------
$Action   = New-ScheduledTaskAction -Execute $BinPath -Argument "run"
$Trigger  = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) -StartWhenAvailable
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "KERN Local Agent" | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "[install] scheduled task $TaskName registered + started"

# -- 6. Self-test ------------------------------------------------------------
& $BinPath status
if ($LASTEXITCODE -ne 0) { Report "failed" "self-test (status) nonzero"; throw "Self-test failed" }

Report "ok" "installed win-$Arch $Version"
Write-Host "[install] done. kern-agent win-$Arch installed, configured, and running."
