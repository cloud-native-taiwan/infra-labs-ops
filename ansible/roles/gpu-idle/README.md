# gpu-idle

讓閒置的 passthrough GPU 維持在低功耗狀態（P8），同時 Nova 使用者仍可隨時啟動 GPU instance。

## 為什麼需要

NVIDIA GPU 綁在 `vfio-pci` 且沒有 guest 使用時不會進入 P8，因為只有 NVIDIA driver 會把它切到 P8；D3hot 也沒有幫助。2026-12-26 實測：

| Host | 顯卡 | 只有 `vfio-pci` | 已載入 driver、閒置 |
|---|---|---|---|
| openstack04 | 2x Tesla T10 | ~345 W | ~268 W |
| openstack05 | RTX A5000 | ~302 W | ~278 W |

## 運作方式

- `gpu-idle@<PCI address>.service` 執行一個 holder：1 vCPU / 2 GB、沒有網路的 VM，只負責載入 NVIDIA driver。它不是 Nova instance，所以 Nova 會認為顯卡是空閒的。
- guest 啟動前（`prepare`），libvirt 會呼叫 `qemu` hook。hook 會停止該 guest 所需顯卡的 holder，並標記顯卡已被占用。若顯卡沒有及時釋放，guest 會啟動失敗。
- guest 結束後（`release`），hook 會移除標記並重新啟動 holder；中間延遲 30 秒，避免 hard reboot 時顯卡來回切換。
- holder 會隨 `nova_libvirt` 一起停止與啟動。libvirt 沒有載入 hook 時 holder 不會啟動，而是每 30 秒重試一次；因此缺少 hook 只會增加耗電，不會讓 guest 啟動失敗。
- QEMU 來自 Kolla 的 `nova-libvirt` image。不要在 host 上安裝 QEMU：可能會改變 `/dev/kvm` 的 group，而 `nova_libvirt` 依賴它。

## 部署

1. 在該 host 的 `host_vars` 把 PCI address 加到 `gpu_idle_devices`，並把 host 加到 `kolla/multinode` 的 `[gpu-idle]`（用來掛載 hook）。
2. `ansible-playbook playbooks/setup-gpu-idle.yml --limit <host>`：安裝檔案並建立 holder image（約 5 分鐘）。
3. `kolla-ansible -i kolla/multinode --configdir kolla reconfigure --tags nova --limit <host>`：以掛載 hook 的設定重建 `nova_libvirt`。libvirt 只會載入啟動時已存在的 hook。
4. 再執行一次步驟 2。只有在 libvirt 已載入 hook 時才會啟動 holder。

升級 OpenStack 後，請更新 `gpu_idle_qemu_image`（有測試會與 `kolla/globals.yml` 比對），並執行步驟 2。

## 檢查

```bash
systemctl status 'gpu-idle@*'
journalctl -u gpu-idle@0000:81:00.0 | grep NVIDIA   # 啟動一分鐘後的 P-state 與功耗
sudo racadm getsensorinfo | grep -E 'PrimaryGPUTemp|PWRConsumption'
```

## 限制

- Suspend GPU instance 後，顯卡仍會標記為占用，因此會維持較高的閒置功耗，直到下次有 instance 使用並釋放它。
- Host 重開機後，先前 suspend 的 GPU instance 可能無法 resume，因為顯卡已被 holder 占用；請改用 hard reboot 啟動該 instance。
- 每次交接時 holder 的 container 都會消失，因此 `KollaContainerDown` 會忽略 `gpu-idle-*`。
- 更換顯卡前，先從 `gpu_idle_devices` 移除其 address 並執行 playbook，這會停止並停用它的 holder。
