from dt_shell import DTCommandAbs, dtslogger, DTShell, __version__ as shell_version

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
import docker
import socket
import getpass
import platform
from datetime import datetime

from utils.cli_utils import ask_confirmation
from utils.docker_utils import DEFAULT_REGISTRY
from utils.duckietown_utils import get_distro
from utils.misc_utils import human_time
from disk_image.create.steps import step_docker, step_push

from disk_image.create.constants import (
    PARTITION_MOUNTPOINT,
    FILE_PLACEHOLDER_SIGNATURE,
    TMP_WORKDIR,
    DISK_IMAGE_STATS_LOCATION,
    DOCKER_IMAGE_TEMPLATE,
    MODULES_TO_LOAD,
    AUTOBOOT_STACKS_DIR,
)

from disk_image.create.utils import (
    VirtualSDCard,
    check_cli_tools,
    disk_template_partitions,
    disk_template_objects,
    find_placeholders_on_disk,
    get_file_first_line,
    get_file_length,
    run_cmd,
    run_cmd_in_partition,
    validator_autoboot_stack,
    validator_yaml_syntax,
    transfer_file,
    replace_in_file,
    copy_file,
    get_validator_fcn,
)

# NOTE: -----------------------------------
#   The input image is the community Ubuntu build for Rockchip boards
#   (https://github.com/Joshua-Riek/ubuntu-rockchip):
#       release:  v2.4.0 (2024-10-23)
#       file:     ubuntu-24.04-preinstalled-desktop-arm64-rock-5c.img.xz
#   Layout: GPT, with U-Boot written raw before the first partition and a single ext4 root
#   partition (label `desktop-rootfs`) starting at 16 MiB. The vendor 6.1 kernel is booted
#   through extlinux from that same partition.
#   It ships with a graphical first-run wizard (oem-config) and no regular user: the
#   `upgrade` step (see provision.sh) replaces both with a headless boot and the `duckie` user.
# -----------------------------------------
DISK_IMAGE_PARTITION_TABLE = {"rootfs": 1}
DISK_IMAGE_SIZE_GB = 20
DISK_IMAGE_VERSION = "1.0.0"
ROOT_PARTITION = "rootfs"
UBUNTU_ROCKCHIP_VERSION = "2.4.0"
UBUNTU_VERSION = "24.04"
DEVICE_ARCH = "arm64v8"
BASE_IMAGE_NAME = f"ubuntu-{UBUNTU_VERSION}-preinstalled-desktop-arm64-rock-5c"
BASE_IMAGE_URL = (
    "https://github.com/Joshua-Riek/ubuntu-rockchip/releases/download/"
    f"v{UBUNTU_ROCKCHIP_VERSION}/{BASE_IMAGE_NAME}.img.xz"
)
# sha256 of the .img.xz above, as published next to it in the release
BASE_IMAGE_SHA256 = "1169bf903d4c8c9ae69eb98ee3c4a0db067788b3eb9c2c4fd6e3ed0f43786499"
OUTPUT_IMAGE_NAME = f"ubuntu-rockchip-v{DISK_IMAGE_VERSION}-rock-5c"
TEMPLATE_FILE_VALIDATOR = {
    f"{ROOT_PARTITION}:/data/autoboot/*.yaml": lambda *a, **kwa: validator_autoboot_stack(*a, **kwa),
    f"{ROOT_PARTITION}:/data/config/calibrations/*/default.yaml": lambda *a, **kwa: validator_yaml_syntax(*a, **kwa),
}
COMMAND_DIR = os.path.dirname(os.path.abspath(__file__))
DISK_TEMPLATE_DIR = os.path.join(COMMAND_DIR, "disk_template")
PROVISION_SCRIPT_NAME = "dt-provision.sh"
PROVISION_SCRIPT = os.path.join(COMMAND_DIR, "provision.sh")
# Duckietown HAT overlays and PCA9685 driver, installed by provision.sh
DTHUT_DIR = os.path.join(COMMAND_DIR, "dthut")
DTHUT_GUEST_DIR_NAME = "dt-dthut"

STACKS = ["robot/basics", "duckietown/duckiebot", "ros1/duckiebot"]
STACKS_BASE_DIR = os.path.join(COMMAND_DIR, "..", "..", "..", "stack", "stacks")

SUPPORTED_STEPS = [
    "download",
    "create",
    "mount",
    "fix",
    "resize",
    "upgrade",
    "docker",
    "setup",
    "finalize",
    "unmount",
    "compress",
]
MANDATORY_STEPS = ["create", "mount", "unmount"]

