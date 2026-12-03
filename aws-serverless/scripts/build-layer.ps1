<#
.SYNOPSIS
  Download the third-party dependencies as Lambda-compatible (Linux x86_64,
  Python 3.12) wheels into layers/common/python/.

  This avoids needing Docker: pip just *downloads* the prebuilt Linux build of
  lxml (and the pure-Python packages) instead of compiling anything locally.

  Run this once now, and again only if you change layers/common/requirements.txt.
  After it finishes, a plain `sam build` (no --use-container) works.
#>
$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$layer = Join-Path $here "..\layers\common"
$target = Join-Path $layer "python"
$req = Join-Path $layer "requirements.txt"

if (Test-Path $target) {
    Write-Host "Cleaning old $target ..."
    Remove-Item $target -Recurse -Force
}

Write-Host "Downloading Linux/py3.12 wheels into $target ..."
pip install `
    --platform manylinux2014_x86_64 `
    --implementation cp `
    --python-version 3.12 `
    --only-binary=:all: `
    --upgrade `
    --target $target `
    -r $req

Write-Host ""
Write-Host "Layer dependencies ready in layers/common/python/." -ForegroundColor Green
Write-Host "Next: sam build   (no --use-container needed)"
