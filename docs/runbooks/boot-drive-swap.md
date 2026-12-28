# Boot drive swap: openstack04 to a single SAS SSD

Move `openstack04` from its mirrored pair of 900 GB 15K hard drives to one
800 GB Seagate 1200 SAS SSD, during a full-cluster shutdown
([cluster-power.md](cluster-power.md)).

This copies files with `rsync` instead of cloning with Clonezilla. The SSD is
smaller than the old root partition, so a clone would first need the only good
copy shrunk. Here the old disks are only read, and stay usable for rollback.

**Done on 2026-12-28.** openstack04 now boots from the SSD, and both old disks
are out of the server. They are stale: never boot them next to the running
cluster. The steps below are kept for the next swap. Not done that day: the
second reboot in step 5, to prove that the host boots unattended.

## The host before the swap

- `/` is `/dev/md0p3`, a partition inside the RAID1 array `md0`.
- The EFI partition is **not** mirrored. It exists only on one disk (`sdb2`).
- `/etc/fstab` mounts by label. The SSD gets new labels, so the old and new
  filesystems are never confused.
- Docker has `live-restore` on: stopping Docker leaves containers running.
  Stop the containers themselves before the final copy.
- Afterwards there is no mirror. If the SSD dies, this host has to be rebuilt
  while openstack01/02 carry MariaDB and the Ceph monitors.

Device names change between boots. `NEW` below must be the SSD. Check its
serial number every time you set it.

## 1. Before the window

The cluster can stay up. Fit the SSD in a free bay, then as root on
openstack04:

```bash
apt install dosfstools          # mkfs.vfat is not installed
lsblk -do NAME,SIZE,MODEL,SERIAL
NEW=/dev/sdX                    # the Seagate 1200, matched by serial
lsblk "$NEW"                    # must show no partitions in use
smartctl -a "$NEW"              # health OK, low "Percentage used endurance"
blockdev --getss "$NEW"         # must print 512
```

If the sector size is 520, install `sg3-utils` and run
`sg_format --format --size=512 "$NEW"`. It erases the drive and can take a
long time.

Partition the SSD. **This erases `$NEW`.**

```bash
sgdisk --zap-all "$NEW"
sgdisk -n1:0:+1G -t1:ef00 -n2:0:0 -t2:8300 "$NEW"
partprobe "$NEW" 2>/dev/null || blockdev --rereadpt "$NEW"
mkfs.vfat -F 32 -n ESP_SSD "${NEW}1"
mkfs.ext4 -L root-ssd "${NEW}2"
```

Make a first copy. It only shortens the window. **Do not boot from it**: the
databases are being written while it runs.

```bash
mkdir -p /mnt/new
mount LABEL=root-ssd /mnt/new
ionice -c3 rsync -aHAXSx --numeric-ids --exclude=/swapfile.swap / /mnt/new/
```

Exit code 24 (files vanished) is normal here.

If there is no free bay, skip this section. During the window, remove the old
disk that does **not** hold the EFI partition, fit the SSD there, and run this
section then. The old array keeps working with one disk.

## 2. Shut the cluster down

Run `cluster-shutdown.yml` as described in
[cluster-power.md](cluster-power.md). It records the running VMs and keeps
them off through reboots. Do not run `cluster-startup.yml` until all the
hardware work is finished.

## 3. Final copy

Power openstack04 on from the **old** disks and log in over `eno8303`
(192.168.0.24). Stop every container, then block Docker until the next reboot:

```bash
systemctl stop 'kolla-*-container.service' 'ceph-*.service' ceph.target
docker ps -q | xargs -r docker stop -t 60
docker ps                       # must list nothing; repeat the stop if not
systemctl mask --runtime --now docker.socket docker.service containerd.service
pgrep -al 'mariadbd|qemu|ceph-|beam|java'   # must print nothing
```

Do not continue while any of those processes is running.

If `/proc/mdstat` shows a resync, it competes with the copy. Slow it down with
`echo 2000 > /sys/block/md0/md/sync_speed_max`, and write `system` to the same
file after the copy.

```bash
mkdir -p /mnt/new
mountpoint -q /mnt/new || mount LABEL=root-ssd /mnt/new
findmnt /mnt/new                # SOURCE must be the SSD
ls -A /mnt/new/boot/efi         # must be empty: --delete would wipe a mounted ESP
rsync -aHAXSx --numeric-ids --delete --exclude=/swapfile.swap / /mnt/new/
echo $?                         # must be 0
```

`--delete` matters: it also removes the "enabled" links of units that the
shutdown playbook disabled, so the SSD does not start them at boot.

