# KERN Local Agent — Windows Installer
# Installs Ollama, pulls nomic-embed-text, installs kern-agent as a Windows Service via NSSM.
# Run in PowerShell as Administrator: .\windows.ps1 <path-to-kern-agent.exe>

param(
    [Parameter(Mandatory=$false)]
    [string]$BinaryPath = "kern-agent.exe"
)

$ErrorActionPreference = "Stop"
$BinaryDest = "$env:ProgramFiles\KERN\kern-agent.exe"
$NssmUrl    = "https://nssm.cc/release/nssm-2.24.zip"
$NssmDir    = "$env:ProgramFiles\KERN\nssm"

Write-Host ""
Write-Host "╔══════════════════════════════════════════╗"
Write-Host "║  KERN Local Agent — Windows Installer    ║"
Write-Host "╚══════════════════════════════════════════╝"
Write-Host ""

# ── Ollama ─────────────────────────────────────────────────────────────────────
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    Write-Host "Installing Ollama..."
    $ollamaInstaller = "$env:TEMP\OllamaSetup.exe"
    Invoke-WebRequest -Uri "https://ollama.ai/download/OllamaSetup.exe" -OutFile $ollamaInstaller
    Start-Process -FilePath $ollamaInstaller -ArgumentList "/S" -Wait
    $env:PATH = "$env:PATH;$env:LOCALAPPDATA\Programs\Ollama"
} else {
    Write-Host "Ollama already installed."
}

# Pull embedding model
Write-Host "Pulling nomic-embed-text (this may take a few minutes)..."
Start-Process ollama -ArgumentList "pull nomic-embed-text" -Wait -NoNewWindow

# ── NSSM ──────────────────────────────────────────────────────────────────────
if (-not (Test-Path "$NssmDir\nssm.exe")) {
    Write-Host "Downloading NSSM..."
    New-Item -ItemType Directory -Force -Path $NssmDir | Out-Null
    $zip = "$env:TEMP\nssm.zip"
    Invoke-WebRequest -Uri $NssmUrl -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $env:TEMP -Force
    Copy-Item "$env:TEMP\nssm-2.24\win64\nssm.exe" "$NssmDir\nssm.exe"
    $env:PATH = "$env:PATH;$NssmDir"
}

# ── kern-agent binary ─────────────────────────────────────────────────────────
Write-Host "Installing kern-agent to $BinaryDest..."
New-Item -ItemType Directory -Force -Path (Split-Path $BinaryDest) | Out-Null
Copy-Item $BinaryPath $BinaryDest -Force

# ── First-run setup ───────────────────────────────────────────────────────────
Write-Host ""
Write-Host "Running first-run setup..."
& $BinaryDest setup

Write-Host ""
Write-Host "Installation complete."
Write-Host "Run 'kern-agent status' to verify."
