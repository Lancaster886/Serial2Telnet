# PyInstaller Qt 组件裁剪实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修正 PyInstaller 对未使用 Qt 组件的误收集，在不改变应用功能的前提下降低 Windows onedir 产物的解压与压缩体积。

**Architecture:** 新增一个无第三方依赖的构建辅助模块，按 PyInstaller TOC 条目的目标路径识别未使用 Qt 模块、插件和软件 OpenGL 运行库。spec 保留模块图 excludes，并把该过滤器同时应用于 `Analysis.binaries` 和 `Analysis.datas`；普通单元测试验证过滤边界，最终以干净构建和打包程序启动作为集成门禁。

**Tech Stack:** Python 3.11+、PyInstaller 6.x、PySide6 6.6+、pytest 8+、Ruff、PowerShell。

## Global Constraints

- 只修改构建辅助代码、PyInstaller spec 和相关测试，不修改串口、Telnet、Controller 或 GUI 行为。
- 保持 Windows onedir 分发方式，不启用 onefile 或安装器。
- 必须保留 QtCore、QtGui、QtWidgets、`platforms/qwindows.dll`、应用资源和非 Qt 运行依赖。
- 必须移除 Qt Quick、QML、PDF、OpenGL、SVG、Virtual Keyboard 组件及 `opengl32sw.dll`。
- 路径匹配必须同时支持 `/`、`\` 和不同大小写，并保持 TOC 条目内容与顺序不变。
- 只有完整 pytest、Ruff、干净 Windows 构建、文件清单检查和 EXE 启动冒烟全部通过，才能报告完成。

---

## 文件结构

- Create: `build_support/__init__.py` — 标识项目专用构建辅助包，不承载运行时逻辑。
- Create: `build_support/pyinstaller_qt_filter.py` — 提供纯函数形式的 TOC 过滤规则。
- Create: `tests/test_pyinstaller_qt_filter.py` — 覆盖排除、保留、大小写、路径分隔符和顺序稳定性。
- Modify: `packaging/SerialTelnetBridge.spec` — 加载过滤器并同时过滤 binaries 与 datas。
- Create: `tests/test_pyinstaller_spec.py` — 静态验证 spec 的两类 TOC 都经过过滤，防止集成配置回退。

### Task 1: 实现可测试的 Qt TOC 过滤器

**Files:**
- Create: `build_support/__init__.py`
- Create: `build_support/pyinstaller_qt_filter.py`
- Create: `tests/test_pyinstaller_qt_filter.py`

**Interfaces:**
- Consumes: PyInstaller TOC 风格的 `list[tuple[str, str, str]]`，每个条目的第一个字段为产物中的目标路径。
- Produces: `should_exclude_qt_toc_entry(destination_name: str) -> bool` 和 `filter_qt_toc_entries(entries: Iterable[TocEntry]) -> list[TocEntry]`。

- [ ] **Step 1: 写入首个失败测试，定义误收集文件的期望行为**

在 `tests/test_pyinstaller_qt_filter.py` 中先用路径加载器确保模块缺失时产生明确断言失败，再覆盖当前产物中实际出现的误收集文件：

```python
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILTER_PATH = ROOT / "build_support" / "pyinstaller_qt_filter.py"


def _load_filter_module():
    assert FILTER_PATH.is_file(), "PyInstaller Qt filter module does not exist"
    spec = importlib.util.spec_from_file_location("pyinstaller_qt_filter", FILTER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "destination",
    [
        "_internal/PySide6/Qt6Quick.dll",
        "_internal/PySide6/Qt6Qml.dll",
        "_internal/PySide6/Qt6QmlMeta.dll",
        "_internal/PySide6/Qt6QmlModels.dll",
        "_internal/PySide6/Qt6QmlWorkerScript.dll",
        "_internal/PySide6/Qt6Pdf.dll",
        "_internal/PySide6/Qt6OpenGL.dll",
        "_internal/PySide6/Qt6Svg.dll",
        "_internal/PySide6/Qt6VirtualKeyboard.dll",
        "_internal/PySide6/opengl32sw.dll",
        "_internal/PySide6/plugins/iconengines/qsvgicon.dll",
        "_internal/PySide6/plugins/imageformats/qpdf.dll",
        "_internal/PySide6/plugins/imageformats/qsvg.dll",
        "_internal/PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
        "_internal/PySide6/Qt/qml/QtQuick/Controls/plugin.dll",
    ],
)
def test_optional_qt_artifacts_are_excluded(destination: str) -> None:
    module = _load_filter_module()
    assert module.should_exclude_qt_toc_entry(destination)
