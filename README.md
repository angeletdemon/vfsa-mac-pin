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

## The short way: one script, by hand

`fix-vfsa-mac.sh` is the whole fix in one file. It needs no arguments, no Ansible
and no FortiOS login. The guest's name, the NIC names and the PCI addresses are
read from the hypervisor it runs on.

It gives the second port of each aggregate the first port's MAC (port3 to port4,
port5 to port6, port7 to port8, port9 to port10) in two places:

- the libvirt definition, so the fix lasts across guest starts and host reboots;
- the live VF, so the running guest is fixed now.

Nothing changes on the FortiGate, and the guest is not restarted.

### Walkthrough

**1. Copy the script to the hypervisor** and log in there as root.

```bash
scp fix-vfsa-mac.sh root@<hypervisor>:/root/
ssh root@<hypervisor>
```

**2. Look. This changes nothing.**

```bash
bash fix-vfsa-mac.sh
```

```text
Guest vFTGTvM1 is running. Each pair: the first port's MAC, then the second port's.
  port3 + port4   (eth0 vf 0 + eth2 vf 0)
      definition  52:54:00:3a:43:f3  52:54:00:ea:e7:9a   NOT PINNED
      live        52:54:00:3a:43:f3  52:54:00:ea:e7:9a   NOT PINNED
  ...

Not pinned. The fix is:
  definition of vFTGTvM1: port4 MAC 52:54:00:ea:e7:9a -> 52:54:00:3a:43:f3   (the MAC of port3)
  ip link set eth2 vf 0 mac 52:54:00:3a:43:f3   # port4: resets the VF, about a 1 s blip on that port
  ...
To do it:  bash fix-vfsa-mac.sh fix
```

A pair is pinned when both MACs on a line are the same. `definition` is what the
guest gets at its next start, `live` is what the host holds now. The lines under
"The fix is" are exactly what step 4 will do, and nothing else.

**3. On an HA pair, start with the hypervisor of the standby node.** To tell which
one you are on, take port3's MAC from step 2 and run this on the FortiGate:

```text
diagnose sys ha mac
```

It lists every port's MAC under `serial#=... Primary` and `serial#=... Secondary`,
written with dots (`52.54.00.3a.43.f3`). The hypervisor whose port3 MAC is under
`Secondary` carries the standby.

**4. Fix.**

```bash
bash fix-vfsa-mac.sh fix
```

It shows the same list, asks `Go ahead? [y/N]`, then:

```text
Definition pinned. Old one kept in /root/vFTGTvM1.xml.before-20261210T053721Z   (undo: virsh define /root/vFTGTvM1.xml.before-20261210T053721Z)
Live: port4 (eth2 vf 0) is now on 52:54:00:3a:43:f3
Live: port6 (eth3 vf 0) is now on 52:54:00:8a:52:4a
Live: port8 (eth2 vf 1) is now on 52:54:00:42:ef:84
Live: port10 (eth3 vf 1) is now on 52:54:00:e2:e4:a7
```

and prints the pairs again, now all `pinned`. The live changes are made one port
at a time, ten seconds apart, so it takes about half a minute. Each one resets
that VF: about a one second blip on that port while the aggregate's other port
keeps carrying traffic.

**5. Check from the FortiGate**, on the node that hypervisor carries, for the second
port of each pair (port4, port6, port8, port10):

```text
diagnose hardware deviceinfo nic port4 | grep -i hwaddr
```

`HWaddr` and `Permanent Hwaddr` must show the same MAC. That is the durable state.
The standby node has its own CLI; from the primary, `execute ha manage` reaches it.

**6. Repeat steps 1, 2, 4 and 5 on the other hypervisor.**

### Good to know

- **Running it again is safe.** Once everything is pinned it says
  `Everything is pinned. Nothing to do.` and changes nothing.
- **Reboots do not undo it.** A FortiOS upgrade or reboot leaves the live VFs as
  they are. A host reboot, or a guest shutdown and start, applies the definition.
- **It pins every pair**, including port9 and port10 on a FortiGate where agg3 is
  not configured, so that agg3 is already covered when it is enabled. Do not run
  it if two ports of a pair are used as two separate interfaces: they would end
  up with the same MAC.
- **Undo.** The definition: the `virsh define <file>` line that step 4 printed.
  A live VF: `ip link set <nic> vf <n> mac <old MAC>`, with the old MAC from the
  step 2 output.

### If it stops

Every stop is before any change unless the message says otherwise.

