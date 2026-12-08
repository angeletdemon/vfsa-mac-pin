"""roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh against stand-ins for virsh, ip and sysfs.

The four fixture states are the ones read from the real hypervisors on
2026-12-08 (MAC addresses as published in the RCA):
  PINNED_74     dal12 node0 host, FortiOS 7.6.9, fix applied 2026-11-20
  STANDBY_140   dal14 standby host, 7.4.14: the guest driver set the right
                primaries, the definition is not pinned
  PRIMARY_139   dal14 primary host: as above, and agg0 runs on an FGCP virtual MAC
  BROKEN_768    dal12 node0 as it was before the fix (RCA table): second members
                on their own random MACs
"""
import json
import os
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh"
FAKES = Path(__file__).parent / "fakes"
sys.path.insert(0, str(FAKES))

# agg: (first VF, PF, index), (second VF, PF, index)
LAYOUT = {
    "agg0": (("0000:18:02.0", "eth0", 0), ("0000:18:0a.0", "eth2", 0)),
    "agg1": (("0000:18:06.0", "eth1", 0), ("0000:18:0e.0", "eth3", 0)),
    "agg2": (("0000:18:02.1", "eth0", 1), ("0000:18:0a.1", "eth2", 1)),
    "agg3": (("0000:18:06.1", "eth1", 1), ("0000:18:0e.1", "eth3", 1)),
}
PF_BDF = {"eth0": "0000:18:00.0", "eth1": "0000:18:00.1", "eth2": "0000:18:00.2", "eth3": "0000:18:00.3"}
VMAC = "00:09:0f:09:01:02"

# name: {agg: (def first, def second, runtime first, runtime second)}, mgmt MACs
PINNED_74 = ({"agg0": ("52:54:00:86:b7:0e",) * 4, "agg1": ("52:54:00:b2:47:51",) * 4,
              "agg2": ("52:54:00:3a:86:3f",) * 4, "agg3": ("52:54:00:a6:01:4c",) * 4},
             ["52:54:00:72:51:31", "52:54:00:1a:17:c4"])
STANDBY_140 = ({"agg0": ("52:54:00:36:ea:78", "52:54:00:12:56:21", "52:54:00:36:ea:78", "52:54:00:36:ea:78"),
                "agg1": ("52:54:00:aa:dd:85", "52:54:00:aa:09:4b", "52:54:00:aa:dd:85", "52:54:00:aa:dd:85"),
                "agg2": ("52:54:00:22:25:4e", "52:54:00:d2:a8:99", "52:54:00:22:25:4e", "52:54:00:22:25:4e"),
                "agg3": ("52:54:00:f2:10:01", "52:54:00:36:d1:f3", "52:54:00:f2:10:01", "52:54:00:f2:10:01")},
               ["52:54:00:ee:48:f9", "52:54:00:1a:65:ea"])
PRIMARY_139 = ({"agg0": ("52:54:00:4e:67:9f", "52:54:00:c6:3c:5b", VMAC, VMAC),
                "agg1": ("52:54:00:52:f4:f6", "52:54:00:6a:45:2d", "52:54:00:52:f4:f6", "52:54:00:52:f4:f6"),
                "agg2": ("52:54:00:62:47:68", "52:54:00:82:7d:0c", "52:54:00:62:47:68", "52:54:00:62:47:68"),
                "agg3": ("52:54:00:72:b4:e9", "52:54:00:1e:11:22", "52:54:00:72:b4:e9", "52:54:00:72:b4:e9")},
               ["52:54:00:02:30:54", "52:54:00:f6:25:1c"])
