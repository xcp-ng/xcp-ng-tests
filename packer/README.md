# Packer: Alpine minimal UEFI image for xcp-ng-tests

Builds the Alpine UEFI VM image used by the CI, including the Secure Boot
tests.

## The image

| Property | Value                                                                  |
|----------|------------------------------------------------------------------------|
| OS       | Alpine Linux 3.24.4, `linux-virt` kernel                               |
| VM       | 1 vCPU, 512 MiB, UEFI, Secure Boot off                                 |
| Disk     | 2 GiB, GPT: 160 MiB ESP, 512 MiB swap, ext4 root                       |
| Boot     | Unified kernel image at `\EFI\BOOT\BOOTX64.EFI`, no GRUB               |
| Network  | DHCP on eth0, bridge `xenbr0`                                          |
| Time     | Europe/Paris, hardware clock in UTC, chrony                            |
| Access   | root over SSH with the CI keys (`ROOTSSHKEY` in `answers.pkrtpl`)      |
| Packages | bash, chrony, efitools, xe-guest-utilities, tcpdump, util-linux, ...   |

`/var/cache/apk` keeps its indexes, because tests run `apk add` without
`apk update`.

The image boots a unified kernel image (UKI) instead of GRUB. Without shim,
GRUB 2.12 and later refuse to load their modules when Secure Boot is on. The
Secure Boot tests sign every EFI binary under `/boot` with their own keys, so
the firmware must load the kernel directly.

## How the build works

1. Packer creates the VM on the XCP-ng host, uploads the Alpine ISO and boots it.
2. Packer types a few commands on the console over VNC. They log in, get an
   address with DHCP, and start sshd and the guest agent.
3. Packer reads the VM's IP from the guest agent and connects to it over SSH.
   The VM never has to reach the Packer machine.
4. In the live ISO session, Alpine's installer does the work:
   - `setup-alpine` configures the live system from `answers.pkrtpl`;
   - the extra packages and the guest agent service are added to it;
   - `setup-disk` installs it all to the disk, without a bootloader;
   - `ukify` builds the UKI on the ESP.

   Alpine's own UKI hook, `secureboot-hook`, isn't used: it relies on
   `efi-mkuki` 1.0.0, which produces UKIs the firmware rejects on Alpine.
   `ukify` runs in the live system, so nothing is written and then deleted on
   the disk, and the image needs no zero fill. The installed system is never
   booted during the build.
5. Packer powers the VM off, ejects the ISO, and exports the VM from the host,
   compressed with zstd. The VM keeps its CD drive, empty, for the tests that
   insert ISOs.
6. `post-process.sh` checks the export's bridge and XCP-ng version, then
   renames it.

## Prerequisites

- [Packer](https://developer.hashicorp.com/packer), with the xenserver plugin
  0.13.0 or later, for `keep_cd_drive` and `xva_zstd`. Install it with
  `packer init`.
- [uv](https://docs.astral.sh/uv/): the build checks the export's bridge with
  `scripts/xva_bridge.py`.
- An **XCP-ng 8.1** host, reachable from the Packer machine on ports 443
  (XAPI) and 22 (SSH with a password, used for the shutdown command). An XVA
  carries the exporting host's XAPI version, and older XAPIs refuse to import
  it. An export from 8.1 imports on 8.2 and 8.3; one from 8.3 doesn't import
  on 8.2. The build fails if the export comes from another version.
- The Packer machine must reach the VM's network on port 22.
- That network must use bridge `xenbr0`. When importing a VM, XAPI attaches
  it to the network with the same name, or else the same bridge, or else to a
  new network with no connectivity. The build fails if the export has another
  bridge.
- Internet access for the VM, to reach `dl-cdn.alpinelinux.org`.
- `sr_iso_name` must be a regular SR, not an ISO library: the ISO is uploaded
  as a VDI.

## Building

```sh
cd packer/
packer init .
packer build -var xen_host=<XCP-ng 8.1 host> -var xen_password=<root password> .
```

Optional variables: `alpine_version`, `xen_username`, `network_name`
(default: the management network), `sr_name`, `sr_iso_name` and
`root_password`.

The result is `export/alpine-minimal-uefi-<version>-created-8.1.zstd.xva`. A
new build overwrites it, and `-force` or a failed build deletes all of
`export/`: move each result out of it.

## Before publishing

Count the non-zero 1 MiB blocks of the disk. `test_xva_export_import` bounds
the size of an export of the VM, and the count shows what the image adds to it:

```sh
zstd -dc export/*.xva | tar -tvf - | awk '
  $6 ~ /^Ref:[0-9]+\/[0-9]+$/ { split($6,a,"/"); n=a[2]+0;
    p=(n<1)?"gpt":(n<161)?"esp":(n<673)?"swap":"root"; c[p]++; t++ }
  END { for (p in c) print p, c[p]; print "total", t }'
```

Expect about 24 for the ESP, 1 for swap and 140 to 160 for root.

CI caches imported VMs by URL, so publish a rebuild of a version that was
already published under a new file name.
The web server must be able to read the file (`chmod 644`).

## Troubleshooting

- **The build stays at "Wait for VM's IP"**, **the typed commands don't
  show up, or they show up at the boot menu**: watch the VM console and
  adjust `boot_wait`.
- **The build fails and you want to look at the VM**: run
  `packer build -on-error=ask`. You can then keep the VM and log into the live
  session with `root_password`.
- **The image has unexpected packages**: the build prints the image's
  `/etc/apk/world`. `setup-disk` installs every package of the live session,
  so anything added there before it runs ends up in the image.
- **`Shutdown command failed`**: the shutdown command reaches the VM through
  an SSH connection to the host, with the host's password. Packer then forces
  the VM off, which is harmless here: the disk is already unmounted.
