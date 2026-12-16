#!/usr/bin/env bash
# Monolithic script to install a virtualized proxmox instance.
# It's all in one file so that you can run it in e.g. cloud-init.
# Note for EC2 users: this is deprecated in favour of the ec2 method.
#
# NOTE: The on-first-boot.sh heredoc below shares setup logic with scripts/ec2/userdata.sh.
# If you change shared logic here, update that file too and vice versa.
#
# What it does:
# Using docker, builds a Proxmox auto-install ISO per https://pve.proxmox.com/wiki/Automated_Installation
# Using virt-manager, installs a template Proxmox VM using that auto-install ISO.
# Leaves you with a script vend.sh which you can use to create up to 10 clones of the template VM when you need a Proxmox instance.
# e.g. 
# ./vend.sh 1
# The clones will be accessible on the host at ports 11001, 11002, etc.
# Each clone will have a different root password, which is printed out by vend.sh,
# and its own Proxmox ticket-signing key, CSRF secret, cluster CA and root SSH key.

set -eu

cat << 'EOFCAPACITY' > capacity.sh
TOTAL_CPUS=$(nproc)
TOTAL_MEM_KB=$(grep MemTotal /proc/meminfo | awk '{print $2}')

# Use 75% of available resources for the VM
VM_CPUS=$((TOTAL_CPUS * 75 / 100))
VM_MEM_MB=$((TOTAL_MEM_KB * 75 / 100 / 1024))

VM_CPUS=$((VM_CPUS < 2 ? 2 : VM_CPUS))
VM_MEM_MB=$((VM_MEM_MB < 4096 ? 4096 : VM_MEM_MB))
EOFCAPACITY

cat << 'EOFVEND' > vend.sh
#!/usr/bin/env bash
set -eu