BROKEN_768 = ({"agg0": ("52:54:00:86:b7:0e", "52:54:00:82:87:5f", "52:54:00:86:b7:0e", "52:54:00:82:87:5f"),
               "agg1": ("52:54:00:b2:47:51", "52:54:00:06:da:2e", "52:54:00:b2:47:51", "52:54:00:06:da:2e"),
               "agg2": ("52:54:00:3a:86:3f", "52:54:00:16:fa:bf", "52:54:00:3a:86:3f", "52:54:00:16:fa:bf"),
               "agg3": ("52:54:00:a6:01:4c", "52:54:00:a6:46:e8", "52:54:00:a6:01:4c", "52:54:00:a6:46:e8")},
              ["52:54:00:72:51:31", "52:54:00:1a:17:c4"])


def _domain_xml(aggs, mgmt):
    """A definition shaped like the real one: two virtio bridges, eight hostdev VFs, and a secret."""
    dom = ET.Element("domain", type="kvm")
    ET.SubElement(dom, "name").text = "vFTGTvM1"
    dev = ET.SubElement(dom, "devices")
    for i, mac in enumerate(mgmt):
        n = ET.SubElement(dev, "interface", type="bridge")
        ET.SubElement(n, "mac", address=mac)
        ET.SubElement(n, "source", bridge="br0")
        ET.SubElement(n, "model", type="virtio")
        ET.SubElement(n, "mtu", size="9100")
        ET.SubElement(n, "address", type="pci", domain="0x0000", bus="0x00", slot="0x%02x" % (3 + i), function="0x0")
    slot = 5
    for agg in LAYOUT:
        for (bdf, _, _), mac in zip(LAYOUT[agg], aggs[agg][:2]):
            n = ET.SubElement(dev, "interface", type="hostdev", managed="yes")
            ET.SubElement(n, "mac", address=mac)
            ET.SubElement(n, "driver", name="vfio")
            src = ET.SubElement(n, "source")
            d, b, sf = bdf.split(":")
            s, f = sf.split(".")
            ET.SubElement(src, "address", type="pci", domain="0x" + d, bus="0x" + b, slot="0x" + s, function="0x" + f)
            ET.SubElement(n, "address", type="pci", domain="0x0000", bus="0x00", slot="0x%02x" % slot, function="0x0")
            slot += 1
    ET.SubElement(dev, "graphics", type="vnc", port="-1", passwd="fixture-not-a-secret")
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("fake_virsh", str(FAKES / "virsh"))
    spec = importlib.util.spec_from_loader("fake_virsh", loader)
    os.environ.setdefault("FAKE", "/nonexistent")
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.canonical(dom)


class Host:
    def __init__(self, tmp, fixture, running=True, layout=LAYOUT):
        aggs, mgmt = fixture
        self.fake = tmp / "fake"
        self.backups = tmp / "root"
        self.sysfs = tmp / "sys"
        (self.fake / "ip").mkdir(parents=True)
        self.backups.mkdir()
        xml = _domain_xml(aggs, mgmt)
        (self.fake / "inactive.xml").write_text(xml)
        (self.fake / "live.xml").write_text(xml)
        (self.fake / "state").write_text("running\n" if running else "shut off\n")
        devs = self.sysfs / "bus/pci/devices"
        vfs = {}
        for agg, members in layout.items():
            for (bdf, pf, idx), mac in zip(members, aggs[agg][2:]):
                vfs.setdefault(pf, {})[idx] = (bdf, mac)
        for pf, table in vfs.items():
            pfdir = devs / PF_BDF[pf]
            (pfdir / "net" / pf).mkdir(parents=True)
            lines = ["4: %s: <BROADCAST,MULTICAST,SLAVE,UP,LOWER_UP> mtu 9100 qdisc mq master bond0 state UP\n" % pf,
                     "    link/ether ba:8e:b9:f1:42:37 brd ff:ff:ff:ff:ff:ff permaddr 3c:ec:ef:1e:e8:de\n"]
            for idx, (bdf, mac) in sorted(table.items()):
                (devs / bdf).mkdir()
                (devs / bdf / "physfn").symlink_to("../" + PF_BDF[pf])
                (pfdir / ("virtfn%d" % idx)).symlink_to("../" + bdf)
                lines.append("    vf %d     link/ether %s brd ff:ff:ff:ff:ff:ff, spoof checking off, link-state auto, trust on\n"
                             % (idx, mac))
            (self.fake / "ip" / pf).write_text("".join(lines))

    def run(self, *args, pairs=None):
        env = dict(os.environ, FAKE=str(self.fake), VIRSH=str(FAKES / "virsh"), IP=str(FAKES / "ip"),
                   SYSFS=str(self.sysfs), BACKUP_DIR=str(self.backups), SETTLE="0", VIRSH_TEST="1")
        if pairs:
            env["PAIRS"] = pairs
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)

    def check(self, *args):
        r = self.run("check", "--json", *args)
        assert r.returncode in (0, 1), r.stderr
        doc = json.loads(r.stdout)
        return r.returncode, doc, {a["agg"]: a for a in doc["aggregates"]}

    def sets(self):
        log = self.fake / "ip.log"
        return [l for l in log.read_text().splitlines() if l.startswith("link set")] if log.exists() else []

    def defines(self):
        log = self.fake / "virsh.log"
        return [l for l in log.read_text().splitlines() if l.startswith("define")] if log.exists() else []

    def def_macs(self):
        root = ET.parse(self.fake / "inactive.xml").getroot()
        return [i.find("mac").get("address") for i in root.iter("interface") if i.get("type") == "hostdev"]