APT_PACKAGES_TO_INSTALL = [
    "docker.io",
    "docker-compose-v2",
    "openssh-server",
    "avahi-daemon",
    "netplan.io",
    "rsync",
    "nano",
    "htop",
    # provides `growpart`, used to grow the root partition at first boot
    "cloud-guest-utils",
    # provides `sgdisk`, used to move the backup GPT header at first boot
    "gdisk",
    # provides `inotifywait`, used to monitor inode events on trigger sockets
    "inotify-tools",
    # needed to be able to perform `docker login` on the device
    "gnupg2",
    "pass",
    # hardware access and debugging
    "i2c-tools",
    "gpiod",
    "v4l-utils",
    # compiles the DTHUT device tree overlays (see dthut/)
    "device-tree-compiler",
]
APT_PACKAGES_TO_HOLD = [
    # these cannot be safely updated from a chroot whose kernel is the build host's
    "linux-image-rockchip",
    "linux-headers-rockchip",
    "linux-rockchip",
    "u-boot-rock-5c",
    "aic8800-usb-dkms",
]
# Docker 29, the same version as the image's docker.io (29.1.3). dockerd 24 needs the legacy iptables
# NAT table, which recent kernels (e.g. the ROCK 5C's own 7.x build host) no longer provide: it exits
# with "failed to create NAT chain DOCKER" seconds after starting.
DIND_IMAGE_NAME = "docker:29.1.3-dind"
DEVICE_PLATFORM = "linux/arm64"


def _host_resolv_conf_source():
    for candidate in ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"):
        if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    raise FileNotFoundError("Could not find a usable host resolv.conf file.")


def _guest_path(partition, *parts):
    return os.path.join(PARTITION_MOUNTPOINT(partition), *parts)


def _guest_resolv_conf_target(partition):
    # /etc/resolv.conf is a relative symlink in the base image: resolve it inside the mounted root
    guest_resolv_conf = _guest_path(partition, "etc", "resolv.conf")
    if os.path.islink(guest_resolv_conf):
        guest_resolv_conf = os.path.realpath(guest_resolv_conf)
    if not guest_resolv_conf.startswith(PARTITION_MOUNTPOINT(partition) + os.sep):
        raise ValueError(f"The guest resolv.conf resolves outside of the disk image: {guest_resolv_conf}")
    run_cmd(["sudo", "mkdir", "-p", os.path.dirname(guest_resolv_conf)])
    if not os.path.exists(guest_resolv_conf):
        run_cmd(["sudo", "touch", guest_resolv_conf])
    return guest_resolv_conf


def _bind_mount(source, target):
    run_cmd(["sudo", "mkdir", "-p", os.path.dirname(target)])
    if not os.path.exists(target):
        if os.path.isdir(source):
            run_cmd(["sudo", "mkdir", "-p", target])
        else:
            run_cmd(["sudo", "touch", target])
    run_cmd(["sudo", "mount", "--bind", source, target])


def _umount_if_mounted(target):
    if os.path.ismount(target):
        run_cmd(["sudo", "umount", target])


