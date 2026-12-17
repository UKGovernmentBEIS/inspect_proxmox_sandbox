import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]
EC2_SCRIPTS = REPO_ROOT / "src" / "proxmoxsandbox" / "scripts" / "ec2"
VIRTUALIZED_SCRIPT = (
    REPO_ROOT
    / "src"
    / "proxmoxsandbox"
    / "scripts"
    / "virtualized_proxmox"
    / "build_proxmox_auto.sh"
)


def test_launch_contains_expected_imds_settings() -> None:
    launch = (EC2_SCRIPTS / "launch.sh").read_text()

    assert (
        "HttpTokens=required,HttpPutResponseHopLimit=1,"
        "HttpProtocolIpv6=disabled,InstanceMetadataTags=enabled"
    ) in launch


def test_password_fixup_reads_instance_id_without_imds() -> None:
    # Hosts can be launched with the metadata endpoint disabled.
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    script = _extract_heredoc(userdata, "FIXUP_PASSWORD")
    unit = _extract_heredoc(userdata, "FIXUP_PASSWORD_UNIT")

    assert "CURRENT_ID=$(cat /sys/devices/virtual/dmi/id/board_asset_tag)" in script
    assert "Before=pveproxy.service amazon-ssm-agent.service" in unit
    assert "RequiredBy=pveproxy.service" in unit


def _run_password_fixup(tmp_path: Path, asset_tag: str) -> subprocess.CompletedProcess:
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    script = _extract_heredoc(userdata, "FIXUP_PASSWORD")
    tag = tmp_path / "board_asset_tag"
    tag.write_text(asset_tag + "\n")
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    script = script.replace("/sys/devices/virtual/dmi/id/board_asset_tag", str(tag))
    script = script.replace("/root/", f"{root}/")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("chpasswd", "passwd"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/bash\necho "{tool} $* $(cat)" >> {tmp_path}/calls\n')
        stub.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )


def test_password_fixup_regenerates_password_for_new_instance(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "root-password").write_text("ami-password\n")
    (root / ".last-instance-id").write_text("i-build\n")

    result = _run_password_fixup(tmp_path, "i-new")

    assert result.returncode == 0, result.stderr
    password = (root / "root-password").read_text().strip()
    assert password not in ("", "ami-password")
    assert (root / ".last-instance-id").read_text() == "i-new\n"
    assert (tmp_path / "calls").read_text() == f"chpasswd  root:{password}\n"


def test_password_fixup_fails_closed_without_instance_id(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "root-password").write_text("ami-password\n")
    (root / ".last-instance-id").write_text("i-build\n")

    result = _run_password_fixup(tmp_path, "")

    assert result.returncode != 0
    assert not (root / "root-password").exists()
    assert not (root / ".last-instance-id").exists()
    assert (tmp_path / "calls").read_text().split() == ["passwd", "-l", "root"]


# Each provisioner with the DMI file that tells one host from another: the EC2
# instance-id, or the UUID virt-clone gives each clone of the template.
CERTS_FIXUP_PROVISIONERS = [
    (EC2_SCRIPTS / "userdata.sh", "/sys/devices/virtual/dmi/id/board_asset_tag"),
    (VIRTUALIZED_SCRIPT, "/sys/devices/virtual/dmi/id/product_uuid"),
]
certs_fixup_provisioners = pytest.mark.parametrize(
    ("provisioner", "host_id_file"), CERTS_FIXUP_PROVISIONERS
)


@certs_fixup_provisioners
def test_certs_fixup_regenerates_secrets_before_signing_daemons(
    provisioner: Path, host_id_file: str
) -> None:
    # The image ships one ticket-signing key, CSRF secret, CA and root SSH key; a
    # fresh host must replace them before any daemon that signs with or rotates the
    # key runs, and before sshd accepts the image's authorized root key.
    provisioning = provisioner.read_text()
    script = _extract_heredoc(provisioning, "FIXUP_CERTS")
    unit = _extract_heredoc(provisioning, "FIXUP_CERTS_UNIT")

    assert f"CURRENT_ID=$(cat {host_id_file})" in script
    for f in (
        "/etc/pve/priv/authkey.key",
        "/etc/pve/authkey.pub",
        "/etc/pve/authkey.pub.old",
        "/etc/pve/pve-www.key",
        "/etc/pve/priv/pve-root-ca.key",
        "/etc/pve/local/pve-ssl.key",
        "/root/.ssh/id_rsa",
        "/root/.ssh/id_rsa.pub",
    ):
        assert f in script
    assert ": > /etc/pve/priv/authorized_keys" in script
    settings = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    daemons = {
        "pvestatd.service",
        "pvedaemon.service",
        "pveproxy.service",
        "ssh.service",
    }
    assert daemons <= set(settings.get("Before", "").split())
    assert "pveproxy.service" in settings.get("RequiredBy", "").split()
    name = Path(settings["ExecStart"]).stem
    assert f"cat > /etc/systemd/system/{name}.service << 'FIXUP_CERTS_UNIT'" in (
        provisioning
    )
    assert f"systemctl enable {name}.service" in provisioning


