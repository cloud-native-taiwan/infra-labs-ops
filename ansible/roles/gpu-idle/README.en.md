# gpu-idle

Keeps idle passthrough GPUs in their low-power state (P8) while Nova users can still start GPU instances at any time.

## Why

An NVIDIA GPU bound to `vfio-pci` with no guest never reaches P8, because only the NVIDIA driver puts it there. D3hot does not help. Measured on 2026-12-26:

| Host | Cards | `vfio-pci` only | Driver loaded, idle |
|---|---|---|---|
| openstack04 | 2x Tesla T10 | ~345 W | ~268 W |
| openstack05 | RTX A5000 | ~302 W | ~278 W |

## How it works

- `gpu-idle@<pci address>.service` runs a holder: a 1 vCPU / 2 GB VM without a network that only loads the NVIDIA driver. It is not a Nova instance, so Nova sees the card as free.
- libvirt calls the `qemu` hook before a guest starts (`prepare`). The hook stops the holder of each card the guest asks for and marks the card as claimed. If a card is not free in time, the guest start fails.
- After the guest is gone (`release`), the hook removes the claim and starts the holder again, with a 30 second delay so a hard reboot does not hand the card back and forth.
- Holders stop and start with `nova_libvirt`. Without a live hook a holder does not start; it retries every 30 seconds, so a missing hook costs power, not guest starts.
- QEMU runs from the `nova-libvirt` Kolla image. Do not install QEMU on the host: it can change the group of `/dev/kvm`, which `nova_libvirt` relies on.

## Deploy

1. Add the PCI addresses to `gpu_idle_devices` in the host's `host_vars`, and the host to `[gpu-idle]` in `kolla/multinode` (this mounts the hook).
2. `ansible-playbook playbooks/setup-gpu-idle.yml --limit <host>` installs the files and builds the holder image (about 5 minutes).
3. `kolla-ansible -i kolla/multinode --configdir kolla reconfigure --tags nova --limit <host>` recreates `nova_libvirt` with the hook. libvirt only loads a hook that exists when it starts.
4. Run step 2 again. It starts the holders only when libvirt runs the hook.

After an OpenStack upgrade, update `gpu_idle_qemu_image` (a test compares it with `kolla/globals.yml`) and run step 2.

## Check

```bash
systemctl status 'gpu-idle@*'
journalctl -u gpu-idle@0000:81:00.0 | grep NVIDIA   # P-state and watts, one minute after start
sudo racadm getsensorinfo | grep -E 'PrimaryGPUTemp|PWRConsumption'
```

## Limits

- Suspending a GPU instance leaves its card claimed, so the card stays in high idle power until an instance next uses and releases it.
- After a host reboot, a GPU instance that was suspended may not resume, because the holder has its card. Hard reboot the instance instead.
- A holder's container disappears on every handover; `KollaContainerDown` ignores `gpu-idle-*` for that reason.
- To swap a card, remove its address from `gpu_idle_devices` and run the playbook first; that stops and disables its holder.