def test_script_parses_and_is_executable():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    assert os.access(SCRIPT, os.X_OK)


def test_a_pinned_host_reports_pinned_and_nothing_changes_it(tmp_path):
    h = Host(tmp_path, PINNED_74)
    rc, doc, aggs = h.check()
    assert rc == 0 and doc["pinned"] is True and doc["running"] is True
    assert {a["state"] for a in aggs.values()} == {"PINNED"}
    assert doc["mgmt_macs"] == PINNED_74[1]                 # how the playbook maps host to HA node
    assert aggs["agg0"]["second_pf"] == "eth2" and aggs["agg0"]["second_vf_index"] == 0
    assert aggs["agg3"]["second_pf"] == "eth3" and aggs["agg3"]["second_vf_index"] == 1
    assert "nothing to do" in h.run("pin-xml", "--yes").stdout
    assert "nothing to do" in h.run("pin-runtime", "--yes").stdout
    assert h.sets() == [] and h.defines() == [] and list(h.backups.iterdir()) == []


def test_runtime_only_host_gets_the_definition_pinned_once(tmp_path):
    h = Host(tmp_path, STANDBY_140)
    rc, doc, aggs = h.check()
    assert rc == 1 and {a["state"] for a in aggs.values()} == {"RUNTIME-ONLY"}
    assert all(a["need_xml"] and not a["need_runtime"] for a in aggs.values())
    before = h.def_macs()
    r = h.run("pin-xml", "--yes")
    assert r.returncode == 0, r.stderr
    after = h.def_macs()
    assert after[0::2] == before[0::2]                      # first members never move
    assert after[1::2] == before[0::2]                      # second members take the first member's MAC
    backup, = h.backups.iterdir()
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600     # the definition carries the console password
    assert "52:54:00:12:56:21" in backup.read_text() and "fixture-not-a-secret" in backup.read_text()
    assert "fixture-not-a-secret" not in r.stdout + r.stderr
    rc, _, aggs = h.check()
    assert rc == 0 and {a["state"] for a in aggs.values()} == {"PINNED"}
    assert "nothing to do" in h.run("pin-xml", "--yes").stdout
    assert len(h.defines()) == 1 and len(list(h.backups.iterdir())) == 1
    assert h.sets() == []                                   # the running guest is never touched by pin-xml


