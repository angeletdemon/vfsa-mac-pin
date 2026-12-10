"""fix-vfsa-mac.sh against stand-ins for virsh, ip and /sys. No device is contacted.

The definition text and the `ip link` lines are shaped like the output read from a real vFSA
hypervisor on 2026-12-09. The MACs of FIFTH are those of a fifth hypervisor, one that is not a lab host.
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "fix-vfsa-mac.sh"

FAKE_VIRSH = r'''#!/usr/bin/env python3
import os, re, sys
from pathlib import Path
FAKE = Path(os.environ["FAKE"]); a = sys.argv[1:]
with open(FAKE / "virsh.log", "a") as log: log.write(" ".join(a) + "\n")
doms = {p.stem: p for p in sorted((FAKE / "domains").glob("*.xml"))}
if a[0] == "list":
    print("\n".join(doms) + "\n"); sys.exit(0)
if a[0] == "define":
    if (FAKE / "define-refuses").exists(): sys.exit("error: Failed to define domain")
    text = Path(a[-1]).read_text()
    if (FAKE / "define-mangles").exists():          # libvirt changing something nobody asked for, once
        (FAKE / "define-mangles").unlink()
        text = text.replace("      <mtu size='9100'/>\n", "", 1)
    name = re.search(r"<name>(.*?)</name>", text).group(1)
    (FAKE / "domains" / (name + ".xml")).write_text(text)
    print("Domain '%s' defined from %s\n" % (name, a[-1])); sys.exit(0)
if a[-1] not in doms:
    sys.exit("error: failed to get domain '%s'" % a[-1])
if a[0] == "domstate":
    print((FAKE / "state" / a[-1]).read_text().strip() + "\n"); sys.exit(0)
if a[0] == "dumpxml":
    assert "--inactive" in a, "the script must read the stored definition"
    sys.stdout.write(doms[a[-1]].read_text()); sys.exit(0)
sys.exit("fake virsh: unsupported: %r" % a)
'''

FAKE_IP = r'''#!/usr/bin/env python3
import os, re, sys
from pathlib import Path
FAKE = Path(os.environ["FAKE"]); a = sys.argv[1:]
if a[:3] == ["link", "show", "dev"]:
    sys.stdout.write((FAKE / "ip" / a[3]).read_text())
elif a[:2] == ["link", "set"] and a[3] == "vf" and a[5] == "mac":
    with open(FAKE / "ip.log", "a") as log: log.write(" ".join(a) + "\n")
    if not (FAKE / "ip-set-ignored").exists():      # a NIC that accepts the command and keeps the old MAC
        f = FAKE / "ip" / a[2]
        f.write_text(re.sub(r"(?m)^(\s+vf %s\s+(?:link/ether|MAC) )[0-9a-f:]+" % a[4], r"\g<1>" + a[6], f.read_text()))
else:
    sys.exit("fake ip: unsupported: %r" % a)
'''

# (first port, second port) per pair, in port order: port3+port4, port5+port6, port7+port8, port9+port10
FIFTH = [("52:54:00:92:6e:6b", "52:54:00:52:da:17"), ("52:54:00:6a:1a:cf", "52:54:00:2a:fc:7f"),
         ("52:54:00:42:ec:a6", "52:54:00:aa:de:74"), ("52:54:00:72:69:46", "52:54:00:2a:0a:ee")]
PINNED = [(a, a) for a, _ in FIFTH]
MGMT = ["52:54:00:ba:d5:4b", "52:54:00:c2:48:ad"]
VMAC = "00:09:0f:09:01:02"
# IBM's layout as (physical NIC number, VF number) for port3 .. port10
IBM_ORDER = [(0, 0), (2, 0), (1, 0), (3, 0), (0, 1), (2, 1), (1, 1), (3, 1)]


def vf_pci(bus, nic, vf):
    return "0000:%s:%02x.%d" % (bus, 2 + 4 * nic, vf)


def definition(name, macs, bus, order=IBM_ORDER, mgmt=MGMT):
    out = ["<domain type='kvm'>", "  <name>%s</name>" % name, "  <devices>"]
    slot = 3
    for mac in mgmt:
        out += ["    <interface type='bridge'>", "      <mac address='%s'/>" % mac, "      <source bridge='br0'/>",
                "      <model type='virtio'/>", "      <mtu size='9100'/>",
                "      <address type='pci' domain='0x0000' bus='0x00' slot='0x%02x' function='0x0'/>" % slot,
                "    </interface>"]
        slot += 1
    for (nic, vf), mac in zip(order, [m for pair in macs for m in pair]):
        out += ["    <interface type='hostdev' managed='yes'>", "      <mac address='%s'/>" % mac,
                "      <driver name='vfio'/>", "      <source>",
                "        <address type='pci' domain='0x0000' bus='0x%s' slot='0x%02x' function='0x%d'/>"
                % (bus, 2 + 4 * nic, vf),
                "      </source>",
                "      <address type='pci' domain='0x0000' bus='0x00' slot='0x%02x' function='0x0'/>" % slot,
                "    </interface>"]
        slot += 1
    out += ["    <graphics type='vnc' port='-1' autoport='yes' passwd='fixture-not-a-secret'/>", "  </devices>",
            "</domain>"]
    return "\n".join(out) + "\n"


class Host:
    """One hypervisor: a guest definition, the VF MACs the host holds now, and a /sys tree."""

    def __init__(self, tmp, definition_macs=FIFTH, live_macs=None, name="vFTGTvM2", bus="06", state="running",
                 nics=("eth0", "eth1", "eth2", "eth3"), bonds=("bond0", "bond1", "bond0", "bond1"), order=IBM_ORDER,
                 mgmt=MGMT, old_ip_format=False):
        self.fake, self.sys, self.root, self.bin = tmp / "fake", tmp / "sys", tmp / "root", tmp / "bin"
        for d in (self.fake / "domains", self.fake / "state", self.fake / "ip", self.root, self.bin):
            d.mkdir(parents=True)
        self.name, self.nics = name, nics
        self.add_guest(name, definition(name, definition_macs, bus, order, mgmt), state)
        live = dict(zip(order, [m for pair in (live_macs or definition_macs) for m in pair]))
        devs = self.sys / "bus/pci/devices"
        (self.sys / "class/net").mkdir(parents=True)
        for i, nic in enumerate(nics):
            pf = devs / ("0000:%s:00.%d" % (bus, i))
            (pf / "net" / nic).mkdir(parents=True)
            (pf / "net" / nic / "device").symlink_to(pf)
            (self.sys / "class/net" / nic).symlink_to(pf / "net" / nic)
            if bonds[i]:
                bond = self.sys / "devices/virtual/net" / bonds[i]
                bond.mkdir(parents=True, exist_ok=True)
                (pf / "net" / nic / "master").symlink_to(bond)
            lines = ["%d: %s: <BROADCAST,MULTICAST,SLAVE,UP,LOWER_UP> mtu 9100 qdisc mq master bond0 state UP mode DEFAULT\n"
                     % (i + 2, nic),
                     "    link/ether 16:e3:1a:8a:c9:a0 brd ff:ff:ff:ff:ff:ff permaddr 3c:fd:fe:98:de:28\n"]
            for vf in (0, 1):
                pci = vf_pci(bus, i, vf)
                (devs / pci).mkdir()
                (devs / pci / "physfn").symlink_to(pf)
                (pf / ("virtfn%d" % vf)).symlink_to(devs / pci)
                mac = live.get((i, vf), "00:00:00:00:00:00")
                lines.append("    vf %d MAC %s, spoof checking off, link-state auto, trust on\n" % (vf, mac) if old_ip_format
                             else "    vf %d     link/ether %s brd ff:ff:ff:ff:ff:ff, spoof checking off, link-state auto, trust on\n"
                             % (vf, mac))
            lines.append("    altname enp6s0f%dnp%d\n" % (i, i))
            (self.fake / "ip" / nic).write_text("".join(lines))
        for tool, body in (("virsh", FAKE_VIRSH), ("ip", FAKE_IP), ("id", "#!/bin/sh\necho 0\n"),
                           ("sleep", '#!/bin/sh\necho "$1" >>"$FAKE/sleep.log"\n')):
            (self.bin / tool).write_text(body)
            (self.bin / tool).chmod(stat.S_IRWXU)

    def add_guest(self, name, xml, state="shut off"):
        (self.fake / "domains" / (name + ".xml")).write_text(xml)
        (self.fake / "state" / name).write_text(state + "\n")

    def run(self, *args, answer=None):
        env = dict(os.environ, FAKE=str(self.fake), SYSFS=str(self.sys), BACKUP_DIR=str(self.root),
                   PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, input=answer, capture_output=True, text=True,
                              timeout=60)

    def xml(self):
        return (self.fake / "domains" / (self.name + ".xml")).read_text()

    def sets(self):
        log = self.fake / "ip.log"
        return log.read_text().splitlines() if log.exists() else []

    def defines(self):
        return [l for l in (self.fake / "virsh.log").read_text().splitlines() if l.startswith("define")]

    def backups(self):
        return sorted(self.root.iterdir())


FIFTH_SETS = ["link set eth2 vf 0 mac 52:54:00:92:6e:6b", "link set eth3 vf 0 mac 52:54:00:6a:1a:cf",
              "link set eth2 vf 1 mac 52:54:00:42:ec:a6", "link set eth3 vf 1 mac 52:54:00:72:69:46"]


def test_with_no_arguments_it_shows_the_state_and_the_exact_changes_and_makes_none(tmp_path):
    h = Host(tmp_path)
    before = h.xml()
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "Guest vFTGTvM2 is running" in r.stdout
    assert "port3 + port4   (eth0 vf 0 + eth2 vf 0)" in r.stdout and "port9 + port10   (eth1 vf 1 + eth3 vf 1)" in r.stdout
    assert r.stdout.count("NOT PINNED") == 8
    assert "port4 MAC 52:54:00:52:da:17 -> 52:54:00:92:6e:6b   (the MAC of port3)" in r.stdout
    for cmd in FIFTH_SETS:
        assert "ip " + cmd in r.stdout
    assert h.xml() == before and h.sets() == [] and h.defines() == [] and h.backups() == []


def test_fix_pins_the_definition_and_the_live_vfs_and_a_second_run_finds_nothing_to_do(tmp_path):
    h = Host(tmp_path)
    before = h.xml()
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert h.xml() == definition("vFTGTvM2", PINNED, "06")
    assert h.sets() == FIFTH_SETS
    assert (h.fake / "sleep.log").read_text().split() == ["10", "10", "10"]         # one VF at a time
    assert "NOT PINNED" not in r.stdout.split("Definition pinned.")[1]
    assert "virsh shutdown" not in r.stdout                                          # no restart is needed
    (backup,) = h.backups()
    assert backup.read_text() == before and oct(backup.stat().st_mode & 0o777) == "0o600"
    r = h.run("fix", "-y")
    assert r.returncode == 0 and "Everything is pinned. Nothing to do." in r.stdout
    assert "Go ahead?" not in r.stdout
    assert len(h.sets()) == 4 and len(h.defines()) == 1 and len(h.backups()) == 1
    assert h.run().returncode == 0


def test_nothing_about_the_host_is_assumed(tmp_path):
    """Another guest name, another PCI bus, NIC names that are not ethN, and a second guest without VFs."""
    nics = ("enp59s0f0np0", "enp59s0f1np1", "enp59s0f2np2", "enp59s0f3np3")
    h = Host(tmp_path, name="fortigate-a", bus="3b", nics=nics)
    h.add_guest("some-other-vm", "<domain type='kvm'>\n  <name>some-other-vm</name>\n  <devices>\n"
                "    <interface type='bridge'>\n      <mac address='52:54:00:00:00:01'/>\n      <source bridge='br0'/>\n"
                "    </interface>\n  </devices>\n</domain>\n")
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Guest fortigate-a is running" in r.stdout
    assert h.sets() == [s.replace("eth2", nics[2]).replace("eth3", nics[3]) for s in FIFTH_SETS]
    assert h.xml() == definition("fortigate-a", PINNED, "3b")


def test_a_guest_that_is_shut_off_gets_its_definition_pinned(tmp_path):
    h = Host(tmp_path, state="shut off")
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert h.xml() == definition("vFTGTvM2", PINNED, "06") and h.sets() == []
    assert "when it starts" in r.stdout and "live " not in r.stdout


def test_live_vfs_that_already_match_are_not_reset(tmp_path):
    """A pair on the 4.x driver: the guest replaced the second VF's MAC itself. Only the definition changes."""
    h = Host(tmp_path, live_macs=PINNED)
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert h.sets() == [] and h.xml() == definition("vFTGTvM2", PINNED, "06")


