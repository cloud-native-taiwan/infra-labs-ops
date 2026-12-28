# Infra Labs Ops

[English](README.en.md)

本 repo 管理 Infra Labs 的主機設定與部署設定。Ansible 相關的 inventory、playbook、role 集中於 [`ansible/`](ansible) 目錄，Kolla-Ansible 部署設定位於 [`kolla/`](kolla)。密碼檔（`kolla/passwords.yml`）以 Ansible Vault 加密後納入版本控制；其餘機敏檔案（如 private key、certificate）則透過 `.gitignore` 排除。

本 repo 為公開 repo：每次 push 都會由 CI 中的 gitleaks 掃描（[`.github/workflows/gitleaks.yml`](.github/workflows/gitleaks.yml)），同時檢查 vault 檔案皆已加密，並啟用 GitHub secret scanning 與 push protection。建議貢獻者執行 `pre-commit install` 安裝本地 hook，在 commit 前即攔截機敏資料。

## 文件入口

- **第一次操作此 repo？** 先讀 [`docs/quickstart.md`](docs/quickstart.md)（10–20 分鐘，含可複製貼上指令）。
- **遇到問題？** [`docs/troubleshooting.md`](docs/troubleshooting.md)
- **不確定哪台主機跑什麼？** [`docs/fleet-topology.md`](docs/fleet-topology.md)
- **名詞看不懂？** [`docs/glossary.md`](docs/glossary.md)
- **找特定文件？** 完整索引在 [`docs/README.md`](docs/README.md)。

| 我想做什麼 | 進入點 |
|---|---|
| 操作 Ansible（playbook、role、inventory） | [`ansible/README.md`](ansible/README.md) |
| 維運 OpenStack 帳號生命週期 | [`tools/account_automation/README.md`](tools/account_automation/README.md) |
| 微調主機效能（sysctl / NVMe / THP / NIC） | [`ansible/roles/tuning/README.md`](ansible/roles/tuning/README.md) |
| 微調 Ceph day-2 設定 | [`ansible/roles/ceph-config/README.md`](ansible/roles/ceph-config/README.md) |
| 處理 OVN floating IP 偏移 | [`docs/ovn-floating-ip-runbook.md`](docs/ovn-floating-ip-runbook.md) |
| 看所有計畫、需求、報告、runbook | [`docs/README.md`](docs/README.md) |

## Repo 結構

```
├── ansible/                 # Ansible 主機設定與 Kolla-Ansible 部署設定
│   ├── hosts                # inventory（group 與 ansible_host 定義）
│   ├── host_vars/           # 各主機變數與 host-specific policy
│   ├── group_vars/all.yml   # 共用預設值
│   ├── playbooks/           # 所有 Ansible playbook
│   ├── roles/               # 各功能的 Ansible role
│   ├── scripts/             # 驗證與工具腳本
│   ├── tests/               # 測試
│   ├── collections/         # Ansible collections
│   └── private/             # 機敏檔案（不納入 git）
├── tools/                   # Deploy host 上的營運工具（各自獨立建置）
│   └── account_automation/  # OpenStack 帳號生命週期自動化
├── kolla/                   # Kolla-Ansible 部署設定
├── docs/                    # 文件（入口：docs/README.md）
├── reports/                 # 事後分析與調校報告
├── README.md
└── README.en.md
```

## 本 Repo 的功能

管理 Infra Labs fleet 的基礎主機設定：

- 基礎套件與 sysctl tuning
- bond 與 resolver 設定
- mail relay 設定
- KVM nested virtualization 設定
- GRUB kernel command line 管理
- BBR tuning
- 主機效能調校（NVMe I/O scheduler、Transparent Hugepages、NIC ring buffer）
- Ceph bootstrap 主機準備
- `openstack05` 的 Battlemage 專屬設定
- Ceph day-2 設定管理（audit-apply-verify 工作流程）
- MariaDB 備份排程
- TLS 憑證自動續期（certbot + Cloudflare DNS-01）

主要進入點為 [`ansible/playbooks/bootstrap.yml`](ansible/playbooks/bootstrap.yml)，依據 [`ansible/hosts`](ansible/hosts) 中定義的 inventory group 套用對應的 role。

## 工作站前置需求

控制機需具備：

