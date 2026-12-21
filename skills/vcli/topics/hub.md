# Topic: `hub` (Asset, Knowledge & Remote Runner Bridge)

Use `hub` to search prior vision solutions across `D:\hub`, publish validated local projects, sync missing `Com_dll` plugins, and run remote field deployment & diagnostics via Option A Runner.

## 1. Auth & Status
- `python -m vision_cli hub status --check --min-json`
- Save token (`user` or `hub_agent_*`) safely via stdin:
  `Get-Content token.txt -Raw | python -m vision_cli hub auth --server http://127.0.0.1:8080 --token-stdin --default-project vision-assets --deps-repo common-deps --apply --json`

## 2. Search Prior Knowledge Before Building
- Global cross-repo search (`/api/v1/knowledge/search` with multi-repo fallback): `python -m vision_cli hub search "二值化" --compact --json`
- Single-repo tree & page:
  - `python -m vision_cli hub knowledge-tree <repo> --json`
  - `python -m vision_cli hub knowledge-page <repo> --path .hub/knowledge/tuning-notes.md --json`

## 3. Publish & Pull (Preview -> `--apply`)
- Publish standard repo layout (`.hub/pipeline.json`, `.hub/pipelines/{deploy,diagnose}.json`, `.hub/knowledge/*.md`):
  `python -m vision_cli hub publish <proj> --repo <slug> [--create-repo] [--target-platform windows-x64] [--target-label line=line-1] --apply --min-json`
- Optional metadata-only environment baseline (preview first):
  `python -m vision_cli hub publish <proj> --repo <slug> --env-root <local-MVP-root> --json`
  Inspect `data.env_inventory` / `data.env_inventory_path` and warnings, then repeat with `--apply` to commit `env.inventory.json`. This scans/hashes all categories but uploads no environment file contents or runtime binaries. The inventory omits volatile `generated_at`; it includes the local absolute root and file names/hashes, so review metadata sensitivity before applying. Scan warnings mean the baseline may be incomplete. Omitting `--env-root` does not scan or delete an existing inventory. It does not restore a runtime or change `env.manifest.json` / dependency sync.
- Publication batches by full UTF-8 JSON body bytes (default 1 MiB, matching the official Hub JSON body limit) and at most 100 changes. Inspect `data.commit_plan` before `--apply`; a single encoded change that cannot fit fails with `HUB_COMMIT_REQUEST_TOO_LARGE` before commits/ref/repository creation. No automatic file splitting or attachment fallback. The decoded 2 MiB blob limit does not imply its base64/escaped JSON fits.
- Multi-batch publication is **not atomic**. The share checksum manifest is committed last; only the final successful `head_oid` is a complete snapshot suitable for deployment. On failure, inspect `partial` and `details.commit_progress` (confirmed receipts/head, rejected vs unknown result). Do not blindly retry a POST or reset the branch. Re-run preview against the current refs/tree, review the remaining diff, then explicitly apply; manifest-only recovery must not be skipped as a timestamp noop. Strict atomic promotion/large single-file upload needs generic Hub staging/blob-upload APIs, not prompt workarounds.
- Pull project and auto-download missing `Com_dll` files with SHA-256 verification:
  `python -m vision_cli hub pull <repo> --as <local_name> --with-deps --apply --json`

## 4. Phase 2: Field Runner, Remote Deploy & Remote Diagnose
- Register field Runner & save credential (admin only):
  `python -m vision_cli hub runner-register line1-win64 --platform windows-x64 --label line=line-1 --save --apply --json`
- 调整 Runner 标签/平台/名称/并发/状态（`--label` 整体替换 labels，默认预览）：
  `python -m vision_cli hub runner-update <runner_id> --label line=line-2 --label node=ipc-test-001 --apply --json`
- 恢复或永久删除 Runner（删除前需先 `--status disabled`，且无运行中任务）：
  `python -m vision_cli hub runner-restore <runner_id> --apply --json`
  `python -m vision_cli hub runner-delete <runner_id> --apply --json`
- Run Option A Runner on the field PC:
  `python -m vision_cli hub runner-run --once --json` (or omit `--once` for continuous polling)
