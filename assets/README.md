# 应用图标

项目图标包含以下文件：

```text
assets/app-icon.svg  # 可编辑矢量母版
assets/app-icon.png  # 1024×1024 透明 PNG 母版
assets/app.ico       # Windows 多尺寸应用图标
```

`packaging/SerialTelnetBridge.spec` 会在该文件存在时自动将它配置为 `SerialTelnetBridge.exe` 的图标；文件不存在时仍可正常构建，只是不设置自定义图标。建议使用包含 16、32、48、256 像素尺寸的标准 `.ico` 文件。

当前 `app.ico` 包含 16、24、32、48、64、128 和 256 像素图层。重新生成图标时，
应从 SVG 母版渲染 PNG，再从同一 PNG 生成所有 ICO 尺寸，避免不同格式出现构图偏差。
