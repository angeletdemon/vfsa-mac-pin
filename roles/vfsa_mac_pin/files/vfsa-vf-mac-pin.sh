#!/usr/bin/env bash
# vfsa-vf-mac-pin.sh: check or apply the vFSA aggregate VF MAC pin on one KVM host.
#
# Fix from the vFSA aggregate MAC desync RCA (2026-11-23): give each aggregate's
# second-member VF the same host-assigned MAC as its first member, so the
# aggregate MAC is the VF's primary filter and survives every VF reset.
#
#   check        (default) read-only report. Exit 0 if every aggregate is pinned,
#                1 if any is not, 2 on an error.
#   pin-xml      durable part: edit the inactive libvirt definition (backup, virsh
#                define, verify, restore on any unexpected difference). Does not
#                touch the running guest; takes effect at the next guest START
#                (a reboot from inside the guest does not re-read it).
#   pin-runtime  live part: ip link set <pf> vf <n> mac <aggregate MAC>. Resets
#                each VF (about 1 s blip on that member). Requires --agg-mac for
#                every aggregate it pins, as FortiOS reports it for the node THIS
#                host carries (`diagnose sys ha mac`, or `diagnose netlink
#                interface list aggN` on that node).
#
# States (per aggregate):
#   PINNED               definition and running VF both hold the aggregate MAC
#   RUNTIME-ONLY         running VF is right, definition is not: next start undoes it
#   DEF-ONLY             definition is right, running VF is not: pin-runtime
#   NOT-PINNED           neither
#   PINNED-VMAC          definition pinned; the aggregate runs on an FGCP virtual
#                        MAC that the guest driver installed as the primary of
#                        both VFs. Healthy; nothing to do at runtime.
#   VMAC-DEF-NOT-PINNED  as above but the definition is not pinned: pin-xml
#   VMAC-MISMATCH        first VF holds a virtual MAC, second does not
#   VMAC-LEGACY          FortiOS says the aggregate runs on a virtual MAC but the
#                        host still shows the assigned MAC as primary: a legacy
#                        format driver. The pin cannot cover it (RCA, Caveats).
#   INCONSISTENT         host, definition and FortiOS disagree about the first
#                        member; nothing is changed for that aggregate
#
# Run as root on the hypervisor. Idempotent: what is already pinned is skipped.
set -euo pipefail
umask 077

VIRSH=${VIRSH:-virsh}
IP=${IP:-ip}
SYSFS=${SYSFS:-/sys}
BACKUP_DIR=${BACKUP_DIR:-/root}
SETTLE=${SETTLE:-10}

# agg  first-member-VF  second-member-VF  guest ports (IBM vFSA layout, per the RCA)
DEFAULT_PAIRS="agg0 0000:18:02.0 0000:18:0a.0 port3/port4
agg1 0000:18:06.0 0000:18:0e.0 port5/port6
agg2 0000:18:02.1 0000:18:0a.1 port7/port8
agg3 0000:18:06.1 0000:18:0e.1 port9/port10"
PAIRS=${PAIRS:-$DEFAULT_PAIRS}

usage() {
  cat <<EOF
Usage: $0 [check|pin-xml|pin-runtime] [-d DOMAIN] [--agg-mac aggN=MAC ...] [--only aggN ...] [--json] [--yes]
  -d DOMAIN          libvirt domain (default vFTGTvM1)
  --agg-mac aggN=MAC aggregate MAC as FortiOS reports it on this host's node
                     (required for pin-runtime; cross-checked in the other modes)
  --only aggN        limit pin-runtime to these aggregates (repeatable)
  --json             check only: print the report as JSON
  --yes              do not prompt before changing anything
Env overrides: PAIRS, BACKUP_DIR, SETTLE (seconds between VF resets, default 10)
EOF
}

die() { echo "ERROR: $*" >&2; exit 2; }
lc() { tr '[:upper:]' '[:lower:]'; }
# FGCP virtual MAC: belongs to whichever node is primary, never a per-VF address.
is_vmac() { [[ $1 == 00:09:0f:09:* ]]; }

MODE=check DOMAIN=vFTGTvM1 YES=0 JSON=0
declare -A AGG_MAC=() ONLY=()
while (($#)); do
  case $1 in
    check|pin-xml|pin-runtime) MODE=$1 ;;
    -d) DOMAIN=${2:?}; shift ;;
    --agg-mac) [[ ${2:-} == agg*=* ]] || die "--agg-mac wants aggN=MAC"
               AGG_MAC[${2%%=*}]=$(lc <<<"${2#*=}"); shift ;;
    --only) ONLY[${2:?}]=1; shift ;;
    --json) JSON=1 ;;
    --yes) YES=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
  shift
