packer {
  required_plugins {
    xenserver = {
      version = ">= v0.13.0"
      source  = "github.com/vatesfr/xenserver"
    }
  }
}

variable "alpine_version" {
  type        = string
  description = "Alpine release to install"
  default     = "3.24.4"
}

variable "xen_host" {
  type        = string
  description = "XCP-ng pool master hostname or IP; use an 8.1 host so that the XVA imports on 8.2 and 8.3"
}

variable "xen_username" {
  type        = string
  description = "XCP-ng username, for XAPI and SSH"
  default     = "root"
}

variable "xen_password" {
  type        = string
  description = "XCP-ng password, for XAPI and SSH"
  sensitive   = true
}

variable "network_name" {
  type        = string
  description = "Name of the XCP-ng network to attach the VM to, which must use bridge xenbr0; empty means the management network"
  default     = ""
}

variable "sr_name" {
  type        = string
  description = "Name of the SR to store the VM disk on (defaults to pool default)"
  default     = ""
}

variable "sr_iso_name" {
  type        = string
  description = "Name of the SR the Alpine ISO is uploaded to as a VDI; not an ISO library SR (defaults to pool default)"
  default     = ""
}

variable "root_password" {
  type        = string
  description = "root password of the live ISO session and of the image; typed over VNC, so keep it alphanumeric"
  default     = "vateslab"
  sensitive   = true
}

locals {
  branch       = join(".", slice(split(".", var.alpine_version), 0, 2))
  mirror       = "http://dl-cdn.alpinelinux.org/alpine/v${local.branch}"
  iso          = "https://dl-cdn.alpinelinux.org/alpine/v${local.branch}/releases/x86_64/alpine-virt-${var.alpine_version}-x86_64.iso"
  randstream   = "https://github.com/xcp-ng/randstream/releases/download/0.6.1/randstream-0.6.1-x86_64-unknown-linux-musl.tar.gz"
  vm_name      = "Alpine minimal uefi ${var.alpine_version} for CI"
  output_dir   = "${path.root}/export"
  host_version = "8.1"
  image_name   = "alpine-minimal-uefi-${var.alpine_version}-created-${local.host_version}.zstd.xva"
}

source "xenserver-iso" "alpine" {
  remote_host     = var.xen_host
  remote_username = var.xen_username
  remote_password = var.xen_password

  vm_name         = local.vm_name
  vm_description  = "Alpine Linux ${var.alpine_version} minimal UEFI (UKI) for xcp-ng-tests, built with Packer"
  vcpus_max       = 1
  vcpus_atstartup = 1
  vm_memory       = 512
  disk_size       = 2048
  disk_name       = local.vm_name

  firmware       = "uefi"
  clone_template = "Other install media"
  # Replaces the template's platform map as a whole, so every key is listed.
  platform_args = {
    "device-model"     = "qemu-upstream-uefi"
    "secureboot"       = "false"
    "viridian"         = "true"
    "acpi"             = "1"
    "apic"             = "true"
    "pae"              = "true"
    "nx"               = "true"
    "hpet"             = "true"
    "timeoffset"       = "0"
    "cores-per-socket" = "1"
  }

  network_names = var.network_name == "" ? [] : [var.network_name]

  sr_name     = var.sr_name
  sr_iso_name = var.sr_iso_name

  iso_url      = local.iso
  iso_checksum = "file:${local.iso}.sha256"

  # Typed on the console over VNC: only enough to let Packer in over SSH. The
  # guest agent reports the IP to XAPI, so the VM never has to reach the
  # machine running Packer. "_" has to be typed as <leftShiftOn>-<leftShiftOff>.
  # The root password and sshd_config carry over to the image.
  boot_wait = "100s"
  boot_command = [
    "root<enter><wait3>",
    "ifconfig eth0 up && udhcpc -i eth0<enter><wait5>",
    "echo ${local.mirror}/community >> /etc/apk/repositories<enter>",
    "apk update && apk add openssh xe-guest-utilities<enter><wait30>",
    "echo root:${var.root_password} | chpasswd<enter>",
    "echo PermitRootLogin yes >> /etc/ssh/sshd<leftShiftOn>-<leftShiftOff>config<enter>",
    "rc-service sshd start && rc-service xe-guest-utilities start<enter>",
  ]
  ip_getter = "tools"

  communicator = "ssh"
  ssh_username = "root"
  ssh_password = var.root_password
  ssh_timeout  = "10m"
  # Otherwise sshd creates ~/.ssh/agent, which setup-disk copies to the image.
  ssh_disable_agent_forwarding = true

  install_timeout   = "30m"
  shutdown_command  = "poweroff"
  skip_set_template = true
  output_directory  = local.output_dir
  keep_vm           = "never"
  format            = "xva_zstd"
  # Tests insert ISOs into the VM: keep its CD drive, empty.
  keep_cd_drive = true
}

