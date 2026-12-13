# Start the demo board: seeds a synthetic history, runs a live crew, prints the URL.
# Extra arguments are passed through, e.g.  .\scripts\demo.ps1 --port 9000
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath (Join-Path $PSScriptRoot "..")
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "uv is required: https://docs.astral.sh/uv/"
    exit 1
}
uv sync --quiet
uv run dispatch serve --demo @args
exit $LASTEXITCODE
