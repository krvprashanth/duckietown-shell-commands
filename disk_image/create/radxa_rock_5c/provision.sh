#!/usr/bin/env bash
#
# Runs inside a chroot of the Radxa ROCK 5C root filesystem during the `upgrade` step of
# `dts disk_image create radxa_rock_5c`. It turns the Ubuntu Rockchip desktop image into a
# headless base for a Duckietown robot.
#
# Inputs (environment):
#   DT_APT_INSTALL  space-separated packages to install
#   DT_APT_HOLD     space-separated packages to keep at their current version while installing
#   DT_DTHUT_DIR    directory holding the DTHUT overlays and PCA9685 driver (see dthut/)
#
set -euxo pipefail

export DEBIAN_FRONTEND=noninteractive
APT_OPTS=(
    -o Acquire::ForceIPv4=true
    -o Dpkg::Options::=--force-confdef
    -o Dpkg::Options::=--force-confold
)
read -r -a TO_INSTALL <<< "${DT_APT_INSTALL:-}"
read -r -a TO_HOLD <<< "${DT_APT_HOLD:-}"
DTHUT_DIR="${DT_DTHUT_DIR:?DT_DTHUT_DIR must point to the dthut/ directory}"

# 1. Boot to a console, with fresh package lists: the image's own lists are as old as the image,
#    and the mirror no longer has every version they name.
systemctl set-default multi-user.target
apt-get update "${APT_OPTS[@]}"

# 2. Remove the graphical first-run wizard and the temporary user it logs in as.
#    Left in place, a headless robot would wait forever at the wizard.
apt-get purge --yes "${APT_OPTS[@]}" oem-config oem-config-gtk
if id oem >/dev/null 2>&1; then
    userdel oem
    rm -rf /home/oem
fi
rm -rf /var/lib/oem-config

# 3. Remove the desktop (GNOME, Xorg, Chromium, LibreOffice, snapd, input methods, CJK fonts),
#    about 1.8 GB of packages plus ~400 MB of stored snaps.
#    `ubuntu-desktop-rockchip` also pulls in the board support (firmware, U-Boot integration,
#    camera and video acceleration) and the robot's network stack, so those are marked as
#    manually installed first: removing the desktop metapackages must not autoremove them.
#    The board boots through U-Boot and /boot/extlinux, so removing grub here is safe.
KEEP_PACKAGES=(
    # kernel, bootloader, first-boot partition growth
    linux-rockchip linux-image-rockchip linux-headers-rockchip linux-sound-base
    u-boot-rock-5c u-boot-menu u-boot-tools cloud-initramfs-growroot cryptsetup-initramfs
    # board support: firmware, Wi-Fi driver, camera ISP, hardware video codecs
    ubuntu-rockchip-settings rockchip-firmware linux-firmware wireless-regdb
    aic8800-usb-dkms dkms
    camera-engine-rkaiq-rk3588 rockchip-multimedia-config libv4l-rkmpp gstreamer1.0-rockchip1
    # networking and remote access
    network-manager wpasupplicant avahi-daemon libnss-mdns openssh-server
    bluez rfkill usb-modeswitch usb-modeswitch-data
    # base system and tools
    ubuntu-minimal ubuntu-standard sudo curl git htop lm-sensors fake-hwclock mtd-utils
)
DESKTOP_PACKAGES=(
    ubuntu-desktop-rockchip ubuntu-desktop ubuntu-desktop-minimal ubuntu-rockchip-settings-desktop
    ubuntu-session gdm3 gnome-shell gnome-session-bin xwayland xserver-xorg-core
    snapd chromium-browser libreoffice-core ibus yaru-theme-icon fonts-noto-cjk
    ubuntu-wallpapers ubuntu-docs mpv speech-dispatcher pocketsphinx-en-us
    # marked as manually installed in the image, so autoremove alone keeps them; left behind,
    # they make apt install substitutes (metacity, notification-daemon, policykit-1-gnome,
    # libreoffice-core-nogui) in the middle of the purge
    '?name(^ubiquity)' '?name(^libreoffice)' '?name(^libuno-)' python3-uno ure uno-libs-private
    fonts-opensymbol network-manager-gnome update-manager update-notifier rhythmbox
)
apt-mark manual "${KEEP_PACKAGES[@]}"
# removing the desktop must never install a new package: check with a dry run first.
# Upgrades of installed packages are fine ("Inst name [old version] (new version)");
# a new package has no "[old version]": "Inst name (version)".
SUBSTITUTES="$(apt-get purge --simulate --autoremove "${APT_OPTS[@]}" "${DESKTOP_PACKAGES[@]}" | grep -E '^Inst [^ ]+ \(' || true)"
if [ -n "${SUBSTITUTES}" ]; then
    echo "Removing the desktop would install these packages; add what depends on them to DESKTOP_PACKAGES:" >&2
    echo "${SUBSTITUTES}" >&2
    exit 1
