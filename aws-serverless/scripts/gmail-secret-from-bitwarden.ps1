<#
.SYNOPSIS
  Copy the Gmail app password from Bitwarden into the apartment/config secret (merged).

.DESCRIPTION
  Run by a person: Bitwarden asks for the master password, then the vault is locked
  again at the end. Reads the Bitwarden login item "apartment/gmail"
  (username = the Gmail address, password = the 16-letter Google app password) and
  MERGES two fields into AWS Secrets Manager "apartment/config":
      gmail_address, gmail_app_password
  Every other field in the secret is kept exactly as it is. The password is never
  printed. Bitwarden access comes from the shared pc_install\lib\Secrets.ps1.

  Without -Apply it only shows the plan (which fields would be added or changed).

  Rotating: make a new app password in Google, put it in the Bitwarden item, re-run.
  Changing the Google account password deletes every app password, so do it then too.

.EXAMPLE
  pwsh aws-serverless/scripts/gmail-secret-from-bitwarden.ps1          # plan only
  pwsh aws-serverless/scripts/gmail-secret-from-bitwarden.ps1 -Apply   # write it
#>
param(
    [switch]$Apply,
    [string]$Item = 'apartment/gmail',
    [string]$SecretId = 'apartment/config',
    [string]$Region = 'eu-central-1'
)

$ErrorActionPreference = 'Stop'
if (-not (Get-Command aws -ErrorAction SilentlyContinue)) { throw 'AWS CLI is not on PATH.' }
$lib = Join-Path $HOME 'my_apps\pc_install\lib'
. (Join-Path $lib 'Common.ps1')
. (Join-Path $lib 'Secrets.ps1')

Connect-Bitwarden
try {
    $entry = Get-BwItemByName -Name $Item
    if (-not $entry) { throw "Bitwarden has no login item named '$Item'." }
    $address = "$($entry.login.username)".Trim()
    $password = "$($entry.login.password)" -replace '\s', ''
} finally {
    Disconnect-Bitwarden
}
if ($address -notmatch '^[^@\s]+@[^@\s]+\.[^@\s]+$') {
    throw "Bitwarden item '$Item': the username must be the Gmail address."
}
if ($password -notmatch '^[a-zA-Z]{16}$') {
    throw "Bitwarden item '$Item': the password must be the 16-letter Google app password."
}

$current = & aws secretsmanager get-secret-value --secret-id $SecretId --region $Region --query SecretString --output text
if ($LASTEXITCODE -ne 0 -or -not $current) { throw "Could not read $SecretId to merge into it." }
# -DateKind String: never turn a date-looking value into a DateTime and write it back changed.
$merged = [ordered]@{}
foreach ($p in ($current | ConvertFrom-Json -DateKind String).PSObject.Properties) { $merged[$p.Name] = $p.Value }

$new = [ordered]@{ gmail_address = $address; gmail_app_password = $password }
$untouched = @($merged.Keys | Where-Object { -not $new.Contains($_) }).Count
foreach ($k in $new.Keys) {
    $state = if (-not $merged.Contains($k)) { 'add' } elseif ($merged[$k] -ceq $new[$k]) { 'same' } else { 'change' }
    Write-Log "${k}: $state" -Level Info
    $merged[$k] = $new[$k]
}
Write-Log "The other $untouched fields stay as they are." -Level Info
if (-not $Apply) {
    Write-Log 'Plan only - nothing written. Re-run with -Apply to store it.' -Level Warn
    return
}

# Temp file + file:// keeps the JSON off the command line (same as guest_ai upload_secrets.ps1).
$tmp = New-TemporaryFile
try {
    ($merged | ConvertTo-Json -Compress) | Set-Content -Path $tmp -Encoding utf8NoBOM -NoNewline
    & aws secretsmanager put-secret-value --secret-id $SecretId --region $Region --secret-string "file://$($tmp.FullName)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "AWS Secrets Manager refused the update of $SecretId." }
} finally {
    Remove-Item $tmp -Force
}
Write-Log "$SecretId updated: gmail_address and gmail_app_password stored." -Level Good
