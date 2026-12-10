#!/usr/bin/env bash
# fix-vfsa-mac.sh: fix the vFSA aggregate MAC desync. Run as root on the hypervisor.
#
#   bash fix-vfsa-mac.sh        show what is pinned and what "fix" would change. Changes nothing.
#   bash fix-vfsa-mac.sh fix    do it (asks first; add -y to skip the question)
#
# The fix: a FortiGate aggregate runs on its first port's MAC, so give the second port's
# VF that same MAC:   port3 -> port4   port5 -> port6   port7 -> port8   port9 -> port10
#   1. In the libvirt definition (XML). libvirt sets it at every guest start, so it lasts.
#   2. On the live VF (ip link set <nic> vf <n> mac <MAC>). That fixes the running guest
#      now, with about a one second blip on that port. No guest restart is needed.
# Nothing changes on the FortiGate. On an HA pair, do the standby's hypervisor first.
#
# Nothing about the host is assumed: the guest's name, the NIC names and the PCI addresses
# are read from this host. The ports are the guest's NICs in the order its definition lists
# them (NIC 1 is port1), and the pairs are its VF NICs two by two, which is IBM's layout.
set -euo pipefail
export LC_ALL=C
umask 077
SYSFS=${SYSFS:-/sys}
BACKUP_DIR=${BACKUP_DIR:-/root}     # the old definition is kept here

USAGE="Usage: bash fix-vfsa-mac.sh [fix] [-y] [guest name]     (with no 'fix' it only shows)"
die() { echo "ERROR: $*" >&2; exit 2; }

MODE=check YES=no GUEST=""
for arg in "$@"; do
  case $arg in
    check|fix) MODE=$arg ;;
    -y)        YES=yes ;;
    -h|--help) echo "$USAGE"; exit 0 ;;
    -*)        die "unknown option $arg. $USAGE" ;;
    *)         GUEST=$arg ;;
  esac
done
[[ $(id -u) -eq 0 ]] || die "run this as root on the hypervisor"

# The VF NICs in a guest definition (on stdin), in order. One line per NIC:
#   port<N>   <its MAC>   <PCI address of the VF on the host>   <line of the MAC in the XML>
vf_nics() {
  awk -v q="'" '
    function attr(name,   v) { v = $0; sub(".*" name "=" q "0x", "", v); sub(q ".*", "", v); return v }
    /<interface /           { n++; vf = ""; hostdev = ($0 ~ "type=" q "hostdev" q) }
    /<mac address=/         { mac = $0; sub(".*address=" q, "", mac); sub(q ".*", "", mac); line = NR }
    /<source>/              { insource = 1 }
    /<\/source>/            { insource = 0 }
    insource && /<address / { vf = attr("domain") ":" attr("bus") ":" attr("slot") "." attr("function") }
    /<\/interface>/         { if (hostdev && vf != "") print "port" n, tolower(mac), tolower(vf), line; hostdev = 0 }'
}

# Which NIC and VF number a PCI address is on this host:   0000:06:0a.0  ->  eth2 0
vf_where() {
  local link
  for link in "$SYSFS"/class/net/*/device/virtfn*; do
    [[ $(readlink -f "$link") == */$1 ]] || continue
    link=${link#"$SYSFS/class/net/"}
    echo "${link%%/*} ${link##*virtfn}"
    return 0
  done
  return 1
}

# The bond a NIC is in (empty if none):   eth2  ->  bond0
bond_of() {
  if [[ -e $SYSFS/class/net/$1/master ]]; then basename "$(readlink -f "$SYSFS/class/net/$1/master")"; fi
}

# The MAC the host has on a VF right now:   eth2 0  ->  52:54:00:...
live_mac() {
  { ip link show dev "$1" | grep -E "^ +vf $2 " | grep -oiE '([0-9a-f]{2}:){5}[0-9a-f]{2}' | head -n1 | tr 'A-F' 'a-f'; } || true
}

