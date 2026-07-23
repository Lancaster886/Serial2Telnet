# 应用图标

可选的 Windows 图标文件应命名为 `app.ico` 并放在本目录：

```text
assets/app.ico
```

`packaging/SerialTelnetBridge.spec` 会在该文件存在时自动将它配置为 `SerialTelnetBridge.exe` 的图标；文件不存在时仍可正常构建，只是不设置自定义图标。建议使用包含 16、32、48、256 像素尺寸的标准 `.ico` 文件。
