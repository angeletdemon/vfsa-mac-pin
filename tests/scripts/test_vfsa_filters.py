"""plugins/filter_plugins/vfsa.py: FortiOS output parsing and the verification verdict.

Fixtures are the real output format of FortiOS 7.4.14 and 7.6.9 (2026-12-08),
trimmed, with stand-in serial numbers.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "filter_plugins"))
import vfsa  # noqa: E402
from ansible.errors import AnsibleFilterError  # noqa: E402

VMAC = "00:09:0f:09:01:02"
HA_MAC_DAL14 = """vfsa02-dal14-securitylab-ftg~de0 # 
HA mac msg
serial#=FGVMTEST00000950 Primary
prio=0, phy_index= 0, itf_name= port1, mac=52.54.00.02.30.54, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 1, itf_name= port2, mac=52.54.00.f6.25.1c, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 2, itf_name= port3, mac=00.09.0f.09.01.02, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 3, itf_name= port4, mac=00.09.0F.09.01.02, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 4, itf_name= port5, mac=52.54.00.52.f4.f6, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 5, itf_name= port6, mac=52.54.00.52.f4.f6, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index= 9, itf_name=port10, mac=52.54.00.72.b4.e9, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index=11, itf_name=  agg0, mac=00.09.0f.09.01.02, vmac=--.--.--.--.--.--, linkfail=0
prio=0, phy_index=12, itf_name=  agg1, mac=52.54.00.52.f4.f6, vmac=--.--.--.--.--.--, linkfail=0
serial#=FGVMTEST00000951 Secondary
prio=1, phy_index= 0, itf_name= port1, mac=52.54.00.ee.48.f9, linkfail=0
prio=1, phy_index= 2, itf_name= port3, mac=52.54.00.36.ea.78, linkfail=0
prio=1, phy_index= 3, itf_name= port4, mac=52.54.00.36.ea.78, linkfail=0
prio=1, phy_index= 4, itf_name= port5, mac=52.54.00.aa.dd.85, linkfail=0
prio=1, phy_index= 5, itf_name= port6, mac=52.54.00.aa.dd.85, linkfail=0
prio=1, phy_index=11, itf_name=  agg0, mac=52.54.00.36.ea.78, linkfail=0
prio=1, phy_index=12, itf_name=  agg1, mac=52.54.00.aa.dd.85, linkfail=0
"""
HA_STATUS = """host(Primary) # HA Health Status: OK
Model: FortiGate-VM64-KVM
Mode: HA A-P
Primary selected using:
    <2026/12/03 02:04:08> vcluster-1: FGVMTEST00000950 is selected as the primary because its override priority is larger
override: disable
Configuration Status:
    FGVMTEST00000950(updated 4 seconds ago): in-sync
    FGVMTEST00000950 chksum dump: cc 74 27 62 19 f1 59 e8 5f 06 8a c3 4c 4f 11 c8 
    FGVMTEST00000951(updated 3 seconds ago): {peer}
    FGVMTEST00000951 chksum dump: cc 74 27 62 19 f1 59 e8 5f 06 8a c3 4c 4f 11 c8 
System Usage stats:
    FGVMTEST00000950(updated 4 seconds ago):
        sessions=89, average-cpu-user/nice/system/idle=0%/0%/0%/100%, memory=12%
