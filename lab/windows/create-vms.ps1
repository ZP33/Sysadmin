# Creates the lab VMs with Multipass on Hyper-V (no admin needed once setup-host.ps1 ran).
#   .\create-vms.ps1                 # all VMs
#   .\create-vms.ps1 -Only dir       # just one (e.g. test 7: rebuild dir)
# Needs an SSH key in %USERPROFILE%\.ssh\oceanev(.pub):  ssh-keygen -t ed25519 -f $HOME\.ssh\oceanev
# eth0 = Multipass default switch (internet, managed by Multipass)
# eth1 = "OceanEV" internal switch, fixed IP 10.10.0.x (used by Ansible and VM-to-VM traffic)
param([string[]]$Only)
$ErrorActionPreference = 'Stop'
$pub = (Get-Content "$HOME\.ssh\oceanev.pub" -Raw).Trim()
$vms = [ordered]@{ lb = '10.10.0.10'; node1 = '10.10.0.11'; node2 = '10.10.0.12'; node3 = '10.10.0.13'; dir = '10.10.0.20'; ctl = '10.10.0.5' }
$size = @{ lb = @('2','2G','15G'); node1 = @('2','2G','20G'); node2 = @('2','2G','20G'); node3 = @('2','2G','20G'); dir = @('1','1G','10G'); ctl = @('1','1G','10G') }
New-Item -ItemType Directory -Force "$PSScriptRoot\cloud-init" | Out-Null
foreach ($name in $vms.Keys) {
  if ($Only -and $name -notin $Only) { continue }
  $ip = $vms[$name]; $mac = "52:54:00:0e:0a:{0:x2}" -f [int]($ip.Split(".")[3])
  $ci = @"
#cloud-config
hostname: $name
ssh_authorized_keys:
  - $pub
write_files:
  - path: /etc/netplan/60-oceanev.yaml
    permissions: '0600'
    content: |
      network:
        version: 2
        ethernets:
          oceanev:
            match:
              macaddress: "$mac"
            set-name: eth1
            dhcp4: false
            addresses: [$ip/24]
runcmd:
  - netplan apply
"@
  $f = "$PSScriptRoot\cloud-init\$name.yaml"
  [IO.File]::WriteAllText($f, $ci.Replace("`r`n","`n"))
  $s = $size[$name]
  Write-Host "Launching $name ($ip)..."
  & 'C:\Program Files\Multipass\bin\multipass.exe' launch 24.04 --name $name --cpus $s[0] --memory $s[1] --disk $s[2] `
    --network "name=OceanEV,mac=$mac,mode=manual" --cloud-init $f --timeout 900
}
& 'C:\Program Files\Multipass\bin\multipass.exe' list


