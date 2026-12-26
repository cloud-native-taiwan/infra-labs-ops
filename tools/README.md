# Tools

[English](README.en.md)

`tools/` 目錄存放部署於 deploy host 上的營運工具。每個工具是獨立的應用程式，擁有自己的建置系統、Docker image 和測試套件。

## 慣例

每個 `tools/<name>/` 必須包含：

| 項目 | 說明 |
|------|------|
| `pyproject.toml`（或同等建置檔） | 定義相依套件與建置設定 |
| `Dockerfile` | 建置可部署的 container image |
| `deploy/` | 排程設定、執行期設定 |
| `tests/` | 可透過標準指令執行的測試 |
| `.env.example` | 所需環境變數的範本 |
| `README.md` | 工具說明文件 |

> **例外（共用函式庫）：** 少數 `tools/<name>/` 是供其他工具引用的函式庫，
> 而非獨立部署的 container（如 `period_reconcile`、`infra_labs_common`）。這類套件沒有自己的
> `Dockerfile`／`deploy/`／docker-compose；由消費端工具在 CI 建置 image 時 vendor
> 進其 build context（見該套件 README 與 `.github/workflows/build-tools.yml`）。

## 機敏檔案

每個工具的機敏檔案存放於 `ansible/private/tools/<name>/`，**不**存放在工具目錄中。此目錄已透過 `.gitignore` 排除於版本控制。

典型的機敏檔案包含：
- `.env` — 環境變數（API key 等）
- `clouds.yaml` — OpenStack 認證資訊
- `service-account.json` — Google 服務帳戶金鑰

Playbook 會將這些檔案複製到 deploy host 上的工具目錄：`.env`（`0600`）與 `secrets/`。`secrets/` 目錄及 playbook 複製進去的機敏檔案屬於容器 uid `10001`，模式分別為 `0700` 與 `0600`。原始碼 rsync 排除這兩者，因此 `--delete` 不會刪除它們；它也不再清理 `secrets/`，從 playbook 移除的檔案須手動刪除。容器以唯讀方式掛載整個 `secrets/` 目錄，替換後的機敏檔案在容器內立即可見。

輪替機敏檔案時，更新 `ansible/private/tools/<name>/` 下的檔案後重新執行該工具的部署 playbook。若該次執行變更了 `.env` 或任一機敏檔案，playbook 會重建容器（`docker compose up --force-recreate`），新的 `.env` 值會在該次執行生效。若某次執行已複製變更、卻在 compose 步驟前失敗，下次執行不會再偵測到變更，也就不會重建；此時加上 `-e tools_force_recreate=true` 重新執行，即可強制重建。

## 部署

每個工具對應一個 Ansible playbook：`ansible/playbooks/deploy-<name>.yml`

這些 playbook 的目標為 `deploy_host` inventory group（192.168.0.1），會將原始碼與機敏檔案同步至遠端主機後執行 `docker compose`；container image 由 `.github/workflows/build-tools.yml` 在 CI 建置並推送至 GHCR，deploy host 改為拉取 image 而非在本機建置。

```bash
cd ansible
ansible-playbook playbooks/deploy-account-automation.yml
```

## 驗證

`ansible/scripts/validate.sh` 會自動偵測 `tools/*/` 下的工具，為每個工具建立獨立的 `.venv`，並執行 pytest 與 ruff check。

## 目前的工具

| 工具 | 說明 |
|------|------|
| [`account_automation`](account_automation/) | OpenStack 帳號生命週期自動化（建立、延期、到期、刪除） |
| [`usage_reports`](usage_reports/) | 透過 CloudKitty 計算的每月專案使用量與估算成本電子報 |
| [`period_reconcile`](period_reconcile/) | 共用函式庫：週期任務完整性契約，補跑 cron 漏掉的已結束週期（usage_reports 已採用） |
| [`infra_labs_common`](infra_labs_common/) | 共用函式庫：secret redaction、retry 分類、環境變數讀取、原子 JSON 寫入、檔案鎖、月份邊界、OpenStack port 常數（三個工具皆採用） |
