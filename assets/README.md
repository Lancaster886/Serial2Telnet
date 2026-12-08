# 应用图标

项目图标包含以下文件：

```text
assets/app-icon.svg  # 可编辑矢量母版
assets/app-icon.png  # 1024×1024 透明 PNG 母版
assets/app.ico       # Windows 多尺寸应用图标
```

Windows 构建通过 `rust/desktop/app.rc` 嵌入 `app.ico`，Linux 桌面版使用 `app-icon.png`。

当前 `app.ico` 包含 16、24、32、48、64、128 和 256 像素图层。重新生成图标时，
应从 SVG 母版渲染 PNG，再从同一 PNG 生成所有 ICO 尺寸，避免不同格式出现构图偏差。