# Look at every pair, print it, and write down what has to change:
#   EDITS = sed commands for the definition      LIVE = "<nic> <vf> <MAC> <port>" per VF to set
#   PLAN  = the same changes in words, for the operator      LEFT_ALONE = a pair it will not touch
look() {
  local nics port1 mac1 pci1 port2 mac2 pci2 line2 nic1 vf1 nic2 vf2 live1 live2 note where
  STATE=$(virsh domstate "$GUEST" | head -n1) || die "no guest named '$GUEST' on this host ('virsh list --all' shows them)"
  XML=$(virsh dumpxml --inactive --security-info "$GUEST")
  nics=$(vf_nics <<<"$XML")
  [[ -n $nics ]] || die "$GUEST has no SR-IOV VF NICs in its definition"
  (( $(wc -l <<<"$nics") % 2 == 0 )) || die "$GUEST has an odd number of VF NICs, so they are not pairs. Nothing changed."
  EDITS="" LIVE="" PLAN="" LEFT_ALONE=no

  echo "Guest $GUEST is $STATE. Each pair: the first port's MAC, then the second port's."
  while read -r port1 mac1 pci1 _ && read -r port2 mac2 pci2 line2; do
    where=$(vf_where "$pci1") || die "$port1 is host device $pci1, which is not an SR-IOV VF of this host. Nothing changed."
    read -r nic1 vf1 <<<"$where"
    where=$(vf_where "$pci2") || die "$port2 is host device $pci2, which is not an SR-IOV VF of this host. Nothing changed."
    read -r nic2 vf2 <<<"$where"
    # The two ports of an aggregate are two different NICs of the same bond. Anything else is not a pair.
    [[ $nic1 != "$nic2" && $(bond_of "$nic1") == "$(bond_of "$nic2")" ]] \
      || die "$port1 ($nic1) and $port2 ($nic2) are not two NICs of one bond, so they are not an aggregate's pair. Nothing changed."

    echo "  $port1 + $port2   ($nic1 vf $vf1 + $nic2 vf $vf2)"
    note="pinned"
    if [[ $mac2 != "$mac1" ]]; then
      note="NOT PINNED"
      EDITS+="${line2}s/$mac2/$mac1/I"$'\n'
      PLAN+="  definition of $GUEST: $port2 MAC $mac2 -> $mac1   (the MAC of $port1)"$'\n'
    fi
    echo "      definition  $mac1  $mac2   $note"

    [[ $STATE == running ]] || continue
    live1=$(live_mac "$nic1" "$vf1"); live2=$(live_mac "$nic2" "$vf2")
    [[ -n $live1 && -n $live2 ]] || die "cannot read the MACs of $nic1 vf $vf1 and $nic2 vf $vf2 from 'ip link show'. Nothing changed."
    note="pinned"
    if [[ $live2 != "$live1" && $live1 != "$mac1" ]]; then
      # The aggregate is not running on the MAC the definition gave it (an FGCP virtual MAC, or a
      # definition edited since the guest started). The right live MAC cannot be known from here.
      note="NOT PINNED, left alone: $port1 is not on its definition MAC"
      LEFT_ALONE=yes
    elif [[ $live2 != "$live1" ]]; then
      note="NOT PINNED"
      LIVE+="$nic2 $vf2 $mac1 $port2"$'\n'
      PLAN+="  ip link set $nic2 vf $vf2 mac $mac1   # $port2: resets the VF, about a 1 s blip on that port"$'\n'
    fi
    echo "      live        $live1  $live2   $note"
  done <<<"$nics"
}

# ---- 1. find the FortiGate: the one guest here whose definition has VF NICs ----------
if [[ -z $GUEST ]]; then
  for name in $(virsh list --all --name); do
    if [[ -n $(virsh dumpxml --inactive "$name" | vf_nics) ]]; then GUEST+=" $name"; fi
  done
  GUEST=${GUEST# }
  [[ -n $GUEST ]] || die "no guest on this host has SR-IOV VF NICs in its definition ('virsh list --all' shows the guests)"
  [[ $GUEST != *" "* ]] || die "more than one guest here has VF NICs: $GUEST. Name one: bash fix-vfsa-mac.sh $MODE <guest name>"
fi

# ---- 2. look, and show what would change ---------------------------------------------
look
echo
if [[ -z $PLAN && $LEFT_ALONE == yes ]]; then echo "Nothing this script can change: see 'left alone' above."; exit 1; fi
if [[ -z $PLAN ]]; then echo "Everything is pinned. Nothing to do."; exit 0; fi
echo "Not pinned. The fix is:"
printf '%s' "$PLAN"
if [[ $MODE == check ]]; then echo "To do it:  bash fix-vfsa-mac.sh fix"; exit 1; fi
if [[ $YES != yes ]]; then
  read -rp "Go ahead? [y/N] " answer || answer=""
  [[ $answer == [yY] ]] || { echo "Nothing changed."; exit 1; }
fi
echo

# ---- 3. the definition: keep the old one, change the MAC lines, hand it to libvirt ---
if [[ -n $EDITS ]]; then
  backup=$BACKUP_DIR/$GUEST.xml.before-$(date -u +%Y%m%dT%H%M%SZ)
  printf '%s\n' "$XML" >"$backup"
  sed "$EDITS" "$backup" >"$backup.new"
  virsh define "$backup.new" >/dev/null || { rm -f "$backup.new"; die "libvirt refused the edited definition. Nothing changed."; }
  rm -f "$backup.new"
  # libvirt must now hold exactly those MAC changes and no other difference. If not, put the old one back.
  after=$(virsh dumpxml --inactive --security-info "$GUEST")
  changed=$(diff <(printf '%s\n' "$XML") <(printf '%s\n' "$after") | grep -c '^[<>]' || true)
  if [[ $changed -ne $((2 * $(grep -c . <<<"$EDITS"))) ]]; then       # one old and one new line per MAC
    virsh define "$backup" >/dev/null
    die "libvirt's copy of the definition is not the old one plus the MAC changes. The old definition is back in place (copy: $backup)."
  fi
  echo "Definition pinned. Old one kept in $backup   (undo: virsh define $backup)"
fi

# ---- 4. the live VFs, one at a time, ten seconds apart -------------------------------
first=yes
while read -r nic vf mac port; do
  [[ -n $nic ]] || continue
  [[ $first == yes ]] || sleep 10
  first=no
  ip link set "$nic" vf "$vf" mac "$mac"
  [[ $(live_mac "$nic" "$vf") == "$mac" ]] || die "$port: $nic vf $vf did not take $mac. Stopped; run the script again to see the state."
  echo "Live: $port ($nic vf $vf) is now on $mac"
done <<<"$LIVE"

# ---- 5. look again -------------------------------------------------------------------
echo
look
echo
[[ $STATE == running ]] || echo "The guest is not running: its VFs get the definition's MACs when it starts."
echo "Check on the FortiGate, for the second port of each pair:"
echo "    diagnose hardware deviceinfo nic <port> | grep -i hwaddr"
echo "HWaddr and Permanent Hwaddr must show the same MAC."
[[ $LEFT_ALONE == no ]] || exit 1