class DTCommand(DTCommandAbs):

    help = "Prepares an .img disk file for a Radxa ROCK 5C"

    @staticmethod
    def command(shell: DTShell, args, **kwargs):
        parser = argparse.ArgumentParser()
        # define parser arguments
        parser.add_argument(
            "--steps",
            type=str,
            default=",".join(SUPPORTED_STEPS),
            help="List of steps to perform (comma-separated)",
        )
        parser.add_argument(
            "--no-steps", type=str, default="", help="List of steps to skip (comma-separated)"
        )
        parser.add_argument(
            "-o", "--output", type=str, default=None, help="The destination directory for the output files"
        )
        parser.add_argument(
            "--no-cache",
            default=False,
            action="store_true",
            help="Whether to use previously downloaded base ISO image/zip archive (download step)",
        )
        parser.add_argument(
            "--workdir", type=str, default=TMP_WORKDIR, help="(Optional) temporary working directory to use"
        )
        parser.add_argument(
            "--cache-target",
            type=str,
            default=None,
            help="Target (cached) step to start from",
        )
        parser.add_argument(
            "--cache-record",
            type=str,
            default=None,
            help="Step to cache",
        )
        parser.add_argument(
            "--push",
            default=False,
            action="store_true",
            help="Whether to push the final compressed image to the Duckietown Cloud Storage",
        )
        parser.add_argument(
            "--input-image",
            type=str,
            default=None,
            help="Path to a pre-downloaded/extracted disk image. "
                 "If provided, the download step will be skipped and this image will be used as the base.",
        )
        parsed = kwargs.get("parsed", None)
        if parsed is None:
            parsed = parser.parse_args(args=args)
        else:
            parsed = DTCommand._resolve_parsed([], parsed, parser=parser)
        stime = time.time()
        # check given steps
        f = lambda s: len(s) > 0
        parsed.steps = parsed.steps.split(",")
        parsed.steps = list(filter(f, parsed.steps))
        non_supported_steps = set(parsed.steps).difference(set(SUPPORTED_STEPS))
        if len(non_supported_steps):
            dtslogger.error(f"These steps are not supported: {non_supported_steps}")
            return
        # check given steps (to skip)
        parsed.no_steps = parsed.no_steps.split(",")
        parsed.no_steps = list(filter(f, parsed.no_steps))
        non_supported_steps = set(parsed.no_steps).difference(set(SUPPORTED_STEPS))
        if len(non_supported_steps):
            dtslogger.error(f"These steps are not supported: {non_supported_steps}")
            return
        # remove skipped steps
        if len(parsed.no_steps) > 0:
            skipped = set(parsed.steps).intersection(set(parsed.no_steps))
            parsed.steps = set(parsed.steps).difference(skipped)
            dtslogger.info(f"Skipping steps: [{', '.join(skipped)}]")
        # check steps caching
        if parsed.cache_target not in [None] + SUPPORTED_STEPS:
            dtslogger.error(f"Unknown step `{parsed.cache_target}`")
            return
        if parsed.cache_record not in [None] + SUPPORTED_STEPS:
            dtslogger.error(f"Unknown step `{parsed.cache_record}`")
            return
        # check dependencies
        check_cli_tools("xz", "sfdisk", "partprobe")
        # check if the output directory exists, create it if it does not
        if parsed.output is None:
            parsed.output = os.getcwd()
        if not os.path.exists(parsed.output):
            os.makedirs(parsed.output)
        # define output file template
        in_file_path = lambda ex: os.path.join(parsed.workdir, f"{BASE_IMAGE_NAME}.{ex}")
        input_image_name = BASE_IMAGE_NAME
        out_file_name = lambda ex: f"dt-{OUTPUT_IMAGE_NAME}.{ex}"
        out_file_path = lambda ex: os.path.join(parsed.output, out_file_name(ex))
        cached_step_file_path = lambda step, ex: os.path.join(
            parsed.output, "cache", out_file_name(ex) + f".{step}"
        )
        # handle custom input image
        custom_input_image = None
        if parsed.input_image is not None:
            custom_input_image = os.path.abspath(parsed.input_image)
            if not os.path.isfile(custom_input_image):
                dtslogger.error(f"Input image file not found: {custom_input_image}")
                return
            dtslogger.info(f"Using custom input image: {custom_input_image}")
        # get version
        distro = get_distro(shell)
        # create a virtual SD card object
        sd_card = VirtualSDCard(out_file_path("img"), DISK_IMAGE_PARTITION_TABLE)
        # this is the surgery plan that will be performed by the sd_card init command
        surgery_plan = []
        # define disk image origin (by default we use the upstream Ubuntu Rockchip image)
        # if a custom input image is provided, use it as the source
        disk_image_origin = in_file_path("img")
        if custom_input_image is not None:
            disk_image_origin = custom_input_image
        using_cached_step = False
        # this holds the stats that will be stored in /data/stats/disk_image/build.json
        stats = {
            "steps": {step: bool(step in parsed.steps) for step in SUPPORTED_STEPS},
            "version": DISK_IMAGE_VERSION,
            "input_name": input_image_name,
            "input_url": BASE_IMAGE_URL,
            "base_type": "Ubuntu Rockchip",
            "base_version": f"{UBUNTU_VERSION} (ubuntu-rockchip v{UBUNTU_ROCKCHIP_VERSION})",
            "environment": {
                "hostname": socket.gethostname(),
                "user": getpass.getuser(),
                "shell_version": shell_version,
                "commands_version": shell.get_commands_version(),
            },
            "modules": [
                DOCKER_IMAGE_TEMPLATE(
                    owner=module["owner"],
                    module=module["module"],
                    version=distro,
                    tag=module["tag"] if "tag" in module else None,
                    arch=DEVICE_ARCH,
                )
                for module in MODULES_TO_LOAD
            ],
            "template": {"directories": [], "files": []},
            "disk_size_gb": DISK_IMAGE_SIZE_GB,
            "stamp": time.time(),
            "stamp_human": datetime.now().isoformat(),
        }

        # create caching function
        def cache_step(step):
            if step != parsed.cache_record:
                return
            # cache step
            dtslogger.info(f"Caching step '{step}'...")
            cache_file_path = cached_step_file_path(step, "img")
            copy_file(out_file_path("img"), cache_file_path)
            dtslogger.info(f"Step '{step}' cached.")

        # use cached step
        if parsed.cache_target is not None:
            disk_image_origin = cached_step_file_path(parsed.cache_target, "img")
            if not os.path.isfile(disk_image_origin):
                dtslogger.error(f"No cached artifact found for step `{parsed.cache_target}`")
                return
            for step in SUPPORTED_STEPS[: SUPPORTED_STEPS.index(parsed.cache_target) + 1]:
                if step in MANDATORY_STEPS:
                    continue
                parsed.steps.discard(step)
            using_cached_step = True
        # verify that the input image exists only when create depends on a pre-existing source image
        if (
            "create" in parsed.steps
            and "download" not in parsed.steps
            and not os.path.isfile(disk_image_origin)
        ):
            dtslogger.error(
                f"Input image file not found at {disk_image_origin}. "
                f"Please ensure the 'download' step is included or provide a valid --input-image."
            )
            return

        # ---
        print()
        dtslogger.info(f"Steps to perform: {[s for s in SUPPORTED_STEPS if s in parsed.steps]}")
        #
        # STEPS:
        # ------>
        # Step: download
        if "download" in parsed.steps:
            dtslogger.info("Step BEGIN: download")
            # if a custom input image was provided, copy it to the working directory
            if custom_input_image is not None:
                dtslogger.info(f"Using provided input image: {custom_input_image}")
                # create temporary dir
                run_cmd(["mkdir", "-p", parsed.workdir])
                # copy custom image to standard location
                if not os.path.isfile(in_file_path("img")):
                    dtslogger.info(f"Copying input image to {in_file_path('img')}...")
                    copy_file(custom_input_image, in_file_path("img"))
                    dtslogger.info("Input image copied successfully")
                else:
                    dtslogger.info(f"Image already exists at {in_file_path('img')}, skipping copy")
            else:
                # standard download flow
                # clear cache (if requested)
                if parsed.no_cache:
                    dtslogger.info("Clearing cache")
                    if os.path.exists(parsed.workdir):
                        if parsed.workdir != TMP_WORKDIR:
                            dtslogger.warn(
                                "A custom working directory is being used. The flag "
                                "--no-cache does not have an effect in this case."
                            )
                        else:
                            shutil.rmtree(parsed.workdir)
                # create temporary dir
                run_cmd(["mkdir", "-p", parsed.workdir])
                # download the compressed image (if necessary)
                xz_path = in_file_path("img.xz")
                if not os.path.isfile(in_file_path("img")):
                    if not os.path.isfile(xz_path):
                        dtslogger.info(f"Downloading {BASE_IMAGE_URL}...")
                        try:
                            run_cmd(["wget", "--no-verbose", "--show-progress", "-O", xz_path, BASE_IMAGE_URL])
                        except BaseException:
                            run_cmd(["rm", "-f", xz_path])
                            raise
                    else:
                        dtslogger.info(f"Reusing cached compressed image [{xz_path}].")
                    # verify the download
                    dtslogger.info("Verifying the SHA256 checksum of the downloaded image...")
                    sha256 = _file_sha256(xz_path)
                    if sha256 != BASE_IMAGE_SHA256:
                        run_cmd(["rm", "-f", xz_path])
                        raise ValueError(
                            f"Checksum mismatch for {xz_path}: expected {BASE_IMAGE_SHA256}, got {sha256}. "
                            f"The corrupted file was deleted; run the command again to download it again."
                        )
                    # decompress
                    dtslogger.info("Extracting the disk image...")
                    try:
                        run_cmd(["xz", "--decompress", "--keep", "--threads=0", xz_path])
                    except BaseException:
                        run_cmd(["rm", "-f", in_file_path("img")])
                        raise
                else:
                    dtslogger.info(f"Reusing cached DISK image file [{in_file_path('img')}].")
            # ---
            cache_step("download")
            dtslogger.info("Step END: download\n")
        # Step: download
        # <------
        #
        # ------>
        # Step: create
        if "create" in parsed.steps:
            dtslogger.info("Step BEGIN: create")
            # check if the destination image already exists
            if os.path.exists(out_file_path("img")):
                msg = (
                    f"The destination file {out_file_path('img')} already exists. "
                    f"If you proceed, the file will be overwritten."
                )
                granted = ask_confirmation(msg)
                if not granted:
                    dtslogger.info("Aborting.")
                    return
            existing_loopdev = VirtualSDCard.find_loopdev(
                out_file_path("img"), quiet=True, include_deleted=True
            )
            if existing_loopdev:
                dtslogger.warning(
                    f"The destination file {out_file_path('img')} is still mounted to {existing_loopdev}. "
                    "Detaching it before overwrite."
                )
                sd_card.set_loopdev(existing_loopdev)
                sd_card.umount()
            # create empty disk image
            if not using_cached_step:
                dtslogger.info(f"Creating empty disk image [{out_file_path('img')}]")
                run_cmd(
                    [
                        "dd",
                        "if=/dev/zero",
                        f"of={out_file_path('img')}",
                        f"bs={1024 * 1024}",
                        f"count={1024 * DISK_IMAGE_SIZE_GB}",
                    ]
                )
                dtslogger.info("Empty disk image created!")
            # make copy of the disk image
            dtslogger.info(f"Copying [{disk_image_origin}] -> [{out_file_path('img')}]")
            run_cmd(
                [
                    "dd",
                    f"if={disk_image_origin}",
                    f"of={out_file_path('img')}",
                    f"bs={1024 * 1024}",
                    "" if using_cached_step else "conv=notrunc",
                ]
            )
            # flush buffer
            dtslogger.info("Flushing I/O buffer...")
            run_cmd(["sync"])
            # ---
            cache_step("create")
            dtslogger.info("Step END: create\n")
        # Step: create
        # <------
        #
        # ------>
        # Step: mount
        if "mount" in parsed.steps:
            dtslogger.info("Step BEGIN: mount")
            # check if the destination image is already mounted
            loopdev = VirtualSDCard.find_loopdev(out_file_path("img"))
            sd_card.set_loopdev(loopdev)
            if loopdev:
                dtslogger.warn(
                    f"The destination file {out_file_path('img')} already exists "
                    f"and is mounted to {sd_card.loopdev}, skipping the 'mount' step."
                )
            else:
                # mount disk image
                dtslogger.info(f"Mounting {out_file_path('img')}...")
                sd_card.mount()
                dtslogger.info(f"Disk {out_file_path('img')} successfully mounted " f"on {sd_card.loopdev}")
            # ---
            cache_step("mount")
            dtslogger.info("Step END: mount\n")
        # Step: mount
        # <------
        #
        # ------>
        # Step: fix
        if "fix" in parsed.steps:
            dtslogger.info("Step BEGIN: fix")
            # fix GPT partition table
            dtslogger.info(f"Fixing GPT partition table on [{sd_card.loopdev}]")
            # the base image is smaller than the output disk, so its backup GPT header is not at the end
            run_cmd(["sudo", "sfdisk", "--relocate", "gpt-bak-std", sd_card.loopdev])
            run_cmd(["sudo", "partprobe", sd_card.loopdev])
            dtslogger.info("Done!")
            # ---
            cache_step("fix")
            dtslogger.info("Step END: fix\n")
        # Step: fix
        # <------
        #
        # ------>
        # Step: resize
        if "resize" in parsed.steps:
            dtslogger.info("Step BEGIN: resize")
            # make sure that the disk is mounted
            if not sd_card.is_mounted():
                dtslogger.error(f"The disk {out_file_path('img')} is not mounted.")
                return
            # get root partition id
            root_device = sd_card.partition_device(ROOT_PARTITION)
            # resize root partition to take the entire disk
            try:
                run_cmd(
                    [
                        "sudo",
                        "parted",
                        "-s",
                        sd_card.loopdev,
                        "resizepart",
                        str(DISK_IMAGE_PARTITION_TABLE[ROOT_PARTITION]),
                        "100%",
                    ]
                )
                # force driver to reload file size
                run_cmd(["sudo", "losetup", "-c", sd_card.loopdev])
                # force kernel to re-read partition table by detaching and re-attaching
                # this is necessary after gdisk modifies the partition table
                run_cmd(["sudo", "losetup", "-d", sd_card.loopdev])
                # re-attach with -P to automatically discover partitions
                lodev_output = subprocess.check_output(
                    ["sudo", "losetup", "-f", "-P", "--show", out_file_path("img")]
                ).decode("utf-8").strip()
                sd_card.set_loopdev(lodev_output)
                # refresh udev to recognize new partition devices
                run_cmd(["sudo", "udevadm", "trigger"])
                # update root_device to use the new loop device
                root_device = sd_card.partition_device(ROOT_PARTITION)
            except subprocess.CalledProcessError as e:
                dtslogger.warning(
                    "Failed to re-read partition table. If running this command inside a container, "
                    "ensure you start it with the '--privileged' flag to allow access to loop devices and "
                    "partition management capabilities."
                )
                pass

            # show info about disk
            dtslogger.debug("\n" + run_cmd(["sudo", "fdisk", "-l", sd_card.loopdev], True))
            # fix file system
            run_cmd(["sudo", "e2fsck", "-f", "-p", root_device])
            # resize file system
            run_cmd(["sudo", "resize2fs", root_device])
            # ---
            cache_step("resize")
            dtslogger.info("Step END: resize\n")
        # Step: resize
        # <------
        #
        # ------>
        # Step: upgrade
        if "upgrade" in parsed.steps:
            dtslogger.info("Step BEGIN: upgrade")
            # make sure that the disk is mounted
            if not sd_card.is_mounted():
                dtslogger.error(f"The disk {out_file_path('img')} is not mounted.")
                return
            # check if the root disk device exists
            root_partition_disk = sd_card.partition_device(ROOT_PARTITION)
            if not os.path.exists(root_partition_disk):
                sd_card.umount()
                raise ValueError(f"Disk device {root_partition_disk} not found")
            # mount `root` partition
            sd_card.mount_partition(ROOT_PARTITION)
            mounted_targets = []
            # from this point on, if anything weird happens, unmount everything
            try:
                # emulate ARM64 only when the host cannot run it natively
                host_arch = platform.machine().lower()
                if host_arch not in {"aarch64", "arm64"}:
                    dtslogger.info(f"Host architecture is {host_arch}: setting up QEMU for ARM64 emulation")
                    _transfer_file(ROOT_PARTITION, ["usr", "bin", "qemu-aarch64-static"])
                    run_cmd(
                        ["docker", "run", "--rm", "--privileged", "multiarch/qemu-user-static:register", "--reset"]
                    )
                else:
                    dtslogger.info(f"Native ARM64 host detected ({host_arch}), skipping QEMU setup")
                # give the chroot the host's DNS configuration and the kernel filesystems
                guest_resolv_conf = _guest_resolv_conf_target(ROOT_PARTITION)
                _bind_mount(_host_resolv_conf_source(), guest_resolv_conf)
                mounted_targets.append(guest_resolv_conf)
                for source, parts in (
                    ("/proc", ["proc"]),
                    ("/sys", ["sys"]),
                    ("/dev", ["dev"]),
                    ("/dev/pts", ["dev", "pts"]),
                ):
                    target = _guest_path(ROOT_PARTITION, *parts)
                    _bind_mount(source, target)
                    mounted_targets.append(target)
                # make sure we can run ARM64 binaries in the chroot
                try:
                    run_cmd_in_partition(ROOT_PARTITION, "echo Hello from an ARM chroot", get_output=True)
                except (subprocess.CalledProcessError, OSError) as e:
                    dtslogger.error(
                        "Could not run an ARM64 binary inside the chroot. On non-ARM hosts, make sure that "
                        "the packages 'qemu-user-static' and 'binfmt-support' are installed.\n\n"
                        f"The full error is:\n\t{e}"
                    )
                    raise
                # provision the root filesystem (see provision.sh)
                guest_script = _guest_path(ROOT_PARTITION, "tmp", PROVISION_SCRIPT_NAME)
                guest_dthut = _guest_path(ROOT_PARTITION, "tmp", DTHUT_GUEST_DIR_NAME)
                run_cmd(["sudo", "cp", PROVISION_SCRIPT, guest_script])
                run_cmd(["sudo", "rm", "-rf", guest_dthut])
                run_cmd(["sudo", "cp", "-r", DTHUT_DIR, guest_dthut])
                try:
                    run_cmd_in_partition(
                        ROOT_PARTITION,
                        f"DT_APT_INSTALL='{' '.join(APT_PACKAGES_TO_INSTALL)}' "
                        f"DT_APT_HOLD='{' '.join(APT_PACKAGES_TO_HOLD)}' "
                        f"DT_DTHUT_DIR='/tmp/{DTHUT_GUEST_DIR_NAME}' "
                        f"bash /tmp/{PROVISION_SCRIPT_NAME}",
                    )
                finally:
                    run_cmd(["sudo", "rm", "-rf", guest_script, guest_dthut])
            except BaseException:
                for target in reversed(mounted_targets):
                    _umount_if_mounted(target)
                sd_card.umount_partition(ROOT_PARTITION)
                sd_card.umount()
                raise
            for target in reversed(mounted_targets):
                _umount_if_mounted(target)
            sd_card.umount_partition(ROOT_PARTITION)
            # ---
            cache_step("upgrade")
            dtslogger.info("Step END: upgrade\n")
        # Step: upgrade
        # <------
        #
        # ------>
        # Step: docker
        if "docker" in parsed.steps:
            dtslogger.info("Step BEGIN: docker")
            # Call the refactored function:
            step_docker(
                sd_card=sd_card,
                out_file_path=out_file_path,
                ROOT_PARTITION=ROOT_PARTITION,
                STACKS=STACKS,
                STACKS_BASE_DIR=STACKS_BASE_DIR,
                DEVICE_PLATFORM=DEVICE_PLATFORM,
                DIND_IMAGE_NAME=DIND_IMAGE_NAME,
                architecture=DEVICE_ARCH
            )
            cache_step("docker")
            dtslogger.info("Step END: docker\n")
        # Step: docker
        # <------
        #
        # ------>
        # Step: setup
        if "setup" in parsed.steps:
            dtslogger.info("Step BEGIN: setup")
            # from this point on, if anything weird happens, unmount the disk
            try:
                # make sure that the disk is mounted
                if not sd_card.is_mounted():
                    dtslogger.error(f"The disk {out_file_path('img')} is not mounted.")
                    return
                # find partitions to update
                partitions = disk_template_partitions(DISK_TEMPLATE_DIR)
                # put template objects inside the stats object
                for partition in partitions:
                    stats["template"]["directories"] = list(
                        map(
                            lambda u: u["relative"],
                            disk_template_objects(DISK_TEMPLATE_DIR, partition, "directory"),
                        )
                    )
                    stats["template"]["files"] = list(
                        map(
                            lambda u: u["relative"],
                            disk_template_objects(DISK_TEMPLATE_DIR, partition, "file"),
                        )
                    )
                # make sure that all the partitions are there
                for partition in partitions:
                    # check if the partition defined in the disk_template dir exists
                    if partition not in DISK_IMAGE_PARTITION_TABLE:
                        raise ValueError(f"Partition {partition} not declared in partition table")
                    # check if the corresponding disk device exists
                    partition_disk = sd_card.partition_device(partition)
                    if not os.path.exists(partition_disk):
                        raise ValueError(f"Disk device {partition_disk} not found")
                    # mount device
                    sd_card.mount_partition(partition)
                    # from this point on, if anything weird happens, unmount the disk
                    try:
                        dtslogger.info(f'Updating partition "{partition}":')
                        # create directory structure from disk template
                        dirs = disk_template_objects(DISK_TEMPLATE_DIR, partition, "directory")
                        for update in dirs:
                            dtslogger.info(f"- Creating directory [{update['relative']}]")
                            # create destination
                            run_cmd(["sudo", "mkdir", "-p", update["destination"]])
                        # copy stacks (APP only)
                        if partition == ROOT_PARTITION:
                            abs_stacks_base = os.path.abspath(STACKS_BASE_DIR)
                            for stack in STACKS:
                                origin = os.path.join(abs_stacks_base, stack + ".yaml")
                                destination = os.path.join(
                                    PARTITION_MOUNTPOINT(partition), AUTOBOOT_STACKS_DIR.lstrip("/"), stack + '.yaml'
                                )
                                relative = os.path.join(AUTOBOOT_STACKS_DIR, stack)
                                # # validate file
                                # validator = _get_validator_fcn(partition, relative)
                                # if validator:
                                #     dtslogger.debug(f"Validating file {relative}...")
                                #     validator(shell, origin, relative, arch=DEVICE_ARCH)
                                # create or modify file
                                effect = "MODIFY" if os.path.exists(destination) else "NEW"
                                dtslogger.info(f"- Updating file ({effect}) [{relative}]")
                                run_cmd(["sudo", "mkdir", "-p", os.path.dirname(destination)])
                                # copy new file
                                run_cmd(["sudo", "cp", origin, destination])
                                # add architecture as default value in the stack file
                                dtslogger.debug(
                                    "- Replacing '{ARCH}' with '{ARCH:-%s}' in %s"
                                    % (DEVICE_ARCH, destination)
                                )
                                replace_in_file("{ARCH}", "{ARCH:-%s}" % DEVICE_ARCH, destination)
                                # add registry as default value in the stack file
                                dtslogger.debug(
                                    "- Replacing '{REGISTRY}' with '{REGISTRY:-%s}' in %s"
                                    % (DEFAULT_REGISTRY, destination)
                                )
                                replace_in_file(
                                    "{REGISTRY}", "{REGISTRY:-%s}" % DEFAULT_REGISTRY, destination
                                )
                        # apply changes from disk_template
                        files = disk_template_objects(DISK_TEMPLATE_DIR, partition, "file")
                        for update in files:
                            # validate file
                            # validator = _get_validator_fcn(partition, update["relative"])
                            # if validator:
                                # dtslogger.debug(f"Validating file {update['relative']}...")
                                # validator(shell, update["origin"], update["relative"], arch=DEVICE_ARCH)
                            # create or modify file
                            effect = "MODIFY" if os.path.exists(update["destination"]) else "NEW"
                            dtslogger.info(f"- Updating file ({effect}) [{update['relative']}]")
                            # copy new file
                            run_cmd(["sudo", "cp", update["origin"], update["destination"]])
                            # get first line of file
                            file_first_line = get_file_first_line(update["destination"])
                            # only files containing a known placeholder will be part of the surgery
                            if file_first_line.startswith(FILE_PLACEHOLDER_SIGNATURE):
                                placeholder = file_first_line[len(FILE_PLACEHOLDER_SIGNATURE):]
                                # get stats about file
                                real_bytes, max_bytes = get_file_length(update["destination"])
                                # saturate file so that it occupies the entire pagefile
                                run_cmd(["sudo", "truncate", f"--size={max_bytes}", update["destination"]])
                                # store preliminary info about the surgery
                                surgery_plan.append(
                                    {
                                        "partition": partition,
                                        "partition_id": DISK_IMAGE_PARTITION_TABLE[partition],
                                        "path": update["relative"],
                                        "placeholder": placeholder,
                                        "offset_bytes": None,
                                        "used_bytes": real_bytes,
                                        "length_bytes": max_bytes,
                                    }
                                )
                        # special handling of the ROOT partition
                        if partition == ROOT_PARTITION:
                            # store stats before closing the [root] partition
                            stats_filepath = os.path.join(
                                PARTITION_MOUNTPOINT(partition), DISK_IMAGE_STATS_LOCATION
                            )
                            with open(out_file_path("stats"), "wt") as fout:
                                json.dump(stats, fout, indent=4, sort_keys=True)
                            run_cmd(["sudo", "cp", out_file_path("stats"), stats_filepath])
                            # setup services
                            run_cmd_in_partition(
                                ROOT_PARTITION,
                                "ln"
                                " -s -f"
                                " /etc/systemd/system/dt_init.service"
                                " /etc/systemd/system/multi-user.target.wants/dt_init.service",
                            )
                        # flush I/O buffer
                        dtslogger.info("Flushing I/O buffer...")
                        run_cmd(["sync"])
                        # ---
                        dtslogger.info(f"Partition {partition} updated!")
                    except Exception as e:
                        sd_card.umount_partition(partition)
                        raise e
                    # umount partition
                    sd_card.umount_partition(partition)
                # ---
            except Exception as e:
                dtslogger.debug(f"An error occurred: {str(e)}")
                sd_card.umount()
                raise e
            # finalize surgery plan
            dtslogger.info("Locating files for surgery in the disk image...")
            placeholders = find_placeholders_on_disk(out_file_path("img"))
            for i in range(len(surgery_plan)):
                full_placeholder = f"{FILE_PLACEHOLDER_SIGNATURE}{surgery_plan[i]['placeholder']}"
                # check if the placeholder was found
                if full_placeholder not in placeholders:
                    raise ValueError(
                        f'The string "{full_placeholder}" '
                        f"was not found in the disk image {out_file_path('img')}"
                    )
                # update surgery plan
                surgery_plan[i]["offset_bytes"] = placeholders[full_placeholder]
            dtslogger.info("All files located successfully!")
            # ---
            cache_step("setup")
            dtslogger.info("Step END: setup\n")
        # Step: setup
        # <------
        #
        # ------>
        # Step: finalize
        if "finalize" in parsed.steps:
            dtslogger.info("Step BEGIN: finalize")
            # compute image sha256
            dtslogger.info(f"Computing SHA256 checksum of {out_file_path('img')}...")
            disk_image_sha256 = sd_card.disk_image_sha()
            dtslogger.info(f"SHA256: {disk_image_sha256}")
            # store surgery plan and other info
            dtslogger.info(f"Storing metadata in {out_file_path('json')}...")
            metadata = {
                "version": DISK_IMAGE_VERSION,
                "disk_image": os.path.basename(out_file_path("img")),
                "sha256": disk_image_sha256,
                "surgery_plan": surgery_plan,
            }
            with open(out_file_path("json"), "wt") as fout:
                json.dump(metadata, fout, indent=4, sort_keys=True)
            dtslogger.info("Done!")
            # ---
            cache_step("finalize")
            dtslogger.info("Step END: finalize\n")
        # Step: finalize
        # <------
        #
        # ------>
        # Step: unmount
        if "unmount" in parsed.steps:
            dtslogger.info("Step BEGIN: unmount")
            # flush I/O buffers before unmounting
            dtslogger.info("Syncing filesystem buffers...")
            run_cmd(["sync"])
            sd_card.umount()
            cache_step("unmount")
            dtslogger.info("Step END: unmount\n")
        # Step: unmount
        # <------
        #
        # ------>
        # Step: compress
        if "compress" in parsed.steps:
            dtslogger.info("Step BEGIN: compress")
            if os.path.isfile(out_file_path("zip")):
                dtslogger.info(f"Reusing existing ZIP file [{out_file_path('zip')}], skipping compression.")
            else:
                dtslogger.info("Compressing disk image...")
                run_cmd(["zip", "-j", out_file_path("zip"), out_file_path("img"), out_file_path("json")])
                dtslogger.info("Done!")
            cache_step("compress")
            dtslogger.info("Step END: compress\n")
        # Step: compress
        # <------
        
        if parsed.push:
            if "compress" not in parsed.steps:
                dtslogger.warning("The step 'compress' was not performed. No artifacts to push.")
                return
            step_push(shell, out_file_name("zip"), out_file_path("zip"))
        
        dtslogger.info(f"Completed in {human_time(time.time() - stime)}")

    @staticmethod
    def complete(shell, word, line):
        return []


def _file_sha256(path, chunk_size=16 * 1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as fin:
        for chunk in iter(lambda: fin.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _get_validator_fcn(partition, path):
    return get_validator_fcn(TEMPLATE_FILE_VALIDATOR, partition, path)


def _transfer_file(partition, location):
    return transfer_file(DISK_TEMPLATE_DIR, partition, location)
