# OCPP on Docker Swarm behind HAProxy (Ocean EV task)

Four Ubuntu 24.04 VMs: `lb` runs HAProxy and is the only public entry point,
and `node1` to `node3` form a Docker Swarm with three managers. The OCPP server
runs as a Swarm service with 3 replicas. The setup includes a firewall, daily
config backups to node3, and Prometheus alerts. It is all Ansible.
Bonus: central login from a fifth VM, `dir` (OpenLDAP + SSSD).

## Architecture

```
                      Internet / tester
                            |
                   80/tcp   |   22/tcp (all VMs)
                            v
                 +---------------------+
                 | lb                  |
                 |  HAProxy :80        |  leastconn, health check GET /health every 2 s
                 |  Prometheus  (lo)   |  + Alertmanager, blackbox, node_exporter
                 |  test client (20 CP)|
                 +---------------------+
                   |        |        |      9000/tcp: only lb -> nodes
                   v        v        v      9100/tcp: only lb -> nodes (metrics)
           +---------+ +---------+ +---------+
           | node1   | | node2   | | node3   |   Swarm: 3 managers (Raft quorum 2 of 3)
           | mgr     | | mgr     | | mgr     |   2377/tcp 7946/tcp+udp 4789/udp only between nodes
           | ocpp #1 | | ocpp #2 | | ocpp #3 |   one replica per node, port 9000 (host mode)
           +---------+ +---------+ +---------+
                                   | /srv/backups  <- every VM pushes its daily config archive (SSH)
                                   +-------------
           +---------+
           | dir     |  bonus: OpenLDAP (ldaps 636, only from lb + nodes)
           +---------+  every other VM: SSSD -> users, groups, SSH keys, password for sudo
```

### Why these choices

| Choice | Reason |
|---|---|
| Replicas publish port 9000 in **host mode**, not the Swarm routing mesh | HAProxy checks and balances each replica directly. With the mesh, a HAProxy health check on node1 could be answered by a replica on node3. A broken replica would then stay hidden and connections would be load-balanced twice. |
| `max_replicas_per_node: 1` | Spreads replicas across nodes. In host mode two replicas cannot share port 9000 on one node anyway. |
| `balance leastconn` | WebSockets stay open for hours. Round robin counts new connections, so after a failover leastconn evens out the load better. |
| `on-marked-down shutdown-sessions` | A powered-off VM sends no TCP reset, so clients would hang until a timeout. HAProxy closes their sessions as soon as the health check fails (about 4 s), and the chargers reconnect at once. Tested on the VMs: HAProxy marked node2 down 7 s after power-off, and all 20 chargers were back on node1/node3 within about 35 s (the client retries with backoff). |
| `update_config: parallelism 1, order stop-first, delay 20s, failure_action rollback` | Rolling update one replica at a time. The other two keep serving. stop-first is required because the new task needs the same host port. A failed health check rolls back. |
| Container **healthcheck** in the stack | Swarm replaces a hung replica on its own and waits for health during an update. |
| **DOCKER-USER** iptables rules on the nodes | Docker's own iptables rules handle published ports before ufw sees them, so ufw alone would leave port 9000 open to everyone. The rule allows 9000 only from lb. Tested in a network namespace: open without the rule, blocked with it, allowed from the lb address. |
| Images built on each node (no registry) | Simplest setup for 3 nodes. `--resolve-image never` makes Swarm use the local image. In production I would use a registry (see Limits). |
| Ubuntu packages for HAProxy and Prometheus (not containers) | lb is not in the Swarm, so monitoring and the entry point keep working when the cluster has trouble. They also update with `apt`. |
| Backups are **pushed** to node3 with a write-only key (`rrsync -wo -no-del`) | node3 never needs root access to other VMs. A hacked VM cannot read or delete any backups (tested). |
| Ansible with plain modules + `community.general.ufw` | Easy to read and run again (idempotent). No roles or Galaxy dependencies beyond community.general. |

## Setup

How I built and ran it on one Windows PC (Hyper-V + Multipass, Ansible on a small control VM): see [lab/README.md](lab/README.md).

Requirements on your machine: Ansible (`pip install ansible`, which includes
community.general), plus SSH access as `ubuntu` with your key on all VMs.

```bash
cd ansible
# 1. put the VM IPs in inventory.ini (ansible_host = how you reach it, private_ip = VM-to-VM)
# 2. optional: e-mail for alerts in group_vars/all.yml
ansible all -m ping                    # all VMs answer
ansible-playbook site.yml              # everything, about 10 min on fresh VMs
```