def test_a_pair_on_a_virtual_mac_is_not_reset(tmp_path):
    h = Host(tmp_path, live_macs=[(VMAC, VMAC)] + FIFTH[1:])
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert h.sets() == FIFTH_SETS[1:] and h.xml() == definition("vFTGTvM2", PINNED, "06")


def test_a_first_port_that_is_off_its_definition_mac_is_left_alone_and_reported(tmp_path):
    h = Host(tmp_path, live_macs=[("52:54:00:99:99:99", FIFTH[0][1])] + FIFTH[1:])
    r = h.run("fix", "-y")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "left alone: port3 is not on its definition MAC" in r.stdout
    assert h.sets() == FIFTH_SETS[1:]
    r = h.run("fix", "-y")
    assert r.returncode == 1 and "Nothing this script can change" in r.stdout and len(h.sets()) == 3


def test_no_answer_or_a_no_changes_nothing(tmp_path):
    h = Host(tmp_path)
    before = h.xml()
    for answer in ("n\n", "", None):
        r = h.run("fix", answer=answer)
        assert r.returncode == 1 and "Nothing changed." in r.stdout
    assert h.xml() == before and h.sets() == [] and h.defines() == []
    assert h.run("fix", answer="y\n").returncode == 0 and h.sets() == FIFTH_SETS


