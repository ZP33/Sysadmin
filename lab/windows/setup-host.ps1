# One-time host setup for the lab (Windows 11 Pro). Run in an ADMIN PowerShell:
#   powershell -ExecutionPolicy Bypass -File lab\windows\setup-host.ps1
# 1st run: enables Hyper-V and asks to reboot.
# 2nd run (after the reboot): installs Multipass and creates the private switch.
# Multipass must be installed AFTER Hyper-V is active, or its service fails to start (MSI error 1920).
$ErrorActionPreference = 'Stop'
$me = "$env:USERDOMAIN\$env:USERNAME"
$hv = Get-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All
if ($hv.State -ne 'Enabled') {
  Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All -All -NoRestart | Out-Null
  # Lets this user manage VMs and switches without admin rights afterwards
  try { Add-LocalGroupMember -SID 'S-1-5-32-578' -Member $me } catch {}
  if ((Read-Host "Hyper-V enabled. Reboot now, then run this script again. Reboot? (y/n)") -eq 'y') { Restart-Computer }
  return
}
if (-not (Get-Command multipass -ErrorAction SilentlyContinue) -and -not (Test-Path 'C:\Program Files\Multipass\bin\multipass.exe')) {
  winget install --id Canonical.Multipass -e --silent --accept-package-agreements --accept-source-agreements
}
if (-not (Get-VMSwitch -Name OceanEV -ErrorAction SilentlyContinue)) {
  New-VMSwitch -Name OceanEV -SwitchType Internal | Out-Null   # VM-to-VM only, the host needs no IP on it
}
& 'C:\Program Files\Multipass\bin\multipass.exe' networks
Write-Host "Done. Next: lab\windows\create-vms.ps1 (no admin needed)"
