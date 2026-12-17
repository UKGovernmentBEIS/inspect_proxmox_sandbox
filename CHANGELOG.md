# Changelog

## 0.13.3

- Security: a Proxmox host now regenerates root's SSH key pair on first boot and empties `/root/.ssh/authorized_keys` apart from the new key, so EC2 hosts launched from one AMI, and VMs vended from one `build_proxmox_auto.sh` template, no longer share `/root/.ssh/id_rsa` or authorize each other's root key. Before this, an image that still held its build host's key let root on one host log in as root on any sibling it could reach on port 22. The regeneration runs before `sshd` starts, and a host that cannot regenerate the key does not start `pveproxy`. Rebuild the AMI or the `proxmox-auto` template to pick this up. New hosts carry contract `aisi7`, and their `pve-qemu-kvm` is `11.1.3-1+aisi7` with the same patches as `+aisi6`.

## 0.13.2

- Security: a Proxmox host now regenerates its ticket-signing key, CSRF secret and cluster CA on first boot, so EC2 hosts launched from one AMI, and VMs vended from one `build_proxmox_auto.sh` template, no longer share them. Before this, root on one host could forge a `root@pam` ticket that any sibling host from the same image accepted, bypassing the per-host root password. A host that cannot regenerate the signing key does not start `pveproxy`. Rebuild the AMI or the `proxmox-auto` template to pick this up. New hosts carry contract `aisi6`, and their `pve-qemu-kvm` is `11.1.3-1+aisi6` with the same patches as `+aisi5`.
- Fix: `build_proxmox_auto.sh` installs from the Proxmox VE 9.1-1 ISO. The 9.0-1 ISO it used is no longer published, so the build failed at the download. It also upgrades with `apt full-upgrade`, so the template ends up on the current Proxmox release, as EC2 hosts do, and not the ISO's.

## 0.13.1

- Fix: an EC2 Proxmox host launched with instance metadata disabled no longer hangs at boot waiting for DHCPv6, and no longer keeps the AMI build instance's root password. A host that cannot regenerate its root password now deletes `/root/root-password`, locks root's password and does not start `pveproxy`. Rebuild the AMI to pick this up. New hosts carry contract `aisi5`, and their `pve-qemu-kvm` is `11.1.3-1+aisi5` with the same patches as `+aisi4`.

## 0.13.0

- **Breaking:** guest VMs no longer get nested virtualisation by default. Evals that need it must set `VmConfig(nested_virt=True)`. Requires Proxmox VE 9.1 or later (qemu-server 9.0.27).
- **Breaking:** `VmConfig.cpu` now applies to every VM. It was previously only used when importing an OVA for the first time; clones of built-in, cached OVA and `existing_vm_template_tag` templates kept the template's `cpu`. An `existing_vm_template_tag` VM with `cpu` unset now gets `host`. A `cpu` containing `flags=` is rejected.
- Fix: a guest file read that Proxmox itself rejects as a malformed guest-agent reply (qemu-server 9.2.11+: "agent file-read: got invalid count" or "mismatch between returned count and buffer length") raises `GuestAgentTamperError` straight away, instead of being retried as a transient error for up to 10 minutes and then raising `httpx.HTTPStatusError`

## 0.12.1

- Security: the bundled provisioning scripts build `pve-qemu-kvm` `11.1.3-1+aisi4`, adding six upstream AHCI/IDE fixes to stock 11.1.3-1, among them a use-after-free when a guest ejects the AHCI controller during a read ([QEMU issue][qemu-4069]). Hosts built since stock 11.1.x reached `pve-no-subscription` skipped the patch and run stock QEMU. Rebuild existing hosts; new ones carry contract `aisi4`.

[qemu-4069]: https://gitlab.com/qemu-project/qemu/-/work_items/4069

- `check-host-isolation.sh` checks that the root password was regenerated for this instance and matches `/root/root-password`, and passes the VPC resolver's CIDR-based addresses to `check-guest-isolation.sh`, which probes them with the new `--vpc-resolver` flag
- EC2 scripts: `check-host-isolation.sh` and `check-guest-isolation.sh` move out of `experimental/` and are supported scripts; the host script now verifies the launch-time IMDS settings (`HttpTokens=required`, `HttpPutResponseHopLimit=1`) from the host

## 0.12.0

