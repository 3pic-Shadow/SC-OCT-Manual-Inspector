$ErrorActionPreference = "Stop"

python -m pip install -r requirements-build.txt
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name ManualInspector `
    run_manual_inspector.py

Write-Host "Built dist\ManualInspector.exe"
