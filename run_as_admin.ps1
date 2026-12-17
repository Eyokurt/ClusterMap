$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtual environment not found at $PythonExe. Run 'uv venv --python 3.12; uv pip install -e `".[dev]`"' first."
    exit 1
}

Start-Process -FilePath $PythonExe -ArgumentList "-m", "clustermap" -WorkingDirectory $ProjectRoot -Verb RunAs
