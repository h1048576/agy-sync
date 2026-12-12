$ErrorActionPreference = 'Stop'
python -B "$PSScriptRoot\install.py" --uninstall
exit $LASTEXITCODE
