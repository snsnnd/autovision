# 实验数据集清单、切分、泄漏与覆盖率：`experiment_data`

## 1. 职责与边界

`experiment_data` 是视觉实验的**数据地基**：把图像路径、标签与现场元数据整理成可复现、可校验的数据集清单（manifest），并提供确定性分层切分、重复/泄漏检测、覆盖率报告与写入安全。

- 只读本地文件：复用 `vision_cli/image_dataset.py` 的 SHA-256 / 解码检查与哈希缓存，不启动宿主、不访问网络。
- **库优先**：全部函数返回普通 `dict`，不注册 CLI 命令；后续由命令层或验证闸门调用。
- 不覆盖既有接口：`image_dataset.inspect_images` 行为与缓存格式保持不变，仅新增公共 `sha256_file()` 辅助函数。
- 实现模块：`vision_cli/experiment_data.py`；测试：`tests/test_experiment_data.py`。
- 耦合：C1（纯文件系统 + JSON 数据结构）。

## 2. Manifest schema（`schema_version = 1`）

顶层字段：

| 字段 | 说明 |
|---|---|
| `schema_version` | 清单结构版本，当前固定为 `1`；未知版本在校验时报 `MANIFEST_VERSION_UNSUPPORTED`。 |
| `kind` | 固定 `vision_experiment_dataset`。 |
| `created_at` | UTC ISO-8601 时间戳；可通过参数覆盖以便测试/复现。 |
| `dataset_id` | 数据集标识；未显式提供时由指纹派生为 `ds-<fingerprint 前 12 位>`。 |
| `dataset_id_derived` | `dataset_id` 是否由指纹派生。重新切分时派生 ID 会随指纹更新。 |
| `fingerprint` | 语义内容的确定性 SHA-256（见 §2.2）。 |
| `root` | 可选数据集根目录（绝对路径）；条目路径优先存为该目录下的相对 POSIX 路径。 |
| `counts` | `total`、`valid`、`invalid`、`by_label`、`by_split`（含 `unassigned`）。 |
| `metadata_fields` | 所有条目 metadata 键的排序并集。 |
| `split_strategy` | 构建时为 `null`；切分后记录 `method`、`stratify_by`、`ratios`、`seed`、`preserve_existing`、`preserved`。 |
| `seed` | 切分随机种子；未切分为 `null`。 |
| `warnings` | `{code, message, ...}` 列表；构建阶段的缺失标签、不可用图像、root 外路径等。 |
| `entries[]` | 数据条目列表。 |

条目字段：

| 字段 | 说明 |
|---|---|
| `path` | 相对 `root` 的 POSIX 路径；无法相对化时存绝对 POSIX 路径。 |
| `size` | 文件字节数；缺失文件为 `null`。 |
| `sha256` | 文件内容 SHA-256；缺失/不可读为 `null`。 |
| `label` | `OK`/`NG` 或用户自定义标签；未提供为 `null`。 |
| `split` | `train` / `validation` / `test` 或 `null`（未分配）。 |
| `metadata` | 视觉相关元数据对象：`station`/`工位`、`lighting`/`光照`、`angle`/`角度`、`batch`/`批次`、`captured_at`、`camera`、`project`、`notes`，以及任意自定义键。 |
| `width` / `height` / `format` | Pillow 解码信息（可能为 `null`）。 |
| `ok` / `error` | 图像是否可解码；不可用时为 `false` 并给出 `error`。 |

### 2.1 确定性

- `entries` 按输入顺序保存；切分算法内部先按 `(path, sha256, metadata)` 排序再洗牌，因此**同一路径集合与同一 seed 的切分结果与输入顺序无关**。
- `fingerprint` 只对排序后的 `path/sha256/label/split/metadata` 做规范化 JSON 哈希，不含 `created_at`、`dataset_id`、`warnings`。
- 同一个 manifest 以 `created_at` 固定后序列化，输出逐字节稳定。

### 2.2 指纹与 `dataset_id`

```python
from vision_cli.experiment_data import compute_fingerprint

fingerprint = compute_fingerprint(manifest)  # 64 位 hex
```

切分改变 `split` 后指纹会变化；若 `dataset_id_derived=True`，`dataset_id` 同步更新，显式传入的 ID 不会被覆盖。

## 3. Public API

