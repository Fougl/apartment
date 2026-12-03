<#
.SYNOPSIS
  Patch the apartment/config secret with the eTurizem mTLS client cert + key
  (base64) and, optionally, the CallMeBot WhatsApp recipients.

  Run this AFTER the first `sam deploy`. The cert/key are too large to pass as
  CloudFormation parameters, so they are injected here.

.EXAMPLE
  ./scripts/upload-secrets.ps1 `
      -CertPath ..\..\cert.pem `
      -KeyPath  ..\..\key.pem `
      -CallmebotRecipients "+38640000001:1234567,+38640000002:7654321"
#>
param(
    [string]$Stack = "apartment-automation",
    [string]$Region = "eu-central-1",
    [string]$CertPath = "..\..\cert.pem",
    [string]$KeyPath = "..\..\key.pem",
    [string]$CallmebotRecipients = ""
)

$ErrorActionPreference = "Stop"

Write-Host "Looking up secret ARN from stack '$Stack'..."
$secretArn = aws cloudformation describe-stacks --stack-name $Stack --region $Region `
    --query "Stacks[0].Outputs[?OutputKey=='ConfigSecretArn'].OutputValue" --output text
if (-not $secretArn) { throw "Could not find ConfigSecretArn output on stack $Stack" }

Write-Host "Fetching current secret value..."
$current = aws secretsmanager get-secret-value --secret-id $secretArn --region $Region `
    --query SecretString --output text | ConvertFrom-Json

if (Test-Path $CertPath) {
    $current.eturizem_cert_pem_b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path $CertPath)))
    Write-Host "  + eTurizem cert loaded from $CertPath"
} else {
    Write-Warning "Cert not found at $CertPath - leaving eturizem_cert_pem_b64 unchanged"
}

if (Test-Path $KeyPath) {
    $current.eturizem_key_pem_b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path $KeyPath)))
    Write-Host "  + eTurizem key loaded from $KeyPath"
} else {
    Write-Warning "Key not found at $KeyPath - leaving eturizem_key_pem_b64 unchanged"
}

if ($CallmebotRecipients -ne "") {
    $current.callmebot_recipients = $CallmebotRecipients
    Write-Host "  + CallMeBot recipients set"
}

# Write to a temp file and use file:// to avoid any shell-quoting issues.
$tmp = New-TemporaryFile
($current | ConvertTo-Json -Compress -Depth 5) | Set-Content -Path $tmp -Encoding utf8
try {
    aws secretsmanager put-secret-value --secret-id $secretArn --region $Region `
        --secret-string "file://$($tmp.FullName)" | Out-Null
    Write-Host "Secret updated successfully." -ForegroundColor Green
}
finally {
    Remove-Item $tmp -Force
}