`site.yml` runs these playbooks in order. Each one can also run alone:

| Playbook | What |
|---|---|
| `base.yml` | hostname, /etc/hosts, SSH hardening, ufw, node_exporter |
| `swarm.yml` | Docker, DOCKER-USER rules, Swarm init + 2 managers join, build images v1 + v2, Swarm metrics |
| `deploy.yml` | `docker stack deploy` (3 replicas) and wait until all run |
| `lb.yml` | HAProxy, Prometheus, Alertmanager, blackbox exporter |
| `backup.yml` | backup user on node3, daily timers, first backup + restore check |
| `client.yml` | test client with 20 chargers via lb (systemd service on lb) |
| `directory.yml` | bonus, only if `[directory]` has a host |

### Update v1 to v2 (and back)

```bash
ansible-playbook deploy.yml -e ocpp_version=v2     # rolling, one replica every ~20 s
ansible-playbook deploy.yml -e ocpp_version=v1     # rollback the same way
# by hand on any manager (same effect, but the stack file then still says v1):
docker service update --image ocpp-server:v2 ocpp_server
```

v1 and v2 are built from the same Dockerfile. v2 has a different image label
(`org.opencontainers.image.version`), so it is a different image ID and Swarm
really replaces the containers.

### Useful commands

```bash
# Monitoring UIs are on lb's localhost only. Open them with an SSH tunnel:
ssh -L 9090:127.0.0.1:9090 -L 9093:127.0.0.1:9093 -L 8404:127.0.0.1:8404 ubuntu@<lb>
#   http://localhost:9090/alerts  Prometheus rules    http://localhost:9093  Alertmanager
#   http://localhost:8404         HAProxy stats
http://<lb>/            # OCPP status page (only the replica that answered, see Limits)
http://<lb>/n1/ /n2/ /n3/   # status page of one replica each
ocpp-status                          # on lb: chargers online per replica + total
docker service ps ocpp_server        # on any node
journalctl -u ocpp-client -f         # on lb: client log
```

## Firewall

| VM | Open to the outside | Open only to other VMs |
|---|---|---|
| lb | 22, 80 | none (Prometheus 9090, Alertmanager 9093, blackbox 9115, HAProxy stats 8404 and node_exporter listen on 127.0.0.1) |
| node1-3 | 22 | 2377/tcp, 7946/tcp+udp, 4789/udp from the other nodes; 9000 and 9100 from lb only |
| dir | 22 | 636 from lb + nodes, 9100 from lb |

SSH: `PermitRootLogin no`, `PasswordAuthentication no` and `KbdInteractiveAuthentication no`
are set in `/etc/ssh/sshd_config.d/00-hardening.conf`. The file name matters:
sshd uses the first value it reads, and Ubuntu cloud images ship
`50-cloud-init.conf` with `PasswordAuthentication yes`.

## Backups

- **What:** all of `/etc` (HAProxy, Prometheus, SSH, ufw, sssd, LDAP TLS ...),
  `/opt/ocpp` (stack file), Swarm state dumps (`docker node ls`, `service inspect`),
  and on `dir` a `slapcat` of the LDAP config and data.
- **When:** daily at 02:30 (systemd timer `config-backup.timer`, up to 10 min random delay).
- **Where:** `node3:/srv/backups/<host>/<host>-YYYY-MM-DD.tar.gz` + `.sha256`.
- **Retention:** node3 keeps the 7 newest archives per host (`backup-maintain.timer`, 03:30).
- **Restore test, automatic:** every day node3 checks the newest archive of each
  host: checksum, full unpack, and the key files are present. The result is the
  metric `backup_verify_ok`, and the `BackupVerifyFailed` / `BackupTooOld` alerts use it.
- **Restore test, real (live demo):** `ansible-playbook restore-drill.yml` deletes
  `haproxy.cfg` on lb, restores it from node3's backup, validates it, reloads
  HAProxy and checks `/health`.
- **Restore any path:** `ansible-playbook restore.yml -e target=lb -e path=etc/haproxy [-e day=2026-12-05]`

Not backed up on purpose: the Swarm Raft store (Ansible rebuilds the Swarm in
minutes, and with 3 managers losing one changes nothing) and Prometheus metric history.

## Monitoring and alerts

Prometheus on lb scrapes node_exporter on every VM and probes `/health` on each
replica directly and through HAProxy. A small script on every manager writes Swarm
state as metrics (`swarm_node_ready`, replica counts) every 15 s. Because every
manager reports every node, a dead node is still reported by the other two.