def _run_certs_fixup(
    tmp_path: Path,
    provisioner: Path,
    host_id_file: str,
    host_id: str,
    saved_id: str | None,
    signing_key_regenerates: bool,
    ssh_key_regenerates: bool,
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    script = _extract_heredoc(provisioner.read_text(), "FIXUP_CERTS")
    tag = tmp_path / "host-id"
    tag.write_text(host_id + "\n")
    pve = tmp_path / "etc-pve"
    (pve / "priv").mkdir(parents=True)
    (pve / "local").mkdir(parents=True)
    (pve / "priv" / "authkey.key").write_text("shared-key\n")
    (pve / "authkey.pub").write_text("shared-pub\n")
    (pve / "authkey.pub.old").write_text("shared-pub-old\n")
    root = tmp_path / "root"
    (root / ".ssh").mkdir(parents=True)
    (root / ".ssh" / "id_rsa").write_text("shared-ssh-key\n")
    (root / ".ssh" / "id_rsa.pub").write_text("ssh-rsa SHARED root@proxmox\n")
    (pve / "priv" / "authorized_keys").write_text(
        "ssh-rsa SHARED root@proxmox\nssh-rsa SIBLING root@proxmox\n"
    )
    if saved_id is not None:
        (root / ".last-certs-instance-id").write_text(saved_id + "\n")
    assert host_id_file in script
    script = script.replace(host_id_file, str(tag))
    script = script.replace("/etc/pve", str(pve)).replace("/root/", f"{root}/")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Stub pvecm updatecerts: like the real one it only (re)creates a missing
    # authkey.pub or root SSH key pair, never touches authkey.pub.old (the fixup's
    # own rm does), and adds root's public key to authorized_keys while keeping the
    # keys already there. A stuck updatecerts regenerates nothing but still exits 0
    # (the real one can give up waiting and do so), which must fail the fixup on a
    # new instance.
    body = "#!/bin/bash\n"
    if signing_key_regenerates:
        pub = f"{pve}/authkey.pub"
        body += f"[ -f {pub} ] || head -c16 /dev/urandom | base64 > {pub}\n"
    if ssh_key_regenerates:
        key = f"{root}/.ssh/id_rsa"
        authorized = f"{pve}/priv/authorized_keys"
        body += (
            f"[ -f {key}.pub ] || {{ echo new-ssh-key > {key};"
            f' echo "ssh-rsa $(head -c16 /dev/urandom | base64) root@proxmox"'
            f" > {key}.pub; }}\n"
            f'grep -qxF "$(cat {key}.pub)" {authorized}'
            f" || cat {key}.pub >> {authorized}\n"
        )
    body += "exit 0\n"
    stub = bin_dir / "pvecm"
    stub.write_text(body)
    stub.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    return result, pve, root


@certs_fixup_provisioners
def test_certs_fixup_regenerates_on_new_instance(
    tmp_path: Path, provisioner: Path, host_id_file: str
) -> None:
    result, pve, root = _run_certs_fixup(
        tmp_path,
        provisioner,
        host_id_file,
        "i-new",
        saved_id="i-build",
        signing_key_regenerates=True,
        ssh_key_regenerates=True,
    )

    assert result.returncode == 0, result.stderr
    assert (pve / "authkey.pub").read_text().strip() != "shared-pub"
    assert not (pve / "authkey.pub.old").exists()
    new_ssh_pub = (root / ".ssh" / "id_rsa.pub").read_text()
    assert new_ssh_pub != "ssh-rsa SHARED root@proxmox\n"
    # Only this host's own key is authorized: not the image's, nor any a sibling
    # host from the same image added.
    assert (pve / "priv" / "authorized_keys").read_text() == new_ssh_pub
    assert (root / ".last-certs-instance-id").read_text().strip() == "i-new"


@certs_fixup_provisioners
def test_certs_fixup_fails_closed_when_key_not_regenerated(
    tmp_path: Path, provisioner: Path, host_id_file: str
) -> None:
    result, pve, root = _run_certs_fixup(
        tmp_path,
        provisioner,
        host_id_file,
        "i-new",
        saved_id="i-build",
        signing_key_regenerates=False,
        ssh_key_regenerates=False,
    )

    assert result.returncode != 0
    # The marker is not stamped with the new id, so the next boot retries the regen
    # instead of treating the host as already done with the image's shared key.
    assert (root / ".last-certs-instance-id").read_text().strip() != "i-new"


@certs_fixup_provisioners
def test_certs_fixup_fails_closed_when_ssh_key_not_regenerated(
    tmp_path: Path, provisioner: Path, host_id_file: str
) -> None:
    result, pve, root = _run_certs_fixup(
        tmp_path,
        provisioner,
        host_id_file,
        "i-new",
        saved_id="i-build",
        signing_key_regenerates=True,
        ssh_key_regenerates=False,
    )

    assert result.returncode != 0
    assert (root / ".last-certs-instance-id").read_text().strip() != "i-new"
    # Root SSH login with the image's key is no longer authorized.
    assert "SHARED" not in (pve / "priv" / "authorized_keys").read_text()


@certs_fixup_provisioners
def test_certs_fixup_leaves_secrets_on_same_instance(
    tmp_path: Path, provisioner: Path, host_id_file: str
) -> None:
    # A reboot of the same host must not churn the signing key, so authkey.pub.old
    # (deleted only on a new host) survives.
    result, pve, root = _run_certs_fixup(
        tmp_path,
        provisioner,
        host_id_file,
        "i-same",
        saved_id="i-same",
        signing_key_regenerates=True,
        ssh_key_regenerates=True,
    )

    assert result.returncode == 0, result.stderr
    assert (pve / "authkey.pub.old").exists()
    assert (root / ".ssh" / "id_rsa").read_text() == "shared-ssh-key\n"
    assert (pve / "priv" / "authorized_keys").read_text() == (
        "ssh-rsa SHARED root@proxmox\nssh-rsa SIBLING root@proxmox\n"
    )


@pytest.mark.parametrize(
    "provisioner",
    [
        EC2_SCRIPTS / "userdata.sh",
        VIRTUALIZED_SCRIPT,
    ],
)
def test_provisioners_contain_expected_iptables_rules(provisioner: Path) -> None:
    # Both provisioners enforce RFC 3927 section 7 (a router must not forward IPv4
    # link-local), rather than denylisting one cloud's metadata IP, and treat
    # IPv6 as unsupported for sandbox guests. The two blocks are kept identical.
    script = provisioner.read_text()

    # Destination drop in raw PREROUTING (host requests are OUTPUT, unaffected).
    assert "iptables -w -t raw -I PREROUTING 2 -d 169.254.0.0/16 -j DROP" in script
    # Source drop in FORWARD, not PREROUTING, so the host's own link-local
    # replies (INPUT) are left intact.
    assert "iptables -w -I FORWARD 1 -s 169.254.0.0/16 -j DROP" in script
    assert "iptables -w -t raw -I PREROUTING 1 -s 169.254.0.0/16 -j DROP" not in script
    # Host-bound traffic is denied before conntrack; infrastructure services
    # and management ingress keep their explicit exceptions.
    assert "CHAIN=INSP-SANDBOX-HOST-LOCAL" in script
    assert "iptables-restore -w --noflush" in script
    assert "cat /etc/inspect-proxmox/host-local.rules" in script
    rules = _extract_heredoc(script, "HOST_LOCAL_RULES")
    assert "--sport 68 --dport 67 -j RETURN" in rules
    assert "-p udp --dport 53 -m addrtype --dst-type LOCAL -j RETURN" in rules
    assert "-p tcp --dport 53 -m addrtype --dst-type LOCAL -j RETURN" in rules
    assert "-m addrtype --dst-type LOCAL -j DROP" in rules
    assert "--physdev-is-bridged" not in script
    assert '[ -e "/sys/class/net/${MEMBER##*/}/device" ] || continue' in script
    # IPv6 unsupported: disabled on guest interfaces + forwarded v6 dropped.
    assert "net.ipv6.conf.default.disable_ipv6 = 1" in script
    assert "ip6tables -w -A FORWARD -j DROP" in script
    # Boot service installed and enabled.
    assert "ExecStart=/usr/local/bin/inspect-proxmox-block-cloud-metadata.sh" in script
    assert "systemctl enable inspect-proxmox-block-cloud-metadata.service" in script
    # The single-cloud denylist is gone.
    assert "169.254.169.254/32" not in script
    assert "fd00:ec2::254" not in script


def _extract_heredoc(script: str, delimiter: str) -> str:
    match = re.search(
        rf"<< '{delimiter}'\n(.*?\n){delimiter}\n", script, flags=re.DOTALL
    )
    assert match, f"heredoc {delimiter} not found"
    return match.group(1)


@pytest.mark.parametrize(
    "provisioner", [EC2_SCRIPTS / "userdata.sh", VIRTUALIZED_SCRIPT]
)
def test_host_guard_gates_api_and_guest_startup(provisioner: Path) -> None:
    unit = _extract_heredoc(provisioner.read_text(), "BLOCK_METADATA_UNIT")
    settings = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    consumers = {"pvedaemon.service", "pveproxy.service", "pve-guests.service"}
    assert consumers <= set(settings.get("RequiredBy", "").split())
    assert consumers <= set(settings.get("Before", "").split())
    # Reload keeps the active dependency and guests running if an invalid policy
    # is rejected atomically; restarting the prerequisite stops its dependents.
    assert settings.get("ExecReload") == settings["ExecStart"]


@pytest.mark.parametrize(
    "delimiter",
    [
        "BLOCK_METADATA",
        "HOST_LOCAL_RULES",
        "EGRESS_LOCKDOWN",
        "EGRESS_LOCKDOWN_UNIT",
        "EGRESS_LOCKDOWN_TIMER",
        "EGRESS_LOCKDOWN_HALT_UNIT",
        "PVE_QEMU_PATCH",
    ],
)
def test_shared_heredocs_identical(delimiter: str) -> None:
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    virtualized = VIRTUALIZED_SCRIPT.read_text()

    assert _extract_heredoc(userdata, delimiter) == _extract_heredoc(
        virtualized, delimiter
    )


@pytest.mark.parametrize(
    "provisioner",
    [
        EC2_SCRIPTS / "userdata.sh",
        VIRTUALIZED_SCRIPT,
    ],
)
def test_provisioners_contain_egress_lockdown(provisioner: Path) -> None:
    script = provisioner.read_text()

    assert "cat > /usr/local/bin/inspect-proxmox-egress-lockdown.sh" in script
    assert "ExecStart=/usr/local/bin/inspect-proxmox-egress-lockdown.sh" in script
    assert "systemctl enable inspect-proxmox-egress-lockdown.service" in script
    assert "systemctl enable inspect-proxmox-egress-lockdown.timer" in script
    assert "OnFailure=inspect-proxmox-egress-lockdown-halt.service" in script
    assert "systemctl mask --runtime pveproxy.service pvedaemon.service" in script
    assert "systemctl stop pveproxy.service pvedaemon.service" in script
    assert (
        'iptables -w -t mangle -I FORWARD 1 -o "$NIC" '
        '-m comment --comment "$COMMENT $RUN_ID" -j DROP'
    ) in script
    assert (
        'iptables -w -t mangle -I FORWARD 1 -i "$NIC" '
        '-m comment --comment "$COMMENT $RUN_ID" -j DROP'
    ) in script
    assert (
        'iptables -w -t mangle -I OUTPUT 1 -o "$NIC" -m owner --uid-owner dnsmasq '
        '-m comment --comment "$COMMENT $RUN_ID" -j DROP'
    ) in script
    assert (
        "iptables -w -t mangle -I FORWARD 1 "
        '-m comment --comment "$COMMENT $RUN_ID" -j DROP'
    ) in script
    assert (
        "iptables -w -t filter -I INPUT 1 ! -i lo -p udp --dport 53 "
        '-m comment --comment "$COMMENT $RUN_ID" -j REJECT'
    ) in script
    assert (
        "iptables -w -t filter -I INPUT 1 ! -i lo -p tcp --dport 53 "
        '-m comment --comment "$COMMENT $RUN_ID" -j REJECT --reject-with tcp-reset'
    ) in script
    assert "OnUnitActiveSec=1min" in script
    lockdown = _extract_heredoc(script, "EGRESS_LOCKDOWN")
    assert "could not determine management NIC" not in lockdown
    assert "ERROR: no default-route NIC found" in lockdown
    assert "RemainAfterExit" not in _extract_heredoc(script, "EGRESS_LOCKDOWN_UNIT")


@unittest.skipUnless(
    os.environ.get("PROXMOX_KERNEL_TESTS") == "1", "requires a disposable Linux host"
)
class HostLocalKernelTest(unittest.TestCase):
    def run_command(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(args, capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, f"{args}: {result.stderr}")
        return result.stdout

    def ns(self, who: str, *args: str, check: bool = True) -> str:
        return self.run_command(
            "ip", "netns", "exec", self.names[who], *args, check=check
        )

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="host-guard-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.names = {
            who: f"guard-{os.getpid()}-{who}" for who in ("host", "ext", "vm")
        }
        for name in self.names.values():
            self.run_command("ip", "netns", "add", name)
            self.addCleanup(self.run_command, "ip", "netns", "del", name, check=False)
        for who in self.names:
            self.ns(who, "ip", "link", "set", "lo", "up")
        self.run_command("modprobe", "br_netfilter")
        self.ns("host", "sysctl", "-qw", "net.bridge.bridge-nf-call-iptables=1")
        self.ns("host", "ip", "link", "add", "vmbr0", "type", "bridge")
        self.ns("host", "ip", "link", "set", "vmbr0", "up")
        self.ns("host", "ip", "addr", "add", "192.0.2.1/24", "dev", "vmbr0")
        for who, port, addr in (("ext", "uplink", "2"), ("vm", "tap1", "3")):
            self.ns(
                "host", "ip", "link", "add", port, "type", "veth", "peer", "name", who
            )
            self.ns("host", "ip", "link", "set", who, "netns", self.names[who])
            self.ns("host", "ip", "link", "set", port, "master", "vmbr0")
            self.ns("host", "ip", "link", "set", port, "up")
            self.ns(who, "ip", "link", "set", who, "up")
            self.ns(who, "ip", "addr", "add", f"192.0.2.{addr}/24", "dev", who)
        self.ns("host", "ip", "route", "add", "default", "via", "192.0.2.2")
        brif = self.root / "sys/vmbr0/brif"
        brif.mkdir(parents=True)
        for port in ("uplink", "tap1"):
            (self.root / f"sys/{port}/brport").mkdir(parents=True)
            (brif / port).symlink_to(f"../../{port}/brport")
        (self.root / "sys/uplink/device").mkdir()
        source = os.environ.get("PROXMOX_GUARD_SCRIPT")
        if source:
            self.script = Path(source).read_text()
        else:
            userdata = Path(__file__).parents[2] / (
                "src/proxmoxsandbox/scripts/ec2/userdata.sh"
            )
            self.script = userdata.read_text().split("<< 'BLOCK_METADATA'\n", 1)[1]
            self.script = self.script.split("\nBLOCK_METADATA\n", 1)[0]
        if source:
            rules = Path("/etc/inspect-proxmox/host-local.rules").read_text()
        else:
            rules = userdata.read_text().split("<< 'HOST_LOCAL_RULES'\n", 1)[1]
            rules = rules.split("\nHOST_LOCAL_RULES\n", 1)[0]
        self.rules_path = self.root / "host-local.rules"
        self.rules_path.write_text(rules + "\n")
        self.script = self.script.replace(
            "/etc/inspect-proxmox/host-local.rules", str(self.rules_path)
        )
        self.script = self.script.replace("/sys/class/net", str(self.root / "sys"))
        self.path = self.root / "guard.sh"
        self.path.write_text(self.script)

    def start(self, who: str, *args: str) -> None:
        process = subprocess.Popen(
            ["ip", "netns", "exec", self.names[who], *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.terminate)

    def connect(self, who: str, address: str, port: int) -> int:
        return int(
            self.ns(
                who,
                "python3",
                "-c",
                f"""
import socket
with socket.socket() as s:
 s.settimeout(1)
 print(s.connect_ex(({address!r},{port})))
""",
            )
        )

    def test_management_peer_and_dns_survive_while_host_services_are_blocked(self):
        self.ns("host", "bash", str(self.path))
        self.ns("host", "bash", str(self.path))
        rules = self.ns("host", "iptables", "-t", "raw", "-S", "PREROUTING")
        self.assertEqual(rules.count("-j INSP-SANDBOX-HOST-LOCAL"), 1)
        listener = """
import socket, time
listeners=[]
for port in (22,8006):
 s=socket.socket(); s.bind(('0.0.0.0',port)); s.listen(20); listeners.append(s)
time.sleep(60)
"""
        self.start("host", "python3", "-c", listener)
        self.start("ext", "python3", "-c", listener)
        self.start(
            "host",
            "dnsmasq",
            "--no-daemon",
            "--no-resolv",
            "--no-hosts",
            "--address=/guard.test/192.0.2.42",
            "--interface=vmbr0",
            "--bind-interfaces",
            "--pid-file=",
        )
        for _ in range(20):
            if self.connect("host", "127.0.0.1", 8006) == 0:
                break
            time.sleep(0.1)
        for port in (22, 8006):
            self.assertEqual(self.connect("ext", "192.0.2.1", port), 0)
            self.assertNotEqual(self.connect("vm", "192.0.2.1", port), 0)
            self.assertEqual(self.connect("vm", "192.0.2.2", port), 0)
        dns = self.ns(
            "vm",
            "python3",
            "-c",
            """
import socket, struct
query=b'\\x12\\x34\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00\\x05guard\\x04test\\x00\\x00\\x01\\x00\\x01'
for kind in (socket.SOCK_DGRAM,socket.SOCK_STREAM):
 with socket.socket(type=kind) as s:
  s.settimeout(2); s.connect(('192.0.2.1',53))
  s.sendall(query if kind == socket.SOCK_DGRAM else struct.pack('!H',len(query))+query)
  if kind == socket.SOCK_DGRAM:
   reply=s.recv(1024)
  else:
   with s.makefile('rb') as response:
    length=struct.unpack('!H',response.read(2))[0]
    reply=response.read(length)
  assert socket.inet_aton('192.0.2.42') in reply, reply
print('UDP_AND_TCP_DNS_OK')
""",
        )
        self.assertIn("UDP_AND_TCP_DNS_OK", dns)

    def test_invalid_policy_keeps_previous_rules_and_other_chains(self):
        self.ns("host", "iptables", "-t", "raw", "-N", "UNRELATED")
        self.ns("host", "iptables", "-t", "raw", "-A", "UNRELATED", "-j", "DROP")
        self.ns("host", "bash", str(self.path))
        before = self.ns("host", "iptables", "-t", "raw", "-S")
        self.rules_path.write_text("-A missing-chain -j DROP\n")
        result = subprocess.run(
            ["ip", "netns", "exec", self.names["host"], "bash", str(self.path)],
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.ns("host", "iptables", "-t", "raw", "-S"), before)
        self.assertIn("-A UNRELATED -j DROP", before)
        self.rules_path.unlink()
        result = subprocess.run(
            ["ip", "netns", "exec", self.names["host"], "bash", str(self.path)],
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.ns("host", "iptables", "-t", "raw", "-S"), before)

    def test_unknown_bridge_uplink_fails_before_changing_rules(self):
        shutil.rmtree(self.root / "sys/uplink/device")
        result = subprocess.run(
            ["ip", "netns", "exec", self.names["host"], "bash", str(self.path)],
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        rules = self.ns("host", "iptables", "-t", "raw", "-S")
        self.assertNotIn("INSP-SANDBOX-HOST-LOCAL", rules)


def _run_ssm_reset(tmp_path: Path, asset_tag: str) -> subprocess.CompletedProcess:
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    script = _extract_heredoc(userdata, "SSMRESET")
    tag = tmp_path / "board_asset_tag"
    tag.write_text(asset_tag + "\n")
    script = script.replace("/sys/devices/virtual/dmi/id/board_asset_tag", str(tag))
    script = script.replace("/var/lib/amazon/ssm", str(tmp_path / "ssm"))
    script = script.replace("/root/", f"{tmp_path}/root/")
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )


def _inherited_ssm_state(tmp_path: Path) -> Path:
    """The SSM state an image of build host i-build carries."""
    ssm = tmp_path / "ssm"
    (ssm / "i-build" / "document").mkdir(parents=True)
    for name, state in (("GuardDuty", 8), ("Inspector", 7)):
        package = ssm / "packages" / name
        package.mkdir(parents=True)
        (package / "installstate").write_text(
            f'{{"name":"{name}","version":"1","state":{state},"retrycount":0}}'
        )
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / ".last-ssm-instance-id").write_text("i-build\n")
    return ssm


def test_ssm_reset_keeps_only_installed_packages_on_a_new_instance(
    tmp_path: Path,
) -> None:
    ssm = _inherited_ssm_state(tmp_path)

    result = _run_ssm_reset(tmp_path, "i-new")

    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in ssm.iterdir()) == ["packages"]
    assert [p.name for p in (ssm / "packages").iterdir()] == ["GuardDuty"]
    assert (tmp_path / "root" / ".last-ssm-instance-id").read_text() == "i-new\n"