| Message | Meaning | What to do |
|---|---|---|
| `run this as root on the hypervisor` | not root | `sudo -i`, then run it again |
| `no guest on this host has SR-IOV VF NICs in its definition` | this is not a vFSA hypervisor, or the VFs are attached another way | check `virsh list --all` |
| `more than one guest here has VF NICs: A B. Name one` | two guests qualify | `bash fix-vfsa-mac.sh fix A` |
| `... are not two NICs of one bond, so they are not an aggregate's pair` | this host is not wired like IBM's layout | do not force it; look at the definition by hand |
| `NOT PINNED, left alone: portN is not on its definition MAC` | the aggregate runs on another MAC than its definition gave it (an FGCP virtual MAC, or a definition edited since the guest started) | the other pairs are still fixed; this one needs a look by hand |
| `libvirt's copy of the definition is not the old one plus the MAC changes` | libvirt altered something else | the old definition was put back; nothing was left changed |
| `did not take ... Stopped` | the host refused a live MAC | the definition is pinned, the remaining live VFs are not; run it again to see the state |

### What it has run on

Run for real on 2026-12-10 on the standby hypervisor of the dal12 lab pair
(Ubuntu 24.04, libvirt 10.0.0, FortiOS 7.6.9): its four second ports were put
back on their original MACs, definition and live, and `fix` repaired all four.
The outputs above are from that run. It has not been run on any other build of
host, nor on a FortiGate without agg3.

The rest of this page describes the Ansible play and the older, larger script
the play uses (`roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh`).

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