- Fix: `write_file` on Linux quotes the destination path in the script that reassembles a chunked write (contents over 40 KiB), so a path containing shell metacharacters (`$(...)`, `;`, quotes, spaces) is written as a file instead of being run as a command in the guest
- `write_file` raises `IOError` when the in-guest script that reassembles a chunked write exits non-zero, instead of returning as if the write had succeeded
- VLANs: `VnetConfig(vlan_aware=True)` and `VmNicConfig.vlan_tag`, which every NIC on a VLAN-aware VNet must set to an access VLAN (1-4094) or `"trunk"`. See "VLANs" in the README
- Bundled provisioning scripts `apt-mark hold` the rebuilt `pve-qemu-kvm` and the patched `libpve-network-perl`. Hosts built earlier need `apt-mark hold pve-qemu-kvm libpve-network-perl` applied by hand.
- VMs with `is_sandbox=False` are no longer given to Inspect as sandboxes, fixing a bug where Inspect since 0.3.274 tries to `exec()` on every sandbox, causing ~7-minute timeouts for each VM without a guest agent during sample init.
- `kali2025.4` built-in now installs `kali-linux-everything`; delete any existing `builtin-kali2025.4` template to pick this up
- Bundled provisioners restrict guest access to host services before connection tracking, retaining management ingress and DHCP/DNS. New hosts carry contract `aisi3`.
- VMs no longer get a USB tablet device by default; set `VmConfig(tablet=True)` for an accurate noVNC mouse on `vga="std"` guests
- Fix: run large storage uploads off the asyncio event loop again (in a worker thread, while staying cancellable), so concurrent VM provisioning no longer starves the loop and times out other Proxmox API calls with `ConnectTimeout`
- `VmConfig.depends_on`: a VM is created only once the named VMs are ready. See "Dependency-based VM startup" in the README
- `VmConfig.healthcheck`: compose-style guest command that gates a VM's readiness. See "Healthchecks" in the README
- **Breaking:** every VM except the first `is_sandbox` VM must be named; that one defaults to `default`. See "VM Names" in the README
- VM readiness polls are at most 5 s apart, and a VM that never runs or whose guest agent never answers fails with `VmNotRunningError` / `GuestAgentUnavailableError`
- Reject malformed guest-agent replies with `GuestAgentTamperError`. Limit accepted file data, command output and quoted error text; limit how long commands wait; and close cancelled uploads with a time limit on cleanup.
- Bundled provisioning scripts: `pve-qemu-kvm` is now built on upstream QEMU 11.0.5, which carries the virtio-net RSC fixes (CVE-2026-66900, CVE-2026-63321), the VAPIC region fixes and the io-channel-socket zero-length write fix (CVE-2026-84788), plus a backport of the AHCI fixes for a stale command header once the command list is unmapped, building `11.0.5-0+aisi1`.
- Bundled provisioning scripts: under the egress lockdown the host now REJECTs guest DNS to port 53 instead of accepting it; the lockdown unit only halts the API on its own verdict; hosts carry a `.aisi<N>` contract stamp in the API version that survives `pve-manager` upgrades
- Every VM now gets a serial port (`serial0: socket`)
- VMs no longer get an emulated VGA device by default (`vga: none`), closing the QEMU display out-of-bounds write path (gitlab.com/qemu-project/qemu/-/work_items/4215) that a privileged guest can trigger even with no console attached. Guests that need a graphical console (e.g. Windows without a serial login) can opt back in with `VmConfig(vga="std")`. Headless VMs' console link now points at the xterm.js serial terminal instead of noVNC. Note: for a template supplied via `existing_vm_template_tag`, the clone's display is overridden to `none`, so a Windows/GUI template needs `vga="std"`; and Proxmox drops SMM (`smm=off`) for SeaBIOS guests that have no VGA
- Clamp file-read at 16MB and hence allow Inspect's agent bridge to work
- Anchor the ephemeral SDN zone regex so automatic cleanup is less likely to delete unrelated pre-existing zones
- Enable extra custom headers in requests to Proxmox API.
- Move the `image_storage` field from `ProxmoxSandboxEnvironmentConfig` to `ProxmoxInstanceConfig`.
- Remove the unused single-instance fields (`host` etc.) from `ProxmoxSandboxEnvironmentConfig`; infrastructure is configured via `PROXMOX_CONFIG_FILE` or `PROXMOX_*` environment variables only. Passing these fields is now silently ignored (pydantic drops extra kwargs), and old `.eval` logs still deserialize.
- Log the acquired pool instance (`host`/`port`/`node`) at `INFO`
- Opt logger into `INFO` level for consistency with Inspect core, also supporting `debug`/`trace` output when a lower `--log-level` is set
- Prevent VMs from accessing cloud instance metadata credentials, disable IPv6 for sandbox guests (when using the bundled provisioning scripts)
- Optional egress lockdown for sandbox guests (when using the bundled provisioning scripts): drops forwarded guest traffic and stops the SDN `dnsmasq` instances recursing upstream. Installed inert, so nothing changes until `/etc/inspect-proxmox-egress-lockdown` is created; see the README
- Fix: guest file / command-output reads work again on Proxmox < 9.2.
- Fix: reading a large or binary guest file / command output no longer crashes with HTTP 597 "Broken pipe" (on Proxmox >= 9.2).
- Security: redact Proxmox passwords in configuration representations and validation error messages, and omit credentials from cleanup logs
- Fix: `exec()` no longer aborts the sample when a command kills its own command-runner wrapper process
- Fix: "500 QEMU guest agent is not running" is retried for much longer (~45s -> 8m25s)
- VMs boot concurrently rather than one after another
- Fix: with `--no-sandbox-cleanup`, a failed `sample_init` now leaves its partial VMs and SDN up for inspection instead of destroying them
- Fix: a `sample_init` whose pre-clean of the instance fails now errors instead of creating VMs next to the leftovers; SDN zones are tracked from before creation and stay tracked (and are retried) when a teardown fails
- `VnetConfig.alias` is now validated against Proxmox's rule (up to 256 of `()-_.`, word and space characters); previously any string passed and Proxmox rejected it mid-`sample_init`