def test_an_aggregate_on_a_virtual_mac_is_reported_not_fatal(tmp_path):
    """dal14 primary: the first version of this script aborted the whole report here."""
    h = Host(tmp_path, PRIMARY_139)
    rc, _, aggs = h.check()
    assert rc == 1
    assert aggs["agg0"]["state"] == "VMAC-DEF-NOT-PINNED" and VMAC in aggs["agg0"]["note"]
    assert aggs["agg0"]["need_xml"] and not aggs["agg0"]["need_runtime"]
    assert {aggs[a]["state"] for a in ("agg1", "agg2", "agg3")} == {"RUNTIME-ONLY"}
    assert h.run("pin-xml", "--yes").returncode == 0
    rc, _, aggs = h.check("--agg-mac", "agg0=" + VMAC, "--agg-mac", "agg1=52:54:00:52:f4:f6")
    assert rc == 0 and aggs["agg0"]["state"] == "PINNED-VMAC" and aggs["agg1"]["state"] == "PINNED"
    # the definition is pinned to the first member's own MAC, never to the virtual MAC
    assert h.def_macs()[:2] == ["52:54:00:4e:67:9f", "52:54:00:4e:67:9f"]
    assert "nothing to do" in h.run("pin-runtime", "--yes", "--agg-mac", "agg0=" + VMAC).stdout
    assert h.sets() == []


def test_runtime_pin_needs_the_fortios_mac_and_only_accepts_the_right_one(tmp_path):
    h = Host(tmp_path, BROKEN_768)
    rc, _, aggs = h.check()
    assert rc == 1 and {a["state"] for a in aggs.values()} == {"NOT-PINNED"}
    r = h.run("pin-runtime", "--yes")
    assert r.returncode == 2 and "needs --agg-mac" in r.stderr and h.sets() == []
    # the other node's MAC for agg0: the aggregate is inconsistent and is left alone
    rc, _, aggs = h.check("--agg-mac", "agg0=52:54:00:3a:43:f3")
    assert aggs["agg0"]["state"] == "INCONSISTENT" and not aggs["agg0"]["need_runtime"]
    r = h.run("pin-runtime", "--yes", "--only", "agg0", "--agg-mac", "agg0=52:54:00:3a:43:f3")
    assert h.sets() == [] and "nothing to do" in r.stdout


def test_runtime_pin_sets_each_second_member_to_its_first_members_mac(tmp_path):
    h = Host(tmp_path, BROKEN_768)
    macs = {a: v[0] for a, v in BROKEN_768[0].items()}
    args = [x for a, m in macs.items() for x in ("--agg-mac", "%s=%s" % (a, m.upper()))]   # FortiOS prints upper or lower
    r = h.run("pin-runtime", "--yes", "--only", "agg1", *args)
    assert r.returncode == 0, r.stderr
    assert h.sets() == ["link set eth3 vf 0 mac 52:54:00:b2:47:51"]
    r = h.run("pin-runtime", "--yes", *args)
    assert r.returncode == 0, r.stderr
    assert h.sets()[1:] == ["link set eth2 vf 0 mac 52:54:00:86:b7:0e",
                            "link set eth2 vf 1 mac 52:54:00:3a:86:3f",
                            "link set eth3 vf 1 mac 52:54:00:a6:01:4c"]
    assert "WARNING: the definition is not pinned" in r.stdout
    rc, _, aggs = h.check(*args)
    assert rc == 1 and {a["state"] for a in aggs.values()} == {"RUNTIME-ONLY"}
    assert h.run("pin-xml", "--yes").returncode == 0
    assert h.check(*args)[0] == 0
    n = len(h.sets())
    assert "nothing to do" in h.run("pin-runtime", "--yes", *args).stdout and len(h.sets()) == n


def test_virtual_mac_under_a_legacy_driver_is_named_and_never_pinned_at_runtime(tmp_path):
    """RCA caveat: FortiOS runs the aggregate on a virtual MAC the host does not see as primary."""
    h = Host(tmp_path, BROKEN_768)
    rc, _, aggs = h.check("--agg-mac", "agg0=" + VMAC)
    assert rc == 1 and aggs["agg0"]["state"] == "VMAC-LEGACY" and not aggs["agg0"]["need_runtime"]
    r = h.run("pin-runtime", "--yes", "--only", "agg0", "--agg-mac", "agg0=" + VMAC)
    assert h.sets() == [] and "nothing to do" in r.stdout