```python
from vision_cli import experiment_data as ed

manifest = ed.build_manifest(
    paths: Iterable[str | Path] | str | Path,
    *,
    labels: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Mapping[str, Any]] | None = None,
    splits: Mapping[str, Any] | None = None,
    root: str | Path | None = None,
    cache_dir: str | Path | None = None,
    dataset_id: str | None = None,
    created_at: str | None = None,
    sidecar: str | Path | None = None,
    inspect_result: Mapping[str, Any] | None = None,
    strict: bool = False,
) -> dict

split_manifest = ed.split_manifest(
    manifest,
    *,
    ratios: Mapping[str, float] | None = None,   # 默认 0.7 / 0.15 / 0.15
    seed: int = 0,
    stratify_by: Iterable[str] | None = ("label",),
    preserve_existing: bool = True,
) -> dict

leakage = ed.detect_leakage(manifest) -> dict

coverage = ed.coverage_report(
    manifest,
    *,
    metadata_keys: Iterable[str] | None = None,
    min_split_size: int = 1,
    imbalance_ratio: float = 2.0,
) -> dict

report = ed.validate_manifest(
    manifest,                      # dict 或 manifest 文件路径
    *,
    root: str | Path | None = None,
    check_files: bool = True,
    check_hashes: bool = True,
    check_duplicates: bool = True,
    raise_on_error: bool = False,
) -> dict

payload = ed.load_sidecar(path) -> dict   # {"labels": ..., "metadata": ..., "splits": ...}
manifest = ed.load_manifest(path) -> dict # 读取失败抛 ValidationError(MANIFEST_INVALID)
fingerprint = ed.compute_fingerprint(manifest) -> str

result = ed.write_manifest(
    manifest,
    destination,
    *,
    target_dir=None,
    name="manifest.json",
    source_paths=None,
    indent=2,
) -> dict

result = ed.write_split_files(
    manifest,
    target_dir,
    *,
    prefix="",
    suffix=".txt",
    source_paths=None,
) -> dict
```

错误类型：参数错误抛 `UsageError`，清单/数据校验失败抛 `ValidationError`；两者都带稳定的 `code` 与 `details`。

## 4. 构建示例

```python
from vision_cli.experiment_data import build_manifest

manifest = build_manifest(
    ["D:/data/batch1/ok_001.bmp", "D:/data/batch1/ng_001.bmp"],
    labels={
        "D:/data/batch1/ok_001.bmp": "OK",
        "D:/data/batch1/ng_001.bmp": "NG",
    },
    metadata={
        "D:/data/batch1/ok_001.bmp": {
            "station": "S1", "lighting": "bright", "angle": 0,
            "batch": "B1", "camera": "cam-0",
        },
        "D:/data/batch1/ng_001.bmp": {
            "station": "S1", "lighting": "dim", "angle": 15,
            "batch": "B1", "camera": "cam-0",
        },
    },
    root="D:/data/batch1",
    cache_dir="D:/vision_work/harness/.state/experiment_cache",
)
```

- `labels` / `metadata` 的键可以是绝对路径、相对路径或 `Path`；查找时兼容 `normcase`/`resolve` 形式。
- `cache_dir` 复用 `image_dataset` 的 `image_hash_cache.json`，重复构建不会重复哈希。
- `inspect_result=` 可传入已算好的 `inspect_images` 结果（顺序需与 `paths` 一致）。
- `strict=True` 时任何缺失/不可解码图像直接抛 `ValidationError`；默认降级为 `warnings` + `entry.ok=False`。

### 4.1 Sidecar（JSON / CSV）

```python
manifest = build_manifest(
    paths,
    sidecar="D:/data/labels.csv",
    root="D:/data",
)
```

CSV 必须包含 `path` 列；`label` 与 `split` 为特殊列，其余列进入 `metadata`：

```csv
path,label,station,lighting
images/ok_001.bmp,OK,S1,bright
images/ng_001.bmp,NG,S2,dim
```

JSON 支持三种形态：`labels/metadata/splits` 对象；记录列表（`path` + 任意字段）；`path -> label` 或 `path -> {label, metadata, ...}` 映射。显式传入的 `labels`/`metadata`/`splits` 覆盖 sidecar。

## 5. 确定性分层切分

