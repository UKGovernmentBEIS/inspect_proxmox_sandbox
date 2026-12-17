#!/bin/bash
# Installs SSM agent on Debian 13 (not included by default), then installs Proxmox VE.
# Follows https://pve.proxmox.com/wiki/Install_Proxmox_VE_on_Debian_13_Trixie
# with workarounds for non-interactive EC2 environments.
#
# NOTE: This script shares setup logic with scripts/virtualized_proxmox/build_proxmox_auto.
# If you change shared logic here, update that file too and vice versa.
set -euxo pipefail
exec > >(while IFS= read -r line; do echo "$(date '+%H:%M:%S') $line"; done | tee /root/install-proxmox.log) 2>&1

apt-get update -y
apt-get install -y wget curl
cat > /usr/local/bin/call-ec2-hypervisor << 'CALL_EC2_HYPERVISOR'
#!/bin/bash
set -euo pipefail
TOKEN=$(curl -sf -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" \
    http://169.254.169.254/latest/api/token)
curl -sf -H "X-aws-ec2-metadata-token: $TOKEN" \
    "http://169.254.169.254/$1"
CALL_EC2_HYPERVISOR
chmod 755 /usr/local/bin/call-ec2-hypervisor

# Pull from the in-region bucket so the build doesn't pay cross-region S3 egress.
REGION=$(/usr/local/bin/call-ec2-hypervisor latest/meta-data/placement/region)
wget -q "https://s3.${REGION}.amazonaws.com/amazon-ssm-${REGION}/latest/debian_amd64/amazon-ssm-agent.deb" \
    -O /tmp/amazon-ssm-agent.deb
dpkg -i /tmp/amazon-ssm-agent.deb
systemctl enable amazon-ssm-agent
systemctl start amazon-ssm-agent

# Rebooting mid SSM Distributor install wedges dpkg or leaves the agent's record of it wrong (#189)
cat > /usr/local/sbin/wait-ssm-idle << 'WAITSSM'
#!/bin/bash
quiet=0
for _ in $(seq 120); do
    busy=$(grep -L '"DocumentType": "StartSession"' /var/lib/amazon/ssm/i-*/document/state/{pending,current}/* 2>/dev/null)
    if [ -n "$busy" ]; then quiet=0; else quiet=$((quiet + 1)); fi
    [ "$quiet" -ge 12 ] && exit 0
    sleep 5
done
echo "SSM still busy after 10 min: $busy"
WAITSSM
# A false Installed from a cut-short install survives the reset below, so check dpkg too
cat > /usr/local/sbin/check-ssm-packages << 'CHKSSM'
#!/bin/bash
rc=0
for f in /var/lib/amazon/ssm/packages/*/installstate; do
    [ -e "$f" ] || continue
    p=$(basename "${f%/*}")
    grep -qE '"state":8[,}]' "$f" || { echo "$p not Installed: $(cat "$f")"; rc=1; continue; }
    case $p in
        AmazonInspector2-InspectorSsmPluginLinux) d=inspectorssmplugin ;;
        AmazonGuardDuty-RuntimeMonitoringSsmPlugin) d=amazon-guardduty-agent ;;
        *) continue ;;
    esac
    [ "$(dpkg-query -W -f '${Status}' $d 2>/dev/null)" = "install ok installed" ] ||
        { echo "$p recorded Installed, but dpkg lacks $d"; rc=1; }