fi
apt-get purge --yes --autoremove "${APT_OPTS[@]}" "${DESKTOP_PACKAGES[@]}"
rm -rf /snap /var/snap /var/lib/snapd /var/cache/snapd /root/snap /home/*/snap
# keep snapd from coming back as a dependency of a later install
cat > /etc/apt/preferences.d/no-snapd.pref <<'EOF'
Package: snapd
Pin: release *
Pin-Priority: -10
EOF

# 4. Create the `duckie` user (uid 1000, as on the other Duckietown images).
#    The account stays locked until `dts init_sd_card` provides a password hash.
if ! id duckie >/dev/null 2>&1; then
    useradd --create-home --uid 1000 --shell /bin/bash duckie
fi
for group in sudo adm video render audio dialout plugdev input netdev i2c gpio spi; do
    getent group "${group}" >/dev/null || groupadd --system "${group}"
    usermod --append --groups "${group}" duckie
done
usermod --lock duckie

# 5. Install packages. Kernel, bootloader and the out-of-tree Wi-Fi driver are held so that
#    this chroot (whose `uname -r` is the build host's kernel) does not rebuild or replace them.
apt-get update "${APT_OPTS[@]}"
if [ "${#TO_HOLD[@]}" -gt 0 ]; then
    apt-mark hold "${TO_HOLD[@]}"
fi
if [ "${#TO_INSTALL[@]}" -gt 0 ]; then
    apt-get install --yes --no-install-recommends "${APT_OPTS[@]}" "${TO_INSTALL[@]}"
fi
if [ "${#TO_HOLD[@]}" -gt 0 ]; then
    apt-mark unhold "${TO_HOLD[@]}"
fi
apt-get autoremove --yes "${APT_OPTS[@]}"
apt-get clean

# 6. Services a robot needs from its first boot.
systemctl enable ssh.service avahi-daemon.service docker.service

# 7. Duckietown HAT (DTHUT v4.0). The Raspberry Pi gets these through dtoverlay= lines;
#    here the same devices come from device tree overlays applied by U-Boot:
#      rk3588-i2c8-m2  (vendor) hardware I2C on header pins 3/5   -> /dev/i2c-8
#      i2c8-pca9548    PCA9548A multiplexer at 0x70 on i2c-8      -> 8 channel buses
#      i2c3-gpio       bit-banged I2C on header pins 19/21        -> /dev/i2c-3
#      i2c3-pca9685    PCA9685 PWM controller at 0x40 on i2c-3    (needs i2c3-gpio first)
#      spi0-ws2812     SPI0 MOSI on header pin 12 for the LEDs    -> /dev/spidev0.0
#    The overlays live in /boot/dthut, outside the per-kernel firmware directory, so they
#    survive kernel upgrades.
mapfile -t KERNELS < <(find /lib/modules -mindepth 1 -maxdepth 1 -type d -name '*-rockchip' -printf '%f\n' | sort -V)
[ "${#KERNELS[@]}" -gt 0 ] || { echo "no Rockchip kernel found in /lib/modules" >&2; exit 1; }
KERNEL_LATEST="${KERNELS[-1]}"

OVERLAY_DIR=/boot/dthut
mkdir -p "${OVERLAY_DIR}"
cp "/lib/firmware/${KERNEL_LATEST}/device-tree/rockchip/overlay/rk3588-i2c8-m2.dtbo" "${OVERLAY_DIR}/"
for dts in "${DTHUT_DIR}"/overlays/*.dts; do
    dtc -q -@ -I dts -O dtb -o "${OVERLAY_DIR}/$(basename "${dts}" .dts).dtbo" "${dts}"
done
# order matters: i2c3-pca9685 attaches to the bus that i2c3-gpio creates
mkdir -p /etc/u-boot-menu/conf.d
cat > /etc/u-boot-menu/conf.d/50-duckietown-dthut.conf <<EOF
# Duckietown HAT overlays, applied by U-Boot in this order (see /boot/dthut).
# Run \`sudo u-boot-update\` after changing this file.
U_BOOT_FDT_OVERLAYS_DIR="${OVERLAY_DIR}"
U_BOOT_FDT_OVERLAYS="rk3588-i2c8-m2.dtbo i2c8-pca9548.dtbo i2c3-gpio.dtbo i2c3-pca9685.dtbo spi0-ws2812.dtbo"
EOF
u-boot-update
# u-boot-update skips overlays it cannot find without failing: make sure all five made it
for dtbo in rk3588-i2c8-m2 i2c8-pca9548 i2c3-gpio i2c3-pca9685 spi0-ws2812; do
    grep -q "^[[:space:]]*fdtoverlays .*${OVERLAY_DIR}/${dtbo}\.dtbo" /boot/extlinux/extlinux.conf \
        || { echo "overlay ${dtbo} missing from /boot/extlinux/extlinux.conf" >&2; exit 1; }
done

# The vendor kernel has no PCA9685 driver: build it with DKMS for every installed kernel,
# and let DKMS rebuild it when a new kernel is installed. udev loads it at boot from the
# overlay's `nxp,pca9685-pwm` compatible, like i2c-gpio and i2c-mux-pca954x.
PCA9685_VERSION="$(sed -n 's/^PACKAGE_VERSION="\(.*\)"$/\1/p' "${DTHUT_DIR}/pwm-pca9685/dkms.conf")"
PCA9685_SRC="/usr/src/pwm-pca9685-${PCA9685_VERSION}"
rm -rf "${PCA9685_SRC}"
cp -r "${DTHUT_DIR}/pwm-pca9685" "${PCA9685_SRC}"
if [ -z "$(dkms status "pwm-pca9685/${PCA9685_VERSION}")" ]; then
    dkms add "pwm-pca9685/${PCA9685_VERSION}"
fi
for kernel in "${KERNELS[@]}"; do
    dkms install --force "pwm-pca9685/${PCA9685_VERSION}" -k "${kernel}"
    modinfo -k "${kernel}" pwm-pca9685 | grep -q "^vermagic:[[:space:]]*${kernel} " \
        || { echo "pwm-pca9685 not installed for ${kernel}" >&2; exit 1; }
done