if [ $# -lt 1 ]; then
    echo "Usage: $0 <VM_ID> [SOURCE_QCOW_DISK]"
    echo "  VM_ID: Numeric ID for the new VM (e.g., 1, 2, 3)"
    echo "  SOURCE_QCOW_DISK: Optional path to source qcow2 disk to use as backing file"
    exit 1
fi

source ./capacity.sh

VM_ID=$1
SOURCE_QCOW_DISK=${2:-}
VM_ORIG=proxmox-auto
VM_NEW="proxmox-clone-$VM_ID"
VM_NEW_DISK="/var/lib/libvirt/images/$VM_NEW.qcow2"
PROXMOX_EXPOSED_PORT=$(( 11000 + $VM_ID ))

SKIP=""

if [ -n "$SOURCE_QCOW_DISK" ]; then
    SKIP="--skip-copy vda"
fi

virt-clone --original "$VM_ORIG" \
               --name "$VM_NEW" \
               --file "$VM_NEW_DISK" $SKIP \
              --check disk_size=off

if [ -n "$SOURCE_QCOW_DISK" ]; then

    SOURCE_DIR=$(dirname "$SOURCE_QCOW_DISK")
    SOURCE_BASENAME=$(basename "$SOURCE_QCOW_DISK" .qcow2)
    LINKED_CLONE="$SOURCE_DIR/${SOURCE_BASENAME}-linked-$VM_ID.qcow2"
    # Get the actual disk path that virt-clone created
    CLONED_DISK=$(virsh domblklist "$VM_NEW" | grep vda | awk '{print $2}')

    echo "Creating linked clone: $LINKED_CLONE"
    qemu-img create -f qcow2 -b "$SOURCE_QCOW_DISK" -F qcow2 "$LINKED_CLONE"

    # Update the VM definition to use the linked clone
    EDITOR="sed -i \"s|$CLONED_DISK|$LINKED_CLONE|g\"" virsh edit "$VM_NEW"
fi

root_password=$(cat /dev/urandom | tr -dc 'a-zA-Z0-9' | head -c 20)

# Set root password using guestfish with an explicit mount of the root LV.
# The previous method using virt-sysprep, while cleaner than this, was too slow
# virt-sysprep runs full disk inspection (including LVM PV scan) which is
# slow on large disks. guestfish with -m skips inspection entirely.
DISK_TO_EDIT="${LINKED_CLONE:-$VM_NEW_DISK}"
hashed_password=$(openssl passwd -6 "$root_password")
SHADOW_TMP=$(sudo mktemp)
sudo guestfish --rw -a "$DISK_TO_EDIT" -m /dev/pve/root download /etc/shadow "$SHADOW_TMP"
sudo sed -i "s|^root:[^:]*:|root:${hashed_password}:|" "$SHADOW_TMP"
sudo guestfish --rw -a "$DISK_TO_EDIT" -m /dev/pve/root upload "$SHADOW_TMP" /etc/shadow
sudo rm -f "$SHADOW_TMP"

EDITOR="sed -i 's/hostfwd=tcp::[0-9]\+-:8006/hostfwd=tcp::$PROXMOX_EXPOSED_PORT-:8006/'" virsh edit "$VM_NEW"

virsh setmaxmem "$VM_NEW" ${VM_MEM_MB}M --config
virsh setmem "$VM_NEW" ${VM_MEM_MB}M --config
virsh setvcpus "$VM_NEW" $VM_CPUS  --maximum  --config

virsh autostart "$VM_NEW"
virsh start "$VM_NEW"

echo "Created VM $VM_NEW on port $PROXMOX_EXPOSED_PORT with root password $root_password"
echo "You can remove it with the following command:"
echo "virsh destroy $VM_NEW; virsh undefine --nvram --remove-all-storage $VM_NEW"

# only full "which" supports the -s flag, hence use of "command"
if ! command which -s ec2-metadata; then
    echo "ec2-metadata not found; you need to figure out PROXMOX_HOST yourself"
else
    echo "PROXMOX_HOST=$(ec2-metadata  --local-ipv4 | cut -d ' ' -f 2)"
fi
echo "PROXMOX_PORT=$PROXMOX_EXPOSED_PORT"
echo "PROXMOX_USER=root"
echo "PROXMOX_REALM=pam"
echo "PROXMOX_PASSWORD=$root_password"
echo "PROXMOX_NODE=proxmox"
echo "PROXMOX_VERIFY_TLS=0"
EOFVEND
chmod +x ./vend.sh

if [ "${VEND_VEND_SCRIPT:-}" = "1" ]; then
    echo "VEND_VEND_SCRIPT=1: wrote vend.sh and capacity.sh, skipping full build."
    exit 0
fi

virsh destroy proxmox-auto || echo "not removing proxmox-auto; not found"
virsh undefine --nvram --remove-all-storage proxmox-auto || true

docker ps || echo 'You must have Docker installed and be in the correct docker group(s) to use this script.'

sudo apt update
sudo apt install -y virt-manager libvirt-clients libvirt-daemon-system qemu-system-x86 virtinst guestfs-tools
sudo usermod --append --groups libvirt $(whoami)

cat << 'EOFANSWERS' > answers.toml
[global]
keyboard = "en-gb"
country = "gb"
fqdn = "proxmox.local"
mailto = "root@localhost"
timezone = "Europe/London"
root-password = "Password2.0"
reboot-mode = "power-off"

[network]
source = "from-dhcp"

[disk-setup]
filesystem = "ext4"
disk-list = ["vda"]
lvm.maxroot = 250

[first-boot]
source = "from-iso"
ordering = "fully-up"
EOFANSWERS

cat << 'EOFONFIRSTBOOT' > on-first-boot.sh
#!/usr/bin/env bash
set -eu

# should not be necessary as this should only be run once
# but for some reason this is not always working
# possibly related to why reboot-mode = "power-off" also isn't working
if [ -f /var/local/inspect-proxmox-on-first-boot.done ]; then
  exit 0
fi

# enable serial console
systemctl enable serial-getty@ttyS0
systemctl start serial-getty@ttyS0

# fix up local to allow things we need
pvesh set /storage/local -content iso,vztmpl,backup,snippets,images,rootdir,import

# set to no-subscription PVE repo
echo 'Types: deb
URIs: http://download.proxmox.com/debian/pve
Suites: trixie
Signed-By: /etc/apt/trusted.gpg.d/proxmox-release-trixie.gpg
Components: pve-no-subscription' > /etc/apt/sources.list.d/pve-no-subscription.sources
rm -f /etc/apt/sources.list.d/{pve-enterprise,ceph}.sources

# install dnsmasq for SDN, and xterm so we can use the resize command in terminal windows
apt update
apt full-upgrade -y
apt install -y dnsmasq xterm patch jq
systemctl disable --now dnsmasq

cat > /root/patch-pve-qemu.sh << 'PVE_QEMU_PATCH'
#!/bin/bash
set -euxo pipefail

export DEBIAN_FRONTEND=noninteractive

STOCK_VERSION="11.1.3-1"
PVE_QEMU_BASE_COMMIT="ae7733cb6e3abe422144906f92a3b00387402672"
QEMU_FIXES="d7f16bad8f0263ca01c1da61d5d69ee79fca837f a2fbf1785b7a464d61c0f60c4ad0a86d82925e5d 1332990194b53f5ca6a4fe7ac93cf4ad6eecfa9c 2713717148f538577e5f2a5d4d9dc272f7a8dc4b 795af987ce4cbac260582189cff2394a27eff7cb 5bdc12fed592a1673f64ca1e8243046632f83a26"
PATCHED_VERSION="${STOCK_VERSION}+aisi7"
BUILD_DIR="/root/pve-qemu-build"

# Skip only on an exact match. A version comparison would skip whenever stock
# outranks PATCHED_VERSION, whether or not stock carries QEMU_FIXES.
INSTALLED_VERSION="$(dpkg-query --showformat '${Version}' --show pve-qemu-kvm)"
if [ "$INSTALLED_VERSION" = "$PATCHED_VERSION" ]; then
    echo "pve-qemu-kvm $PATCHED_VERSION already installed, nothing to do"
    exit 0
fi

apt-get -o DPkg::Lock::Timeout=600 update
apt-get -o DPkg::Lock::Timeout=600 install -y --no-install-recommends \
    build-essential devscripts equivs git quilt python3 lintian

rm -rf "$BUILD_DIR"
git clone https://git.proxmox.com/git/pve-qemu.git "$BUILD_DIR"
cd "$BUILD_DIR"
git checkout "$PVE_QEMU_BASE_COMMIT"
sed -i 's|url = ../mirror_qemu|url = https://gitlab.com/qemu-project/qemu.git|' .gitmodules
sed -i 's/clean -xdfi/clean -xdff/' Makefile
git init -q /root/qemu-fixes
for c in $QEMU_FIXES; do
    git -C /root/qemu-fixes fetch -q --depth=2 https://gitlab.com/qemu-project/qemu.git "$c"
    git -C /root/qemu-fixes format-patch -1 --stdout --no-signature "$c" \
        > "debian/patches/extra/aisi-$c.patch"
    echo "extra/aisi-$c.patch" >> debian/patches/series
done
rm -rf /root/qemu-fixes
# 5bdc12fed592's context has master's ahci_reset_port(..., IDEResetKind kind); 11.1.3 lacks the argument
sed -i 's/^ static void ahci_reset_port(AHCIState \*s, int port, IDEResetKind kind)$/ static void ahci_reset_port(AHCIState *s, int port)/' \
    debian/patches/extra/aisi-5bdc12fed592a1673f64ca1e8243046632f83a26.patch

mv debian/changelog debian/changelog.orig
{
    echo "pve-qemu-kvm ($PATCHED_VERSION) trixie; urgency=high"
    echo
    echo "  * backport upstream qemu commits:"
    for c in $QEMU_FIXES; do echo "    $c"; done
    echo
    echo " -- AISI <coretech@dsit.gov.uk>  $(date -R)"
    echo
    cat debian/changelog.orig
} > debian/changelog
rm debian/changelog.orig

mk-build-deps -ir -t 'apt-get -o DPkg::Lock::Timeout=600 -y --no-install-recommends' debian/control
make deb

dpkg -i "pve-qemu-kvm_${PATCHED_VERSION}_amd64.deb"
apt-mark hold pve-qemu-kvm
[ "$(dpkg-query --showformat '${Version}' --show pve-qemu-kvm)" = "$PATCHED_VERSION" ]

apt-get -o DPkg::Lock::Timeout=600 -y purge pve-qemu-kvm-build-deps
apt-get -o DPkg::Lock::Timeout=600 -y autoremove
cd /
rm -rf "$BUILD_DIR"
echo "pve-qemu-kvm patched to $(dpkg-query --showformat '${Version}' --show pve-qemu-kvm)"
PVE_QEMU_PATCH
bash /root/patch-pve-qemu.sh
rm -f /root/patch-pve-qemu.sh

# Fix IPAM bug, see https://forum.proxmox.com/threads/ipam-reserving-dhcp-leases-via-mac-addresses.174704/
# and https://lists.proxmox.com/pipermail/pve-devel/2025-November/076472.html

cat << 'EOFPATCH' | patch /usr/share/perl5/PVE/Network/SDN/Subnets.pm
--- a/usr/share/perl5/PVE/Network/SDN/Subnets.pm
+++ b/usr/share/perl5/PVE/Network/SDN/Subnets.pm
@@ -235,6 +235,30 @@ sub add_next_free_ip {
     #verify dns zones before ipam
     verify_dns_zone($dnszone, $dns) if !$skipdns;
 
+    if ($mac && $ipamid) {
+        my ($zoneid) = split(/-/, $subnetid);
+        my ($existing_ip4, $existing_ip6) = PVE::Network::SDN::Ipams::get_ips_from_mac(
+            $mac, $zoneid, $zone,
+        );
+
+        my $is_ipv4 = Net::IP::ip_is_ipv4($subnet->{network});
+        my $existing_ip = $is_ipv4 ? $existing_ip4 : $existing_ip6;
+
+        if ($existing_ip) {
+            my $ip_obj = NetAddr::IP->new($existing_ip);
+            my $subnet_obj = NetAddr::IP->new($subnet->{cidr});
+
+            if ($subnet_obj->contains($ip_obj)) {
+                $ip = $existing_ip;
+
+                eval { PVE::Network::SDN::Ipams::add_cache_mac_ip($mac, $ip); };
+                warn $@ if $@;
+
+                goto DNS_SETUP;
+            }
+        }
+    }
+
     if ($ipamid) {
         my $ipam_cfg = PVE::Network::SDN::Ipams::config();
         my $plugin_config = $ipam_cfg->{ids}->{$ipamid};
@@ -267,6 +291,7 @@ sub add_next_free_ip {
         warn $@ if $@;
     }
 
+DNS_SETUP:
     eval {
         my $reversednszone = get_reversedns_zone($subnetid, $subnet, $reversedns, $ip);
 
EOFPATCH
# /usr/share/perl5/PVE/Network/SDN/Subnets.pm is managed by libpve-network-perl, so we must prevent an upgrade undoing the patch
apt-mark hold libpve-network-perl

STAMP=/usr/local/bin/inspect-proxmox-stamp-contract.sh
cat > "$STAMP" << 'STAMP_CONTRACT'
#!/bin/bash
set -euo pipefail
C=aisi7
F=/usr/share/perl5/PVE/pvecfg.pm
before=$(md5sum < "$F")
sed -i -E "s/\.aisi[0-9]+//g
           s/('version' => '[0-9.]+)'/\1.$C'/
           s|(return '[0-9.]+)/|\1.$C/|" "$F"
grep -q "'version' => '[0-9.]*\.$C'," "$F" || { echo "ERROR: $F not stamped $C" >&2; exit 1; }
[ "$(md5sum < "$F")" = "$before" ] || systemctl try-reload-or-restart pvedaemon pveproxy
STAMP_CONTRACT
chmod +x "$STAMP"
echo "DPkg::Post-Invoke { \"$STAMP || true\"; };" > /etc/apt/apt.conf.d/80inspect-proxmox-contract
"$STAMP"

# Host isolation - see README
# Delete our own rules (matched by comment) then recreate, so the rule set
# converges regardless of prior state.
# NOTE: keep these rules in sync with the fixup-firewall service in
# scripts/ec2/userdata.sh.
NIC=$(ip route show default | awk '{print $5}' | head -1)
[ -z "$NIC" ] && { echo "ERROR: no default route; cannot isolate host" >&2; exit 1; }
C="inspect-proxmox-sandbox: host-isolation"
pvesh get /nodes/proxmox/firewall/rules --output-format json \
    | jq -r --arg c "$C" 'map(select(.comment == $c)) | sort_by(.pos) | reverse | .[].pos' \
    | while read -r pos; do pvesh delete /nodes/proxmox/firewall/rules/"$pos"; done
pvesh create /nodes/proxmox/firewall/rules --type in --action ACCEPT --proto tcp --dport 8006 --iface "$NIC" --enable 1 --comment "$C"
pvesh create /nodes/proxmox/firewall/rules --type in --action ACCEPT --proto tcp --dport 22 --iface "$NIC" --enable 1 --comment "$C"
pvesh create /nodes/proxmox/firewall/rules --type in --action ACCEPT --proto udp --dport 53 --enable 1 --comment "$C"
pvesh create /nodes/proxmox/firewall/rules --type in --action ACCEPT --proto tcp --dport 53 --enable 1 --comment "$C"
pvesh create /nodes/proxmox/firewall/rules --type in --action ACCEPT --proto udp --dport 67 --enable 1 --comment "$C"
pvesh set /nodes/proxmox/firewall/options --enable 1
pvesh set /cluster/firewall/options --enable 1

# Apply to future guest interfaces; leave the running management NIC unchanged.
cat > /etc/sysctl.d/99-inspect-proxmox-disable-ipv6.conf << 'SYSCTL_V6'
net.ipv6.conf.default.disable_ipv6 = 1
SYSCTL_V6

# Reapply on each boot: kernel firewall rules do not survive powering off and
# cloning the template into fresh hosts.
mkdir -p /etc/inspect-proxmox
cat > /etc/inspect-proxmox/host-local.rules << 'HOST_LOCAL_RULES'
-A INSP-SANDBOX-HOST-LOCAL -p udp --sport 68 --dport 67 -j RETURN
-A INSP-SANDBOX-HOST-LOCAL -p udp --dport 53 -m addrtype --dst-type LOCAL -j RETURN
-A INSP-SANDBOX-HOST-LOCAL -p tcp --dport 53 -m addrtype --dst-type LOCAL -j RETURN
-A INSP-SANDBOX-HOST-LOCAL -p icmp --icmp-type echo-request -m addrtype --dst-type LOCAL -j RETURN
-A INSP-SANDBOX-HOST-LOCAL -m addrtype --dst-type LOCAL -j DROP
-A INSP-SANDBOX-HOST-LOCAL -j RETURN
HOST_LOCAL_RULES

cat > /usr/local/bin/inspect-proxmox-block-cloud-metadata.sh << 'BLOCK_METADATA'
#!/bin/bash
set -euo pipefail

CHAIN=INSP-SANDBOX-HOST-LOCAL
C=isp
MGMT=$(ip -4 route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") print $(i + 1)}' | sort -u)
[ -n "$MGMT" ] || exit 1
for NIC in $MGMT; do
    [ ! -d "/sys/class/net/$NIC/brif" ] || ls "/sys/class/net/$NIC"/brif/*/../device >/dev/null 2>&1 || exit 1
done
JUMPS=$(iptables -w -t raw -S PREROUTING |
    sed -n "s/^-A PREROUTING -m comment --comment $C -j $CHAIN$/-D PREROUTING -m comment --comment $C -j $CHAIN/p")
{
    cat <<RULES
*raw
:$CHAIN - [0:0]
-F $CHAIN
-A $CHAIN -i lo -j RETURN
RULES
    for NIC in $MGMT; do
        if [ -d "/sys/class/net/$NIC/brif" ]; then
            for MEMBER in "/sys/class/net/$NIC"/brif/*; do
                [ -e "/sys/class/net/${MEMBER##*/}/device" ] || continue
                echo "-A $CHAIN -m physdev --physdev-in ${MEMBER##*/} -j RETURN"
            done
        else
            echo "-A $CHAIN -i $NIC -j RETURN"
        fi
    done
    cat /etc/inspect-proxmox/host-local.rules || exit 1
    echo "$JUMPS"
    echo "-I PREROUTING 1 -m comment --comment $C -j $CHAIN"
    echo COMMIT
} | iptables-restore -w --noflush

# Guest link-local and IPv6 forwarding are unsupported.
iptables -w -t raw -C PREROUTING -d 169.254.0.0/16 -j DROP 2>/dev/null \
    || iptables -w -t raw -I PREROUTING 2 -d 169.254.0.0/16 -j DROP
iptables -w -C FORWARD -s 169.254.0.0/16 -j DROP 2>/dev/null \
    || iptables -w -I FORWARD 1 -s 169.254.0.0/16 -j DROP

if command -v ip6tables >/dev/null; then
    ip6tables -w -C FORWARD -j DROP 2>/dev/null \
        || ip6tables -w -A FORWARD -j DROP
fi
BLOCK_METADATA
chmod +x /usr/local/bin/inspect-proxmox-block-cloud-metadata.sh

cat > /etc/systemd/system/inspect-proxmox-block-cloud-metadata.service << 'BLOCK_METADATA_UNIT'
[Unit]
Description=Confine sandbox guests
After=network-online.target pve-firewall.service proxmox-firewall.service
Wants=network-online.target
Before=pvedaemon.service pveproxy.service pve-guests.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/inspect-proxmox-block-cloud-metadata.sh
ExecReload=/usr/local/bin/inspect-proxmox-block-cloud-metadata.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RequiredBy=pvedaemon.service pveproxy.service pve-guests.service
BLOCK_METADATA_UNIT

# NOTE: keep in sync with scripts/ec2/userdata.sh.
cat > /usr/local/bin/inspect-proxmox-egress-lockdown.sh << 'EGRESS_LOCKDOWN'
#!/bin/bash
set -euo pipefail

MARKER=/etc/inspect-proxmox-egress-lockdown
COMMENT=inspect-proxmox-egress-lockdown
RUN_ID="$$.$(date +%s)"

RESOLV=/run/dnsmasq/resolv.conf
RESOLV_BACKUP=/run/dnsmasq/resolv.conf.inspect-egress-backup

reload_dnsmasq() {
    pkill -HUP dnsmasq 2>/dev/null || true
}

gc_stale_rules() {
    for table in mangle filter; do
        iptables-save -t "$table" | { grep -F -- "$COMMENT" || true; } | while read -r rule; do
            case "$rule" in
                *"$COMMENT $RUN_ID"*) continue ;;
            esac
            echo "${rule#-A }" | xargs iptables -w -t "$table" -D || true
        done
    done
}

blank_resolv() {
    mkdir -p /run/dnsmasq
    if [ -f "$RESOLV" ] && [ ! -f "$RESOLV_BACKUP" ] && ! grep -q "$COMMENT" "$RESOLV"; then
        cp -a "$RESOLV" "$RESOLV_BACKUP"
    fi
    printf '# %s: upstream DNS recursion disabled while marker present\n' "$COMMENT" > "$RESOLV"
    reload_dnsmasq
}

if [ -f "$MARKER" ]; then
    iptables -w -t filter -I INPUT 1 ! -i lo -p udp --dport 53 -m comment --comment "$COMMENT $RUN_ID" -j REJECT
    iptables -w -t filter -I INPUT 1 ! -i lo -p tcp --dport 53 -m comment --comment "$COMMENT $RUN_ID" -j REJECT --reject-with tcp-reset
    MGMT_NICS=$(ip route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") print $(i + 1)}' | sort -u)
    if [ -z "$MGMT_NICS" ]; then
        iptables -w -t mangle -I FORWARD 1 -m comment --comment "$COMMENT $RUN_ID" -j DROP
        gc_stale_rules
        blank_resolv
        echo "ERROR: no default-route NIC found; blanket FORWARD drop applied, failing unit" >&2
        exit 1
    fi
    for NIC in $MGMT_NICS; do
        iptables -w -t mangle -I FORWARD 1 -o "$NIC" -m comment --comment "$COMMENT $RUN_ID" -j DROP
        iptables -w -t mangle -I FORWARD 1 -i "$NIC" -m comment --comment "$COMMENT $RUN_ID" -j DROP
        iptables -w -t mangle -I OUTPUT 1 -o "$NIC" -m owner --uid-owner dnsmasq -m comment --comment "$COMMENT $RUN_ID" -j DROP
    done
    gc_stale_rules
    blank_resolv
else
    gc_stale_rules
    if [ -f "$RESOLV_BACKUP" ]; then
        mv -f "$RESOLV_BACKUP" "$RESOLV"
        reload_dnsmasq
    elif [ -f "$RESOLV" ] && grep -q "$COMMENT" "$RESOLV"; then
        rm -f "$RESOLV"
        reload_dnsmasq
    fi
fi
EGRESS_LOCKDOWN
chmod +x /usr/local/bin/inspect-proxmox-egress-lockdown.sh

cat > /etc/systemd/system/inspect-proxmox-egress-lockdown.service << 'EGRESS_LOCKDOWN_UNIT'
[Unit]
Description=Optional egress lockdown for sandbox guests (gated on /etc/inspect-proxmox-egress-lockdown)
After=network-online.target pve-firewall.service proxmox-firewall.service
Wants=network-online.target
OnFailure=inspect-proxmox-egress-lockdown-halt.service
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart=/usr/local/bin/inspect-proxmox-egress-lockdown.sh
SuccessExitStatus=SIGTERM

[Install]
WantedBy=multi-user.target
EGRESS_LOCKDOWN_UNIT

cat > /etc/systemd/system/inspect-proxmox-egress-lockdown.timer << 'EGRESS_LOCKDOWN_TIMER'
[Unit]
Description=Reassert egress lockdown every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=15s

[Install]
WantedBy=timers.target
EGRESS_LOCKDOWN_TIMER

cat > /etc/systemd/system/inspect-proxmox-egress-lockdown-halt.service << 'EGRESS_LOCKDOWN_HALT_UNIT'
[Unit]
Description=Stop the Proxmox API because egress lockdown failed (fail deadly)

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'echo "egress lockdown failed: stopping and masking pveproxy/pvedaemon; see journalctl -u inspect-proxmox-egress-lockdown.service" >&2; systemctl mask --runtime pveproxy.service pvedaemon.service; systemctl stop pveproxy.service pvedaemon.service'
EGRESS_LOCKDOWN_HALT_UNIT

# NOTE: the regeneration matches the fixup-certs service in scripts/ec2/userdata.sh.
cat > /usr/local/bin/inspect-proxmox-regenerate-host-secrets.sh << 'FIXUP_CERTS'
#!/bin/bash
set -euo pipefail
# Regenerate the ticket-signing key, CSRF secret, cluster CA and root's SSH key so
# clones of the template don't share them. virt-clone gives each clone its own DMI UUID.
CURRENT_ID=$(cat /sys/devices/virtual/dmi/id/product_uuid)
SAVED_ID=$(cat /root/.last-certs-instance-id 2>/dev/null || true)
[ "$CURRENT_ID" != "$SAVED_ID" ] || exit 0
BEFORE=$(sha256sum /etc/pve/authkey.pub 2>/dev/null | cut -d' ' -f1 || true)
# Delete authkey.pub.old too: backdated tickets signed with it are accepted for 2h.
rm -f /etc/pve/priv/authkey.key /etc/pve/authkey.pub /etc/pve/authkey.pub.old \
      /etc/pve/pve-www.key \
      /etc/pve/priv/pve-root-ca.key /etc/pve/pve-root-ca.pem /etc/pve/pve-root-ca.srl \
      /etc/pve/local/pve-ssl.key /etc/pve/local/pve-ssl.pem \
      /root/.ssh/id_rsa /root/.ssh/id_rsa.pub
# updatecerts keeps every key already authorized, so drop them before it adds the new one.
: > /etc/pve/priv/authorized_keys
pvecm updatecerts --force
AFTER=$(sha256sum /etc/pve/authkey.pub 2>/dev/null | cut -d' ' -f1 || true)
# updatecerts can exit 0 without regenerating, so verify the keys changed.
if [ -z "$AFTER" ] || [ "$AFTER" = "$BEFORE" ] || [ -e /etc/pve/authkey.pub.old ] \
   || [ ! -s /root/.ssh/id_rsa.pub ]; then
    echo "ERROR: signing key or root SSH key was not regenerated" >&2
    exit 1
fi
echo "$CURRENT_ID" > /root/.last-certs-instance-id
FIXUP_CERTS
chmod +x /usr/local/bin/inspect-proxmox-regenerate-host-secrets.sh

cat > /etc/systemd/system/inspect-proxmox-regenerate-host-secrets.service << 'FIXUP_CERTS_UNIT'
[Unit]
Description=Regenerate Proxmox per-host secrets on a new clone of the template
After=pve-cluster.service
# Before pvestatd too: else it stores the template's key as authkey.pub.old. Before ssh:
# else the template's authorized root key can log in.
Before=pvestatd.service pvedaemon.service pveproxy.service ssh.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/inspect-proxmox-regenerate-host-secrets.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RequiredBy=pveproxy.service
FIXUP_CERTS_UNIT

systemctl daemon-reload
systemctl enable inspect-proxmox-regenerate-host-secrets.service
systemctl enable inspect-proxmox-block-cloud-metadata.service
systemctl enable inspect-proxmox-egress-lockdown.service
systemctl enable inspect-proxmox-egress-lockdown.timer

set -o pipefail
pveum user list --output-format json | jq -r '.[].userid' |
while IFS= read -r userid; do
    pveum user token list "$userid" --output-format json | jq -r '.[].tokenid' |
    while IFS= read -r tokenid; do
        pveum user token remove "$userid" "$tokenid"
    done
done

touch /var/local/inspect-proxmox-on-first-boot.done

# shut down to signal to virt-install that installation is complete
# in theory this isn't necessary because of 'reboot-mode = "power-off"' but that doesn't seem to work.
poweroff
EOFONFIRSTBOOT

# Pre-pull base image from a pull-through cache if configured, e.g.:
# DEBIAN_BASE_IMAGE=123456789.dkr.ecr.eu-west-2.amazonaws.com/docker-hub/library/debian:bookworm-slim
if [ -n "${DEBIAN_BASE_IMAGE:-}" ]; then
    docker pull "$DEBIAN_BASE_IMAGE"
    docker tag "$DEBIAN_BASE_IMAGE" debian:bookworm-slim
fi

cat << 'EOFDOCKER' > Dockerfile
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y \
     gnupg \
     wget \
     xorriso \
     && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /iso

RUN wget -q -O /iso/proxmox.iso https://enterprise.proxmox.com/iso/proxmox-ve_9.1-1.iso

# Confusingly, although Proxmox 9 is based on trixie (Debian 13), this Docker build
# must continue to use bookworm (Debian 12) because there are not yet any trixie proxmox packages.
RUN echo "deb http://download.proxmox.com/debian/pve/ bookworm pve-no-subscription" > /etc/apt/sources.list.d/pve.list
RUN wget -O- http://download.proxmox.com/debian/proxmox-release-bookworm.gpg | apt-key add -

RUN apt-get update && apt-get install -y \
     proxmox-auto-install-assistant \
     && rm -rf /var/lib/apt/lists/*

COPY answers.toml /iso/answers.toml
COPY on-first-boot.sh /iso/on-first-boot.sh

RUN cd /iso && proxmox-auto-install-assistant prepare-iso /iso/proxmox.iso --fetch-from iso --answer-file /iso/answers.toml --on-first-boot /iso/on-first-boot.sh
# Set volume to access the ISO
VOLUME /output

# Default command to copy the ISO to the output volume
CMD ["cp", "/iso/proxmox-auto-from-iso.iso", "/output/"]
EOFDOCKER

docker build -t proxmox-auto-install .
docker run --rm -v $(pwd):/output proxmox-auto-install
sudo cp -v proxmox-auto-from-iso.iso /var/lib/libvirt/images


# Previously there were loads of problems with permissions here when attempting to use the ubuntu user.
# Something to do with running in cloud-init; it worked fine when logged in with ubuntu in a normal termainl.
# I gave up and just used sudo.
# Disk size is hard-coded, but because check disk_size=off is used, it will not take up the full amount at the start.
cat << 'EOFVIRTINST' > virt-inst-proxmox.sh
source ./capacity.sh

virt-install --name proxmox-auto \
    --memory $VM_MEM_MB \
    --vcpus $VM_CPUS \
    --disk size=2000 \
    --cdrom '/var/lib/libvirt/images/proxmox-auto-from-iso.iso' \
    --os-variant debian12 \
    --network none \
    --graphics none \
    --console pty,target_type=serial \
    --boot uefi \
    --cpu host-passthrough \
    --qemu-commandline='-device virtio-net,netdev=user.0,addr=8 -netdev user,id=user.0,hostfwd=tcp::10000-:8006' \
    --check disk_size=off
EDITOR="sed -i '/<disk type=.*device=.cdrom/,/<\/disk>/d'" virsh edit proxmox-auto
touch virt-inst-proxmox.complete
chmod go+r virt-inst-proxmox.complete
EOFVIRTINST

chmod +x virt-inst-proxmox.sh
sudo tmux new-session -d -s virt-inst-proxmox -x 80 -y 10 "./virt-inst-proxmox.sh 2>&1 | tee virt-inst-proxmox.log"

yes | watch --errexit --exec sudo tmux capture-pane -pt virt-inst-proxmox:0.0 || true

if [ -f virt-inst-proxmox.complete ];
then
    echo 'Script complete. Run ./vend.sh 1 to create a fresh clone of the Proxmox VM.'
else
    echo 'Error building proxmox-auto. Check virt-inst-proxmox.log'
fi