```python
from vision_cli.experiment_data import split_manifest

split = split_manifest(
    manifest,
    ratios={"train": 0.7, "validation": 0.15, "test": 0.15},
    seed=42,
    stratify_by=("label", "lighting"),   # label + 任意 metadata 键
    preserve_existing=True,
)
```

语义：

- 按 `(label, metadata[stratify_by...])` 分组；组内按稳定键排序后用 `seed + 分组键` 派生的随机源洗牌，结果确定且与输入顺序无关。
- 比例先归一化；非法/负数/未知 split 名抛 `UsageError(INVALID_RATIOS)`。
- 小数据集保护：当样本数不少于非空 split 数时，每个非空 split 至少分到 1 个；其余用最大余数法分配。
- `preserve_existing=True` 时已有合法 `split` 的条目原样保留，只分配 `null` 或未知值；未知值会记 `UNKNOWN_SPLIT_RESET` 警告并重新分配。
- 不会重复分配：每个待分配条目只进入一个 split。
- 返回新的深拷贝 manifest，并刷新 `counts`、`metadata_fields`、`fingerprint`、`dataset_id`（派生时）、`split_strategy`、`seed`。

## 6. 泄漏与重复检测

```python
from vision_cli.experiment_data import detect_leakage

report = detect_leakage(split)
# report["duplicates"] = [{
#   "sha256", "indices", "paths", "splits", "cross_split"
# }]
# report["path_aliases"] = [{"path", "indices", "paths"}]
```

语义：

- **内容重复**：相同 SHA-256 出现在两个及以上条目即为重复；即使路径不同。
- **跨 split 泄漏**：同一 SHA-256 出现在两个及以上**已分配** split（train/validation/test）中，`cross_split=True` 且计入 `leakage_count`。
- **路径别名**：同一规范化路径在清单中出现多次，记入 `path_aliases`，对应校验错误 `DUPLICATE_ENTRY`。
- 近重复（缩放、重编码、裁剪）**不在当前范围**；仅做完整内容哈希级别的检测。
- `validate_manifest(check_duplicates=True)` 会把重复 SHA-256 作为 `DUPLICATE_HASH` 错误，使清单整体 `ok=False`。

## 7. 覆盖率报告

```python
from vision_cli.experiment_data import coverage_report

coverage = coverage_report(
    split,
    metadata_keys=None,       # 默认使用 manifest["metadata_fields"]
    min_split_size=10,
    imbalance_ratio=3.0,
)
```

返回：

- `by_label` / `by_split` / `by_label_split`：标签、split 及交叉计数（含 `unassigned`）。
- `metadata[field]`：`present`、`missing`、`values[value] = {count, by_split}`。
- `strata[]`：每个 `(field, value)` 的 `count` 与 `by_split`，用于逐层覆盖检查。
- `empty_splits` / `small_splits` / `missing_labels` / `imbalance_ratio`。
- `warnings[]`：`EMPTY_DATASET`、`EMPTY_SPLIT`、`SMALL_SPLIT`、`MISSING_LABEL`、`MISSING_METADATA`、`SINGLE_LABEL`、`CLASS_IMBALANCE`。
- `ok`：仅当存在条目且没有空 split 时为 `true`；其余为建议性警告。

## 8. 校验

```python
from vision_cli.experiment_data import validate_manifest

report = validate_manifest(
    "D:/vision_work/harness/.state/experiments/manifest.json",
    root="D:/data/batch1",
    check_files=True,
    check_hashes=True,
    check_duplicates=True,
)
if not report["ok"]:
    for error in report["errors"]:
        print(error["code"], error.get("path"), error["message"])
```

错误码：