- Python 3
- 以 `debian` 使用者 SSH 連線至目標主機的權限
- 目標主機上該 SSH 使用者的 passwordless sudo
- 本地安裝 Ansible 工具

本 repo 的驗證流程假設本地有 `.venv/` virtualenv。若尚未建立：

```bash
python3 -m venv .venv
.venv/bin/pip install ansible-core ansible-lint yamllint jinja2 pyyaml
```

## 機敏檔案

執行 bootstrap playbook 前，需建立以下本地檔案：

- `ansible/private/authorized_keys`
- `ansible/private/passwd.client`

`roles/base` 會將 `private/authorized_keys` 複製至 `/home/debian/.ssh/authorized_keys`。
`roles/mail` 會將 `private/passwd.client` 複製至 `/etc/exim4/passwd.client`。

```text
ansible/private/
  authorized_keys
  passwd.client
```

## Inventory 架構

本 repo 使用：

- [`ansible/hosts`](ansible/hosts) 中的 group membership 與 `ansible_host`
- [`ansible/host_vars/`](ansible/host_vars) 中的各主機變數

重要 group：

- `managed_hosts`：穩定運行的 fleet
- `temporary`：非穩定狀態的主機（`arm01` decommission 後目前為空）
- `controller`：Kolla controller 節點
- `compute`：compute 節點
- `ceph_bootstrap`：Ceph 初始 bootstrap 主機
- `ceph_cluster`：參與 Ceph cluster 的主機
- `pci_pass`：需要 VFIO 相關 boot/module 設定的主機

## Cephadm 套件說明

[`ansible/roles/ceph-bootstrap`](ansible/roles/ceph-bootstrap) 從 Ceph upstream apt repository 安裝 `cephadm`，在 Debian 13 主機上使用原生的 `trixie` suite：

- repo release：`umbrella`
- package suite：`trixie`
- 目標套件版本：`21.2.2`（與 cluster 的 Umbrella 版本一致）

此 role 會以整個檔案的方式寫入 `/etc/apt/sources.list.d/ceph.list`，避免殘留過時的 suite。Release key 以 checksum 固定；Ceph 於 2026 年重新發布此 key（fingerprint 不變），因為 Debian 13 的 apt 拒絕舊的 SHA-1 binding signature。

## 驗證

對主機進行任何操作前，先執行本地靜態驗證：

```bash
./ansible/scripts/validate.sh
```

驗證內容：

- `yamllint`
- 對 `ansible/playbooks/` 下所有 playbook 執行 `ansible-lint`（含 playbook syntax check）
- inventory target 驗證
- template rendering 檢查
- `ansible/tests/` 下所有 pytest 測試，包含 Prometheus 告警規則測試（`PATH` 中需有 `promtool`，否則 script 會直接失敗）
- `tools/` 下每個工具的 pytest 與 `ruff check`

## 對實際主機進行 Dry Run

可對實際主機執行 Ansible dry-run。所有 `ansible-playbook` 指令需在 `ansible/` 目錄下執行，或指定 `ANSIBLE_CONFIG`。

單一主機範例：

```bash
cd ansible
ansible-playbook playbooks/bootstrap.yml --check --diff --limit openstack01
```

穩定 fleet 範例：

```bash
cd ansible
ansible-playbook playbooks/bootstrap.yml --check --diff --limit managed_hosts
```

注意事項：

- `--check` 仍會連線至主機並收集 facts
- `--diff` 對 GRUB、網路、mail 等 rendered file 特別有用
- command-driven task 在 check mode 下的資訊較有限
- `ansible/private/` 下的機敏檔案在 dry-run 或 apply 前必須存在
- 網路重啟會逐台進行，主機間間隔 15 秒

針對特定變更，可指定個別 playbook：

```bash
cd ansible
ansible-playbook playbooks/gpu-monitor.yml --check --diff --limit openstack04
ansible-playbook playbooks/swap.yml --check --diff --limit openstack05
ansible-playbook playbooks/exporter.yml --check --diff --limit managed_hosts
```

## 建議的 Apply 流程

日常變更：

1. 更新 inventory、host vars、role 或 template。
2. 執行 `./ansible/scripts/validate.sh`。
3. 在 `ansible/` 目錄下執行 `ansible-playbook playbooks/<playbook> --check --diff --limit <host-or-group>`。
4. 檢視 proposed file diff 與 changed task。
5. dry-run 無誤後，移除 `--check` 正式套用。

