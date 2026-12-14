# Setup Windows development environment for Church Production Director

param(
    [string]$PythonVersion = "3.11",
    [string]$NodeVersion = "18"
)

$ErrorActionPreference = "Stop"

Write-Host "Church Production Director - Windows Setup" -ForegroundColor Green
Write-Host "==========================================" -ForegroundColor Green

# Check Python
Write-Host "`nChecking Python installation..." -ForegroundColor Cyan
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: Python not found. Please install Python 3.11+" -ForegroundColor Red
    Write-Host "Download from: https://www.python.org/downloads/" -ForegroundColor Yellow
    exit 1
}

$pythonVersion = python --version
Write-Host "Found: $pythonVersion" -ForegroundColor Green

# Check Node.js
Write-Host "`nChecking Node.js installation..." -ForegroundColor Cyan
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: Node.js not found. Please install Node.js 18+" -ForegroundColor Red
    Write-Host "Download from: https://nodejs.org/" -ForegroundColor Yellow
    exit 1
}

$nodeVersion = node --version
Write-Host "Found: $nodeVersion" -ForegroundColor Green

# Create .env if it doesn't exist
Write-Host "`nSetting up environment..." -ForegroundColor Cyan
function New-Secret([int]$Bytes = 32) {
    $buf = New-Object byte[] $Bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf)
    return ([Convert]::ToBase64String($buf)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    # Never ship placeholder secrets: generate per-install values now. The backend
    # refuses non-mock startup while any of these are empty or a known default.
    $env_text = Get-Content ".env" -Raw
    $env_text = $env_text -replace '(?m)^API_KEY=.*$',           ("API_KEY=" + (New-Secret))
    $env_text = $env_text -replace '(?m)^API_ADMIN_KEY=.*$',     ("API_ADMIN_KEY=" + (New-Secret))
    $env_text = $env_text -replace '(?m)^SECRET_KEY=.*$',        ("SECRET_KEY=" + (New-Secret 48))
    $env_text = $env_text -replace '(?m)^POSTGRES_PASSWORD=.*$', ("POSTGRES_PASSWORD=" + (New-Secret 18))
    $env_text = $env_text -replace '(?m)^EASYWORSHIP_AGENT_TOKEN=.*$', ("EASYWORSHIP_AGENT_TOKEN=" + (New-Secret))
    Set-Content ".env" $env_text -NoNewline
    Write-Host "Created .env from .env.example with generated API keys, SECRET_KEY, POSTGRES_PASSWORD and agent token" -ForegroundColor Green
    Write-Host "  Edit .env with your hardware configuration (ATEM, cameras, EasyWorship PC, mixer)." -ForegroundColor Yellow
    Write-Host "  Copy EASYWORSHIP_AGENT_TOKEN to the EasyWorship PC as EW_AGENT_TOKEN if you use the keystroke agent." -ForegroundColor Yellow
} else {
    Write-Host ".env already exists" -ForegroundColor Green
}

# Ollama is independently managed; never silently install or download models.
Write-Host "`nAI inference uses Ollama on the EasyWorship PC (OLLAMA_BASE_URL, or port 11434 on EASYWORSHIP_REMOTE_HOST)." -ForegroundColor Cyan
Write-Host "  On the EasyWorship PC: set OLLAMA_HOST=0.0.0.0:11434 and allow TCP 11434 from this machine only." -ForegroundColor Gray
Write-Host "  Configure OLLAMA_BASE_URL and OLLAMA_MODEL/FAST_MODEL/VISION_MODEL in .env." -ForegroundColor Gray
Write-Host "  qwen3.8:latest is the exact locally installed tag, not qwen3:8b or a public registry guarantee." -ForegroundColor Yellow
Write-Host "  Other machines need a matching provisioned tag or explicit compatible model overrides." -ForegroundColor Yellow
Write-Host "  This script does not install/start Ollama or download models; existing .env values are preserved." -ForegroundColor Gray
Write-Host "  RAG embeddings are separate. This migration does not enable voice playback." -ForegroundColor Gray

# Backend setup
Write-Host "`nSetting up backend..." -ForegroundColor Cyan
cd backend

if (-not (Test-Path "venv")) {
    Write-Host "  Creating Python virtual environment..." -ForegroundColor Gray
    python -m venv venv
    Write-Host "  Virtual environment created" -ForegroundColor Green
}

Write-Host "  Activating virtual environment..." -ForegroundColor Gray
.\venv\Scripts\Activate.ps1

Write-Host "  Installing dependencies..." -ForegroundColor Gray
pip install -r requirements.txt
Write-Host "  Backend dependencies installed" -ForegroundColor Green

cd ..

# Frontend setup
Write-Host "`nSetting up frontend..." -ForegroundColor Cyan
cd frontend

Write-Host "  Installing dependencies..." -ForegroundColor Gray
npm install
Write-Host "  Frontend dependencies installed" -ForegroundColor Green

cd ..

# Register weekly log retention and clean up existing stale logs.
Write-Host "`nSetting up weekly log cleanup..." -ForegroundColor Cyan
& (Join-Path $PSScriptRoot "install-log-purge-task.ps1")

# Docker check
Write-Host "`nChecking Docker installation..." -ForegroundColor Cyan
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Write-Host "Docker found" -ForegroundColor Green
    Write-Host "  Run 'docker-compose up -d' to start PostgreSQL" -ForegroundColor Gray
} else {
    Write-Host "Docker not found (optional)" -ForegroundColor Yellow
    Write-Host "  For development, install Docker Desktop: https://www.docker.com/products/docker-desktop" -ForegroundColor Gray
}

Write-Host "`n✅ Setup complete!" -ForegroundColor Green
Write-Host ""
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "1. Edit .env with your configuration" -ForegroundColor Gray
Write-Host "2. Run services:" -ForegroundColor Gray
Write-Host "   - Backend: .\scripts\start-backend.ps1" -ForegroundColor Gray
Write-Host "   - Frontend: .\scripts\start-frontend.ps1" -ForegroundColor Gray
Write-Host "   - All:      .\scripts\start-all.ps1" -ForegroundColor Gray
Write-Host "3. Start your configured Ollama server separately; verify the exact tag in its /api/tags." -ForegroundColor Gray
Write-Host "4. Check http://localhost:8000/health/ollama (bounded inference, default budget 480 seconds)." -ForegroundColor Gray
Write-Host "   Or, from backend with its environment active: python scripts/test_ollama.py" -ForegroundColor Gray