| code | 含义 |
|---|---|
| `MANIFEST_INVALID` | 顶层不是对象、JSON 解析失败、`entries` 非列表/条目非对象、缺 `schema_version` 等。 |
| `MANIFEST_VERSION_UNSUPPORTED` | `schema_version` 不是当前支持版本。 |
| `ENTRY_INVALID` | 条目缺少字符串 `path`、`label` 非法等。 |
| `DUPLICATE_ENTRY` | 同一规范化路径出现多次。 |
| `DUPLICATE_HASH` | 相同 SHA-256 出现多次（内容重复/泄漏）。 |
| `UNKNOWN_SPLIT` | `split` 不是 `train/validation/test`/空。 |
| `UNSAFE_PATH` | NUL、`..` 穿越、盘符相对路径，或（给定 `root` 时）逃逸出 root。 |
| `MISSING_FILE` | 文件不存在。 |
| `NOT_A_FILE` | 路径存在但不是文件。 |
| `SIZE_MISMATCH` | 实际文件大小与条目 `size` 不一致。 |
| `HASH_MISMATCH` | 实际文件 SHA-256 与条目 `sha256` 不一致。 |
| `UNREADABLE_FILE` | stat/读哈希失败。 |
| `UNSAFE_WRITE` | 写入目标越界或位于源图像目录。 |
| `INVALID_SIDECAR` | sidecar JSON/CSV 无法解析或缺少 `path` 列。 |
| `INVALID_RATIOS` | split 名未知、比例为负/非有限或总和为 0。 |
| `INVALID_INSPECT_RESULT` | 预计算 `inspect_result` 与 `paths` 数量不一致。 |

`raise_on_error=True` 时抛 `ValidationError`，其 `code` 取首个错误码，`details` 携带完整报告。

## 9. 原子写入与路径安全

```python
from vision_cli.experiment_data import write_manifest, write_split_files

write_manifest(
    split,
    ".state/experiments/run-001",          # 目录或文件
    target_dir=".state/experiments/run-001",
)
write_split_files(split, ".state/experiments/run-001")
# -> train.txt / validation.txt / test.txt（有未分配条目时额外 unassigned.txt）
```

- 先写同目录临时文件，`flush + fsync` 后 `os.replace` 原子替换；异常时清理临时文件。
- 给定 `target_dir` 时，解析后的目标必须位于其中，否则 `UNSAFE_WRITE`。
- **永不写入源图像目录**：目标位于任何源图像文件所在目录（或 `source_paths` 指定目录）内时拒绝写入。
- split 文件按路径排序、每行一个，便于审计与后续闸门消费。
- 写入返回 `path`、`bytes`、`sha256`（以及 manifest 的 `dataset_id`/`fingerprint`）。

## 10. 后续如何接入验证闸门（设计，不在本任务实现）

该模块只产出事实与结构化错误，不决定实验流程。建议后续闸门按以下顺序消费：

1. `build_manifest` → 固定数据快照与 `fingerprint`。
2. `split_manifest` → 产出 train/validation/test，并保存 `split_strategy`/`seed` 以便复现。
3. `validate_manifest`（`check_files/check_hashes/check_duplicates`）→ 任何 `ok=False` 阻断训练/评测。
4. `detect_leakage` → `leakage_count > 0` 视为数据隔离失败；跨 split 泄漏必须清零。
5. `coverage_report` → 空 split、类别不平衡、元数据缺失作为告警或策略阈值；验证集/测试集覆盖不足时阻止晋级。
6. `write_manifest` / `write_split_files` → 将清单与 split 文件写入 `.state/experiments/<run>/`，作为证据与运行记录的一部分。

## 11. CLI

```powershell
python -m vision_cli experiment dataset build --image a.bmp --image b.bmp `
  --sidecar labels.json --root .state/datasets/demo `
  --split train=0.7,validation=0.15,test=0.15 --out .state/datasets/demo/manifest.json --json
python -m vision_cli experiment dataset validate .state/datasets/demo/manifest.json --json
python -m vision_cli experiment dataset coverage .state/datasets/demo/manifest.json --json
python -m vision_cli experiment dataset leakage .state/datasets/demo/manifest.json --json
python -m vision_cli experiment dataset split .state/datasets/demo/manifest.json `
  --ratio train=0.6,validation=0.2,test=0.2 --seed 3 --out .state/datasets/demo/split.json --json
```

`build`/`split` 的 `--out` 使用原子写；不传 `--out` 时直接返回 manifest。`--paths-file` 可替代重复 `--image`，`--strict` 让缺失/不可读图片直接失败。

## 12. 当前缺口

- **近重复检测**：目前仅完整文件 SHA-256；感知哈希（pHash/dHash）与裁剪/缩放检测未实现。
- **标签与元数据采集 UI**：本层只接受映射/sidecar；人工标注界面由其他层提供。
- **复杂分层联合配额**：仅按分组独立分配比例，未做多键联合的严格配额求解（例如同时满足每个工位在每个 split 的最低数量）。
- **增量 manifest**：当前每次构建读取给定路径；未实现大型数据集的部分增量更新。