number of member: 2
Primary: FGVMTEST00000950, HA operating index = 0
Secondary: FGVMTEST00000951, HA operating index = 1
"""
NIC = "host # Name:\t\t port4\nDriver:\t\t iavf\nVersion:\t 4.5.3\nBus:\t\t 0000:00:06.0\nHWaddr:\t\t {hw}\nPermanent Hwaddr:{perm}\nState:\t\t up\n"


def _agg(agg, ports, state="PINNED", note=""):
    return {"agg": agg, "ports": ports, "state": state, "note": note}


@pytest.fixture
def nodes():
    return vfsa.vfsa_ha_mac_table(HA_MAC_DAL14)


def test_ha_mac_table_gives_both_nodes_from_the_primary(nodes):
    assert [(n["serial"], n["role"]) for n in nodes] == [("FGVMTEST00000950", "primary"), ("FGVMTEST00000951", "secondary")]
    assert nodes[0]["macs"]["agg0"] == VMAC and nodes[0]["macs"]["port4"] == VMAC      # case folded
    assert nodes[0]["macs"]["port10"] == "52:54:00:72:b4:e9"                            # no space after itf_name=
    assert nodes[1]["macs"]["agg0"] == "52:54:00:36:ea:78" and nodes[1]["macs"]["port1"] == "52:54:00:ee:48:f9"
    with pytest.raises(AnsibleFilterError):
        vfsa.vfsa_ha_mac_table("Command fail. Return code -61")


def test_a_hypervisor_is_matched_to_its_node_by_management_mac(nodes):
    assert vfsa.vfsa_node_for_host(nodes, ["52:54:00:EE:48:F9", "52:54:00:1a:65:ea"])["role"] == "secondary"
    assert vfsa.vfsa_node_for_host(nodes, ["52:54:00:02:30:54"])["serial"] == "FGVMTEST00000950"
    with pytest.raises(AnsibleFilterError):            # a hypervisor of another pair
        vfsa.vfsa_node_for_host(nodes, ["52:54:00:72:51:31"])
    with pytest.raises(AnsibleFilterError):            # ambiguous
        vfsa.vfsa_node_for_host(nodes, ["52:54:00:02:30:54", "52:54:00:ee:48:f9"])


def test_ha_status_health_roles_and_sync():
    ok = vfsa.vfsa_ha_status(HA_STATUS.format(peer="in-sync"))
    assert ok == {"health": "OK", "primary": "FGVMTEST00000950", "secondary": "FGVMTEST00000951",
                  "sync": {"FGVMTEST00000950": "in-sync", "FGVMTEST00000951": "in-sync"}, "in_sync": True}
    assert vfsa.vfsa_ha_status(HA_STATUS.format(peer="out-of-sync"))["in_sync"] is False
    alone = vfsa.vfsa_ha_status("HA Health Status: OK\nConfiguration Status:\n    FGVMTEST00000950(updated 1 seconds ago): in-sync\nSystem Usage stats:\n")
    assert alone["in_sync"] is False                   # one member is not a synchronised pair
    assert vfsa.vfsa_ha_status("")["health"] == "unknown"


def test_serial_and_nic_parsers():
    assert vfsa.vfsa_serial("host # Version: FortiGate-VM64-KVM v7.4.14\nSerial-Number: FGVMTEST00000950\n") == "FGVMTEST00000950"
    nic = vfsa.vfsa_nic(NIC.format(hw="00:09:0F:09:01:02", perm=VMAC))
    assert nic == {"hwaddr": VMAC, "permanent": VMAC, "driver": "iavf", "version": "4.5.3"}


def test_agg_macs_come_from_the_nodes_own_block(nodes):
    report = {"aggregates": [_agg("agg0", "port3/port4"), _agg("agg1", "port5/port6")]}
    assert vfsa.vfsa_agg_macs(report, nodes[0]) == {"agg0": VMAC, "agg1": "52:54:00:52:f4:f6"}
    assert vfsa.vfsa_agg_macs(report, nodes[1]) == {"agg0": "52:54:00:36:ea:78", "agg1": "52:54:00:aa:dd:85"}
    with pytest.raises(AnsibleFilterError):
        vfsa.vfsa_agg_macs({"aggregates": [_agg("agg9", "port1/port2")]}, nodes[0])


def test_verdict_is_clean_only_when_every_end_agrees(nodes):
    ha = vfsa.vfsa_ha_status(HA_STATUS.format(peer="in-sync"))
    report = {"aggregates": [_agg("agg0", "port3/port4", "PINNED-VMAC"), _agg("agg1", "port5/port6")]}
    nics = {"port4": {"hwaddr": VMAC, "permanent": VMAC}, "port6": {"hwaddr": "52:54:00:52:f4:f6", "permanent": "52:54:00:52:f4:f6"}}
    assert vfsa.vfsa_problems(report, nodes[0], ha, nics) == []
    # the standby cannot be asked for its NICs: a templated "none" reaches the filter as text
    standby = {"aggregates": [_agg("agg0", "port3/port4"), _agg("agg1", "port5/port6")]}
    for absent in (None, "", "None"):
        assert vfsa.vfsa_problems(standby, nodes[1], ha, absent) == []


def test_verdict_names_each_kind_of_failure(nodes):
    ha = vfsa.vfsa_ha_status(HA_STATUS.format(peer="in-sync"))
    good = {"port4": {"hwaddr": VMAC, "permanent": VMAC}, "port6": {"hwaddr": "52:54:00:52:f4:f6", "permanent": "52:54:00:52:f4:f6"}}
    report = {"aggregates": [_agg("agg0", "port3/port4", "PINNED-VMAC"), _agg("agg1", "port5/port6", "RUNTIME-ONLY")]}
    assert any("agg1 is RUNTIME-ONLY" in p for p in vfsa.vfsa_problems(report, nodes[0], ha, good))
    pinned = {"aggregates": [_agg("agg0", "port3/port4", "PINNED-VMAC"), _agg("agg1", "port5/port6")]}
    # RCA detection table: HWaddr right but Permanent different = working on a secondary filter
    fragile = dict(good, port6={"hwaddr": "52:54:00:52:f4:f6", "permanent": "52:54:00:6a:45:2d"})
    assert any("port6" in p and "fragile" in p for p in vfsa.vfsa_problems(pinned, nodes[0], ha, fragile))
    broken = dict(nodes[0], macs=dict(nodes[0]["macs"], port6="52:54:00:6a:45:2d"))
    assert any("port6 is 52:54:00:6a:45:2d" in p for p in vfsa.vfsa_problems(pinned, broken, ha, None))
    bad_ha = vfsa.vfsa_ha_status(HA_STATUS.format(peer="out-of-sync"))
    assert any("not in sync" in p for p in vfsa.vfsa_problems(pinned, nodes[0], bad_ha, good))