當 `bond0` 設定變更時，network role 會逐台重啟網路，主機間等待 15 秒，以減少對 Ceph 及其他 cluster service 的影響。

範例：

```bash
cd ansible
ansible-playbook playbooks/bootstrap.yml --check --diff --limit openstack06
ansible-playbook playbooks/bootstrap.yml --limit openstack06
```

## 新主機首次設定

本 repo 假設：

- 主機可透過 SSH 連線
- `debian` 使用者已存在或可供 Ansible 使用
- 該使用者具有 passwordless sudo
- 操作者已決定該主機屬於哪些 inventory group

新增穩定主機的步驟：

1. 將主機名稱與 `ansible_host` 加入 [`ansible/hosts`](ansible/hosts)。
2. 建立 [`ansible/host_vars/<hostname>.yml`](ansible/host_vars)，至少包含：
   - `node_num`
   - `interface1`
   - `interface2`
   - 若由 GRUB role 管理，需包含 GRUB 清單
3. 手動確認 SSH 與 sudo 存取。
4. 執行 `./ansible/scripts/validate.sh`。
5. 在 `ansible/` 目錄下對該主機 dry-run `playbooks/bootstrap.yml`。
6. 正式 apply `playbooks/bootstrap.yml`。

## Ceph Bootstrap 流程

本 repo 的 Ceph role 會在 `ceph_bootstrap` 主機上準備 upstream Ceph apt repository 並安裝 `cephadm`。

典型流程：

1. Bootstrap 主機基礎設定：

```bash
cd ansible
ansible-playbook playbooks/bootstrap.yml --limit ceph_bootstrap
```

2. 確認主機端工具已安裝：

```bash
ssh debian@<bootstrap-host> 'which cephadm && cephadm version'
```

3. 在 bootstrap 主機上執行 Ceph cluster bootstrap：

```bash
ssh debian@<bootstrap-host> 'sudo cephadm bootstrap --mon-ip <mon-ip>'
```

4. Bootstrap 完成後，透過 `cephadm` 加入其餘 cluster 主機。

本 repo 尚未完全自動化 cluster bootstrap 指令本身，僅準備好主機環境，讓操作者能以正確的 monitor IP 與 cluster 選項手動執行。

## 主機效能調校

[`tuning`](ansible/roles/tuning) role（包含於 `bootstrap.yml`）負責 NVMe I/O scheduler、Transparent Hugepage、NIC ring buffer 等調校。各設定的詳細說明請參閱 [`ansible/roles/tuning/README.md`](ansible/roles/tuning/README.md)。

```bash
cd ansible
ansible-playbook playbooks/apply-tuning.yml    # 套用（逐台 rolling apply）
ansible-playbook playbooks/verify-tuning.yml   # 驗證（唯讀，不做變更）
```

## Ceph 設定管理

[`ceph-config`](ansible/roles/ceph-config) role 管理 Ceph day-2 設定（config entries、cephadm labels、service specs），透過 audit-apply-verify 工作流程運作。詳細文件請參閱 [`ansible/roles/ceph-config/README.md`](ansible/roles/ceph-config/README.md)。

```bash
cd ansible
ansible-playbook playbooks/ceph-audit.yml --limit ceph_bootstrap     # 審計差異（唯讀）
ansible-playbook playbooks/ceph-apply.yml --limit ceph_bootstrap -e ceph_iac_apply=true  # 套用變更
ansible-playbook playbooks/ceph-verify.yml --limit ceph_bootstrap    # 驗證 live 狀態
```

設定基準線定義於 [`ansible/group_vars/ceph_cluster.yml`](ansible/group_vars/ceph_cluster.yml)。套用 playbook 需明確傳入 `-e ceph_iac_apply=true`，並自動建立套用前的設定快照。

## MariaDB 備份

```bash
cd ansible
ansible-playbook playbooks/setup-mariadb-backup.yml
```

