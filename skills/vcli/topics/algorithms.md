# Topic: Built-in MVP Algorithms (`vcli algo` & `PowerCV` Reference)

Live tuning checkpoints only search parameters (including conditional parameters). Numeric metrics may have a single trailing `;`; multi-value lists are not scalars. Preserve exact parameter strings for strict write verification.

MVPlatform vision tools live inside `Com_dll/` (`PowerCV.dll`, `BasePackage.dll`, `TCCScript.dll`, `ACP_Runtime2.dll`).

## 1. Progressive Discovery (Save Tokens)
1. Narrow down by category:
   `python -m vision_cli algo list --category locate --compact --json`
2. Inspect inputs, `<LinkAttr>`, and outputs concisely (pass `--with-doc` to attach inline CHM documentation; static DLL/.ui evidence is **not** a verified runtime schema):
   `python -m vision_cli algo info <AlgorithmType> [--with-doc] --compact --json`
   Probe the real kernel schema/slots once when correctness matters (creates a temporary factory instance in an isolated local kernel, then deletes it):
   `python -m vision_cli algo info <AlgorithmType> --native-schema --compact --json`
   Check `schema_source` (`native_runtime|ui_schema|static_dll|project_xml|none`) and `schema_verified`; only `native_runtime` sets it `true`.
3. Benchmark & sweep parameters of a single built-in operator in an isolated headless `MVP_BaseLib` sandbox (`mvp_bridge.exe serve`, one kernel + one `eval.prepare` reused for all cases, without editing `<bin_dir>`):
   `python -m vision_cli algo bench <AlgorithmType> --image <path_or_dir> [--param K=V] [--sweep "K=v1,v2"] [--out-dir dir] --json`
   Defaults: **no images**, per-case `status`, earlier results preserved on failure, automatic one-shot fallback if `serve` is unavailable. Render only with `--out-dir`, `--render-all`, `--render-failures` or `--render-best`.
   Image preflight runs before the warm session (`dataset` in the response, per-image width/height/format/SHA-256): corrupt/missing images raise `ValidationError` unless `--allow-invalid-images`; duplicate hashes are warnings only.
   Every run writes `<state_dir>/tune_runs/<timestamp>_bench_<shortid>/` (`manifest.json`, `report.json`, `command.txt`, optional `images/`) and returns `run_id`/`run_dir`; `metrics.case_durations_ms` enables later trend comparison. Pass `--no-run-record` to skip.
4. Auto-tune over a parameter space in the same warm session (preview by default; `--apply` checkpoints and rolls back on failure):
   `python -m vision_cli algo auto-tune <AlgorithmType> --image <dir_or_file> --space '{"二值化下限值":[80,100,120]}' --objective '{"metric":"当前斑点个数","goal":"target","target":2,"tolerance":0}' --constraint '{"metric":"检测结果","eq":"通过"}' --strategy grid --max-evals 12 --json`
   Strategies: `grid`, `coordinate`, `random` (`--seed`, legacy parity), `tpe`/`bayesian`, `evolution` (sequential from evaluated history; `gp` is included automatically when the search module exposes it), `successive_halving`/`hyperband` (image-fraction multi-fidelity; each row has `round`/`fidelity`/`images_evaluated` and the winner is preferred at `fidelity=1.0`). Add `--early-stop-patience N` (0 disables) + `--min-delta`; multi-fidelity early stopping uses each completed round's best score (`metric="round_best_score"`). Use `--halving-rounds`/`--reduction-factor` for multi-fidelity. `--max-evals` is the evaluation count for sequential/adaptive strategies and a hard total evaluation cap (including promotions) for successive halving/Hyperband; plans report `budget_mode="total"`, `allocated_evaluations`, `evaluations_used`, `budget_truncated`, `budget_remaining`. Validation/test splits are preflighted before session start (`validation_dataset`/`test_dataset`) and missing images fail unless `--allow-invalid-images`. Rows carry `score/status/failure_reason/duration`; `best` is null when no candidate satisfies constraints.
   Space is either legacy `--space '{"k":[v...]}'` or typed/conditional `--space-schema`; normalized schema + `space_fingerprint` are returned and recorded. Use `--dataset-manifest` (then `--image` is optional) with `--dataset-search-split train`, `--dataset-validation-split validation`, and optional `--dataset-test-split test`; search/validation/test read manifest splits without copying data. Without a manifest, `--validation-image` keeps its old behaviour.
   Same image preflight (`dataset`, `--allow-invalid-images`, duplicates are warnings) applies before the session and in `--plan-only` (which also shows `fidelity_plan` and manifest split counts). Each run is recorded by default and returns `run_id`/`run_dir`/`metrics` (`total_candidate_ms`, `mean_candidate_ms`, `best_candidate_ms`); use `--no-run-record` to disable.
   **Live-host alternative** (`algo live-tune`) for components whose result depends on the whole running pipeline (links, upstream tools, real camera frames):
   `python -m vision_cli algo live-tune --project <project> --component <Tool> --space '{"二值化下限值":[80,100]}' --objective '{"metric":"当前斑点个数","goal":"target","target":2}' --metric 当前斑点个数 --frames 3 --confirm-live --json`
   Without `--confirm-live` it is plan-only (returns `requires_confirmation/plan/context/candidates/metrics`) and never writes, checkpoints or records. With it, the host project (`组件管理器.当前工程名称`, stem casefold) and component are verified first, an `attr checkpoint` is always created, candidates are written with `attr set --strict` and sampled with `attr sample`, and the baseline is restored by default (`restored`); `--apply-best` keeps the winner (`applied_best`). There is **no `--apply`** flag. One failing candidate is isolated; a lost host stops the batch and still attempts rollback. Default `--max-evals 8` (live writes are slow); `expression`/`script` objectives require explicit `--metric`. Runs persist under `<state_dir>/tune_runs/` (`kind=live-tune`, `--no-run-record` to skip), `execution_mode="live_host"`.
   **Isolated-project backend** (`--isolated`, implemented in `vision_cli/tuning_isolated.py`) reuses the same core when the source host cannot be written directly: it materializes a runnable copy from `--source-bin-dir` (default `--bin-dir`) via env_snapshot inventory + Workspace core (default categories `project/dependencies/machine_config/unknown`) into `--workspace-root` (default `<state_dir>/tune_workspaces`), starts a temporary host from that copy, and stops it in `finally`. The source host must be stopped first (fixed 18066/WebApi ports); it stays plan-only without `--confirm-live`; `--apply-best` is rejected; `--discard-workspace` deletes the copy after the host stops. Results add `execution_mode="isolated_project"` and an `isolated{source_bin_dir,workspace_dir,host_started,host_state,host_stop,discarded,duration_ms}` block, and runs record `kind=isolated-tune` under `<state_dir>/tune_runs/`.
   `python -m vision_cli algo live-tune --isolated --project <project> --component <Tool> --space '{"二值化下限值":[80,100]}' --objective '{"metric":"当前斑点个数","goal":"target","target":2}' --metric 当前斑点个数 --confirm-live --discard-workspace --json`
   Browse immutable run records read-only (no host, no writes/deletes):
   `python -m vision_cli algo tune-runs list [--limit N] [--kind auto-tune|bench|live-tune|isolated-tune] --json`
   `python -m vision_cli algo tune-runs show <run_id> [--compact] --json`
   Long live/isolated runs can add `--progress`: stage/candidate lines go to stderr while `--json` data stays unchanged; Ctrl+C still hits the existing restore/host-stop `finally` paths. Use `state gc --keep-tune-runs N --keep-tune-workspaces N` to prune old runs/workspaces (preview unless `--apply`).