```

- [ ] **Step 2: 运行首个测试并确认按预期失败**

Run: `.venv\Scripts\python -m pytest tests/test_pyinstaller_qt_filter.py -q`

Expected: FAIL，信息包含 `PyInstaller Qt filter module does not exist`，证明测试捕获的是尚未实现的过滤器。

- [ ] **Step 3: 写入最小过滤实现**

创建 `build_support/__init__.py`：

```python
"""Build-only helpers for SerialTelnetBridge packaging."""
```

创建 `build_support/pyinstaller_qt_filter.py`：

```python
"""Filter unused Qt artifacts from PyInstaller TOC collections."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar

TocEntry = TypeVar("TocEntry", bound=tuple[str, ...])

_OPTIONAL_QT_PREFIXES = (
    "qt6quick",
    "qtquick",
    "qt6qml",
    "qtqml",
    "qt6pdf",
    "qtpdf",
    "qt6opengl",
    "qtopengl",
    "qt6svg",
    "qtsvg",
    "qt6virtualkeyboard",
    "qtvirtualkeyboard",
)
_OPTIONAL_QT_FILENAMES = frozenset(
    {
        "opengl32sw.dll",
        "qpdf.dll",
        "qsvg.dll",
        "qsvgicon.dll",
        "qtvirtualkeyboardplugin.dll",
    }
)


def should_exclude_qt_toc_entry(destination_name: str) -> bool:
    normalized = destination_name.replace("\\", "/").casefold()
    parts = tuple(part for part in normalized.split("/") if part)
    filename = parts[-1] if parts else ""
    return (
        "qml" in parts
        or filename in _OPTIONAL_QT_FILENAMES
        or filename.startswith(_OPTIONAL_QT_PREFIXES)
    )


def filter_qt_toc_entries(entries: Iterable[TocEntry]) -> list[TocEntry]:
    return [entry for entry in entries if not should_exclude_qt_toc_entry(entry[0])]
```

- [ ] **Step 4: 运行目标测试并确认转绿**

Run: `.venv\Scripts\python -m pytest tests/test_pyinstaller_qt_filter.py -q`

Expected: PASS。

- [ ] **Step 5: 添加保留边界和 TOC 稳定性测试**

向 `tests/test_pyinstaller_qt_filter.py` 添加：

```python
@pytest.mark.parametrize(
    "destination",
    [
        "_internal/PySide6/Qt6Core.dll",
        "_internal/PySide6/Qt6Gui.dll",
        "_internal/PySide6/Qt6Widgets.dll",
        "_internal/PySide6/plugins/platforms/qwindows.dll",
        "_internal/python312.dll",
        "serial_telnet_bridge/styles.qss",
    ],
)
def test_required_runtime_artifacts_are_preserved(destination: str) -> None:
    module = _load_filter_module()
    assert not module.should_exclude_qt_toc_entry(destination)


def test_filter_is_case_insensitive_and_accepts_windows_paths() -> None:
    module = _load_filter_module()
    assert module.should_exclude_qt_toc_entry(
        r"_INTERNAL\PYSIDE6\PLUGINS\IMAGEFORMATS\QSVG.DLL"
    )


def test_filter_preserves_entry_contents_and_order() -> None:
    module = _load_filter_module()
    core = ("_internal/PySide6/Qt6Core.dll", "C:/qt/Qt6Core.dll", "BINARY")
    quick = ("_internal/PySide6/Qt6Quick.dll", "C:/qt/Qt6Quick.dll", "BINARY")
    style = ("serial_telnet_bridge/styles.qss", "C:/app/styles.qss", "DATA")

    assert module.filter_qt_toc_entries([core, quick, style]) == [core, style]
```

- [ ] **Step 6: 运行过滤器测试和 Ruff**

Run: `.venv\Scripts\python -m pytest tests/test_pyinstaller_qt_filter.py -q`

Expected: PASS。

Run: `.venv\Scripts\python -m ruff check build_support tests/test_pyinstaller_qt_filter.py`

Expected: `All checks passed!`

- [ ] **Step 7: 提交过滤器与测试**

```powershell
git add -- build_support/__init__.py build_support/pyinstaller_qt_filter.py tests/test_pyinstaller_qt_filter.py
git commit -m "build: 增加可测试的 Qt 组件过滤器" -m "识别未使用的 Quick、QML、PDF、OpenGL、SVG 和虚拟键盘文件。`n`n保留核心 Qt 运行库，并覆盖路径、大小写和 TOC 顺序边界。`n`n已通过过滤器单元测试与 Ruff 检查。"
```

### Task 2: 将过滤器接入 PyInstaller spec

**Files:**
- Modify: `packaging/SerialTelnetBridge.spec`
- Create: `tests/test_pyinstaller_spec.py`

**Interfaces:**
- Consumes: Task 1 的 `filter_qt_toc_entries(entries)`。
- Produces: 分别过滤后的 `filtered_binaries` 和 `filtered_datas`，供 `COLLECT` 使用。

- [ ] **Step 1: 写入失败的 spec 集成测试**

创建 `tests/test_pyinstaller_spec.py`：

```python
from pathlib import Path


SPEC_PATH = Path(__file__).resolve().parents[1] / "packaging" / "SerialTelnetBridge.spec"


def test_spec_filters_binaries_and_datas() -> None:
    spec_source = SPEC_PATH.read_text(encoding="utf-8")

    assert "filter_qt_toc_entries(analysis.binaries)" in spec_source
    assert "filter_qt_toc_entries(analysis.datas)" in spec_source
    assert "filtered_datas" in spec_source
```

- [ ] **Step 2: 运行测试并确认按预期失败**

Run: `.venv\Scripts\python -m pytest tests/test_pyinstaller_spec.py -q`

Expected: FAIL，缺少 `filter_qt_toc_entries(analysis.datas)` 或 `filtered_datas`。

- [ ] **Step 3: 修改 spec 使用共享过滤器**

在 `packaging/SerialTelnetBridge.spec` 中：

1. 导入 `sys`。
2. 在计算 `PROJECT_ROOT` 后，将其字符串路径插入 `sys.path`。
3. 导入 `filter_qt_toc_entries`。
4. 删除 spec 内部 `_optional_qt` 和列表推导过滤规则。
5. 使用以下结果：

```python
filtered_binaries = filter_qt_toc_entries(analysis.binaries)
filtered_datas = filter_qt_toc_entries(analysis.datas)
```

6. 将 `COLLECT` 的 datas 参数从 `analysis.datas` 改为 `filtered_datas`。

- [ ] **Step 4: 运行 spec 集成测试和过滤器测试**

Run: `.venv\Scripts\python -m pytest tests/test_pyinstaller_spec.py tests/test_pyinstaller_qt_filter.py -q`

Expected: PASS。

- [ ] **Step 5: 运行完整自动化测试和 Ruff**

Run: `.venv\Scripts\python -m pytest -q`

Expected: 全部测试通过，数量至少为现有 138 项加本计划新增参数化用例。

Run: `.venv\Scripts\python -m ruff check .`

Expected: `All checks passed!`

- [ ] **Step 6: 提交 spec 集成**

```powershell
git add -- packaging/SerialTelnetBridge.spec tests/test_pyinstaller_spec.py
git commit -m "build: 修正 PyInstaller 的 Qt 误收集" -m "同时过滤 Analysis 的 binaries 与 datas，移除无用 Qt 组件。`n`n保留模块图 excludes，并增加 spec 集成回归测试。`n`n已通过完整 pytest 与 Ruff 检查。"
```

### Task 3: 执行干净构建、启动冒烟与体积验收

**Files:**
- Verify: `dist/SerialTelnetBridge/`
- Verify: `dist/SerialTelnetBridge/SerialTelnetBridge.exe`

**Interfaces:**
- Consumes: Task 2 更新后的 PyInstaller spec。
- Produces: 不含目标可选 Qt 文件、能够启动的 Windows onedir 产物和可复核的体积数据。

- [ ] **Step 1: 记录当前产物基线**

在清理前运行 PowerShell：

```powershell
$root = Resolve-Path 'dist\SerialTelnetBridge'
$files = Get-ChildItem -LiteralPath $root -Recurse -File
$bytes = ($files | Measure-Object -Property Length -Sum).Sum
[pscustomobject]@{ Files = $files.Count; Bytes = $bytes; MiB = [math]::Round($bytes / 1MB, 2) }
```

Expected: 记录文件数量和解压总字节数；若当前 dist 不存在，则使用 v0.2.0 已记录的 173 个文件、112.63 MiB 作为发布基线并明确说明来源。

- [ ] **Step 2: 执行干净 Windows onedir 构建**

`build_windows.bat` 含交互式 `pause`，自动验证时直接调用等价非交互命令：

```powershell
Remove-Item -LiteralPath 'build' -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath 'dist' -Recurse -Force -ErrorAction SilentlyContinue
.venv\Scripts\python -m PyInstaller --noconfirm --clean packaging\SerialTelnetBridge.spec
```

Expected: exit code 0，并生成 `dist\SerialTelnetBridge\SerialTelnetBridge.exe`。

- [ ] **Step 3: 验证误收集文件已经消失、核心文件仍存在**

```powershell
$root = Resolve-Path 'dist\SerialTelnetBridge'
$forbidden = Get-ChildItem -LiteralPath $root -Recurse -File | Where-Object {
    $_.Name -match '(?i)(quick|qml|pdf|opengl|svg|virtualkeyboard)' -or
    $_.FullName -match '(?i)[\\/]qml[\\/]'
}
if ($forbidden) { $forbidden.FullName; throw 'Optional Qt artifacts remain' }

$required = @(
    'SerialTelnetBridge.exe',
    '_internal\PySide6\Qt6Core.dll',
    '_internal\PySide6\Qt6Gui.dll',
    '_internal\PySide6\Qt6Widgets.dll',
    '_internal\PySide6\plugins\platforms\qwindows.dll'
)
foreach ($relative in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $root $relative))) {
        throw "Required artifact missing: $relative"
    }
}
```

Expected: 没有 forbidden 输出，所有 required 文件存在。

- [ ] **Step 4: 启动并关闭打包程序完成 GUI 冒烟**

```powershell
$exe = Resolve-Path 'dist\SerialTelnetBridge\SerialTelnetBridge.exe'
$process = Start-Process -FilePath $exe -PassThru -WindowStyle Hidden
Start-Sleep -Seconds 3
if ($process.HasExited) { throw "Packaged GUI exited early with code $($process.ExitCode)" }
Stop-Process -Id $process.Id
$process.WaitForExit()
```

Expected: 程序在 3 秒后仍存活，并可正常终止。实板串口/Telnet 回归由用户设备环境补充；本次构建层修改不改变业务代码。

- [ ] **Step 5: 计算新产物体积并生成对比 ZIP**

```powershell
$root = Resolve-Path 'dist\SerialTelnetBridge'
$files = Get-ChildItem -LiteralPath $root -Recurse -File
$bytes = ($files | Measure-Object -Property Length -Sum).Sum
$zip = Join-Path (Resolve-Path 'dist') 'SerialTelnetBridge-pyinstaller-pruned.zip'
Compress-Archive -Path "$root\*" -DestinationPath $zip -CompressionLevel Optimal -Force
$zipBytes = (Get-Item -LiteralPath $zip).Length
[pscustomobject]@{
    Files = $files.Count
    UnpackedBytes = $bytes
    UnpackedMiB = [math]::Round($bytes / 1MB, 2)
    ZipBytes = $zipBytes
    ZipMiB = [math]::Round($zipBytes / 1MB, 2)
}
```

Expected: 解压和 ZIP 体积均小于 v0.2.0 基线，并报告精确字节数与 MiB。

- [ ] **Step 6: 最终重新运行测试与静态检查**

Run: `.venv\Scripts\python -m pytest -q`

Expected: 全部测试通过。

Run: `.venv\Scripts\python -m ruff check .`

Expected: `All checks passed!`

- [ ] **Step 7: 检查提交范围**

```powershell
git status --short
git diff --check HEAD~2..HEAD
git log -3 --oneline
```

Expected: 源码工作树干净；只有设计文档、实施计划、构建辅助模块、spec 和相关测试进入提交，`build`、`dist` 与 ZIP 不进入 Git。
