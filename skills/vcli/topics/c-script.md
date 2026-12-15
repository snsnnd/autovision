# Topic: MVPlatform TCC C Scripts (`C语言脚本组件` & `C语言脚本对象`)

Event-driven C scripts compile on TCC via `MVPScriptTest.exe` and `TCCScript.dll`.

## 1. Two Script Types & Minimum Callbacks
| Type | Role | Required Callbacks |
|---|---|---|
| `C语言脚本组件` (project flow component) | Custom logic / I/O bridge between flow slots | `main(MVP_HANDLE)` (+ `OnRecvData` when receiving slots exist) |
| `C语言脚本对象` (detector tool, type=103) | Pixel processing on `ROIBuff`, geometry clustering, aggregate pass/fail | `main(MVP_HANDLE)` + `OnImageProc(MVP_HANDLE, unsigned char* ROIBuff, REGION_HANDLE hRegion)` |

## 2. Core Macros & Safety Rules (Distilled from `MVP平台C语言脚本编程规则`)
- **Attributes (`ADD_ATTR` / `GET_ATTR_*` / `SET_ATTR_*`)**:
  - Register in `main()`: `ADD_ATTR("阈值", ATTRIBUT_TYPE_FLOAT);`, mark outputs/readonly via `SET_ATTR_PROP("结果", ATTR_PROP_OUTPUT | ATTR_PROP_READONLY);`.
  - **Null-check rule**: `GET_ATTR_INT` / `GET_ATTR_FLOAT` / `GET_ATTR_BOOL` have NO null guard; check `GET_ATTR_VAL("Comp.Attr")` != NULL on external/optional attributes first.
  - **Bool trap**: `GET_ATTR_BOOL` treats non-empty string `"0"` as truthy in `mvp.h`; parse string values explicitly when reading `"0"` vs `"false"`.
  - **Persist boundary**: runtime `ADD_ATTR` properties only exist in memory when WebApi runs (`attr set --strict` works online, but `host stop` persist skips dynamic non-XML attributes cleanly). Save script parameter defaults inside the `.c` `main()` initializer via `script write`.
- **Slots (`C语言脚本组件`)**:
  - In `OnRecvData`, every received `hMVPData` MUST be either forwarded once (`SEND_MVPDATA`) or freed (`RELEASE_MVPDATA`), never both or neither.
  - Payload byte conventions: `INT`=4, `BOOL`/`TRIGGER`=1, `STRING`=len+1 (`\0`). Forward host image handles rather than raw byte buffers.
- **`ROIBuff` & `REGION_HANDLE` (`C语言脚本对象`)**:
  - `hRegion` is opaque `void*` in `mvp.h`; inspect existing reference `.c` scripts (`script read <ref> --head 80 --json`) for verified `REGION_HANDLE` (`ver=1, left, top, right, bottom`) and `ROIBuff` ROI-stride usage before writing pixel loops.
  - To inspect extracted `ROIBuff` imagery via `snap`, set tool `输出图像=图像处理结果` (or `用户自绘图形`) and verify via `host eval --wait 1.5 --snap <Tool>:<out.jpg> --compact`.

## 3. CLI Script Workflow
1. Choose the right layer: **C 语言工具** (`C语言脚本对象`, inside detector) uses `script scaffold <proj> <name.c> --mode tool --apply --json` -> `tool add <proj> <Detector> C语言脚本对象`; **C 语言组件** (`C语言脚本组件`, top-level flow node) uses `script scaffold <proj> <name.c> --mode component --apply --json` -> `comp add <proj> C语言脚本组件`. For lock-free zero-race image + metrics bundling into Win32 SPSC Shared Memory Ring (`atomic=true, sync_status=exact`), use `script scaffold <proj> <name.c> --mode atomic-shm --shm <name> --link-attr "<上游.属性1>,<属性2>" --apply --json` -> attach at detector end -> consume via `snap --shm <name>` or `collect start --project <proj> --shm <name>`. Also browse via `script list --compact --json`.
2. Read slices (avoid reading 50 KB whole files): `python -m vision_cli script read <file> --head 80 --json` / `--range 81:180 --json`
3. Offline compile, callback & batch sweep check: `python -m vision_cli script test <file> --project <proj> --compact --json` / `python -m vision_cli script bench <file> --project <proj> --sweep "二值阈值=100,150,200" --json`
4. Safe write (UTF-8 input -> GBK file + mandatory pre-compile gate): `python -m vision_cli script write <proj> <name.c> --from-file <src> --apply --json`
   Live update of a running host (write through the kernel + re-set `组件源代码文件` to trigger compile; requires `--apply` and `--live-comp`, optional runtime expectation):
   `python -m vision_cli script write <proj> <name.c> --from-file <src> --live --live-comp <component> --live-expect "<component>.<output>=<value>" --apply --json`
   If `--live-expect` is not met within `--live-timeout`, the previous source is restored and the command fails. A successful live write alone does **not** prove the runtime effect.
5. Declarative C + `.ui` twin & isolated `f_mainFrame.ui` toolbar bind: `python -m vision_cli script scaffold <proj> <name.c> --params-json - --with-ui --factory <Factory> --main-ui .state/ui_staging/f_mainFrame.ui --bootstrap-ui --apply --json` (or `script ui-bind <proj> <Factory> --script <name.c> ...`). Load topic `c-script-qapp-integration` for full QApp rules.