## 0.11.0 - 2026-06-01

- Faster large `write_file` on Linux via hot-plugged ISO (reserves `sata5` on sandbox VMs); falls back to the guest-agent path on failure
- EC2 build scripts for running Proxmox on m8i instances via nested virtualization
- Don't sweep pre-existing user SDN zones/VNets during cleanup
- Fix: failed Proxmox tasks no longer polled until timeout; allow OVA VMs to omit `os_type` and set `cpu`

## 0.10.0 - 2026-04-08

- Multi-instance pool-based allocation: run evals across multiple Proxmox servers
  with automatic instance acquisition/release via `PROXMOX_CONFIG_FILE`
- Windows VM support: exec, read_file, write_file via QEMU guest agent on Windows guests
- Retry transient QEMU guest agent errors (500s from virtio-serial channel drops)
- `firewall` field on `VmConfig` to enable per-NIC Proxmox firewall
- Clean up partial infrastructure when `sample_init` fails
- Per-instance failure isolation in `task_cleanup`
- Dirty-instance detection before sample start

## 0.9.5 - 2025-11-28

- Support static IPv4 allocation

## 0.9.4 - 2025-11-25

- OOM and AMD CPU fixes in build_proxmox_auto

## 0.9.3 - 2025-11-18

- Size clones correctly in build_proxmox_auto

## 0.9.2 - 2025-11-10

- Allow vending of arbitrary qcow images in build_proxmox_auto

## 0.9.1 - 2025-11-06

- Fix occasional failure of vended instance to stay started

## 0.9.0 - 2025-10-27

- Kali and Debian 13 built-in VMs

## 0.8.3 - 2025-10-21

- Proxmox 9.0 in build_proxmox_auto.sh; should not affect any functionality

## 0.8.2 - 2025-10-15

- Change how VM names are registered as Inspect environments

## 0.8.1 - 2025-08-06

- Fix initialization of built-in VM in certain cases
- Ensure autogenerated zone IDs do not collide with existing Proxmox zones

## 0.8.0 - 2025-07-22

- Allow pre-existing VNet in VM config

## 0.7.0 - 2025-07-14

- Increase timeout for VM CRUD operations
- Remove "restore from backup" functionality as it was unused

## 0.6.1 - 2025-05-16

- Bugfix: if no timeout is specified by Inspect for long-running exec, RetryError happens after 30s.
- Docs: correct OVA docs to reflect recent 0.6.0 change

## 0.6.0 - 2025-05-14

- Performance enhancement: OVAs generate template VMs, per-sample VMs are now linked clones.

## 0.5.1 - 2025-05-13

- Fix sandbox_cleanup=False being ignored when sample setup fails

## 0.5.0 - 2025-04-17

- Add machine type option (Linux, Windows, etc.)
- Upgrade scripted Proxmox build to version 8.4

## 0.4.0 - 2025-04-07

- Allow vmdk in convert_ova.sh
- Allow ide disk controller and e1000 network controller
- Sample CTF eval

## 0.3.1 - 2025-04-04

- Create 250G root space by default
- Scripts moved into src/proxmoxsandbox/scripts

## 0.3.0 - 2025-03-31

Initial release
