# PyInstaller Qt 误收集修正设计

## 背景

当前 Windows onedir 产物使用 PyInstaller 打包 PySide6 应用。应用只直接使用
QtCore、QtGui 和 QtWidgets，但构建目录仍包含 Qt Quick、QML、PDF、软件 OpenGL
渲染器等未使用组件。现有 spec 已配置模块排除和二进制名称过滤，但过滤范围不足：
它只处理 `Analysis.binaries`，并且无法识别 `opengl32sw.dll` 这类名称中不带 Qt
模块名的可选运行库。

这些误收集文件显著增加 ZIP 和解压目录体积。本次优化只修正打包边界，不更换
PySide6，不改变程序功能、Telnet 行为或串口性能。

## 目标

1. 从 Windows onedir 产物中移除应用未使用的 Qt Quick、QML、PDF、OpenGL、SVG
   和 Virtual Keyboard 组件。
2. 移除仅供 Qt 软件 OpenGL 渲染使用的 `opengl32sw.dll`。
3. 保留 QtCore、QtGui、QtWidgets、Windows 平台插件以及应用启动所需的运行库。
4. 让过滤规则可以脱离 PyInstaller 构建进行单元测试，防止后续依赖升级导致回归。
5. 记录优化前后 ZIP、解压目录和文件数量的实测差异。

## 非目标

- 不追求本次产物小于 10 MiB。
- 不切换到 C#、Rust、C++ 或其他 GUI 技术栈。
- 不启用 onefile，也不引入安装器。
- 不删除未经过启动验证的 Qt 平台插件、图像插件或系统运行库。
- 不修改业务源代码和现有配置格式。

## 方案比较

### 方案 A：继续在 spec 内扩展字符串过滤

直接向现有 `_optional_qt` 列表添加名称，并分别过滤 binaries 和 datas。改动最少，
但规则只能在执行 spec 时运行，不便单元测试，也容易因路径分隔符和大小写变化失效。

### 方案 B：提取独立、可测试的 TOC 过滤器（采用）

在 `packaging` 下增加一个无第三方依赖的小模块。模块接收 PyInstaller TOC 条目，
统一规范化目标路径并应用精确的可选组件规则。spec 对 `analysis.binaries` 和
`analysis.datas` 都调用该函数。

该方案改动仍然局限于打包层，同时能用普通 pytest 覆盖保留和排除行为，后续升级
PyInstaller 或 PySide6 时更容易发现回归。

### 方案 C：改用 Qt/PySide6 的全量白名单

只允许已知 DLL 和插件进入产物，理论上体积最小，但 Qt 在不同版本和 Windows
环境下的隐式依赖可能变化。白名单容易误删平台插件、图像格式插件或 ICU 等启动
依赖，维护风险高，因此不采用。

## 过滤器设计

新增 `packaging/pyinstaller_qt_filter.py`，提供一个面向 TOC 列表的纯函数。每个
TOC 条目以第一个字段的目标路径作为判断依据；路径判断统一转换反斜杠为正斜杠，
并使用不区分大小写的比较。

过滤规则覆盖两类内容：

1. 可选 Qt 模块及其 Python 扩展、原生 DLL和相关资源目录：QtQuick、QtQml、
   QtPdf、QtOpenGL、QtSvg、QtVirtualKeyboard。
2. 独立软件渲染运行库：文件名精确匹配 `opengl32sw.dll`。

规则应同时识别文件名和目录段，避免只过滤 DLL、却留下对应 `.pyd`、QML 资源或
元数据。匹配必须限定在组件边界，不能因为普通路径包含相似子串而误删核心文件。

spec 保留当前 `Analysis.excludes`，用于阻止模块图继续扩散；随后分别过滤
`analysis.binaries` 和 `analysis.datas`，把过滤结果传给 `COLLECT`。这种两层策略
分别控制依赖分析和最终收集结果。

## 安全边界

以下内容明确保留：

- `Qt6Core.dll`、`Qt6Gui.dll`、`Qt6Widgets.dll`；
- `PySide6.QtCore`、`PySide6.QtGui`、`PySide6.QtWidgets` 对应扩展；
- `platforms/qwindows.dll`；
- 应用实际收集到的 Windows C/C++、Python、Telnet 和串口运行依赖；
- `styles.qss` 以及应用图标和版本资源。

如果构建产物启动失败，不通过恢复全部 PySide6 组件解决；应先确认缺失文件属于
哪项实际依赖，再最小化调整过滤规则。

## 测试设计

新增单元测试验证：

1. 六类可选 Qt 模块的 DLL、`.pyd` 和资源路径会被移除。
2. `opengl32sw.dll` 在不同大小写和路径分隔符下都会被移除。
3. Qt Core、Gui、Widgets 和 `qwindows.dll` 会被保留。
4. 非 Qt 的普通二进制、应用数据以及 TOC 条目的其余字段保持不变。
5. 输入顺序保持不变，便于稳定复现构建结果。

完成单元测试后执行完整 pytest 和 Ruff，再执行干净的 Windows onedir 构建。

## 构建与验收

验收步骤如下：

1. 记录当前 v0.2.0 产物的 ZIP 大小、解压目录大小和文件数量作为基线。
2. 清理项目自己的 `build` 和 `dist` 后重新执行 `packaging/build_windows.bat`。
3. 检查产物中不存在目标可选组件和 `opengl32sw.dll`。
4. 启动打包后的 `SerialTelnetBridge.exe`，确认主窗口能够正常创建并关闭。
5. 执行一次最小串口/Telnet 功能检查；没有实板时至少完成 GUI 和服务生命周期
   冒烟测试，并明确标注实板验证状态。
6. 重新生成 ZIP，报告优化后的压缩大小、解压大小、文件数量和相对变化。

只有测试、静态检查、构建、文件清单检查和打包程序启动全部通过，才视为本次优化
完成。

## 风险与回退

- PySide6 的间接依赖会随版本变化。单元测试只能验证规则，最终启动验证仍是必要
  门禁。
- 某些显卡环境可能需要不同的 OpenGL 后端。本应用是普通 Widgets 工具且不使用
  Qt OpenGL API，因此先移除软件 OpenGL 渲染库；若在目标环境出现可复现的启动或
  绘制故障，再恢复该单一文件，而不是恢复全部可选模块。
- 所有修改集中在 `packaging` 和测试目录，回退时可以独立撤销，不影响业务代码。