def test_first_member_that_disagrees_with_the_definition_is_left_alone(tmp_path):
    aggs = dict(BROKEN_768[0], agg2=("52:54:00:3a:86:3f", "52:54:00:16:fa:bf", "52:54:00:99:99:99", "52:54:00:16:fa:bf"))
    h = Host(tmp_path, (aggs, BROKEN_768[1]))
    rc, _, got = h.check()
    assert rc == 1 and got["agg2"]["state"] == "INCONSISTENT"
    assert not got["agg2"]["need_xml"] and not got["agg2"]["need_runtime"]
    assert h.run("pin-xml", "--yes").returncode == 0
    macs = h.def_macs()
    assert macs[4:6] == ["52:54:00:3a:86:3f", "52:54:00:16:fa:bf"]      # agg2 untouched
    assert macs[0] == macs[1] and macs[2] == macs[3] and macs[6] == macs[7]
    assert h.check()[0] == 1                                             # and the host still reports not pinned


def test_definition_is_restored_when_libvirt_changes_more_than_the_mac_lines(tmp_path):
    h = Host(tmp_path, STANDBY_140)
    original = (h.fake / "inactive.xml").read_text()
    (h.fake / "define-mangles-once").touch()
    r = h.run("pin-xml", "--yes")
    assert r.returncode == 2 and "restored" in r.stderr
    assert (h.fake / "inactive.xml").read_text() == original
    assert len(h.defines()) == 2                                         # the edit, then the backup


def test_two_members_on_one_physical_port_are_refused(tmp_path):
    h = Host(tmp_path, STANDBY_140)
    r = h.run("check", pairs="agg0 0000:18:02.0 0000:18:02.1 port3/port4")
    assert r.returncode == 2 and "both members are on eth0" in r.stderr


def test_guest_not_running_checks_the_definition_and_refuses_runtime(tmp_path):
    h = Host(tmp_path, STANDBY_140, running=False)
    rc, doc, aggs = h.check()
    assert rc == 1 and doc["running"] is False and {a["state"] for a in aggs.values()} == {"NOT-PINNED"}
    r = h.run("pin-runtime", "--yes")
    assert r.returncode == 2 and "not running" in r.stderr
    assert h.run("pin-xml", "--yes").returncode == 0 and h.check()[0] == 0


def test_runtime_pin_stops_at_the_first_vf_that_does_not_take_the_mac(tmp_path):
    h = Host(tmp_path, BROKEN_768)
    (h.fake / "ip-set-ignored").touch()
    args = [x for a, v in BROKEN_768[0].items() for x in ("--agg-mac", "%s=%s" % (a, v[0]))]
    r = h.run("pin-runtime", "--yes", *args)
    assert r.returncode == 2 and "stopping" in r.stderr and len(h.sets()) == 1


def test_without_yes_nothing_changes_unless_confirmed(tmp_path):
    h = Host(tmp_path, STANDBY_140)
    r = subprocess.run(["bash", str(SCRIPT), "pin-xml"], input="n\n", capture_output=True, text=True,
                       env=dict(os.environ, FAKE=str(h.fake), VIRSH=str(FAKES / "virsh"), IP=str(FAKES / "ip"),
                                SYSFS=str(h.sysfs), BACKUP_DIR=str(h.backups), VIRSH_TEST="1"))
    assert r.returncode == 2 and "aborted" in r.stderr and h.defines() == []


@pytest.mark.parametrize("args", [["--agg-mac", "agg0=nonsense"], ["--agg-mac", "bogus"], ["--frobnicate"],
                                  ["pin-xml", "--json"]])
def test_bad_arguments_are_errors(tmp_path, args):
    h = Host(tmp_path, PINNED_74)
    assert h.run(*args).returncode == 2