在 deploy host 上建立 systemd timer：每週日凌晨 2:00 完整備份、週一至週六凌晨 2:00 增量備份，皆透過 `kolla-ansible mariadb-backup` 執行。備份資料存放於 `openstack04`（`kolla/globals.yml` 的 `mariadb_backup_host`）的 mariadb_backup Docker volume。每次完整備份成功後，`mariadb-backup-prune` 會保留最新 4 份完整備份及其增量備份，並刪除更舊的備份。更換備份主機時，須同時修改並重新執行 `setup-mariadb-backup.yml`，以 `kolla-ansible genconfig -t mariadb` 在新主機產生備份設定，再於下次增量備份前執行一次完整備份：增量備份無法以另一台 Galera 節點的完整備份為基礎。異地備份尚未自動化。

每次成功執行會在 deploy host 的 textfile node_exporter 記錄 `deploy_host_task_last_success_timestamp_seconds{task="mariadb_backup_full|mariadb_backup_incremental"}`（部署時預設為 0）。`kolla/config/prometheus/deploy-host-alerts.rules` 中的 `DeployHostTaskStale` 會在最後一次完整備份超過 8 天、增量備份超過 50 小時，或部署後從未成功時發出警告。首次部署後請手動執行一次 `sudo systemctl start mariadb-backup-full.service mariadb-backup-incremental.service`（增量備份排在完整備份之後），確認整條路徑可用並清除「從未成功」告警。

## TLS 憑證自動續期

```bash
cd ansible
ansible-playbook playbooks/setup-cert-renewal.yml
```

在 deploy host 上建立 systemd timer，每日兩次（00:00 與 12:00，含隨機延遲）嘗試透過 certbot + Cloudflare DNS-01 驗證續期 `*.cloudnative.tw` 萬用字元憑證。續期成功後自動組裝 HAProxy PEM、更新 deploy host 邊緣 HAProxy 憑證包（`/etc/haproxy/certs`，reload）、重新產生 Harbor 憑證（`./prepare` + `docker compose up -d` + 重啟 proxy），並執行 `kolla-ansible reconfigure -t haproxy`。這三項更新彼此獨立：其中一項失敗（例如 Harbor）不會跳過其他項，但整次執行會以非零結束，並在下一次 timer 觸發時重試全部三項。只有完全成功的執行才會記錄 `deploy_host_task_last_success_timestamp_seconds{task="cert_renewal"}`；超過 30 小時沒有成功紀錄，或部署後從未成功時，`DeployHostTaskStale` 會發出警告；首次部署後請手動執行一次 `sudo systemctl start cert-renewal.service`。

前置條件：
- deploy host 上已安裝 certbot 與 python3-certbot-dns-cloudflare
- Cloudflare API 憑證位於 `/home/<deploy-user>/.certbot/cloudflare.ini`
- 初始憑證已透過 `certbot certonly` 取得（`/etc/letsencrypt/renewal/cloudnative.tw.conf` 必須存在）
- Harbor 安裝於 `/home/<deploy user>/harbor`，`harbor.yml` 的 `certificate`/`private_key` 指向 `/etc/letsencrypt/live/cloudnative.tw/`

## 帳號自動化

[`tools/account_automation/`](tools/account_automation/) 管理 Infra Labs 的 OpenStack 使用者/專案生命週期。以 Docker 容器形式在 deploy host 上每日執行。

使用 Ansible playbook 部署或更新：

```bash
cd ansible
ansible-playbook playbooks/deploy-account-automation.yml
```

首次部署前，需在 `ansible/private/tools/account_automation/` 中放入機敏檔案（已從 git 排除）：

```
ansible/private/tools/account_automation/
  .env                  # 從 tools/account_automation/.env.example 複製
  service-account.json  # Google 服務帳戶金鑰
  clouds.yaml           # OpenStack 認證資訊
```

完整設定參考與狀態生命週期說明請見 [`tools/account_automation/README.md`](tools/account_automation/README.md)。

## 主機專屬說明

- `openstack05`：Battlemage 專屬 GRUB flag、SR-IOV restore unit。
- `openstack04`：目前唯一被 [`ansible/playbooks/gpu-monitor.yml`](ansible/playbooks/gpu-monitor.yml) 管理的主機。
- 舊的 `arm01` inventory 已移除；目前 fleet 沒有 ARM 主機。

## Kolla-Ansible 設定

`kolla/` 目錄包含所有 Kolla-Ansible 部署設定，先前維護於獨立的 `infra-labs-kolla-ansible` repository。

