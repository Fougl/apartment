<#
.SYNOPSIS
    Refresh the public GitHub mirror from the current master tree.

.DESCRIPTION
    The mirror is ONE parentless commit, not a copy of master: master's early
    history still contains cert.pem / key.pem / "sigen-ca fiz.p12", so pushing
    that history would publish the eTurizem mTLS private key.

    This rebuilds the orphan `public` branch from the working tree, sweeps every
    tracked file for credentials first, force-pushes it to github:master, and
    returns to master. Safe to re-run; it never touches master's history.
#>
[CmdletBinding()]
param([switch]$DryRun)

$ErrorActionPreference = 'Stop'
Set-Location (git rev-parse --show-toplevel)

$startBranch = git rev-parse --abbrev-ref HEAD
if ($startBranch -ne 'master') { throw "Run this from master (currently on '$startBranch')." }
if (git status --porcelain)    { throw "Working tree is dirty - commit or stash first." }

# 1) Credential sweep over tracked files. The only tolerated matches are the
#    documented fake placeholder numbers used in docs and examples.
$pattern = 'LIVE_|Bearer [A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{20,}|BEGIN (RSA )?PRIVATE KEY|\+386[0-9]{8}|[0-9]{12}'
# This script's own regex definitions match the pattern they define, as does
# any doc line quoting it - exclude the definitions, not the whole file.
$allowed = '\+3864000000[0-9]|git ls-files \| while read|^\s*\$(pattern|allowed)\s*='
$hits = git ls-files | ForEach-Object {
    Select-String -Path $_ -Pattern $pattern -AllMatches -ErrorAction SilentlyContinue
} | Where-Object { $_.Line -notmatch $allowed }
if ($hits) {
    $hits | ForEach-Object { Write-Host "  LEAK $($_.Path):$($_.LineNumber): $($_.Line.Trim())" -ForegroundColor Red }
    throw "Credential sweep failed - $($hits.Count) suspicious line(s). Nothing pushed."
}
Write-Host "sweep clean over $((git ls-files | Measure-Object -Line).Lines) tracked files" -ForegroundColor Green

if ($DryRun) { Write-Host "DryRun - stopping before publish."; return }

# 2) Rebuild the orphan branch from scratch so no master history comes with it.
$summary = git log -1 --format='%s' master
try {
    git branch -D public 2>&1 | Out-Null
    git checkout --orphan public | Out-Null
    git add -A

    $staged = git diff --cached --name-only
    $bad = $staged | Select-String -Pattern '\.pem$|\.p12$|samconfig|^legacy/'
    if ($bad) { throw "Refusing to publish - secret file staged: $bad" }

    git commit -q -m "Apartment automation on AWS SAM" -m @"
Serverless apartment automation: Smoobu webhooks + EventBridge schedules
driving Lambda, with DynamoDB for reservation state, S3 for invoice PDFs
and SNS for SMS.

Published as a single squashed commit - master's history is not mirrored
here because it still contains the eTurizem mTLS key material. Credentials
live in Secrets Manager and a gitignored samconfig.toml.

Mirrors master at: $summary
"@
    git push -f github public:master
    Write-Host "published $(git rev-parse --short HEAD) -> github:master ($($staged.Count) files)" -ForegroundColor Green
}
finally {
    git checkout $startBranch | Out-Null
}