| Alert | Rule | Required by the task |
|---|---|---|
| `OcppServiceDown` | /health through HAProxy fails 30 s | server not working |
| `OcppReplicaDown` | /health of one replica fails 30 s | server not working |
| `SwarmNodeNotReady` | `docker node ls` status not Ready for 30 s | node not Ready |
| `DiskAbove85Percent` | any real filesystem > 85 % for 2 min | disk > 85 % |
| `OcppReplicasMissing`, `SwarmNoManagerAnswers`, `HostDown`, `BackupTooOld`, `BackupVerifyFailed` | extras | |

Alerts show in Alertmanager (tunnel above). If `alert_email_to` and the SMTP
settings are filled in, they also go out by e-mail. Disk test:
`fallocate -l <size> /var/tmp/fill` on a node until `df` shows > 85 %, then delete the file.

## Acceptance tests: how to run them

| # | Test | How | Expected |
|---|---|---|---|
| 1 | Fresh setup | `ansible-playbook site.yml` | `http://<lb>/` + `/n1/ /n2/ /n3/` show 20 chargers online in total |
| 8 | Power off a node | power off node2 | Measured: HAProxy marks it down after 7 s and closes its sessions; all 20 chargers are back on node1/node3 within ~35 s. `SwarmNodeNotReady` and `OcppReplicaDown` fire after ~50 s, `HostDown` after ~80 s. The third replica goes to `Pending` ("no suitable node": one per node, host port). When node2 is back, the Swarm re-elects a leader (~20 s, the service keeps running), the replica starts again on node2 and new chargers go there. |
| 9 | v1 to v2 | `ansible-playbook deploy.yml -e ocpp_version=v2` | one replica at a time, chargers reconnect each time, `docker service ps` shows v2 |
| 10 | nmap from outside | `nmap -Pn -p- <lb>` and each node | lb: 22, 80. Nodes: 22 only |
| 2-7 | Central login | see below | |

### Results on the real VMs (6 Dec 2026)

All run from ctl against the 5 VMs described in [lab/README.md](lab/README.md).

| # | Result |
|---|---|
| 1 | `site.yml` on fresh VMs: no failures after the fixes listed under "Time and AI use". 3 replicas, one per node, 20 chargers online (7/7/6). A second run changes only the two tasks that always report a change (`docker stack deploy`, LDAP config). |
| 2-5 | alice: login + sudo on lb and node1-3. bob: login, sudo refused (not in sudoers). carol: key accepted, then `Access denied ... by PAM account configuration`. dave added on dir with `ldap-useradd` + `ldap-passwd`: login + sudo on all 4 VMs at once, no change on them. |
| 6 | dir powered off: alice login + sudo, bob login and `ubuntu` work from the SSSD cache; carol still refused. |
| 7 | dir deleted and created again (same name + IP), then `base.yml -l dir`, `directory-restore.yml`, `backup.yml`: users back from node3's backup, clients unchanged, alice login + sudo works. SSSD was online again within 2 min. |
| 8 | node2 powered off: down in HAProxy after 7 s, 20 chargers back on node1/node3 after ~35 s, SwarmNodeNotReady + OcppReplicaDown + HostDown fired. Back on: leader re-election ~20 s, replica restarted on node2. |
| 9 | v1 to v2: 74 s for the playbook, one replica at a time, after each step all 20 chargers back within ~25 s. |
| 10 | `nmap -Pn -p-` from ctl to every VM, on both its outside and its lab address: lb 22 + 80, node1-3 and dir 22 only. |
| backups | Restore drill passed (`haproxy.cfg` deleted and restored, `/health` 200). `restore.yml` restored `opt/ocpp` on node1. With 10 lb archives the daily job kept the newest 7. The node1 backup key cannot list or read node3. |
| disk | node1 filled to 88 %: `DiskAbove85Percent` fired after ~2 min, cleared after deleting the file. |

## Central login (bonus)

**Choice: OpenLDAP on `dir` + SSSD on every other VM.**
I picked it because it is the standard, small and well documented on Ubuntu
(FreeIPA's server is not packaged for Ubuntu, and Kerberos would add a lot for a
4-VM lab). SSSD gives offline caching, which test 6 needs.