def test_ssm_reset_leaves_the_build_host_alone(tmp_path: Path) -> None:
    ssm = _inherited_ssm_state(tmp_path)

    result = _run_ssm_reset(tmp_path, "i-build")

    assert result.returncode == 0, result.stderr
    assert (ssm / "i-build").is_dir()
    assert sorted(p.name for p in (ssm / "packages").iterdir()) == [
        "GuardDuty",
        "Inspector",
    ]


def test_ssm_reset_runs_before_the_agent_and_without_imds() -> None:
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    script = _extract_heredoc(userdata, "SSMRESET")
    unit = _extract_heredoc(userdata, "SSMRESET_UNIT")

    assert "iid=$(cat /sys/devices/virtual/dmi/id/board_asset_tag)" in script
    assert "Before=amazon-ssm-agent.service" in unit


def _run_ssm_package_check(
    tmp_path: Path, states: dict[str, int], installed: set[str]
) -> subprocess.CompletedProcess:
    userdata = (EC2_SCRIPTS / "userdata.sh").read_text()
    script = _extract_heredoc(userdata, "CHKSSM")
    ssm = tmp_path / "ssm"
    for name, state in states.items():
        (ssm / "packages" / name).mkdir(parents=True)
        (ssm / "packages" / name / "installstate").write_text(
            f'{{"name":"{name}","state":{state},"retrycount":0}}'
        )
    script = script.replace("/var/lib/amazon/ssm", str(ssm))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "dpkg-query"
    cases = "".join(f'"{p}") echo -n "install ok installed" ;; ' for p in installed)
    stub.write_text(f'#!/bin/bash\ncase "${{@: -1}}" in {cases}*) exit 1 ;; esac\n')
    stub.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )


