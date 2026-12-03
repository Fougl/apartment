<#
.SYNOPSIS
  Print the full Smoobu + CheckinScan webhook URLs (base + secret path segment)
  to paste into the Smoobu / CheckinScan dashboards.

.EXAMPLE
  ./scripts/show-webhook-urls.ps1
#>
param(
    [string]$Stack = "apartment-automation",
    [string]$Region = "eu-central-1"
)

$ErrorActionPreference = "Stop"

function Get-Output($key) {
    aws cloudformation describe-stacks --stack-name $Stack --region $Region `
        --query "Stacks[0].Outputs[?OutputKey=='$key'].OutputValue" --output text
}

$secretArn   = Get-Output "ConfigSecretArn"
$smoobuBase  = Get-Output "SmoobuWebhookBaseUrl"
$checkinBase = Get-Output "CheckinScanWebhookBaseUrl"

$secret = aws secretsmanager get-secret-value --secret-id $secretArn --region $Region `
    --query SecretString --output text | ConvertFrom-Json
$ws = $secret.webhook_secret

Write-Host ""
Write-Host "=== Webhook URLs ===" -ForegroundColor Cyan
Write-Host "Smoobu      ->  $smoobuBase/$ws"
Write-Host "CheckinScan ->  $checkinBase/$ws"
Write-Host ""
Write-Host "Paste the Smoobu URL into: Smoobu -> Settings -> For developers -> Webhooks."
Write-Host "(CheckinScan webhook is optional; the scheduled poller runs every 10 min regardless.)"