5. When parameter physics or default behavior is unclear (e.g. `斑点融合到原图`), read the official help page (auto-aggregates CHM child sections; `--head`/`--tail` slice lines, `--offset`/`--max-chars`/`--full` slice chars):
   `python -m vision_cli doc show <AlgorithmType> [--head N | --offset 0 | --full] --json`

## 2. Operator Patterns & Guardrails (Distilled from `MVP图像预处理工具算子手册`)
- **Preprocess -> Downstream Linking (`图像预处理工具`)**:
  - Chain operators step-by-step (`选择算子类别N` -> `选择图像算子N`, input = `初始图像` or `第N步输出`) and link downstream tool `图像源` via `<LinkAttr>` to `<Preproc>.输出图像`.
  - Keep locators (`模版匹配工具` / `形状匹配工具`) on grayscale `灰度平面`, NEVER feed binarized images to template locators (destroys gradient detail).
  - Weak contrast boundaries: prefer `导向滤波` (edge-preserving smoothing) or `图像相减` (original minus large-window smooth) over heavy mean blur (`邻域窗口尺寸 <= 5`).
- **Positioning + Measurement**:
  - `模版匹配工具` / `形状匹配工具` -> `直线查找工具` / `圆查找工具` / `边缘测量工具` / `边对测量工具` / `距离测量工具`, binding downstream `位置参考 <- <Locator>.当前位置`.
  - Note: Match templates are stored in `<project>/<tool>-Pt0-模板图像.mem` (with `<Pt0-模板图像>` byte size in XML). Use `algo template-make --mode shape` (grayscale + clean `[0,255]` mask) or `--mode ncc` (multi-frame aligned average + denoise) + `algo template-attach --apply`, or switch to `C语言脚本对象` (`skill show c-script`).
- **Runtime Enum & Value Traps**:
  - `.ui` schemas can leave dynamic enum choices empty; always trust live `attr info <Tool>` `range` before `attr set`. Example: `PowerCV` local binarization uses `"局部自适应二值化"`, not `"局部二值化"`.
  - `图像检测器` outputs `处理结果图` vs `图像处理结果` vary by tool/host; check `attr info` before configuring `snap --image`.

## 3. Rules
- Preserve historical spellings (`模版匹配工具`, `多点园查找工具`).
- Algorithms mount in detector `图像处理对象列表`, NOT `组件管理器.工程界面的组件`.
- Check `project resources <proj>` after cross-project cloning to verify `Com_dll/*.dll` exists.
