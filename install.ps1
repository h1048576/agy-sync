$ErrorActionPreference = 'Stop'
python -B "$PSScriptRoot\install.py"
exit $LASTEXITCODE
