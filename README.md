# vfsa-mac-pin

Automation for the vFSA aggregate MAC desync fix. On every KVM hypervisor that
carries a FortiGate-VM (vFSA) HA node, it gives each aggregate's second-member
SR-IOV VF the same host-assigned MAC as its first member: in the libvirt
definition, and on the running VF. It reads FortiOS and the hypervisor before
it changes anything, pins standby nodes before primaries, and verifies the
result from both ends.

Nothing is changed inside FortiOS. Every FortiOS command the play runs is a
read.

Background, proof and caveats are in the root cause analysis:
<https://docs.slashvar.io/network-security/fortigate/vfsa-aggregate-mac-desync-rca/>

## Contents

1. [What the fix is](#1-what-the-fix-is)
2. [What is in this repository](#2-what-is-in-this-repository)
3. [How a run works](#3-how-a-run-works)
4. [Set it up](#4-set-it-up)
5. [Use it](#5-use-it)
   - [Without Ansible: the script by hand](#without-ansible-the-script-by-hand)
6. [Read the output](#6-read-the-output)
7. [After a run](#7-after-a-run)
8. [Variables](#8-variables)
9. [What has been proven on real devices](#9-what-has-been-proven-on-real-devices)
10. [Troubleshooting](#10-troubleshooting)
11. [Development](#11-development)

## 1. What the fix is

A vFSA has four aggregates. Each aggregate has two members, and each member is
an SR-IOV virtual function (VF) on a different physical port of the
hypervisor:

| Aggregate | FortiOS ports | First-member VF | Second-member VF |
|---|---|---|---|
| agg0 | port3 / port4 | `eth0` VF 0 | `eth2` VF 0 |
| agg1 | port5 / port6 | `eth1` VF 0 | `eth3` VF 0 |
| agg2 | port7 / port8 | `eth0` VF 1 | `eth2` VF 1 |
| agg3 | port9 / port10 | `eth1` VF 1 | `eth3` VF 1 |

This is the layout of the four hosts the automation has run on, and it is the
script's default. A VF is named by physical port and VF index, not by PCI
address: the PCI bus number depends on the slot the card sits in and differs
between hosts with the same ports. A host that is cabled differently needs its
own layout (`PAIRS` by hand, `vfsa_pairs` in the play, section 8).

libvirt assigns every VF its own MAC. FortiOS runs the whole aggregate on the
first member's MAC, so the second member's VF has to accept a MAC that is not
the one the host assigned to it. The host keeps that address only as a
secondary filter, and a VF reset can drop it. The member then stops receiving
traffic while FortiOS still shows it up.

The fix removes the difference: the host assigns the second member the same
MAC as the first. There are two parts, and a pair needs both.

| Part | Command the tool runs | Takes effect | Lasts |
|---|---|---|---|
| Definition pin | edits `<mac address=.../>` of the second member in the libvirt definition, then `virsh define` | at the next guest **start** | permanently |
| Runtime pin | `ip link set <pf> vf <n> mac <aggregate MAC>` | at once (resets that VF for about a second) | until the guest is next started |

## 2. What is in this repository

| Path | What it is |
|---|---|
| `roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh` | The tool that runs on a hypervisor: `check`, `pin-xml`, `pin-runtime`, `show`. Bash, plus Python 3 for the XML edit. Usable on its own, without Ansible: see [the script by hand](#without-ansible-the-script-by-hand). |
| `plugins/filter_plugins/vfsa.py` | Parsers for the FortiOS output, and the function that decides whether a pair is verified. |
| `roles/vfsa_mac_pin/` | The Ansible role: `tasks/read.yml` (reads, changes nothing) and `tasks/apply.yml` (pins and verifies). |
| `playbooks/deploy-vfsa-mac-pin.yml` | The playbook: read everything, pin standby hosts, pin primary hosts. |
| `inventory/example.yml` | Inventory template. Your own copy, `inventory/hosts.yml`, is ignored by git. |
| `tests/` | 31 tests. They run the real script against stand-ins for `virsh`, `ip` and `/sys`, seeded with states read from real hypervisors. |

## 3. How a run works

```mermaid
flowchart TD
    A[Read FortiOS on the cluster address:<br/>HA health, sync, MACs of both nodes] --> B[Read each hypervisor:<br/>libvirt definition and running VF MACs]
    B --> C[Match each hypervisor to its HA node<br/>by the guest's management MAC]
    C --> D{Anything to pin?}
    D -- no --> V
    D -- yes --> E[Hypervisor of the STANDBY node:<br/>definition pin, then runtime pin]
    E --> F[Read both ends again and assert]
    F -- failed --> X[Stop. The primary is not touched.]
    F -- ok --> G[Hypervisor of the PRIMARY node:<br/>same steps]
    G --> V[Read both ends again and assert:<br/>every aggregate pinned, HA healthy and in sync]
```

The rules the code enforces, in the order it applies them:

1. **Read first.** The play never assumes which hypervisor carries which HA
   node. `diagnose sys ha mac` lists both nodes' MACs; the guest's `port1` MAC
   is in the libvirt definition; the two are matched. This is repeated on
   every run, because a failover changes the answer.
2. **Pin only to the MAC FortiOS reports.** A running VF is set only to the
   MAC FortiOS reports for that node's aggregate, and only if that equals the
   first member's MAC on the hypervisor. If the three sources disagree the
   aggregate is reported as `INCONSISTENT` and nothing is changed.
3. **Never pin a virtual MAC at runtime.** An aggregate that runs on an FGCP
   virtual MAC (`00:09:0f:09:...`) is reported, its definition is pinned to
   the first member's own MAC, and its running VFs are left alone.
4. **Standby first, one host at a time.** A failure on the standby's
   hypervisor stops the play before the primary's is touched.
5. **Runtime pins need a healthy cluster.** HA health must be `OK` and both
   members `in-sync`. VFs are reset one at a time, 10 seconds apart, and never
   both members of one aggregate.
6. **The definition edit is checked.** The previous definition is saved first.
   After `virsh define` the new definition must differ from the saved one in
   exactly the pinned `<mac>` lines. If anything else differs, the saved
   definition is restored and the run fails.
7. **Verify from both ends.** After any change the play reads the hypervisor
   and FortiOS again and fails unless every aggregate is pinned.

## 4. Set it up

### 4.1 What you need

| Where | Requirement |
|---|---|
| Control node (where you run Ansible) | Linux with `ssh` and `make`, Python 3.11 to 3.13, and network reach to the hypervisors and the FortiGate cluster address |
| Each hypervisor | root login by SSH key; `bash`, `python3`, `virsh` and `ip` (all present on the four hosts it has run on) |
| Each FortiGate cluster | an administrator account with an SSH public key, reachable on the cluster's management address; the control node's source address in that account's trusted hosts, if trusted hosts are set |

The play was run from Fedora with ansible-core 2.18 on Python 3.13. The Python
range is the one ansible-core 2.18 supports on a control node.

### 4.2 Clone and install

```bash
git clone git@github.com:angeletdemon/vfsa-mac-pin.git
cd vfsa-mac-pin
make venv PYTHON=python3.13      # creates .venv and installs ansible-core, pytest, the linters
source .venv/bin/activate
make test                        # 31 tests, no device is contacted
```

### 4.3 Write your inventory

```bash
cp inventory/example.yml inventory/hosts.yml
```

Edit `inventory/hosts.yml`. Each pair is one group under `vfsa_hypervisors`:

```yaml
vfsa_pair_site1:
  vars:
    vfsa_cluster_address: 192.0.2.10    # FortiGate cluster address; the HA primary answers there
  hosts:
    site1-kvm-a:
      ansible_host: 192.0.2.11          # hypervisor A
    site1-kvm-b:
      ansible_host: 192.0.2.12          # hypervisor B
```

Do not record which hypervisor is primary. The play works that out.

`inventory/hosts.yml` is in `.gitignore`, so your addresses are never
committed.

### 4.4 Give the control node access to the hypervisors

The play logs in as root with your SSH key and checks host keys
(`host_key_checking = True`). Accept each hypervisor's host key once, after
comparing the fingerprint with one you trust (the console, or a host that
already knows it):

```bash
ssh root@192.0.2.11 'hostname; virsh list --all'
```

If your key is not the default one, pass it on the command line with
`--private-key ~/.ssh/your_key`.

### 4.5 Give the control node read access to FortiOS

The play runs these four commands on the cluster address, over SSH, and
nothing else:

```text
get system status
get system ha status
diagnose sys ha mac
diagnose hardware deviceinfo nic <port>
```

Add your public key to an administrator account on the FortiGate:

```text
config system admin
    edit <admin-name>
        set ssh-public-key1 "ssh-ed25519 AAAA... you@host"
    next
end
```

Then check that a command works without a password prompt:

```bash
printf 'get system ha status\n' | ssh -T -o BatchMode=yes admin@192.0.2.10
```

The role defaults are user `admin` and key `~/.ssh/id_ed25519`. Change them in
the inventory or with `-e` (section 8). All testing so far used a
`super_admin` account. Whether a read-only profile is allowed to run the two
`diagnose` commands has not been tested.

### 4.6 First run: a report

```bash
ansible-playbook playbooks/deploy-vfsa-mac-pin.yml --check
```

`--check` changes nothing on any device. It prints the state of every
aggregate on every hypervisor and what a real run would do.

## 5. Use it

| Goal | Command |
|---|---|
| Report only | `ansible-playbook playbooks/deploy-vfsa-mac-pin.yml --check` |
| Pin and verify every pair in the inventory | `ansible-playbook playbooks/deploy-vfsa-mac-pin.yml` |
| One pair | add `--limit vfsa_pair_site1` |
| Definition only, no VF is reset | add `-e vfsa_pin_runtime=false` |
| Different key for the hypervisors | add `--private-key ~/.ssh/your_key` |
| Different key for FortiOS | add `-e vfsa_cluster_ssh_key=~/.ssh/your_key` |

Limit by pair group, not by single host. With only one hypervisor in the run
the play cannot put the standby's host before the primary's.

The play is idempotent. A second run on a pinned pair reports `changed=0` and
still verifies.

### Without Ansible: the script by hand

`roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh` is one self-contained file. It
needs nothing else from this repository, so it can be handed over on its own.
On the hypervisor it needs root, `bash`, `python3`, `virsh` and `ip`.

The script finds the FortiGate-VM's libvirt domain itself, whatever it is
called: it is the one domain on the hypervisor whose definition holds a VF of
the layout in section 1. Every run starts by printing the name it is working
on. If more than one domain qualifies, for example because an old copy of the
guest is still defined, the script stops without changing anything and lists
them. Name the right one with `-d <domain>` on every command.

Before anything else, look at what the guest uses. This reads only:

```bash
./vfsa-vf-mac-pin.sh show
```

```text
domain: vFTGTvM1 (running)
GUEST PCI     TYPE     HOST VF       PORT:INDEX  MAC (definition)
0000:00:03.0  bridge   -             -           52:54:00:bb:01:01
0000:00:05.0  hostdev  0000:18:02.0  eth0:0      52:54:00:bb:00:01
0000:00:06.0  hostdev  0000:18:0a.0  eth2:0      52:54:00:bb:00:99
```

`PORT:INDEX` is the physical port and VF index of each VF. If the pairs differ
from section 1, write the layout for this host and export it before every
command (format in section 8). `GUEST PCI` is the address the guest sees; on
FortiOS, `diagnose hardware deviceinfo nic portN` prints it as `Bus:`, which
tells you which row is which port.

The script works on the hypervisor it runs on and never contacts FortiOS. That
leaves you four things the play otherwise does:

| The play does this | By hand |
|---|---|
| Reads HA health and sync before any VF is reset | step 1 |
| Reads the MAC each aggregate runs on, per node | step 2 |
| Matches each hypervisor to the HA node it carries | step 3 |
| Pins the standby's hypervisor before the primary's, and verifies in between | steps 4 to 6 |

Copy the script to both hypervisors:

```bash
scp roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh root@<hypervisor>:/root/
```

**Step 1. Confirm the cluster is healthy.** On the FortiGate cluster address:

```text
get system ha status
```

`HA Health Status` must read `OK`, and under `Configuration Status` both
serial numbers must read `in-sync`. If either is not so, do not run
`pin-runtime`. `pin-xml` is still safe, because it resets no VF.

**Step 2. Read the MAC each aggregate runs on.** On the same address:

```text
diagnose sys ha mac
```

The output has one block per node. The MACs below are illustrative.

```text
serial#=FGVMXXXXXXXXXX01 Primary
prio=0, phy_index= 0, itf_name= port1, mac=52.54.00.aa.01.01, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index=11, itf_name=  agg0, mac=52.54.00.aa.00.01, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index=12, itf_name=  agg1, mac=52.54.00.aa.00.02, vmac=--.--.--.--.--.--, linkfail=0
serial#=FGVMXXXXXXXXXX02 Secondary
prio=1, phy_index= 0, itf_name= port1, mac=52.54.00.bb.01.01, linkfail=0
prio=1, phy_index=11, itf_name=  agg0, mac=52.54.00.bb.00.01, linkfail=0
prio=1, phy_index=12, itf_name=  agg1, mac=52.54.00.bb.00.02, linkfail=0
```

Each node has its own aggregate MACs, so note the `aggN` rows of both blocks.
FortiOS prints a MAC with dots and the script takes it with colons:
`52.54.00.bb.00.01` is `52:54:00:bb:00:01`.

**Step 3. Find which block belongs to which hypervisor.** On each hypervisor:

```bash
./vfsa-vf-mac-pin.sh check --json | grep -o '"mgmt_macs":\[[^]]*\]'
```

These are the MACs of the guest's management ports in the libvirt definition.
The block from step 2 that lists one of them (as `port1` on the hosts it has run on) is
the node this hypervisor carries, and its heading says whether that node is
the primary or the standby. Do not go by host names. A failover changes the
answer, so read it again if one has happened since.

**Step 4. Pin the hypervisor that carries the standby node.** Use the
aggregate MACs of that node's block.

```bash
# The table, cross-checked against FortiOS. Changes nothing.
./vfsa-vf-mac-pin.sh check --agg-mac agg0=<MAC> --agg-mac agg1=<MAC> --agg-mac agg2=<MAC> --agg-mac agg3=<MAC>

# Definition pin. Lists its edits and asks before it changes anything.
./vfsa-vf-mac-pin.sh pin-xml

# Runtime pin. Lists the commands and asks. Each one resets a VF for about a second, 10 seconds apart.
./vfsa-vf-mac-pin.sh pin-runtime --agg-mac agg0=<MAC> --agg-mac agg1=<MAC> --agg-mac agg2=<MAC> --agg-mac agg3=<MAC>
```

The table has one row per aggregate. The states are the ones in section 6.

```text
domain: vFTGTvM1 (found by its VFs)
AGG   PORTS        2ND VF      1ST (def)         2ND (def)         1ST (runtime)     2ND (runtime)     STATE
agg0  port3/port4  eth2 vf 0   52:54:00:bb:00:01 52:54:00:bb:00:01 52:54:00:bb:00:01 52:54:00:bb:00:01 PINNED
agg1  port5/port6  eth3 vf 0   52:54:00:bb:00:02 52:54:00:bb:00:02 52:54:00:bb:00:02 52:54:00:bb:00:99 DEF-ONLY
agg2  port7/port8  eth2 vf 1   52:54:00:bb:00:03 52:54:00:cc:00:07 52:54:00:bb:00:03 52:54:00:bb:00:03 RUNTIME-ONLY
agg3  port9/port10 eth3 vf 1   52:54:00:bb:00:04 52:54:00:cc:00:08 52:54:00:bb:00:04 52:54:00:cc:00:08 NOT-PINNED
```

Rules for `--agg-mac`:

- **Take every value from step 2, never from the script's own table.** The
  script compares what you pass with the first member's MAC on the hypervisor
  and refuses to pin where they differ. A value copied from its table always
  agrees with it, so the comparison then proves nothing.
- **Pass an FGCP virtual MAC (`00.09.0f.09...`) as FortiOS reports it too.**
  The script then reports that aggregate as one of the `VMAC` states and does
  not reset its VFs. Do not substitute the first member's MAC for it.
- **Stop on `INCONSISTENT` or `VMAC-MISMATCH`.** The hypervisor, the
  definition and FortiOS disagree about that aggregate. The script changes
  nothing for it; see section 10.

Every mode prints the table first, so read the `STATE` column of each run.
`pin-runtime` skips an aggregate it will not touch and can still end with
`nothing to do` and exit code 0. The `check` in step 5 is what tells you the
result.

`--only aggN` limits `pin-runtime` to the aggregates you name. `--yes` skips
the questions. Both pin modes are idempotent: what is already pinned is
skipped.

**Step 5. Verify before you touch the primary's hypervisor.**

```bash
./vfsa-vf-mac-pin.sh check --agg-mac agg0=<MAC> --agg-mac agg1=<MAC> --agg-mac agg2=<MAC> --agg-mac agg3=<MAC>; echo "exit $?"
```

| Exit code of `check` | Meaning |
|---|---|
| 0 | every aggregate is pinned |
| 1 | at least one is not |
| 2 | an error; nothing was changed |

Then run `get system ha status` again. HA status alone is not proof (section
9), but an unhealthy cluster is a reason to stop here.

**Step 6. Repeat steps 4 and 5 on the hypervisor that carries the primary
node,** with the aggregate MACs of the primary's block. Afterwards, check each
second member from inside FortiOS on the cluster address:

```text
diagnose hardware deviceinfo nic port4
diagnose hardware deviceinfo nic port6
diagnose hardware deviceinfo nic port8
diagnose hardware deviceinfo nic port10
```

`HWaddr` and `Permanent Hwaddr` must both equal the aggregate's MAC. This
check reaches only the node that answers the cluster address. For the standby
node, the table from step 5 on its hypervisor is the proof.

Section 7 applies unchanged: the definition pin takes effect at the next guest
start, and the previous definition is kept in `/root` on the hypervisor.

## 6. Read the output

Each hypervisor gets one block. The MACs below are illustrative.

```text
HA node FGVMXXXXXXXXXX01 (primary), HA health OK, config in sync
agg0 port3/port4  PINNED    def 52:54:00:aa:00:01 / 52:54:00:aa:00:01  running 52:54:00:aa:00:01 / 52:54:00:aa:00:01
agg1 port5/port6  PINNED    def 52:54:00:aa:00:02 / 52:54:00:aa:00:02  running 52:54:00:aa:00:02 / 52:54:00:aa:00:02
agg2 port7/port8  PINNED    def 52:54:00:aa:00:03 / 52:54:00:aa:00:03  running 52:54:00:aa:00:03 / 52:54:00:aa:00:03
agg3 port9/port10 DEF-ONLY  def 52:54:00:aa:00:04 / 52:54:00:aa:00:04  running 52:54:00:aa:00:04 / 52:54:00:bb:00:99
```

`def` is the libvirt definition, `running` is the VF on the host. In each pair
the first value is the first member and the second is the second member. The
aggregate is pinned when all four are equal.

| State | Meaning | What a run does |
|---|---|---|
| `PINNED` | definition and running VF hold the aggregate MAC | nothing |
| `NOT-PINNED` | neither does | definition pin and runtime pin |
| `DEF-ONLY` | definition is right, running VF is not: a fragile or broken member | runtime pin |
| `RUNTIME-ONLY` | running VF is right, definition is not: the next guest start undoes it | definition pin |
| `PINNED-VMAC` | definition pinned; the aggregate runs on an FGCP virtual MAC that the guest driver installed on both VFs | nothing |
| `VMAC-DEF-NOT-PINNED` | as above, definition not pinned | definition pin |
| `VMAC-LEGACY` | FortiOS runs the aggregate on a virtual MAC that the host does not show on the VF | nothing: the pin cannot cover this, it needs the driver fix from Fortinet |
| `VMAC-MISMATCH`, `INCONSISTENT` | hypervisor, definition and FortiOS disagree | the play stops for that hypervisor without changing it |

A run ends with one verdict per hypervisor:

```text
site1-kvm-a (primary FGVMXXXXXXXXXX01): 4 aggregates pinned in the definition and on the running VFs;
FortiOS reads HWaddr = Permanent Hwaddr = aggregate MAC on every second member; HA OK, in sync.
```

For the hypervisor of a standby node the verdict says that the hypervisor view
is the proof. That is deliberate, see section 9.

## 7. After a run

**The definition pin needs a guest start to take effect.** `virsh start`, or a
reboot of the hypervisor, reads the definition. A reboot from inside FortiOS,
or `virsh reboot`, does not. Where the runtime pin was also applied, the
running guest is already correct and the start can wait for a maintenance
window.

To restart a node deliberately, do the standby first:

```bash
virsh shutdown vFTGTvM1      # the guest powered off cleanly within 15 s in testing
virsh domstate vFTGTvM1      # wait for "shut off"
virsh start vFTGTvM1
```

Then run the play again. It verified both restarted nodes in testing about a
minute after the start, once HA was back in sync.

**Roll back the definition.** Every definition pin leaves the previous
definition on the hypervisor, readable by root only:

```bash
ls /root/vFTGTvM1.xml.before-*
virsh define /root/vFTGTvM1.xml.before-<UTC timestamp>
```

That file holds the full definition, which includes a console password. Do not
copy it off the host or paste it anywhere.

**A runtime pin is not rolled back.** Setting a second member back to its old
MAC puts it in the broken state the fix removes.

**After a hypervisor rebuild** the definition is new and unpinned. Run the
play again.

## 8. Variables

Set them in `inventory/hosts.yml` (per pair or per host) or with `-e`.

| Variable | Default | Meaning |
|---|---|---|
| `vfsa_cluster_address` | none, required per pair | FortiGate cluster management address |
| `vfsa_domain` | `vFTGTvM1` | libvirt domain name of the FortiGate-VM. The play always passes this name to the script, so set it per pair or per host where the name differs. Run by hand, the script finds the domain itself. |
| `vfsa_pin_runtime` | `true` | `false` pins the definition only |
| `vfsa_pin_settle` | `10` | seconds between VF resets on one host |
| `vfsa_verify_settle` | `20` | seconds between a runtime pin and the read-back |
| `vfsa_cluster_ssh_user` | `admin` | FortiOS account |
| `vfsa_cluster_ssh_key` | `~/.ssh/id_ed25519` | private key for that account |
| `vfsa_cluster_ssh_extra_args` | `[]` | extra `ssh` arguments for the FortiOS connection, as a list |
| `vfsa_pairs` | empty | aggregate layout, if it differs from section 1 |

`vfsa_pairs` takes one line per aggregate: name, first-member VF, second-member
VF, FortiOS ports. A VF is written `PORT:INDEX` (`eth0:0` is VF 0 of `eth0`) or
as its PCI address (`0000:18:02.0`). By hand the same lines go in the `PAIRS`
environment variable. `vfsa-vf-mac-pin.sh show` on the hypervisor prints the
`PORT:INDEX` and PCI address of every VF the guest uses.

```yaml
vfsa_pairs: |
  agg0 eth0:0 eth2:0 port3/port4
  agg1 eth1:0 eth3:0 port5/port6
```

## 9. What has been proven on real devices

Run on two lab pairs on 2026-12-08: one on FortiOS 7.6.9 (guest driver iavf
5.15.210) and one on FortiOS 7.4.14 (iavf 4.5.3), on Intel i40e hosts.

| Path | Proven on a device | How |
|---|---|---|
| Report, node matching, standby-first order | yes | both pairs, including with HA roles swapped after a failover |
| Definition pin | yes | both hosts of the 7.4.14 pair |
| Guest start from a pinned definition | yes | both guests of the 7.4.14 pair: libvirt assigned the pinned MACs to all eight VFs |
| Runtime pin, one VF | yes | a standby member and a primary member were broken on purpose, then repaired by the play |
| Runtime pin, three VFs in one run | yes | standby node |
| Idempotence | yes | repeated runs report `changed=0` |
| Aggregate on an FGCP virtual MAC | partly | reported and definition-pinned once; a guest start into that state is covered by the stand-in tests only |
| `VMAC-LEGACY`, restore after a bad `virsh define` | no | stand-in tests only |
| Finding the domain by its VFs, the layout by port and VF index, `show` | no | stand-in tests only; added 2026-12-09 after a host with another PCI bus number rejected the PCI-address layout |

Two things learned from those runs that shape how the play verifies:

- **`diagnose sys ha mac` does not show a broken member.** With a member's VF
  moved to a wrong MAC, that table kept listing the member on the aggregate
  MAC, and HA health stayed `OK`. On the primary,
  `diagnose hardware deviceinfo nic <port>` does show it, and the play reads
  it. A standby node cannot be asked per NIC from the cluster address, so for
  a standby the hypervisor's own view of the VF is the proof.
- **A broken member does not degrade HA health.** The cluster reported healthy
  and in sync every time a member was broken. Do not use HA status as evidence
  that the aggregates are intact.

## 10. Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| `Host key verification failed` for a hypervisor | its key is not in your `known_hosts`, or the host was rebuilt | compare the fingerprint with a trusted source, then accept it (section 4.4); do not disable checking |
| The first task fails with `Permission denied (publickey)` on the cluster address | the FortiOS account has no SSH key, or your source address is not in its trusted hosts | section 4.5 |
| `0 HA nodes carry one of this guest's management MACs ... expected exactly 1` | the hypervisor is grouped with the wrong `vfsa_cluster_address` | fix the inventory group |
| `no 'serial#=... Primary\|Secondary' block in the output` | the address is not an HA cluster, or the account cannot run `diagnose sys ha mac` | run the command by hand on that address |
| `the hypervisor, the libvirt definition and FortiOS disagree about aggN. Nothing was changed.` | `INCONSISTENT` or `VMAC-MISMATCH` | compare `ip link show <pf>` on the host with `diagnose hardware deviceinfo nic <port>` on the node; see the RCA's caveats |
| `HA health ..., sync ...: not resetting a VF on a cluster in that state.` | the cluster is not healthy or not in sync | fix HA first; or pin the definition only with `-e vfsa_pin_runtime=false` |
| `domain <name> not found` | the name given with `-d`, or `vfsa_domain`, is not a domain on that hypervisor | `virsh list --all` on the hypervisor |
| `no libvirt domain on this host holds a VF of the layout` | the script was not run as root, or the guest's VFs are at other PCI addresses than section 1 | run as root; compare the `hostdev` addresses in `virsh dumpxml <domain>` with the layout and set `PAIRS` (`vfsa_pairs` in the play) |
| `more than one libvirt domain holds VFs of the layout: ...` | two definitions on the hypervisor use the same VFs | name the one to work on with `-d` |
| `layout: <port> has no VF <n> on this host`, `layout: <address> is not an SR-IOV VF on this host` | the layout names a VF this hypervisor does not have | `vfsa-vf-mac-pin.sh show` lists the VFs each guest uses; write the layout from it |
| `aggN: <domain> does not use <port> vf <n> ... together` | the VFs exist, but this guest's definition does not hold both | as above |
| `aggN: <pf> vf <n> reads <MAC> after set; stopping` | the host did not take the MAC | check `dmesg` on the hypervisor for the PF driver's message |
| `the new definition differed from the old one in more than the pinned mac lines; restored <file>` | libvirt rewrote something else on `virsh define` | nothing was left changed; compare the backup with `virsh dumpxml --inactive` by hand |
| The final assertion lists `FortiOS: portN HWaddr ... / Permanent ...` | the member is fragile or broken inside the guest | run the play again without `--check`; if it persists, restart the guest (section 7) |

## 11. Development

```bash
make test     # pytest: the script against the stand-ins, and the parsers
make lint     # yamllint, ansible-lint, bash -n
```

The stand-ins are `tests/scripts/fakes/virsh` and `tests/scripts/fakes/ip`.
The script reaches them through the `VIRSH`, `IP` and `SYSFS` environment
variables, so the tests run the same file that runs on a hypervisor.

XML is parsed with Python's standard library, not `defusedxml`. The only input
is the output of `virsh dumpxml` on the hypervisor itself, read as root, and
the hypervisors do not carry `defusedxml`.

CI (`.github/workflows/ci.yml`) runs a secrets scan, the linters and the tests
on every pull request. It contacts no device.
