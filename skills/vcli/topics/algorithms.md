# Topic: Built-in MVP Algorithms (`vcli algo`)

MVPlatform ships built-in vision algorithms inside `PowerCV.dll`, `BasePackage.dll`, `TCCScript.dll`, and `ACP_Runtime2.dll`.

## 1. Dynamic Discovery (Never Guess Names)
1. List available algorithms by category:
   `python -m vision_cli algo list [--category preprocess|locate|measure|inspect|script] --json`
2. Inspect exact parameters, default values, `<LinkAttr>` patterns, and live WebApi types:
   `python -m vision_cli algo info <AlgorithmType> [--live] --json`

## 2. Common Algorithm Patterns
- **Gray / Color check**: `图像预处理工具` -> `颜色统计工具` (ROI `区域位置`, mean/variance outputs).
- **Positioning + Measurement**: `模版匹配工具` / `形状匹配工具` -> `直线查找工具` / `圆查找工具` / `边缘测量工具` / `边对测量工具` / `距离测量工具`, linking downstream `位置参考` via `<LinkAttr>` to `<Locator>.当前位置`.
- **Defect / Blob / Code**: `斑点分析工具`, `图案缺陷检测工具`, `二维码识别工具`, `一维码识别工具`, `自动OCR识别工具`.

## 3. Rules
- Preserve exact historical spelling (e.g., `模版匹配工具`, `多点园查找工具`).
- Algorithms mount inside a detector's `图像处理对象列表`, NOT in `组件管理器.工程界面的组件`.
- Always check `project resources <project>` after adding algorithms from external donor projects to confirm DLLs exist in `Com_dll/`.
