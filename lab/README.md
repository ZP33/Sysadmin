# Running the lab on one Windows PC

This is how I built and tested the VMs: one Windows 11 Pro PC (32 GB RAM)
with Hyper-V and Multipass. Any other way to get Ubuntu 24.04 VMs works too
(cloud, Proxmox, VirtualBox); then only `ansible/inventory.ini` changes.

```
 Windows PC (Hyper-V)
   "Multipass vNetwork" switch  10.97.0.0/24  DHCP + NAT to the internet   = "outside"
   "OceanEV" internal switch    10.10.0.0/24  fixed IPs, VM to VM          = private network
       ctl   10.10.0.5   Ansible + nmap (control machine, not part of the task)
       lb    10.10.0.10
       node1 10.10.0.11   node2 10.10.0.12   node3 10.10.0.13
       dir   10.10.0.20  (bonus)
```

Every VM has two NICs: `eth0` on the Multipass switch (internet, and the
"outside" address used for the nmap test) and `eth1` on the private switch
with the fixed IP from the inventory. The firewall rules are built from the
`10.10.0.x` addresses.

## Steps

1. Once, in an admin PowerShell: `lab\windows\setup-host.ps1` (enables
   Hyper-V and installs Multipass; reboot when it asks, then run it again).
2. `lab\windows\create-vms.ps1` creates all six VMs with cloud-init
   (SSH key, fixed IP on eth1). About 3 minutes per VM.
   On my PC a launch sometimes timed out with the VM running but not
   reachable; `multipass restart <name>` fixed it every time.
3. On ctl: `sudo apt install ansible nmap git`, copy the SSH private key to
   `~/.ssh/id_ed25519`, clone this repo, then `cd ansible && ansible-playbook site.yml`.

Why Ansible runs on a VM: WSL on the same PC cannot route to the Hyper-V VM
networks (tested in NAT and mirrored mode), and tunnelling SSH through the
Windows `ssh.exe` corrupted the stream. A small control VM on both networks
is simpler and also gives a real "outside" machine for the nmap test.