done
[[ $JSON -eq 0 || $MODE == check ]] || die "--json is for check only"

MAC_RE='^([0-9a-f]{2}:){5}[0-9a-f]{2}$'
for a in "${!AGG_MAC[@]}"; do
  [[ ${AGG_MAC[$a]} =~ $MAC_RE ]] || die "$a: '${AGG_MAC[$a]}' is not a MAC"
done

# --- helpers -------------------------------------------------------------------

# Print "pf_netdev vf_index" for a VF PCI address, from sysfs.
vf_locate() {
  local bdf=$1 dev="$SYSFS/bus/pci/devices/$1" pf link
  [[ -e $dev/physfn ]] || die "$bdf is not an SR-IOV VF on this host"
  pf=$(ls "$dev/physfn/net" 2>/dev/null | head -n1)
  [[ -n $pf ]] || die "$bdf: cannot find the PF netdev"
  for link in "$dev"/physfn/virtfn*; do
    if [[ $(basename "$(readlink -f "$link")") == "$bdf" ]]; then
      echo "$pf ${link##*virtfn}"; return
    fi
  done
  die "$bdf: VF index not found under its PF"
}

# Runtime VF MAC (the PF's primary for that VF) from ip link.
vf_runtime_mac() {
  "$IP" link show dev "$1" | awk -v n="$2" '
    $1 == "vf" && $2 == n { for (i = 3; i < NF; i++) if ($i == "link/ether") { print tolower($(i + 1)); exit } }'
}

# From a domain XML on stdin: "bdf mac" per hostdev interface, "mgmt mac" per other interface.
xml_macs() {
  python3 -I -c '
import sys, xml.etree.ElementTree as ET
for i in ET.parse(sys.stdin).getroot().iter("interface"):
    m = i.find("mac")
    if m is None: continue
    a = i.find("source/address")
    if i.get("type") != "hostdev" or a is None:
        print("mgmt", m.get("address").lower()); continue
    print("%04x:%02x:%02x.%x %s" % (int(a.get("domain"), 16), int(a.get("bus"), 16),
          int(a.get("slot"), 16), int(a.get("function"), 16), m.get("address").lower()))'
}

lookup() { awk -v k="$1" '$1 == k { print $2; exit }' <<<"$2"; }

confirm() {
  ((YES)) && return 0
  local r; read -rp "$1 [y/N] " r; [[ $r == [yY] ]] || die "aborted, nothing changed"
}

# --- gather state ----------------------------------------------------------------

[[ $MODE == check ]] || [[ $(id -u) -eq 0 ]] || [[ -n ${VIRSH_TEST:-} ]] || die "run as root"
"$VIRSH" dominfo "$DOMAIN" >/dev/null || die "domain $DOMAIN not found"

INACTIVE_XML=$("$VIRSH" dumpxml --inactive --security-info "$DOMAIN")
INACTIVE=$(xml_macs <<<"$INACTIVE_XML")
RUNNING=0 LIVE=""
if "$VIRSH" domstate "$DOMAIN" | grep -qx running; then
  RUNNING=1; LIVE=$("$VIRSH" dumpxml "$DOMAIN" | xml_macs)
fi

declare -a ROWS=() JROWS=()
declare -A NEED_XML=() NEED_RT=() TARGET=() LOC2=() SECOND=() STATE=()
bad=0
((JSON)) || printf '%-5s %-12s %-11s %-17s %-17s %-17s %-17s %s\n' \
  AGG PORTS "2ND VF" "1ST (def)" "2ND (def)" "1ST (runtime)" "2ND (runtime)" STATE