INSPECTOR = "AmazonInspector2-InspectorSsmPluginLinux"
GUARDDUTY = "AmazonGuardDuty-RuntimeMonitoringSsmPlugin"


def test_ssm_package_check_passes_installed_packages(tmp_path: Path) -> None:
    result = _run_ssm_package_check(
        tmp_path,
        {INSPECTOR: 8, GUARDDUTY: 8, "SomeOtherPackage": 8},
        {"inspectorssmplugin", "amazon-guardduty-agent"},
    )

    assert result.returncode == 0, result.stdout


def test_ssm_package_check_fails_an_install_in_progress(tmp_path: Path) -> None:
    result = _run_ssm_package_check(tmp_path, {INSPECTOR: 7}, {"inspectorssmplugin"})

    assert result.returncode == 1
    assert f"{INSPECTOR} not Installed" in result.stdout


def test_ssm_package_check_fails_installed_record_without_the_deb(
    tmp_path: Path,
) -> None:
    result = _run_ssm_package_check(
        tmp_path, {INSPECTOR: 8, GUARDDUTY: 8}, {"amazon-guardduty-agent"}
    )

    assert result.returncode == 1
    assert result.stdout == (
        f"{INSPECTOR} recorded Installed, but dpkg lacks inspectorssmplugin\n"
    )


def test_ssm_package_check_runs_before_the_install_is_reported_complete() -> None:
    stage2 = _extract_heredoc((EC2_SCRIPTS / "userdata.sh").read_text(), "STAGE2")

    check = stage2.index("/usr/local/sbin/check-ssm-packages ||")
    assert stage2.index("/usr/local/sbin/wait-ssm-idle") < check
    assert check < stage2.index('echo "PROXMOX INSTALL COMPLETE')
