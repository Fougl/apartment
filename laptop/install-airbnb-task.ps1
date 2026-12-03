<#
.SYNOPSIS
  Register the Windows scheduled task that runs the Airbnb invoice robot.

.DESCRIPTION
  The 4th-7th of each month at 12:00, as the signed-in user (the robot opens a real
  Chrome window, so it needs the desktop session). When the laptop was off or asleep
  then, Windows runs it at the next chance (StartWhenAvailable). Runs on battery too.
  A run with nothing to file ends in seconds without opening Chrome.

  Without -Apply it only prints the task definition. -Apply replaces an existing
  task of the same name.

.EXAMPLE
  pwsh laptop/install-airbnb-task.ps1           # show the plan
  pwsh laptop/install-airbnb-task.ps1 -Apply    # register it
#>
param(
    [switch]$Apply,
    [string]$TaskName = 'Apartment - Airbnb invoice robot',
    [string]$Pythonw = (Join-Path $HOME '.pyenv\pyenv-win\versions\apartment\Scripts\pythonw.exe')
)

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'airbnb_invoice.py'
foreach ($f in $Pythonw, $script) { if (-not (Test-Path $f)) { throw "Missing: $f" } }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Downloads last month's Airbnb VAT invoice and files it in the accountant's Dropbox (apartment repo, laptop/airbnb_invoice.py).</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-01T12:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByMonth>
        <DaysOfMonth><Day>4</Day><Day>5</Day><Day>6</Day><Day>7</Day></DaysOfMonth>
        <Months><January/><February/><March/><April/><May/><June/><July/><August/><September/><October/><November/><December/></Months>
      </ScheduleByMonth>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$user</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT15M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$Pythonw</Command>
      <Arguments>"$script"</Arguments>
      <WorkingDirectory>$PSScriptRoot</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

if (-not $Apply) {
    Write-Host "Plan only - would register '$TaskName' for ${user}:" -ForegroundColor Yellow
    Write-Host $xml
    Write-Host 'Re-run with -Apply to register it.' -ForegroundColor Yellow
    return
}
Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force | Out-Null
$info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host "Registered '$TaskName'. Next run: $($info.NextRunTime)" -ForegroundColor Green