while read -r agg first second ports; do
  [[ -n $agg ]] || continue
  read -r pf1 n1 <<<"$(vf_locate "$first")"
  read -r pf2 n2 <<<"$(vf_locate "$second")"
  # Same MAC on two VFs of one physical port cannot work (one filter table); the RCA layout avoids it.
  [[ $pf1 != "$pf2" ]] || die "$agg: both members are on $pf1; refusing"
  d1=$(lookup "$first" "$INACTIVE"); d2=$(lookup "$second" "$INACTIVE")
  [[ -n $d1 && -n $d2 ]] || die "$agg: $first or $second has no hostdev interface with a mac in $DOMAIN"
  r1=- r2=- note="" need_xml=0 need_rt=0
  fos=${AGG_MAC[$agg]:-}
  [[ $d2 == "$d1" ]] || need_xml=1
  if ((!RUNNING)); then
    ((need_xml)) && state=NOT-PINNED || state=PINNED
    note="guest not running"
  else
    r1=$(vf_runtime_mac "$pf1" "$n1"); r2=$(vf_runtime_mac "$pf2" "$n2")
    l1=$(lookup "$first" "$LIVE")
    if is_vmac "$r1"; then
      # The guest driver replaced the VF primary with the cluster's virtual MAC.
      if [[ $r2 != "$r1" ]]; then
        state=VMAC-MISMATCH; note="first VF on virtual MAC $r1, second on $r2"
      elif [[ -n $fos && $fos != "$r1" ]]; then
        state=INCONSISTENT; note="FortiOS reports $fos, host shows virtual MAC $r1"
      elif ((need_xml)); then
        state=VMAC-DEF-NOT-PINNED; note="runs on FGCP virtual MAC $r1 (set by the guest driver)"
      else
        state=PINNED-VMAC; note="runs on FGCP virtual MAC $r1 (set by the guest driver)"
      fi
    elif [[ $l1 != "$d1" ]]; then
      # The first member's MAC is the aggregate MAC; if the definition moved it since the
      # guest started, the running aggregate is not on the definition's value.
      state=INCONSISTENT; note="first-member MAC in definition ($d1) differs from the running guest ($l1)"
    elif [[ $r1 != "$d1" ]]; then
      state=INCONSISTENT; note="first-member VF $pf1 vf $n1 runtime MAC $r1 != definition $d1"
    elif [[ -n $fos ]] && is_vmac "$fos"; then
      state=VMAC-LEGACY; note="FortiOS runs $agg on virtual MAC $fos but the host primary is $r1: the pin cannot cover it"
    elif [[ -n $fos && $fos != "$d1" ]]; then
      state=INCONSISTENT; note="FortiOS reports $fos, first member is $d1"
    else
      [[ $r2 == "$d1" ]] || need_rt=1
      if ((need_xml && need_rt)); then state=NOT-PINNED
      elif ((need_xml)); then state=RUNTIME-ONLY
      elif ((need_rt)); then state=DEF-ONLY
      else state=PINNED; fi
    fi
  fi
  # Nothing is changed for an aggregate whose first member cannot be trusted.
  [[ $state != INCONSISTENT ]] || need_xml=0
  [[ $state == PINNED || $state == PINNED-VMAC ]] || bad=1
  ((need_xml)) && NEED_XML[$agg]=1
  ((need_rt)) && NEED_RT[$agg]=1
  TARGET[$agg]=$d1; LOC2[$agg]="$pf2 $n2"; SECOND[$agg]=$second; STATE[$agg]=$state; ROWS+=("$agg")
  JROWS+=("$(printf '{"agg":"%s","ports":"%s","first_vf":"%s","second_vf":"%s","second_pf":"%s","second_vf_index":%s,"def_first":"%s","def_second":"%s","runtime_first":"%s","runtime_second":"%s","state":"%s","need_xml":%s,"need_runtime":%s,"note":"%s"}' \
    "$agg" "$ports" "$first" "$second" "$pf2" "$n2" "$d1" "$d2" "$r1" "$r2" "$state" \
    "$( ((need_xml)) && echo true || echo false)" "$( ((need_rt)) && echo true || echo false)" "$note")")
  ((JSON)) || printf '%-5s %-12s %-11s %-17s %-17s %-17s %-17s %s\n' \
    "$agg" "$ports" "$pf2 vf $n2" "$d1" "$d2" "$r1" "$r2" "$state${note:+  ($note)}"
done <<<"$PAIRS"
((JSON)) || ((RUNNING)) || echo "note: $DOMAIN is not running; runtime columns skipped"

# --- act -------------------------------------------------------------------------

case $MODE in
check)
  if ((JSON)); then
    mgmt=$(awk '$1 == "mgmt" { printf "%s\"%s\"", (n++ ? "," : ""), $2 }' <<<"$INACTIVE")
    printf '{"domain":"%s","running":%s,"pinned":%s,"mgmt_macs":[%s],"aggregates":[%s]}\n' \
      "$DOMAIN" "$( ((RUNNING)) && echo true || echo false)" "$( ((bad)) && echo false || echo true)" \
      "$mgmt" "$(IFS=,; echo "${JROWS[*]}")"
  fi
  exit "$bad" ;;