done
exit $rc
CHKSSM
# First boot as a new instance: drop inherited SSM state and packages not Installed (8).
# Instance-id from DMI, not IMDS or cloud-init, as the password fixup.
cat > /usr/local/sbin/ssm-reset-inherited << 'SSMRESET'
#!/bin/bash
set -euo pipefail
iid=$(cat /sys/devices/virtual/dmi/id/board_asset_tag)
[[ "$iid" == i-* ]] || { echo "no EC2 instance-id in DMI board_asset_tag (got '$iid')" >&2; exit 1; }
[ "$iid" != "$(cat /root/.last-ssm-instance-id 2>/dev/null || true)" ] || exit 0
cd /var/lib/amazon/ssm
shopt -s nullglob
for d in i-*; do [ "$d" = "$iid" ] || rm -rf "$d"; done
for f in packages/*/installstate; do grep -qE '"state":8[,}]' "$f" || rm -rf "${f%/*}"; done
echo "$iid" > /root/.last-ssm-instance-id
SSMRESET
chmod 755 /usr/local/sbin/wait-ssm-idle /usr/local/sbin/check-ssm-packages /usr/local/sbin/ssm-reset-inherited
cat > /etc/systemd/system/ssm-reset-inherited.service << 'SSMRESET_UNIT'
[Unit]
Description=Drop SSM agent state inherited from the AMI's build host
Before=amazon-ssm-agent.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/ssm-reset-inherited
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
SSMRESET_UNIT
systemctl enable ssm-reset-inherited.service
# So the build host's own reboots don't reset it
cat /sys/devices/virtual/dmi/id/board_asset_tag > /root/.last-ssm-instance-id

cat > /usr/local/bin/eic_authorized_keys << 'EICSCRIPT'
#!/bin/bash
exec /usr/local/bin/call-ec2-hypervisor "latest/meta-data/managed-ssh-keys/active-keys/${1}/"
EICSCRIPT
chmod 755 /usr/local/bin/eic_authorized_keys
cat >> /etc/ssh/sshd_config << 'SSHDCONF'
AuthorizedKeysCommand /usr/local/bin/eic_authorized_keys %u
AuthorizedKeysCommandUser nobody
SSHDCONF
systemctl restart ssh

PRIVATE_IP=$(hostname -I | awk '{print $1}')

hostnamectl set-hostname proxmox
echo "$PRIVATE_IP proxmox.localdomain proxmox" >> /etc/hosts

wget -q https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg \
    -O /usr/share/keyrings/proxmox-archive-keyring.gpg
echo "136673be77aba35dcce385b28737689ad64fd785a797e57897589aed08db6e45  /usr/share/keyrings/proxmox-archive-keyring.gpg" \
    | sha256sum -c

cat > /etc/apt/sources.list.d/pve-install-repo.sources << 'EOF'
Types: deb
URIs: http://download.proxmox.com/debian/pve
Suites: trixie
Components: pve-no-subscription
Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg
EOF

apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get full-upgrade -y

# Preseed grub-pc install device to avoid interactive prompt on NVMe-based EC2 instances
echo "grub-pc grub-pc/install_devices string /dev/nvme0n1" | debconf-set-selections
DEBIAN_FRONTEND=noninteractive apt-get install -y proxmox-default-kernel

/usr/local/sbin/wait-ssm-idle

cat > /etc/systemd/system/proxmox-install-stage2.service << 'UNIT'
[Unit]
Description=Proxmox VE install stage 2 (post-kernel-reboot)
After=network-online.target
Wants=network-online.target
ConditionPathExists=/root/proxmox-install-stage2.sh

[Service]
Type=oneshot
ExecStart=/bin/bash /root/proxmox-install-stage2.sh
ExecStartPost=/bin/rm -f /etc/systemd/system/proxmox-install-stage2.service
RemainAfterExit=yes
StandardOutput=append:/root/install-proxmox.log
StandardError=append:/root/install-proxmox.log

[Install]
WantedBy=multi-user.target
UNIT

cat > /root/proxmox-install-stage2.sh << 'STAGE2'
#!/bin/bash
set -euxo pipefail

echo "postfix postfix/main_mailer_type select Local only" | debconf-set-selections
echo "postfix postfix/mailname string proxmox.localdomain" | debconf-set-selections
DEBIAN_FRONTEND=noninteractive apt-get install -y proxmox-ve postfix open-iscsi chrony

rm -vf /etc/apt/sources.list.d/{pve-enterprise,ceph}.sources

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

DEBIAN_FRONTEND=noninteractive apt-get remove -y linux-image-amd64 'linux-image-6.12*' os-prober
update-grub

# dnsmasq: needed for SDN DHCP/IPAM; disable the system service (PVE manages per-zone instances)
DEBIAN_FRONTEND=noninteractive apt-get install -y dnsmasq patch jq
systemctl disable --now dnsmasq
# frr: needed for SDN routing (EVPN/OSPF zones); installed with proxmox-ve but not enabled.
# Not needed for simple zones (the default), only for EVPN/OSPF.
# systemctl enable frr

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

# PVE launches per-zone dnsmasq with -r /run/dnsmasq/resolv.conf for upstream DNS.
# On EC2 that file doesn't exist, so dnsmasq can't forward queries and VMs have
# no working DNS. Point it at the VPC resolver (second IP in the VPC CIDR).
cat > /etc/tmpfiles.d/dnsmasq-resolv.conf <<'EOF'
d /run/dnsmasq 0755 root root -
f /run/dnsmasq/resolv.conf 0644 root root - nameserver 169.254.169.253
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/dnsmasq-resolv.conf

# VMs can't use IPs directly on the VPC subnet (EC2 only routes traffic to
# IPs assigned to ENIs), so we give VMs a private 10.10.10.0/24 network and
# NAT their traffic through the host's single NIC.
pvesh create /nodes/proxmox/network \
    --iface vmbr0 --type bridge \
    --autostart 1 \
    --cidr 10.10.10.1/24
grep -qxF 'source /etc/network/interfaces.d/*' /etc/network/interfaces.new \
    || sed -i '1s|^|source /etc/network/interfaces.d/*\n\n|' /etc/network/interfaces.new

# NAT/FORWARD rules are applied at boot by proxmox-ami-fixup-nat.service below.
echo 'net.ipv4.ip_forward = 1' > /etc/sysctl.d/99-vm-nat.conf
sysctl -w net.ipv4.ip_forward=1

pvesm set local --content images,rootdir,vztmpl,backup,iso,snippets,import

# When an AMI is launched with a new IP, EC2 changes the hostname to ip-x-x-x-x,
# breaking Proxmox node identity, SSL certs, and pveproxy. These services fix
# that on every boot. The password fixup additionally detects fresh launches
# (by EC2 instance-id) and regenerates the root password so credentials don't
# leak across instances launched from the same AMI.
NODE_NAME="proxmox"

cat > /usr/local/bin/proxmox-ami-fixup-hostname.sh << 'FIXUP_HOSTNAME'
#!/bin/bash
set -euo pipefail
PRIVATE_IP=$(hostname -I | awk '{print $1}')
hostnamectl set-hostname proxmox
sed -i "/proxmox/d" /etc/hosts
echo "$PRIVATE_IP proxmox.localdomain proxmox" >> /etc/hosts
FIXUP_HOSTNAME
chmod +x /usr/local/bin/proxmox-ami-fixup-hostname.sh

cat > /etc/systemd/system/proxmox-ami-fixup-hostname.service << 'FIXUP_HOSTNAME_UNIT'
[Unit]
Description=Fix hostname and /etc/hosts for AMI-launched Proxmox
Before=pve-cluster.service
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/proxmox-ami-fixup-hostname.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
FIXUP_HOSTNAME_UNIT

cat > /usr/local/bin/proxmox-ami-fixup-certs.sh << 'FIXUP_CERTS'
#!/bin/bash
set -euo pipefail
# Regenerate the ticket-signing key, CSRF secret, cluster CA and root's SSH key so
# hosts from one AMI don't share them. New-instance detection and fail-closed as the
# password fixup.
CURRENT_ID=$(cat /sys/devices/virtual/dmi/id/board_asset_tag)
SAVED_ID=$(cat /root/.last-certs-instance-id 2>/dev/null || true)
if [ "$CURRENT_ID" != "$SAVED_ID" ]; then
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
else
    pvecm updatecerts --force
fi
FIXUP_CERTS
chmod +x /usr/local/bin/proxmox-ami-fixup-certs.sh

cat > /etc/systemd/system/proxmox-ami-fixup-certs.service << 'FIXUP_CERTS_UNIT'
[Unit]
Description=Regenerate Proxmox SSL certs and per-host secrets on a new instance
After=pve-cluster.service
# Before pvestatd too: else it stores the AMI's key as authkey.pub.old. Before ssh:
# else the AMI's authorized root key can log in.
Before=pvestatd.service pvedaemon.service pveproxy.service ssh.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/proxmox-ami-fixup-certs.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RequiredBy=pveproxy.service
FIXUP_CERTS_UNIT

# Keyed on the EC2 instance-id, so every launch from an AMI gets its own password rather
# than sharing the one set during the build run.
# From DMI, not IMDS, which may be disabled
cat > /usr/local/bin/proxmox-ami-fixup-password.sh << 'FIXUP_PASSWORD'
#!/bin/bash
set -euo pipefail
# Fail closed: a host that can't regenerate its password must not keep the AMI's
trap '[ $? -eq 0 ] || { rm -f /root/root-password /root/.last-instance-id; passwd -l root; }' EXIT
CURRENT_ID=$(cat /sys/devices/virtual/dmi/id/board_asset_tag)
if [[ "$CURRENT_ID" != i-* ]]; then
    echo "ERROR: no EC2 instance-id in DMI board_asset_tag (got '$CURRENT_ID'); not a Nitro instance?" >&2
    exit 1
fi
SAVED_ID=$(cat /root/.last-instance-id 2>/dev/null || true)
if [ "$CURRENT_ID" = "$SAVED_ID" ] && [ -s /root/root-password ]; then
    exit 0
fi
( umask 077
  PASSWORD=$(openssl rand -base64 18)
  echo "root:$PASSWORD" | chpasswd
  echo "$PASSWORD" > /root/root-password
  echo "$CURRENT_ID" > /root/.last-instance-id
)
FIXUP_PASSWORD
chmod +x /usr/local/bin/proxmox-ami-fixup-password.sh

cat > /etc/systemd/system/proxmox-ami-fixup-password.service << 'FIXUP_PASSWORD_UNIT'
[Unit]
Description=Regenerate root password when EC2 instance-id changes
# Clients read /root/root-password over SSM as soon as the agent is up
Before=pveproxy.service amazon-ssm-agent.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/proxmox-ami-fixup-password.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RequiredBy=pveproxy.service
FIXUP_PASSWORD_UNIT

cat > /usr/local/bin/proxmox-ami-fixup-nat.sh << 'FIXUP_NAT'
#!/bin/bash
set -euo pipefail
MGMT_NIC=$(ip route show default | awk '{print $5}' | head -1)
if [ -z "$MGMT_NIC" ]; then
    echo "ERROR: could not determine management NIC from default route" >&2
    exit 1
fi
iptables -w -t nat -C POSTROUTING -s 10.10.10.0/24 -o "$MGMT_NIC" -j MASQUERADE 2>/dev/null \
    || iptables -w -t nat -A POSTROUTING -s 10.10.10.0/24 -o "$MGMT_NIC" -j MASQUERADE
iptables -w -C FORWARD -i vmbr0 -o "$MGMT_NIC" -j ACCEPT 2>/dev/null \
    || iptables -w -A FORWARD -i vmbr0 -o "$MGMT_NIC" -j ACCEPT
iptables -w -C FORWARD -i "$MGMT_NIC" -o vmbr0 -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null \
    || iptables -w -A FORWARD -i "$MGMT_NIC" -o vmbr0 -m state --state RELATED,ESTABLISHED -j ACCEPT
FIXUP_NAT
chmod +x /usr/local/bin/proxmox-ami-fixup-nat.sh

cat > /etc/systemd/system/proxmox-ami-fixup-nat.service << 'FIXUP_NAT_UNIT'
[Unit]
Description=Apply NAT/FORWARD iptables rules with current management NIC
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/proxmox-ami-fixup-nat.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
FIXUP_NAT_UNIT

# Apply to future guest interfaces; leave the running management NIC unchanged.
cat > /etc/sysctl.d/99-inspect-proxmox-disable-ipv6.conf << 'SYSCTL_V6'
net.ipv6.conf.default.disable_ipv6 = 1
SYSCTL_V6

# Keep in sync with the virtualized provisioner.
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
Before=proxmox-ami-fixup-nat.service pvedaemon.service pveproxy.service pve-guests.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/inspect-proxmox-block-cloud-metadata.sh
ExecReload=/usr/local/bin/inspect-proxmox-block-cloud-metadata.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
RequiredBy=pvedaemon.service pveproxy.service pve-guests.service
BLOCK_METADATA_UNIT

# NOTE: keep in sync with scripts/virtualized_proxmox/build_proxmox_auto.sh.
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

# Recreate node-scoped rules after hostname/NIC changes; see README.
# Keep in sync with the virtualized provisioner.
cat > /usr/local/bin/proxmox-ami-fixup-firewall.sh << 'FIXUP_FIREWALL'
#!/bin/bash
set -euo pipefail
NIC=$(ip route show default | awk '{print $5}' | head -1)
[ -z "$NIC" ] && { echo "ERROR: no default route; cannot isolate host" >&2; exit 1; }
NODE=$(hostname)
C="inspect-proxmox-sandbox: host-isolation"
# Delete any of our existing rules first, descending pos (deletes renumber).
pvesh get /nodes/$NODE/firewall/rules --output-format json \
    | jq -r --arg c "$C" 'map(select(.comment == $c)) | sort_by(.pos) | reverse | .[].pos' \
    | while read -r pos; do pvesh delete /nodes/$NODE/firewall/rules/"$pos"; done
pvesh create /nodes/$NODE/firewall/rules --type in --action ACCEPT --proto tcp --dport 8006 --iface "$NIC" --enable 1 --comment "$C"
pvesh create /nodes/$NODE/firewall/rules --type in --action ACCEPT --proto tcp --dport 22 --iface "$NIC" --enable 1 --comment "$C"
pvesh create /nodes/$NODE/firewall/rules --type in --action ACCEPT --proto udp --dport 53 --enable 1 --comment "$C"
pvesh create /nodes/$NODE/firewall/rules --type in --action ACCEPT --proto tcp --dport 53 --enable 1 --comment "$C"
pvesh create /nodes/$NODE/firewall/rules --type in --action ACCEPT --proto udp --dport 67 --enable 1 --comment "$C"
pvesh set /nodes/$NODE/firewall/options --enable 1
pvesh set /cluster/firewall/options --enable 1
FIXUP_FIREWALL
chmod +x /usr/local/bin/proxmox-ami-fixup-firewall.sh

cat > /etc/systemd/system/proxmox-ami-fixup-firewall.service << 'FIXUP_FIREWALL_UNIT'
[Unit]
Description=Enable Proxmox host firewall isolation with current management NIC
# After the hostname fixup so rules are created under the final node name, not
# the transient EC2 ip-x-x-x-x hostname.
After=proxmox-ami-fixup-hostname.service pve-cluster.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/proxmox-ami-fixup-firewall.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
FIXUP_FIREWALL_UNIT

# Without IMDS, cloud-init falls back to DHCPv4 and DHCPv6 on the NIC, and
# ifupdown blocks boot waiting for a DHCPv6 lease the VPC doesn't offer. So
# cloud-init stays out of networking, and the NIC is eth0 on every instance type.
echo 'GRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX net.ifnames=0"' > /etc/default/grub.d/99-net-ifnames.cfg
update-grub
echo 'network: {config: disabled}' > /etc/cloud/cloud.cfg.d/99-disable-network-config.cfg
# The Ec2 datasource enables cloud-init's hotplug hook, which ignores
# config: disabled and rewrites 50-cloud-init when an ENI is attached.
echo 'updates: {network: {when: [boot-new-instance]}}' > /etc/cloud/cloud.cfg.d/99-disable-network-hotplug.cfg
rm -f /etc/udev/rules.d/90-cloud-init-hook-hotplug.rules
rm -f /etc/netplan/50-cloud-init.yaml
# With no netplan config, networkd manages no links and this times out after 120s
systemctl disable systemd-networkd-wait-online.service
printf 'auto eth0\niface eth0 inet dhcp\n' > /etc/network/interfaces.d/50-cloud-init

systemctl daemon-reload
systemctl enable proxmox-ami-fixup-hostname.service
systemctl enable proxmox-ami-fixup-certs.service
systemctl enable proxmox-ami-fixup-nat.service
systemctl enable proxmox-ami-fixup-password.service
systemctl enable proxmox-ami-fixup-firewall.service
systemctl enable inspect-proxmox-block-cloud-metadata.service
systemctl enable inspect-proxmox-egress-lockdown.service
systemctl enable inspect-proxmox-egress-lockdown.timer

# pvestatd -> localhost CloudWatch agent -> CloudWatch OTLP, SigV4-signed with the instance
# role (403s harmlessly without cloudwatch:PutMetricData). The build only stages files; the
# agent is configured and started at first boot, so the endpoint is never tested here.
# cumulativetodelta is required: PVE emits cumulative sums without StartTimeUnixNano.
# The instance Name comes from IMDS via OTEL_RESOURCE_ATTRIBUTES and resourcedetection's env
# detector (the launcher must enable InstanceMetadataTags). Do NOT use the ec2 detector's
# tags_from_imds: the agent's embedded collector rejects that key.
curl -fsSL "https://amazoncloudwatch-agent.s3.amazonaws.com/debian/amd64/latest/amazon-cloudwatch-agent.deb" \
    -o /tmp/cwagent.deb
dpkg -i /tmp/cwagent.deb

cat > /opt/aws/amazon-cloudwatch-agent/etc/otel-metrics.yaml << 'OTELYAML'
receivers:
  otlp/cwagent:
    protocols:
      http:
        endpoint: 127.0.0.1:4318
processors:
  resourcedetection/cwagent:
    # env reads ec2.tag.Name from OTEL_RESOURCE_ATTRIBUTES (set at boot from IMDS);
    # ec2 adds instance-id/region/AZ/type.
    detectors: [env, ec2]
    timeout: 5s
  # pvestatd emits ~1400 datapoints/cycle, past CloudWatch's 1000-per-request limit, mostly
  # per-VM-per-disk proxmox_vm_blockstat_*. Of those keep rd/wr operations + total_time_ns
  # per device (IOPS, and latency = Dtime/Dops); the [a-z]+[0-9]+ match deliberately excludes
  # failed_/invalid_ counters. pressureio* is io PSI. Everything else is dropped.
  filter/cwagent:
    error_mode: ignore
    metrics:
      metric:
        - 'not IsMatch(name, "^(proxmox_vm_(cpu|cpus|mem|maxmem|memhost|balloon|freemem|disk|maxdisk)|proxmox_vm_pressureio(full|some)|proxmox_vm_blockstat_[a-z]+[0-9]+_(rd|wr)_(operations|total_time_ns)_total|proxmox_node_(memory|cpustat|blockstat)_.+|proxmox_storage_(used|total|avail))$")'
  cumulativetodelta/cwagent: {}
  # Backstop for the 1000-datapoint limit if the guest count outgrows the filter.
  batch/cwagent:
    send_batch_size: 1000
    send_batch_max_size: 1000
exporters:
  otlphttp/cwagent:
    metrics_endpoint: "https://monitoring.${env:AWS_REGION}.amazonaws.com/v1/metrics"
    compression: gzip
    auth: { authenticator: sigv4auth/cwagent }
extensions:
  sigv4auth/cwagent: { service: monitoring, region: "${env:AWS_REGION}" }
service:
  extensions: [sigv4auth/cwagent]
  pipelines:
    metrics/cwagent:
      receivers: [otlp/cwagent]
      processors: [filter/cwagent, resourcedetection/cwagent, cumulativetodelta/cwagent, batch/cwagent]
      exporters: [otlphttp/cwagent]
OTELYAML
echo '{"agent":{}}' > /opt/aws/amazon-cloudwatch-agent/etc/cw-base.json

# pvestatd -> local collector. Write status.cfg directly: `pvesh create` connection-tests
# the endpoint, which isn't running at build time. Persists in pmxcfs (baked in).
printf 'opentelemetry: cloudwatch-otel\n\tserver 127.0.0.1\n\tport 4318\n\totel-protocol http\n\totel-path /v1/metrics\n\totel-compression gzip\n' >> /etc/pve/status.cfg

# Every boot, so ${env:AWS_REGION} and Name follow an AMI relaunch. fetch-config(base) +
# append-config is idempotent, so re-running doesn't duplicate the pipeline.
cat > /usr/local/bin/cloudwatch-otel-apply.sh << 'OTELAPPLY'
#!/bin/bash
set -euo pipefail
REGION=$(/usr/local/bin/call-ec2-hypervisor latest/meta-data/placement/region)
echo "AWS_REGION=${REGION}" > /etc/default/amazon-cloudwatch-agent-otel
# Absent Name tag -> no Name label; instance-id still identifies the box.
NAME=$(/usr/local/bin/call-ec2-hypervisor latest/meta-data/tags/instance/Name 2>/dev/null || true)
if [ -n "${NAME}" ]; then
    echo "OTEL_RESOURCE_ATTRIBUTES=ec2.tag.Name=${NAME}" >> /etc/default/amazon-cloudwatch-agent-otel
fi
export AWS_REGION="${REGION}"
ctl=/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
"$ctl" -a fetch-config -c file:/opt/aws/amazon-cloudwatch-agent/etc/cw-base.json
"$ctl" -a append-config -c file:/opt/aws/amazon-cloudwatch-agent/etc/otel-metrics.yaml -s
OTELAPPLY
chmod +x /usr/local/bin/cloudwatch-otel-apply.sh

# The agent service reads AWS_REGION (written above) so otelcol resolves ${env:AWS_REGION}.
mkdir -p /etc/systemd/system/amazon-cloudwatch-agent.service.d
cat > /etc/systemd/system/amazon-cloudwatch-agent.service.d/otel-region.conf << 'OTELDROPIN'
[Service]
EnvironmentFile=/etc/default/amazon-cloudwatch-agent-otel
OTELDROPIN

cat > /etc/systemd/system/cloudwatch-otel-apply.service << 'OTELAPPLYUNIT'
[Unit]
Description=Configure and start the CloudWatch agent OTel pipeline
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/cloudwatch-otel-apply.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
OTELAPPLYUNIT
systemctl daemon-reload
systemctl enable cloudwatch-otel-apply.service

pveum user list --output-format json | jq -r '.[].userid' |
while IFS= read -r userid; do
    pveum user token list "$userid" --output-format json | jq -r '.[].tokenid' |
    while IFS= read -r tokenid; do
        pveum user token remove "$userid" "$tokenid"
    done
done

/usr/local/sbin/wait-ssm-idle
/usr/local/sbin/check-ssm-packages || { echo "PROXMOX INSTALL FAILED: SSM packages"; exit 1; }
echo "PROXMOX INSTALL COMPLETE: $(pveversion)"

# Final reboot: pvenetcommit.service will promote interfaces.new -> interfaces
# and ifreload will bring up vmbr0 cleanly before networking.service runs.
echo "Stage 2 complete. Rebooting to apply network config..."
systemctl reboot
STAGE2

chmod +x /root/proxmox-install-stage2.sh
systemctl enable proxmox-install-stage2.service

echo "Stage 1 complete. Rebooting into Proxmox kernel..."
systemctl reboot
