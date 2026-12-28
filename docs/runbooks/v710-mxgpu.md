# Radeon PRO V710 with MxGPU on openstack04

`openstack04` (PowerEdge R7515) has an AMD Radeon PRO V710, shared between VMs
through SR-IOV with AMD's GIM host driver, and one Tesla T10.

| Slot | Card | PCI address |
|---|---|---|
| 3 (Gen4 x16) | V710 | `c6:00.0`, VFs from `c6:02.0` |
| 2 (Gen3) | Tesla T10 | `81:00.0` |

AMD supports V710 hosts on Ubuntu 24.04 and 26.04 only ([release notes][rel]).
Debian 13 works in the tests below, but AMD does not test it.

## Tested on 2026-12-28

GIM 9.4.0.K, kernel 6.12.122, BIOS 2.26.0, one VF, a libvirt VM outside Nova with
Ubuntu 24.04, `amdgpu-dkms` 31.70.1 and ROCm 10.2:

- The guest sees 26000 MB and 54 compute units. `clpeak` reaches about 16 TFLOPS
  single precision and 370 GB/s memory bandwidth.
- The VF works again after the VM was killed and started again, twice.
- Both the `q35` and `pc` (i440fx) machine types work, with OVMF.
- The number of VFs changes while GIM stays loaded (1, 2, 4 and back to 1).
- Idle power is 15 W with a guest driver on the VF and 15 W with no VM. The V710
  needs no `gpu-idle` holder; the T10 does.

Not tested: several VFs in use at once, and load for longer than two minutes.

## Setup

- BIOS: `SriovGlobalEnable=Enabled`. IOMMU and above-4G decoding were already on.
  Resizable BAR is not needed: GIM resizes the VF BAR itself.
- `modprobe.blacklist=amdgpu` in the GRUB config keeps amdgpu off the card.
- `ansible/playbooks/setup-mxgpu.yml` installs GIM through DKMS and loads it at
  boot with `mxgpu_vf_num` VFs. AMD's package does not build on Debian as shipped
  ([issue 11][i11]); `/etc/dkms/gim.conf` corrects the build command.
- `ansible/playbooks/gpu-monitor.yml` raises the fans for both cards. iDRAC does
  not report the V710, so its temperature comes from `amd-smi`.

## Change the number of VFs

No reboot, driver reload or Nova config change is needed. The card supports 1 to
12 VFs, which share its 26 GB equally.

**Every VF is removed and created again, so none may be in use.** First delete or
shelve every instance that has one. A stopped instance still owns its VF in Nova.

```bash
sudo amd-smi set --num-vf=2 -g=0
lspci -nnk -d 1002:7461                   # one line per VF
```

Then set `mxgpu_vf_num` in `ansible/host_vars/openstack04.yml` to the same number
and run `setup-mxgpu.yml`, or the next boot goes back to the old one.

Nova matches VFs by product ID and rereads the device list about once a minute.
All VFs look the same to Nova: a flavor asks for one VF, not for an amount of GPU
memory, so what a flavor delivers changes with the number of VFs.

## Nova

`kolla/config/nova/openstack04/nova.conf` has the `device_spec` and the
`AMD-V710-VF` alias, and `kolla/config/nova/nova-api.conf` has the same alias.
Both need it, see the comment in the first one.

1. Pull on the deploy host, then run this for all three controllers, because
   nova-api validates the alias:

   ```bash
   kolla-ansible reconfigure -i /etc/kolla/multinode \
     --vault-password-file /etc/kolla/ansible_vault_pass --tags nova --limit control
   ```

   Guests keep running.
2. Create a flavor with `pci_passthrough:alias=AMD-V710-VF:1`.
3. Boot an Ubuntu 24.04 guest and install [ROCm][rocm] and AMD's driver. The cloud
   image also needs `linux-modules-extra-$(uname -r)`. Run `rocminfo`, hard-reboot
   the instance and run it again.
4. Add `AMD-V710-VF` to `GPU_RATE_HOUR` in `tools/usage_reports/scripts/rate.py`
   and to [cloudkitty-rate-card.md](cloudkitty-rate-card.md). Until then the GPU
   is not billed.

## Checks after a reboot or kernel update

```bash
sudo dkms status gim                      # lists the running kernel
sudo dmesg | grep 'AMD GIM is Running'
sudo amd-smi static -g=0 --num-vf
sudo amd-smi metric --temperature --csv
```

| Message | Meaning | Try |
|---|---|---|
| `not enough MMIO resources for SR-IOV` | Not enough address space for the VFs | Add `pci=realloc` to `grub_cmdline_linux` in `host_vars/openstack04.yml`, run `pci-pass.yml --limit openstack04`, reboot |
| No SR-IOV support | BIOS setting was reset | Check `SriovGlobalEnable` |
| Firmware or PSP timeout | Card did not initialise | Full power cycle, not a warm reboot |

## Known risks

- AMD lists VF reset timeouts on the V710 that may need a **server power cycle**
  ([release notes][rel]). openstack04 is also a controller and a Ceph OSD host.
- A new kernel rebuilds GIM through DKMS. If the build failed, that kernel boots
  without VFs.

## Rollback

1. Delete or shelve every instance that uses a VF, then `sudo modprobe -r gim`.
2. Remove the V710 lines from both Nova files and reconfigure again.
3. `sudo apt purge gim-dkms`, and delete `/etc/dkms/gim.conf`,
   `/etc/modprobe.d/gim.conf` and `/etc/modules-load.d/gim.conf`.
4. Remove `mxgpu_vf_num` and the blacklist from `host_vars/openstack04.yml`, run
   `pci-pass.yml --limit openstack04`, and reboot.

To put a second T10 back, add its address to `gpu_idle_devices` and follow the
[gpu-idle README](../../ansible/roles/gpu-idle/README.en.md).

[rel]: https://github.com/amd/MxGPU-Virtualization/releases/tag/9.4.0.K
[i11]: https://github.com/amd/MxGPU-Virtualization/issues/11
[rocm]: https://rocm.docs.amd.com/en/latest/install/rocm.html