### 目錄結構

- `kolla/globals.yml`：Kolla-Ansible 主設定檔（OpenStack release、網路、啟用的 service、Ceph 整合、TLS、Prometheus 等）
- `kolla/multinode`：Kolla-Ansible inventory，定義 control、compute、network、storage、monitoring group
- `kolla/config/`：各 service 的設定覆寫，部署時會放置於主機的 `/etc/kolla/config/`

### 主要設定

| 設定項目 | 值 |
|---------|-------|
| OpenStack release | 2026.1 |
| Base distro | Debian (source install) |
| Neutron plugin | OVN |
| Internal VIP | 192.168.113.252 |
| External VIP | 192.168.113.253 |
| External FQDN | openstack.cloudnative.tw |
| Docker registry | registry.cloudnative.tw |
| TLS | External only |
| Ceph integration | Glance, Cinder, Nova, RGW |
| Monitoring | Prometheus + Grafana |

### 搭配 Kolla-Ansible 使用

Kolla-Ansible 指令參照本目錄的檔案：

```bash
# 部署（--configdir 確保使用 repo 中的 globals.yml）
kolla-ansible -i kolla/multinode --configdir kolla deploy

# 重新設定特定 service
kolla-ansible -i kolla/multinode --configdir kolla reconfigure --tags nova

# 部署前檢查（下方兩項是已知、刻意略過的失敗）
kolla-ansible -i kolla/multinode --configdir kolla prechecks \
  --skip-tags rabbitmq-ha-precheck \
  -e '{"cinder_cluster_skip_precheck": true}'
```

直接跑 `prechecks` 會在兩項檢查失敗，一項是本 fleet 刻意為之，一項是尚未處理：

- **`rabbitmq-ha-precheck`**（kolla-ansible `ansible/roles/rabbitmq/tasks/precheck.yml`）要求所有 `reply_*` queue，以及 stream fanout 關閉時的所有 `*_fanout` queue 都是 quorum queue。本 fleet 刻意讓 RPC reply queue 維持 classic（`kolla/config/global.conf` 的 `rabbit_transient_quorum_queue = false`，見 [ADR-0006](docs/adr/0006-rabbitmq-messaging-topology.md)），所以這項永遠不會通過。同一個 tag 也包含「其餘（durable service）queue 必須是 quorum」的檢查，略過 tag 會一併略過它；改由 `ansible-playbook playbooks/verify-tuning.yml` 的 live「service queues are quorum」檢查涵蓋（排除 reply_/fanout）。tag 以外的 RabbitMQ prechecks 照常執行。
- **cinder HA**（`ansible/roles/cinder/tasks/precheck.yml`）在超過一台主機跑 cinder-volume 時（openstack01、openstack02）要求設定 `cinder_cluster_name`。設定它會改變既有 volume 的歸屬，屬於計畫性變更：[docs/runbooks/cinder-cluster-name.md](docs/runbooks/cinder-cluster-name.md)。完成該 runbook 前，用 `cinder_cluster_skip_precheck`（只影響 precheck 的開關）略過此檢查；設定好 `cinder_cluster_name` 後拿掉這個 `-e`。

`kolla/config/` 目錄對應 `globals.yml` 中的 `node_custom_config` 設定。部署時，請確保此路徑可存取，或將其 symlink 至 deploy host 上的 `/etc/kolla/config`。

### Inventory 關聯

`ansible/hosts`（Ansible inventory）與 `kolla/multinode`（Kolla-Ansible inventory）參照相同的實體主機。新增或移除主機時，須同時更新兩個檔案。test suite 會驗證 `kolla/multinode` 中的主機與 `ansible/hosts` 一致。

### 機敏檔案

`kolla/passwords.yml` 以 Ansible Vault 加密後納入 git 版本控制。僅 vault password（`kolla/ansible_vault_pass`）不納入 git。

以下 kolla 檔案透過 `.gitignore` 排除於 git 之外：
- `kolla/*certificates/`
- `kolla/*.keyring`
- `kolla/*.pem`
- `kolla/clouds.yaml`
- `kolla/ansible_vault_pass`
- `kolla/prometheus-alertmanager.yml`

這些檔案須由操作者在部署前自行提供。