def test_two_guests_with_vfs_must_be_told_apart_by_name(tmp_path):
    h = Host(tmp_path)
    h.add_guest("vFTGTvM9", definition("vFTGTvM9", FIFTH, "06"))
    r = h.run("fix", "-y")
    assert r.returncode == 2 and "vFTGTvM2 vFTGTvM9" in r.stderr and h.sets() == [] and h.defines() == []
    r = h.run("fix", "-y", "vFTGTvM2")
    assert r.returncode == 0 and h.sets() == FIFTH_SETS
    r = h.run("check", "no-such-guest")
    assert r.returncode == 2 and "no guest named 'no-such-guest'" in r.stderr


def test_a_definition_libvirt_alters_beyond_the_mac_lines_is_put_back(tmp_path):
    h = Host(tmp_path)
    before = h.xml()
    (h.fake / "define-mangles").touch()
    r = h.run("fix", "-y")
    assert r.returncode == 2 and "old definition is back in place" in r.stderr
    assert h.xml() == before and h.sets() == []


def test_a_definition_libvirt_refuses_changes_nothing(tmp_path):
    h = Host(tmp_path)
    before = h.xml()
    (h.fake / "define-refuses").touch()
    r = h.run("fix", "-y")
    assert r.returncode == 2 and "Nothing changed" in r.stderr and h.xml() == before and h.sets() == []