pin-xml)
  ((${#NEED_XML[@]})) || { echo "definition already pinned; nothing to do"; exit 0; }
  edits=""
  for agg in "${ROWS[@]}"; do
    [[ -n ${NEED_XML[$agg]:-} ]] || continue
    edits+="${SECOND[$agg]} ${TARGET[$agg]}"$'\n'
    echo "will set $agg second member ${SECOND[$agg]} mac -> ${TARGET[$agg]}"
  done
  confirm "Define $DOMAIN with these changes (running guest is not touched)?"
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  backup="$BACKUP_DIR/$DOMAIN.xml.before-$ts"
  printf '%s\n' "$INACTIVE_XML" >"$backup"
  new="$backup.new"
  EDITS=$edits python3 -I -c '
import os, sys, xml.etree.ElementTree as ET
want = dict(l.split() for l in os.environ["EDITS"].splitlines() if l.strip())
tree = ET.parse(sys.argv[1]); done = set()
for i in tree.getroot().iter("interface"):
    a = i.find("source/address")
    if i.get("type") != "hostdev" or a is None: continue
    bdf = "%04x:%02x:%02x.%x" % tuple(int(a.get(k), 16) for k in ("domain", "bus", "slot", "function"))
    if bdf in want:
        i.find("mac").set("address", want[bdf]); done.add(bdf)
missing = set(want) - done
if missing: sys.exit("not found in XML: %s" % " ".join(sorted(missing)))
tree.write(sys.argv[2])' "$backup" "$new"
  "$VIRSH" define "$new" >/dev/null
  rm -f "$new"
  # Verify from libvirt, not from our file: the new definition must differ from the
  # backup in exactly the wanted mac lines and nothing else. Otherwise put it back.
  after="$backup.after"
  "$VIRSH" dumpxml --inactive --security-info "$DOMAIN" >"$after"
  if ! EDITS=$edits python3 -I -c '
import difflib, os, re, sys
want = sorted(l.split()[1] for l in os.environ["EDITS"].splitlines() if l.strip())
a = [l.strip() for l in open(sys.argv[1]) if l.strip()]
b = [l.strip() for l in open(sys.argv[2]) if l.strip()]
minus = [l[1:] for l in difflib.ndiff(a, b) if l.startswith("- ")]
plus = [l[1:] for l in difflib.ndiff(a, b) if l.startswith("+ ")]
mac = re.compile(r"^\s*<mac address=.([0-9a-f:]{17}).\s*/>$")
got = sorted(m.group(1) for m in map(mac.match, plus) if m)
if len(plus) != len(got) or len(minus) != len(plus) or not all(mac.match(l) for l in minus) or got != want:
    sys.exit("unexpected difference: -%r +%r" % (minus, plus))' "$backup" "$after"; then
    "$VIRSH" define "$backup" >/dev/null
    rm -f "$after"
    die "the new definition differed from the old one in more than the pinned mac lines; restored $backup"
  fi
  rm -f "$after"
  echo "defined. backup: $backup (revert: virsh define $backup)"
  echo "takes effect at the next guest start; run pin-runtime for the running guest" ;;

pin-runtime)
  ((RUNNING)) || die "$DOMAIN is not running; pin-xml alone covers the next start"
  todo=()
  for agg in "${ROWS[@]}"; do
    [[ -n ${NEED_RT[$agg]:-} ]] || continue
    ((${#ONLY[@]} == 0)) || [[ -n ${ONLY[$agg]:-} ]] || continue
    # Safety rule from the RCA: pin only to the MAC the aggregate is running on,
    # as FortiOS reports it for this node. (A virtual MAC or a mismatch never gets
    # here: those aggregates are VMAC-* or INCONSISTENT above, not NEED_RT.)
    [[ -n ${AGG_MAC[$agg]:-} ]] || die "$agg needs --agg-mac $agg=<MAC of $agg on this host's node, from 'diagnose sys ha mac'>"
    [[ ${AGG_MAC[$agg]} == "${TARGET[$agg]}" ]] || die "$agg: --agg-mac ${AGG_MAC[$agg]} != first-member MAC ${TARGET[$agg]}"
    todo+=("$agg")
  done
  ((${#todo[@]})) || { echo "runtime already pinned for the selected aggregates; nothing to do"; exit 0; }
  for agg in "${todo[@]}"; do
    read -r pf n <<<"${LOC2[$agg]}"
    echo "will run: $IP link set $pf vf $n mac ${TARGET[$agg]}   # $agg, resets that VF (~1 s)"
  done
  confirm "Apply, one VF at a time, ${SETTLE}s apart?"
  first=1
  for agg in "${todo[@]}"; do
    ((first)) || sleep "$SETTLE"; first=0
    read -r pf n <<<"${LOC2[$agg]}"
    "$IP" link set "$pf" vf "$n" mac "${TARGET[$agg]}"
    got=$(vf_runtime_mac "$pf" "$n")
    [[ $got == "${TARGET[$agg]}" ]] || die "$agg: $pf vf $n reads $got after set; stopping"
    echo "$agg: $pf vf $n = $got"
  done
  echo "done. On the FortiGate: diagnose hardware deviceinfo nic <second port> | grep -i hwaddr"
  echo "  HWaddr and Permanent Hwaddr must both equal the aggregate MAC."
  ((${#NEED_XML[@]} == 0)) || echo "WARNING: the definition is not pinned; run pin-xml or the next guest start undoes this" ;;
esac
