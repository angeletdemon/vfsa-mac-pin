"""Parsers for the FortiOS output the vFSA VF MAC pin automation reads.

The pin's safety rule (RCA, Caveats) is that a VF may only be pinned to the MAC
its aggregate is running on, as FortiOS reports it for the node that hypervisor
carries. `diagnose sys ha mac` on the cluster address lists every interface's
running MAC for BOTH nodes, each block headed `serial#=<SN> Primary|Secondary`,
so nothing has to log in to the standby. A node is matched to its hypervisor
by the MAC of a virtio management port, which the libvirt definition holds.
"""

from __future__ import annotations

import re

from ansible.errors import AnsibleFilterError

_NODE = re.compile(r"^\s*serial#=(\S+)\s+(Primary|Secondary)\s*$")
_ROW = re.compile(r"itf_name=\s*(\S+),\s*mac=([0-9a-fA-F.]{17})")
_SYNC = re.compile(r"^\s*(\S+)\(updated [^)]*\):\s*(\S+)\s*$")


def _mac(dotted):
    return dotted.replace(".", ":").lower()


def vfsa_ha_mac_table(text):
    """`diagnose sys ha mac` -> [{serial, role, macs: {interface: mac}}], in output order."""
    nodes = []
    for line in (text or "").splitlines():
        head = _NODE.match(line)
        if head:
            nodes.append({"serial": head.group(1), "role": head.group(2).lower(), "macs": {}})
            continue
        row = _ROW.search(line)
        if row and nodes:
            nodes[-1]["macs"][row.group(1)] = _mac(row.group(2))
    if not nodes:
        raise AnsibleFilterError("vfsa_ha_mac_table: no 'serial#=... Primary|Secondary' block in the output")
    return nodes


def vfsa_ha_status(text):
    """`get system ha status` -> {health, primary, secondary, sync: {serial: state}, in_sync}."""
    text = text or ""
    health = re.search(r"HA Health Status:\s*(.+?)\s*$", text, re.M)
    primary = re.search(r"^\s*Primary\s*:\s*(\S+?),", text, re.M)
    secondary = re.search(r"^\s*Secondary\s*:\s*(\S+?),", text, re.M)
    sync = {}
    section = re.search(r"Configuration Status:\s*\n(.*?)(?=^\S)", text, re.S | re.M)
    for line in (section.group(1) if section else "").splitlines():
        m = _SYNC.match(line)
        if m:
            sync[m.group(1)] = m.group(2)
    return {
        "health": health.group(1) if health else "unknown",
        "primary": primary.group(1) if primary else "",
        "secondary": secondary.group(1) if secondary else "",
        "sync": sync,
        "in_sync": len(sync) == 2 and all(v == "in-sync" for v in sync.values()),
    }


def vfsa_serial(text):
    """`get system status` -> the serial number of the node that answered."""
    m = re.search(r"^.*Serial-Number:\s*(\S+)", text or "", re.M)
    if not m:
        raise AnsibleFilterError("vfsa_serial: no Serial-Number line")
    return m.group(1)


def vfsa_nic(text):
    """`diagnose hardware deviceinfo nic <port>` -> {hwaddr, permanent, driver, version}."""
    def grab(pattern):
        m = re.search(pattern, text or "", re.M | re.I)
        return m.group(1).strip().lower() if m else ""
    return {
        "hwaddr": grab(r"^\s*(?:Current_)?HWaddr:?\s*([0-9a-f:]{17})"),
        "permanent": grab(r"^\s*Permanent[_ ]HWaddr:?\s*([0-9a-f:]{17})"),
        "driver": grab(r"^.*Driver(?: Name)?:\s*(\S+)"),
        "version": grab(r"^\s*Version:\s*(\S+)"),
    }


def vfsa_node_for_host(nodes, mgmt_macs):
    """The HA node this hypervisor carries: the one whose port MACs include a management MAC of the guest."""
    wanted = {m.lower() for m in mgmt_macs or []}
    hits = [n for n in nodes if wanted & set(n["macs"].values())]
    if len(hits) != 1:
        raise AnsibleFilterError(
            "vfsa_node_for_host: %d HA nodes carry one of this guest's management MACs %s; expected exactly 1 "
            "(is this hypervisor paired with the right cluster address?)" % (len(hits), sorted(wanted)))
    return hits[0]


def vfsa_agg_macs(report, node):
    """{aggregate: MAC FortiOS reports for it on this node} for the script's --agg-mac arguments."""
    out = {}
    for a in report["aggregates"]:
        mac = node["macs"].get(a["agg"])
        if not mac:
            raise AnsibleFilterError("FortiOS reports no MAC for %s on %s" % (a["agg"], node["serial"]))
        out[a["agg"]] = mac
    return out


def vfsa_problems(report, node, ha, nics=None):
    """Everything that is not as the fix leaves it, as sentences. Empty list = verified.

    report: the script's JSON for this hypervisor; node: its block of the HA MAC
    table; ha: vfsa_ha_status; nics: {port: vfsa_nic} for the second members,
    readable only on the node that answers the cluster address (else None).
    """
    if not isinstance(nics, dict):      # a templated "none" arrives as text, not as None
        nics = None
    problems = []
    if ha["health"] != "OK":
        problems.append("HA health is %s" % ha["health"])
    if not ha["in_sync"]:
        problems.append("HA configuration is not in sync: %s" % ha["sync"])
    for a in report["aggregates"]:
        agg, (first, second) = a["agg"], a["ports"].split("/")
        if a["state"] not in ("PINNED", "PINNED-VMAC"):
            problems.append("%s is %s on the hypervisor%s" % (agg, a["state"], ": " + a["note"] if a["note"] else ""))
        want = node["macs"].get(agg)
        for port in (first, second):
            if node["macs"].get(port) != want:
                problems.append("FortiOS: %s runs on %s but %s is %s" % (agg, want, port, node["macs"].get(port)))
        if nics is not None:
            nic = nics.get(second, {})
            # RCA, Detection: both addresses equal to the aggregate MAC is the durable state.
            if nic.get("hwaddr") != want or nic.get("permanent") != want:
                problems.append("FortiOS: %s HWaddr %s / Permanent %s, aggregate %s is %s (fragile or broken)" % (
                    second, nic.get("hwaddr"), nic.get("permanent"), agg, want))
    return problems


def vfsa_row(a):
    """One aggregate of the script's JSON report as a line for the play output."""
    line = "%-4s %-12s %-19s def %s / %s  running %s / %s" % (
        a["agg"], a["ports"], a["state"], a["def_first"], a["def_second"], a["runtime_first"], a["runtime_second"])
    return line + ("  (%s)" % a["note"] if a.get("note") else "")


class FilterModule:
    def filters(self):
        return {
            "vfsa_ha_mac_table": vfsa_ha_mac_table,
            "vfsa_ha_status": vfsa_ha_status,
            "vfsa_serial": vfsa_serial,
            "vfsa_nic": vfsa_nic,
            "vfsa_node_for_host": vfsa_node_for_host,
            "vfsa_row": vfsa_row,
            "vfsa_agg_macs": vfsa_agg_macs,
            "vfsa_problems": vfsa_problems,
        }