def test_a_vf_that_does_not_take_the_mac_stops_the_run(tmp_path):
    h = Host(tmp_path)
    (h.fake / "ip-set-ignored").touch()
    r = h.run("fix", "-y")
    assert r.returncode == 2 and "did not take" in r.stderr and len(h.sets()) == 1


@pytest.mark.parametrize("order, bonds, why", [
    ([(0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1)], ("bond0", "bond1", "bond0", "bond1"),
     "port3 (eth0) and port4 (eth0) are not two NICs of one bond"),
    ([(0, 0), (1, 0), (2, 0), (3, 0), (0, 1), (1, 1), (2, 1), (3, 1)], ("bond0", "bond1", "bond0", "bond1"),
     "port3 (eth0) and port4 (eth1) are not two NICs of one bond"),
], ids=["same-nic", "different-bonds"])
def test_pairs_that_are_not_two_links_of_one_bond_stop_everything(tmp_path, order, bonds, why):
    h = Host(tmp_path, order=order, bonds=bonds)
    before = h.xml()
    r = h.run("fix", "-y")
    assert r.returncode == 2 and why in r.stderr and "Nothing changed" in r.stderr
    assert h.xml() == before and h.sets() == [] and h.defines() == []


def test_the_standalone_layout_pairs_port2_with_port3(tmp_path):
    """IBM's standalone vFSA: one management NIC, agg0 = port2 + port3, agg1 = port4 + port5."""
    h = Host(tmp_path, definition_macs=FIFTH[:2], mgmt=MGMT[:1], order=[(0, 0), (2, 0), (1, 0), (3, 0)])
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "port2 + port3   (eth0 vf 0 + eth2 vf 0)" in r.stdout and "port4 + port5   (eth1 vf 0 + eth3 vf 0)" in r.stdout
    assert h.sets() == FIFTH_SETS[:2]


def test_the_older_ip_link_format_is_read_too(tmp_path):
    h = Host(tmp_path, old_ip_format=True)
    r = h.run("fix", "-y")
    assert r.returncode == 0, r.stdout + r.stderr
    assert h.sets() == FIFTH_SETS


def test_nics_without_a_bond_are_accepted(tmp_path):
    h = Host(tmp_path, bonds=(None, None, None, None))
    assert h.run("fix", "-y").returncode == 0 and h.sets() == FIFTH_SETS


def test_a_host_without_a_fortigate_and_a_wrong_option_say_so(tmp_path):
    h = Host(tmp_path)
    r = h.run("pin-xml")                                # the old script's word: taken as a guest name
    assert r.returncode == 2 and "no guest named 'pin-xml'" in r.stderr
    r = h.run("--domain", "vFTGTvM2")
    assert r.returncode == 2 and "unknown option --domain" in r.stderr and "Usage:" in r.stderr
    assert h.run("--help").returncode == 0
    (h.fake / "domains" / "vFTGTvM2.xml").unlink()
    h.add_guest("plain-vm", "<domain type='kvm'>\n  <name>plain-vm</name>\n  <devices>\n  </devices>\n</domain>\n")
    r = h.run()
    assert r.returncode == 2 and "no guest on this host has SR-IOV VF NICs" in r.stderr


def test_it_must_run_as_root(tmp_path):
    h = Host(tmp_path)
    (h.bin / "id").write_text("#!/bin/sh\necho 1000\n")
    r = h.run()
    assert r.returncode == 2 and "as root" in r.stderr