The aggregates and their ports are IBM's default configuration for a highly
available vFSA
([Understanding the vFSA default configuration](https://cloud.ibm.com/docs/vfsa?topic=vfsa-understanding-the-vfsa-default-configuration#vfsa-ha-interfaces)):
agg0 and agg1 are the private and public control plane, agg2 and agg3 the
private and public data plane. The VF of each port is what every hypervisor
the automation has seen shows, and it is the script's default layout.

A VF is named by physical port and VF index, not by PCI address: the PCI bus
number depends on the slot the card sits in and differs between hosts with the
same ports. A standalone vFSA has another layout (agg0 is port2 with port3,
agg1 is port4 with port5, per the same page) and needs its own (`PAIRS` by
hand, `vfsa_pairs` in the play, section 8).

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
| `tests/` | 34 tests. They run the real script against stand-ins for `virsh`, `ip` and `/sys`, seeded with states read from real hypervisors. |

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

This section describes the playbook. Run by hand, the script needs none of
the FortiOS reads (section 5).

The rules the play enforces, in the order it applies them:

1. **Read first.** The play never assumes which hypervisor carries which HA
   node. `diagnose sys ha mac` lists both nodes' MACs; the guest's `port1` MAC
   is in the libvirt definition; the two are matched. This is repeated on
   every run, because a failover changes the answer.
2. **Cross-check the MAC with FortiOS.** In the play a running VF is set only to the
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
make test                        # 34 tests, no device is contacted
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

It needs no arguments and nothing from FortiOS. The layout is fixed (section
1), so the script:

- finds the FortiGate-VM's libvirt domain by the VFs it uses, whatever the
  domain is called;
- finds each VF by physical port and VF index, whatever PCI bus the card is on;
- gives every second member its first member's MAC, in the definition
  (`pin-xml`) and on the running VF (`pin-runtime`).

A pair whose aggregate is not configured yet is pinned like the others, so the
aggregate is protected from the moment it is created.

#### Run it

Copy the script to both hypervisors:

```bash
scp roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh root@<hypervisor>:/root/
```

Do the hypervisor of the **standby** node first, then the primary's. Before a
runtime pin on either, confirm on the FortiGate that the cluster is healthy:
`get system ha status` must show `HA Health Status: OK` and both serial
numbers `in-sync`.

```bash
./vfsa-vf-mac-pin.sh                # check: the table. Changes nothing.
./vfsa-vf-mac-pin.sh pin-xml        # definition pin
./vfsa-vf-mac-pin.sh pin-runtime    # runtime pin
./vfsa-vf-mac-pin.sh                # check again: every row PINNED, exit code 0
```

The table has one row per aggregate. The states are the ones in section 6.
The MACs here are illustrative.

```text
domain: vFTGTvM1 (found by its VFs)
AGG   PORTS        2ND VF      1ST (def)         2ND (def)         1ST (runtime)     2ND (runtime)     STATE
agg0  port3/port4  eth2 vf 0   52:54:00:bb:00:01 52:54:00:bb:00:01 52:54:00:bb:00:01 52:54:00:bb:00:01 PINNED
agg1  port5/port6  eth3 vf 0   52:54:00:bb:00:02 52:54:00:bb:00:02 52:54:00:bb:00:02 52:54:00:bb:00:99 DEF-ONLY
agg2  port7/port8  eth2 vf 1   52:54:00:bb:00:03 52:54:00:cc:00:07 52:54:00:bb:00:03 52:54:00:bb:00:03 RUNTIME-ONLY
agg3  port9/port10 eth3 vf 1   52:54:00:bb:00:04 52:54:00:cc:00:08 52:54:00:bb:00:04 52:54:00:cc:00:08 NOT-PINNED
```

| Exit code of `check` | Meaning |
|---|---|
| 0 | every aggregate is pinned |
| 1 | at least one is not |
| 2 | an error; nothing was changed |

#### What each pin shows before it acts

Both pins list exactly what they will change and then ask. Answering anything
but `y` ends the run with `ERROR: aborted, nothing changed` and exit code 2,
so a run answered with `n` is a dry run. `--yes` skips the question.

```text
$ ./vfsa-vf-mac-pin.sh pin-xml
will set agg3 second member 0000:18:0e.1 mac -> 52:54:00:bb:00:04
Define vFTGTvM1 with these changes (running guest is not touched)? [y/N]

$ ./vfsa-vf-mac-pin.sh pin-runtime
will run: ip link set eth3 vf 1 mac 52:54:00:bb:00:04   # agg3, resets that VF (~1 s)
from the host alone, no --agg-mac cross-check: agg3
Apply, one VF at a time, 10s apart? [y/N]
```

- `pin-xml` saves the current definition in `/root` first, changes only the
  listed `<mac>` lines, and restores the saved definition if anything else
  differs afterwards. It never touches the running guest. It takes effect at
  the next guest start (section 7).
- `pin-runtime` resets one VF at a time. Flows on that member drop for about a
  second. `--only aggN` limits it to the aggregates you name.

The script stops a pin on its own when the hypervisor shows something is off:
an aggregate whose VFs carry an FGCP virtual MAC is not reset, and neither is
one whose first member is not on the MAC in its definition (`INCONSISTENT`,
section 10). `pin-runtime` skips such an aggregate and can still end with
`nothing to do` and exit code 0, so the check afterwards is what tells you the
result.

#### See what the guest uses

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

`show` only reads. It lists every interface of every guest: the address the
guest sees, the VF behind it as PCI address and as `PORT:INDEX`, and the MAC
in the definition. On FortiOS, `diagnose hardware deviceinfo nic portN` prints
the `GUEST PCI` value as `Bus:`, which tells you which row is which port.

#### When a host differs from the default

| Difference | What to do |
|---|---|
| Two libvirt domains use the same VFs (an old copy of the guest is still defined) | The script stops and lists them. Name the right one with `-d <domain>` on every command. |
| A standalone vFSA, or any other pairing | Write the layout from `show` and export it as `PAIRS` before every command (format in section 8). |
| A port of the layout is in use on its own, not in its aggregate | Leave that pair out of `PAIRS`. The script cannot see this, and pinning would give two separate interfaces one MAC. |

#### Optional: cross-check with FortiOS

The play compares every aggregate's MAC with FortiOS before it pins. By hand
you can do the same with `--agg-mac`. It is not required. It catches the one
case the hypervisor cannot see: an aggregate that runs on a MAC of its own (an
FGCP virtual MAC under a legacy-format driver, or `set macaddr`) while the
host still shows the assigned one.

1. On the cluster address, run `diagnose sys ha mac`. It prints one block per
   node, headed `serial#=<serial number> Primary` or `Secondary`.
2. Pick the block of the node this hypervisor carries: its `port1` MAC is one
   of the `bridge` rows of `show`.
3. Take the `aggN` rows of that block and change the dots to colons
   (`52.54.00.bb.00.01` is `52:54:00:bb:00:01`). Go by the `aggN` rows, not
   the member port rows: on some builds an unpinned second member is listed
   there with its own MAC.

```bash
./vfsa-vf-mac-pin.sh check --agg-mac agg0=<MAC> --agg-mac agg1=<MAC> --agg-mac agg2=<MAC> --agg-mac agg3=<MAC>
```

An aggregate whose FortiOS MAC disagrees with its first member reads
`INCONSISTENT`, or `VMAC-LEGACY` for a virtual MAC, and no mode changes it.
Pass the same arguments to `pin-runtime`. Take the values from FortiOS, never
from the script's own table: a value copied from the table always agrees with
it.

#### Verify from inside FortiOS

After a runtime pin, on the cluster address:

```text
diagnose hardware deviceinfo nic port4
```

and the same for port6, port8 and port10. `HWaddr` and `Permanent Hwaddr` must
both equal the aggregate's MAC. Before the fix they differ on every second
member. This reaches only the node that answers the cluster address; for the
standby node the check table on its hypervisor is the proof (section 9).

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
| Runtime pin without `--agg-mac` | no | stand-in tests only; every runtime pin on a device so far was given the FortiOS MAC |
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
| `no libvirt domain on this host holds a VF of the layout` | the script was not run as root, or the guest uses other VFs than the layout in section 1 | run as root; compare the `hostdev` addresses in `virsh dumpxml <domain>` with the layout and set `PAIRS` (`vfsa_pairs` in the play) |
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
