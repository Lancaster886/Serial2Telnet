# Linux 无界面版

解压 `linux-x86_64-headless.tar.gz` 后，进入包内目录。先用 `./serial-telnet-headless --list-ports` 查看串口，复制 `config.example.toml` 为 `config.toml` 并修改设备路径。前台启动：

```sh
./serial-telnet-headless --config ./config.toml --check-config
./serial-telnet-headless --config ./config.toml
```

## 可选：部署为 systemd 服务

需要 MCP 时，在 TOML 中添加 `[mcp]`。`token_env` 和 `password_env` 引用进程环境变量；systemd 服务可从 `/etc/serial-telnet-bridge/credentials.env` 读取 `变量名=值`。手动运行 `--check-config`（包括安装脚本中的预检查）时也要向该进程提供这些变量。若配置文件中没有 `[mcp]`，只启动 Telnet。

适用于带 `dialout` 用户组的 Debian / Ubuntu 系统。若已安装旧版服务，先停止 `serial-telnet-bridge` 并备份旧配置，根据新示例迁移 `/etc/serial-telnet-bridge/config.toml`。安装脚本会检查并保留已有配置，不兼容时会退出。

```sh
sudo sh install.sh
sudoedit /etc/serial-telnet-bridge/config.toml
sudo systemctl enable --now serial-telnet-bridge
journalctl -u serial-telnet-bridge -f
```

从源码安装时，先构建无界面版，再从仓库根执行 `sudo sh deploy/linux/install.sh rust/target/release/serial-telnet-headless`。修改服务配置后使用 `sudo systemctl restart serial-telnet-bridge` 应用。