- Groups: `admins` (SSH + sudo), `sshusers` (SSH only), `staff` (everyone's primary group, no access).
- Users: alice in `admins`, bob in `sshusers`, carol in neither.
- **SSH keys live in LDAP** (`sshPublicKey`). sshd fetches them with
  `AuthorizedKeysCommand /usr/bin/sss_ssh_authorizedkeys`. Password SSH stays off, as the task requires.
- **Who may log in:** SSSD `access_provider = simple`,
  `simple_allow_groups = admins, sshusers`. carol's key is valid, but PAM refuses her account.
- **sudo:** `/etc/sudoers.d/ldap-admins` contains `%admins ALL=(ALL:ALL) ALL`. sudo asks for the
  user's LDAP password. bob is not in `admins`, so sudo refuses him.
- **Security:** ldaps only (private CA, `ldap_tls_reqcert = demand`). Password hashes
  are never readable. SSSD binds with a read-only service account. Anonymous users can read nothing.

Setup: put the users' public keys in `ansible/keys/` (see `keys/README.md`),
uncomment `dir` in `inventory.ini`, then run `ansible-playbook base.yml directory.yml backup.yml`.

| # | Test | Result / how |
|---|---|---|
| 2 | alice on all VMs + sudo | `ssh -i ~/.ssh/alice alice@node1 sudo -v` works |
| 3 | bob + sudo | login works. `sudo` fails with "bob is not in the sudoers file" |
| 4 | carol | `Connection closed`; `/var/log/auth.log` shows `pam_sss ... Access denied` |
| 5 | new admin, no server change | on dir: `ldap-useradd dave admins dave.pub && ldap-passwd dave`. dave can log in everywhere within about a minute (SSSD cache is 60 s; new users are looked up at once). |
| 6 | **dir powered off** | SSSD goes offline and serves from its cache. Users who logged in to that VM before can still log in (key cached). If they used sudo there before, sudo still works (password hash cached, `cache_credentials = true`). A user who never logged in to that VM, or a user added while dir was down, cannot log in. The local `ubuntu` account keeps working as break-glass access. Nothing is lost; when dir is back, SSSD reconnects by itself within 2 min (`offline_timeout_max = 120`). Tested: alice login + sudo, bob login and the ubuntu account all worked on lb and node1 with dir powered off; carol stayed refused. |
| 7 | restore dir on a fresh VM | new VM with the same IP and name, then `ansible-playbook base.yml -l dir`, `ansible-playbook directory-restore.yml`, `ansible-playbook backup.yml`. Restores the TLS keys, slapd config and data from node3, so clients still trust the CA and need no change. |

Ansible is the source of truth for group membership in `group_vars/all.yml`. A
user added with `ldap-useradd` should also be added there, or the next
`directory.yml` run resets that group's membership.

## Runbook

**A Swarm node is down** (alerts: SwarmNodeNotReady, OcppReplicaDown, HostDown)
1. Check that the service is fine: `OcppServiceDown` is not firing, and `docker service ps ocpp_server` shows 2 running.
   Chargers have already moved (HAProxy). Quorum is 2 of 3, so the cluster still accepts changes.
2. Find the cause: console or hypervisor, `journalctl -u docker` after reboot, disk full?
3. If it comes back: nothing to do. The replica starts again, HAProxy adds it after 2 good checks.
   Existing chargers do not move back. New connections go there first (leastconn).
4. If it is lost: on a healthy manager run `docker node demote nodeX && docker node rm --force nodeX`.
   Create a fresh VM with the same IP, put your SSH key on it and run `ansible-playbook site.yml`
   (everything is idempotent, the other VMs do not change). The playbook joins it as a manager through
   a node that is still in the Swarm. It runs `swarm init` only if no node is in a Swarm, so even replacing
   node1 never creates a second cluster.
5. If node3 is lost: also restore `/srv/backups` from the off-site copy (see Limits) or start fresh.
6. **Two nodes down = quorum lost:** containers keep running but nothing can change.
   On the survivor run `docker swarm init --force-new-cluster --advertise-addr <ip>`, then rejoin the others.

**lb is down** (no alert can reach you, because Prometheus runs there too. An external uptime check is listed under Limits.)
1. Impact: total. All chargers are disconnected and retry with backoff (≤ 30 s).
2. Reboot or fix it. HAProxy starts at boot and chargers reconnect by themselves.
3. If lost: create a new VM with the same IPs, then run `ansible-playbook site.yml`.
   All lb configs come from Ansible. Metric history is lost, which is acceptable.

**dir is down** (bonus)
1. Impact: see test 6. Known users keep working from cache, and new logins for unknown users fail.
2. Fix or reboot. If it is lost, follow test 7 (`directory-restore.yml`).

## Limits and what I would add for production

- **lb is a single point of failure.** I would run two HAProxy VMs with keepalived (VRRP floating IP) or a cloud LB.
- **Monitoring runs on lb,** so it dies with lb. I would add a second Prometheus or an external uptime check (for example Uptime Kuma or Healthchecks.io), and a real alert channel (Slack, PagerDuty).
- **The app keeps state in memory per replica.** The status page at `/` shows only one replica's chargers, and a duplicate charger ID is only detected within one replica. For production the CSMS needs a shared store (Redis or Postgres). After a failover, chargers do not move back to a returning replica; a real system would rebalance slowly (for example by closing a few connections at a time).
- **No TLS on port 80.** Production OCPP should use `wss://` with certificates on HAProxy (OCPP security profile 2/3).
- **No registry.** I would use a private registry (or GHCR) with signed, pinned images instead of building on each node.
- **Backups stay inside the cluster (node3).** I would add an off-site copy (restic to S3 or similar) and encryption.
- **Secrets** in `group_vars` are placeholders. I would use `ansible-vault` and Docker secrets.
- **Central login:** one LDAP server. I would add a second slapd with replication (syncrepl), or use FreeIPA/Keycloak with 2FA.
  sudo rules could also come from LDAP (`sudo_provider = ldap`).
- **Logs:** central logs (Loki or journald forwarding) for HAProxy and the app.
- **OS:** unattended-upgrades, time sync check, CIS hardening, fail2ban on 22, or SSH only through lb as a bastion.

## Time and AI use

- **Time spent:** about 18 hours over 1 to 8 December 2026: reading the task and planning (~3 h),
  preparing the lab PC and the test runs on real VMs (~5 h), reviewing and learning the code and
  configs (~7 h), README and demo preparation (~3 h).
- **AI use:** built with the help of an AI assistant, for example for the Swarm and HAProxy configs,
  the LDAP/SSSD setup and the backup scripts. Items marked (AI draft) below were mistakes in that help.

Problems found and fixed during the build and testing:

- (AI draft) A group variable in a play's `hosts:` line (`hosts: "{{ swarm_leader }}"`) failed: Ansible does not load group_vars at that point. Changed to `hosts: swarm[0]`.
- (AI draft) A backup account named `backup` clashed with the Ubuntu system user (home /var/backups). Renamed to `backup_rx`.
- `docker stack deploy --detach=false` does not exist in older Docker versions. Removed; the playbook waits with `docker service ps` instead.
- The `community.crypto` collection was not needed just to create an SSH key. Replaced with `ssh-keygen ... creates=`.
- HAProxy `maxconn 20000` failed in a container test because of the FD limit. Fine on a VM, but worth knowing.
- Found only on the real VMs:
  - backup.yml wrote `/srv/backups/.ssh/authorized_keys` before creating `.ssh`. Fixed the order.
  - On the first run, dir's first backup was taken before slapd existed, so the restore check failed. site.yml now runs directory.yml before backup.yml.
  - (AI draft) The debconf preseed for slapd failed on re-runs when `no_log` is on (ansible-core 2.16). It now runs only before slapd is installed.
  - `ldap-passwd` could only ask for the password interactively. It now also reads it from stdin.
  - After a power-off/on, a node lost the lab entries in /etc/hosts: the cloud image's vendor data lets cloud-init rebuild the file at every boot, so backups failed (`could not resolve node3`). A cloud.cfg.d override did not help; the block now also goes into cloud-init's hosts template. Proven with a reboot.
  - SSSD backs off up to 1 h while dir is down, so it could take long to notice that dir is back. Set `offline_timeout_max = 120`.
  - The first failover estimate (about 10 s) was too optimistic. Measured: HAProxy marks the node down after ~7 s and all 20 chargers are back after ~35 s (test 8).

## Repo layout

```
lab/                    how I ran the VMs on one Windows PC (Hyper-V + Multipass)
app/                    server.py, client.py, Dockerfile (as given) + original docker-compose.yml
ansible/
  inventory.ini         VMs and groups
  group_vars/all.yml    all settings
  site.yml              runs everything
  base.yml swarm.yml deploy.yml lb.yml backup.yml client.yml directory.yml
  restore.yml restore-drill.yml directory-restore.yml
  templates/  files/    configs (HAProxy, Prometheus, alerts, stack, scripts, LDAP)
  keys/                 public keys for the LDAP test users
```