- Runner 是机器级的：上报 `environment.instances`（主实例 `main` + 主状态目录 `ipc_client.json` 中注册的其他 MVP 实例）。Job/pipeline 可用 `instance_id`/`target_instance`/`instance` 指定本机实例，未指定时用 `--default-instance main`。Runner 按所选实例设置 `VISION_BIN_DIR`/`VISION_PROJECT_DIR`/`VISION_STATE_DIR`，注入 `VISION_INSTANCE_ID`/`VISION_INSTANCE_NAME`，并支持步骤参数 `${INSTANCE_ID}`、`${INSTANCE_NAME}`、`${INSTANCE_BIN_DIR}`、`${INSTANCE_PROJECT_DIR}`、`${INSTANCE_STATE_DIR}`。普通 CLI 可用 `--instance <ID_OR_NAME> --state-dir <主状态目录>` 选择同一注册表实例。
- Hub SSH 中继：Runner 连续模式自动建立出站 `/relay/tunnel`，`hub ssh <环境> --dry-run` 可看到 `connection_mode=relay` 或 `direct`；中继可用时无需知道工控机 IP（环境 host 可填 `relay` 等占位值，用户与证书仍使用环境 SSH 配置），中继不可用时回退环境直连 host。多个匹配 Runner 会报歧义。
- Trigger remote deploy or remote diagnose (human session token):
  - `python -m vision_cli hub deploy <repo> --wait --download-artifacts .\deploy_out --apply --json`
  - `python -m vision_cli hub remote-diagnose <repo> --wait --download-artifacts .\diag_out --apply --json`
- Inspect or cancel jobs:
  - `python -m vision_cli hub job <job_id> --logs --download-artifacts .\out --json`
  - `python -m vision_cli hub job-cancel <job_id> --apply --json`

## 5. Schema 15: Releases, Environments, Health Checks & Rollbacks
- Publish an immutable Release from a succeeded build Job:
  `python -m vision_cli hub release-publish <repo> --job <build_job_id> --version-label v1.0.0 --apply --json`
- Create a target Environment (human `project.manage`):
  `python -m vision_cli hub env-create line-1-prod --name "产线1" --platform windows-x64 --label line=line-1 --apply --json`
- Deploy Release to Environment (runs `.hub/deploy.json` steps + `health_check`):
  `python -m vision_cli hub release-deploy line-1-prod --release <release_id> --wait --apply --json`
- Rollback on a succeeded Deployment, or reconcile an `unknown` Deployment:
  - `python -m vision_cli hub deployment-rollback <deployment_id> --wait --apply --json`
  - `python -m vision_cli hub deployment-reconcile <deployment_id> --observed failed --apply --json`

## 6. Short-lived SSH Sessions
- Plan only (GET /ssh; no keygen, no certificate POST, no temp files): `python -m vision_cli hub ssh <env> --dry-run --json`
- Print only (same side-effect-free plan; `<temp_key>`/`<temp_cert>` placeholders): `python -m vision_cli hub ssh <env> --print --json`
- Open an interactive session with a Hub-issued certificate: `python -m vision_cli hub ssh <env> --ttl 600 --json`
- Flow (real execution only): resolve Environment id/slug; fetch `GET /api/v1/environments/{id}/ssh` (`enabled`, `host`, `port`, `username`); generate a temporary Ed25519 key with system `ssh-keygen`; request `POST /api/v1/environments/{id}/ssh/certificates` with only `{public_key, ttl_seconds}`; then run `ssh -i <key> -o CertificateFile=<cert> -o IdentitiesOnly=yes -p <cert.port> <cert.username>@<cert.host>` with inherited stdio. The certificate response (201) is authoritative for `host`/`port`/`username`.
- `--dry-run`/`--print` must never call the certificate endpoint (avoids audit records, serial consumption and unused certificates) and must not create key/cert files.
- If the Environment cannot be resolved, `resolution=host_fallback` uses the ref as host plus `--user`/`--port`, does not request a certificate, and runs normal native ssh authentication (no `CertificateFile`). When an Environment config exists, a differing `--user` is rejected with `SSH_USER_MISMATCH`.
- Temp key/cert files are always removed after real execution. `--identity PATH` reuses an existing private key. Server codes `SSH_NOT_CONFIGURED`/`SSH_CONFIG_DISABLED` map to `HUB_SSH_NOT_CONFIGURED`; `SSH_CA_UNAVAILABLE`/`SSH_PUBLIC_KEY_INVALID` map to `HUB_SSH_GRANT_FAILED`; the raw code is kept in `data.server_code`. Other structured errors: `SSH_KEYGEN_FAILED`, `SSH_EXEC_FAILED` (ssh failures exit 5 and keep `data.exit_code`).
