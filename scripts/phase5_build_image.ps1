param(
    [string]$Distribution = "Ubuntu-24.04"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $projectRoot
try {
    $python = Join-Path $projectRoot ".venv311\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $python)) {
        throw "Project Python 3.11 environment is missing at $python"
    }
    & $python -c "from backend.sandbox import build_test_image; print(build_test_image())"
    if ($LASTEXITCODE -ne 0) {
        throw "Phase 5.1 test image build failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}