## 4. Make the SSD bootable

```bash
mount LABEL=ESP_SSD /mnt/new/boot/efi
fallocate -l 8G /mnt/new/swapfile.swap
chmod 600 /mnt/new/swapfile.swap
mkswap /mnt/new/swapfile.swap
sed -i 's/^LABEL=cloudimg-rootfs /LABEL=root-ssd /; s/^LABEL=MKFS_ESP /LABEL=ESP_SSD /' /mnt/new/etc/fstab
cat /mnt/new/etc/fstab          # root-ssd on /, ESP_SSD on /boot/efi, swapfile

for d in dev proc sys run; do
  mount --rbind "/$d" "/mnt/new/$d" && mount --make-rslave "/mnt/new/$d"
done
chroot /mnt/new /bin/bash
```

Inside the chroot:

```bash
grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=debian
grub-install --target=x86_64-efi --efi-directory=/boot/efi --removable
update-initramfs -u -k all
update-grub
exit
```

Check before powering off:

```bash
SSD_UUID=$(blkid -s UUID -o value -t LABEL=root-ssd)
grep -c "root=UUID=$SSD_UUID" /mnt/new/boot/grub/grub.cfg          # 1 or more
grep -c 4c6e0a8b-2fcd-45ec-9587-b8a7329b17cc /mnt/new/boot/grub/grub.cfg  # 0: old root
ls /mnt/new/boot/efi/EFI/debian/grubx64.efi /mnt/new/boot/efi/EFI/BOOT/BOOTX64.EFI
efibootmgr
V=/var/lib/docker/volumes/mariadb/
rsync -aHAXSxnic --delete "$V" "/mnt/new$V"   # compares checksums; must print nothing
```

Unmount the SSD and check the filesystem:

```bash
sync; umount -R /mnt/new
ls /sys/fs/ext4                 # the SSD partition must not be listed
```

If the SSD partition is still listed, services that started while it was
mounted (udevd, logind, chronyd, exim4) hold a private copy of the mount.
Find them with `grep -l ' /mnt/new' /proc/[0-9]*/mountinfo`, and run
`nsenter -t <pid> -m umount -R /mnt/new` for each. Continue only when the
partition is gone from the list:

```bash
e2fsck -fp "$(blkid -L root-ssd)"   # exit code 0 or 1 is fine
poweroff
```

## 5. Boot from the SSD

1. Pull **both** old disks. Label them with the host, the date, and which one
   holds the EFI partition. Do not wipe them.
2. Disconnect any iDRAC virtual media, then power on. If the SSD is not
   chosen, use the Dell boot menu. On 2026-12-28 one boot stopped at a red
   screen (UEFI0011, a fault in `UsbBusDxe.efi`) and it has not come back
   since. The cause was not confirmed; virtual media is the suspect.
3. Check:

```bash
findmnt / /boot/efi             # both on the SSD
swapon --show
systemctl --failed
systemctl is-enabled kolla-mariadb-container.service \
  kolla-nova_compute-container.service kolla-haproxy-container.service  # all disabled
docker exec nova_libvirt virsh list    # no VMs
```

Reboot once more to prove it boots unattended. When all the maintenance is
finished, run `cluster-startup.yml`.

## Rollback

Roll back only before `cluster-startup.yml` runs. MariaDB is still stopped then.
The Ceph monitor and RabbitMQ do start at boot, so check that both rejoin their
peers afterwards. Once startup has run, the old disks are stale: fix the SSD
instead, or rebuild the host. **Never boot the old disks next to a running
cluster.**

1. Power off, remove the SSD, and refit both old disks.
2. In the Dell boot menu choose to boot from a file, and pick
   `\EFI\debian\grubx64.efi` on the old EFI partition. Do not use
   `\EFI\BOOT\BOOTX64.EFI`: it dates from 2023, and the GRUB config beside it
   names a kernel that is no longer installed.
3. Restore the boot entry with `grub-install --bootloader-id=debian`.

## Afterwards

- `CephNodeDiskspaceWarning` can fire for `/mnt/new` for up to 48 h after the
  SSD was last mounted there. The rule projects the last 48 h of free space
  forward, so it reads the copy as a disk filling up. Check `df -h /`, then
  silence that mount point or wait.
- Watch wear: `smartctl -a` on the SSD, "Percentage used endurance indicator".
- Keep the old disks until the cluster has run well for a few weeks.
- To add a mirror later, use a second SSD. An old hard drive in the mirror
  would slow every database write again.