build {
  sources = ["xenserver-iso.alpine"]

  provisioner "file" {
    content     = templatefile("${path.root}/answers.pkrtpl", { mirror = local.mirror })
    destination = "/tmp/answers"
  }

  # Alpine's installer does the work: setup-alpine configures the live system,
  # the extra packages and services are added to it, and setup-disk copies it
  # all to the disk, with no bootloader. The firmware boots a UKI from the EFI
  # fallback path instead. Alpine's own UKI hook (secureboot-hook) uses
  # efi-mkuki 1.0.0, whose awk reads section addresses as 0 on Alpine and
  # produces a UKI the firmware rejects, so the UKI is built with ukify, in the
  # live system so that nothing is left behind on the disk.
  provisioner "shell" {
    inline = [
      "setup-alpine -e -f /tmp/answers",
      "apk add bash dosfstools e2fsprogs e2fsprogs-extra efitools gawk openssl tcpdump util-linux",
      "rc-update add xe-guest-utilities default",
      # setup-disk copies /root, where the console's shell saved the typed
      # commands, root password included.
      "rm -f /root/.ash_history",
      "ERASE_DISKS=/dev/xvda BOOT_SIZE=160 BOOTLOADER=none setup-disk -m sys -s 512 -k virt /dev/xvda",
      "apk add ukify",
      "mount /dev/xvda3 /mnt && mount /dev/xvda1 /mnt/boot/efi",
      # setup-disk copies packages and configuration, not other files of the
      # live system, so randstream goes straight to the disk. Same version and
      # checksum as install_randstream in tests/storage/storage.py. -o: the
      # archive stores uid 1001 as the owner.
      "wget -nv -O /tmp/randstream.tgz ${local.randstream}",
      "echo '2aef357cfdfed09d6492cfb60ab145f304abd7ccda9b77d47e15a9048c1a6eee  /tmp/randstream.tgz' | sha256sum -c",
      "tar -xzof /tmp/randstream.tgz -C /mnt/usr/bin ./randstream",
      "ROOT=$(awk '$2 == \"/\" { print $1 }' /mnt/etc/fstab)",
      "mkdir -p /mnt/boot/efi/EFI/boot",
      "ukify build --linux=/mnt/boot/vmlinuz-virt --initrd=/mnt/boot/initramfs-virt --os-release=@/mnt/etc/os-release --cmdline=\"root=$ROOT ro modules=sd-mod,usb-storage,ext4 quiet rootfstype=ext4\" --output=/mnt/boot/efi/EFI/boot/bootx64.efi",
      "cat /mnt/etc/apk/world",
      "umount /mnt/boot/efi /mnt",
    ]
  }

  # Checks the export's bridge and XCP-ng version, then gives it the name it
  # is published under.
  post-processor "shell-local" {
    script = "${path.root}/post-process.sh"
    environment_vars = [
      "XVA=${local.output_dir}/${local.vm_name}.xva",
      "IMAGE=${local.output_dir}/${local.image_name}",
      "HOST_VERSION=${local.host_version}",
    ]
  }
}
