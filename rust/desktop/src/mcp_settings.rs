use std::net::Ipv4Addr;

use eframe::egui;
use tokio::{
    runtime::{Handle, Runtime},
    sync::oneshot,
    task::JoinHandle,
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::{
    CHROME, MUTED, ONLINE, SURFACE,
    controls::{self, BORDER, ICON, INK, Icon},
    mcp::{self, Bridges, Config},
};

const SETTINGS_KEY: &str = "mcp-service-v1";

#[derive(Default)]
pub(crate) struct StartupOptions {
    port: Option<u16>,
    skip_auto_start: bool,
}

impl StartupOptions {
    pub(crate) fn parse(mut args: impl Iterator<Item = String>) -> std::io::Result<Self> {
        let mut options = Self::default();
        while let Some(arg) = args.next() {
            if arg == "--no-mcp" {
                options.skip_auto_start = true;
                continue;
            }
            let value = if arg == "--mcp-port" {
                args.next()
            } else if let Some(port) = arg.strip_prefix("--mcp-port=") {
                Some(port.to_owned())
            } else {
                continue;
            };
            options.port = Some(
                value
                    .and_then(|s| s.parse().ok())
                    .filter(|p| *p != 0)
                    .ok_or_else(|| {
                        std::io::Error::new(
                            std::io::ErrorKind::InvalidInput,
                            "--mcp-port requires a port between 1 and 65535",
                        )
                    })?,
            );
        }
        Ok(options)
    }
}

pub(crate) struct McpSettings {
    pub(crate) bridges: Bridges,
    saved: Config,
    form: Config,
    host: String,
    port: String,
    open: bool,
    error: Option<String>,
    service: Option<Service>,
    restart: Option<Config>,
    import: Option<crate::legacy::Profiles>,
    import_confirmed: bool,
    startup_port: Option<u16>,
}

struct Service {
    config: Config,
    cancel: CancellationToken,
    ready: oneshot::Receiver<()>,
    finished: oneshot::Receiver<std::io::Result<()>>,
    task: JoinHandle<()>,
    running: bool,
}

impl McpSettings {
    #[cfg(all(test, unix))]
    pub(crate) fn new(storage: Option<&dyn eframe::Storage>, runtime: &Handle) -> Self {
        Self::with_legacy(storage, runtime, None, StartupOptions::default())
    }

    pub(crate) fn with_legacy(
        storage: Option<&dyn eframe::Storage>,
        runtime: &Handle,
        legacy: Option<Config>,
        options: StartupOptions,
    ) -> Self {
        let mut saved: Config = storage
            .and_then(|storage| eframe::get_value(storage, SETTINGS_KEY))
            .or(legacy)
            .unwrap_or_default();
        saved.state_directory = eframe::storage_dir("serial-telnet-bridge-rust");
        let mut settings = Self {
            bridges: Bridges::default(),
            form: saved.clone(),
            host: saved.host.to_string(),
            port: saved.port.to_string(),
            saved,
            open: false,
            error: None,
            service: None,
            restart: None,
            import: None,
            import_confirmed: false,
            startup_port: options.port,
        };
        if settings.saved.auto_start && !options.skip_auto_start {
            let mut config = settings.saved.clone();
            config.port = options.port.unwrap_or(config.port);
            settings.start(config, runtime);
        }
        settings
    }

    pub(crate) fn open(&mut self) {
        if !self.open {
            self.form = self.saved.clone();
            self.host = self.saved.host.to_string();
            self.port = self.startup_port.unwrap_or(self.saved.port).to_string();
            self.open = true;
        }
    }

    pub(crate) fn save(&self, storage: &mut dyn eframe::Storage) {
        eframe::set_value(storage, SETTINGS_KEY, &self.saved);
    }

    fn start(&mut self, config: Config, runtime: &Handle) {
        self.error = None;
        if let Some(service) = &self.service {
            self.restart = Some(config);
            service.cancel.cancel();
            return;
        }
        let cancel = CancellationToken::new();
        let (mark_ready, ready) = oneshot::channel();
        let (mark_finished, finished) = oneshot::channel();
        let task = runtime.spawn({
            let config = config.clone();
            let bridges = self.bridges.clone();
            let cancel = cancel.clone();
            async move {
                let result = mcp::serve(config, bridges, cancel, mark_ready).await;
                let _ = mark_finished.send(result);
            }
        });
        self.service = Some(Service {
            config,
            cancel,
            ready,
            finished,
            task,
            running: false,
        });
    }

    pub(crate) fn refresh(&mut self, runtime: &Handle) {
        if let Some(service) = &mut self.service {
            if !service.running && service.ready.try_recv().is_ok() {
                service.running = true;
            }
            let result = match service.finished.try_recv() {
                Ok(result) => result.map_err(|error| error.to_string()),
                Err(oneshot::error::TryRecvError::Empty) => return,
                Err(oneshot::error::TryRecvError::Closed) => Err("服务任务意外退出。".into()),
            };
            if let Err(error) = result {
                self.error = Some(format!("MCP 服务：{error}"));
                service.cancel.cancel();
            }
            self.service = None;
            if let Some(config) = self.restart.take() {
                self.start(config, runtime);
            }
        }
    }

    pub(crate) fn is_open(&self) -> bool {
        self.open
    }

    pub(crate) fn is_active(&self) -> bool {
        self.service.is_some()
    }

    pub(crate) fn status(&self) -> &'static str {
        match &self.service {
            Some(service) if service.cancel.is_cancelled() => "正在停止",
            Some(service) if service.running => "运行中",
            Some(_) => "正在启动",
            None if self.error.is_some() => "有错误",
            None => "已停止",
        }
    }

    pub(crate) fn shutdown(&mut self, runtime: &Runtime) {
        if let Some(service) = self.service.take() {
            service.cancel.cancel();
            let _ = runtime.block_on(service.task);
        }
    }

    pub(crate) fn show(
        &mut self,
        ctx: &egui::Context,
        runtime: &Handle,
        frame: &mut eframe::Frame,
    ) {
        if !self.open {
            return;
        }
        let panel = egui::Frame::popup(&ctx.style())
            .fill(SURFACE)
            .corner_radius(9)
            .stroke(egui::Stroke::new(1.0_f32, BORDER))
            .inner_margin(18);
        let modal = egui::Modal::new(egui::Id::new("desktop-mcp-settings"))
            .backdrop_color(egui::Color32::from_black_alpha(52))
            .frame(panel)
            .show(ctx, |ui| {
                ui.set_width(440.0_f32.min(ctx.content_rect().width() - 48.0));
                ui.horizontal(|ui| {
                    let (icon, _) =
                        ui.allocate_exact_size(egui::Vec2::splat(18.0), egui::Sense::hover());
                    Icon::Plug.paint(ui, icon, ICON);
                    ui.label(
                        egui::RichText::new("MCP 设置")
                            .size(16.0)
                            .strong()
                            .color(INK),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if controls::action(ui, Icon::Close, "", "关闭 MCP 设置", ICON).clicked()
                        {
                            self.open = false;
                        }
                    });
                });
                ui.add_space(5.0);
                egui::ScrollArea::vertical()
                    .max_height((ctx.content_rect().height() - 144.0).max(80.0))
                    .auto_shrink([false, true])
                    .show(ui, |ui| {
                        egui::Frame::new()
                            .fill(CHROME)
                            .corner_radius(6)
                            .inner_margin(10)
                            .show(ui, |ui| {
                                ui.set_min_width(ui.available_width());
                                ui.horizontal(|ui| {
                                    let status = self.status();
                                    let color = if status == "运行中" {
                                        ONLINE
                                    } else if self.error.is_some() {
                                        ui.visuals().error_fg_color
                                    } else {
                                        MUTED
                                    };
                                    ui.colored_label(INK, "服务状态");
                                    ui.colored_label(color, format!("●  {status}"));
                                });
                                if let Some(service) = &self.service
                                    && service.running
                                    && !service.cancel.is_cancelled()
                                {
                                    let url = service.config.url();
                                    ui.horizontal(|ui| {
                                        ui.monospace(&url);
                                        if controls::action(
                                            ui,
                                            Icon::Copy,
                                            "复制地址",
                                            "复制 MCP 地址",
                                            ICON,
                                        )
                                        .clicked()
                                        {
                                            ctx.copy_text(url);
                                        }
                                    });
                                    if service.config.host.is_unspecified() {
                                        ui.label("局域网客户端请使用本机的局域网 IPv4 地址。");
                                    }
                                    if service.config != self.saved {
                                        ui.label("已保存配置与当前运行配置不同，重启后生效。");
                                    }
                                }
                            });
                        ui.add_space(8.0);
                        egui::Grid::new("mcp-config")
                            .min_col_width(78.0)
                            .spacing([12.0, 6.0])
                            .show(ui, |ui| {
                                ui.label("监听 IPv4");
                                ui.add(controls::text_field(&mut self.host, 188.0));
                                ui.end_row();
                                ui.label("端口");
                                ui.add(controls::text_field(&mut self.port, 76.0));
                                ui.end_row();
                                ui.label("认证");
                                controls::switch(
                                    ui,
                                    &mut self.form.auth_enabled,
                                    "启用 Bearer Token",
                                    INK,
                                );
                                ui.end_row();
                                if self.form.auth_enabled {
                                    ui.label("Token");
                                    ui.horizontal(|ui| {
                                        ui.add(
                                            controls::text_field(&mut self.form.token, 164.0)
                                                .password(true),
                                        );
                                        if ui.add(controls::button("生成")).clicked() {
                                            self.form.token = format!(
                                                "{}{}",
                                                Uuid::new_v4().simple(),
                                                Uuid::new_v4().simple()
                                            );
                                        }
                                        if ui
                                            .add_enabled(
                                                !self.form.token.is_empty(),
                                                controls::button("复制"),
                                            )
                                            .clicked()
                                        {
                                            ctx.copy_text(self.form.token.clone());
                                        }
                                    });
                                    ui.end_row();
                                }
                                ui.label("启动方式");
                                controls::switch(
                                    ui,
                                    &mut self.form.auto_start,
                                    "随桌面程序自动启动",
                                    INK,
                                );
                                ui.end_row();
                            });
                        ui.collapsing("文件传输 · WebDAV", |ui| {
                            self.form.webdav.resize_with(2, Default::default);
                            for (i, ep) in self.form.webdav.iter_mut().enumerate() {
                                ui.push_id(i, |ui| {
                                    ui.label(if i == 0 { "主服务" } else { "备用服务" });
                                    ui.horizontal(|ui| {
                                        ui.label("地址");
                                        ui.add(controls::text_field(&mut ep.url, 285.0));
                                    });
                                    ui.horizontal(|ui| {
                                        ui.label("用户");
                                        ui.add(controls::text_field(&mut ep.username, 135.0));
                                        ui.label("密码");
                                        ui.add(
                                            controls::text_field(&mut ep.password, 135.0)
                                                .password(true),
                                        );
                                    });
                                });
                            }
                        });
                        if ui.button("从 v0.4 导入配置…").clicked() {
                            self.import=crate::legacy::load();
                            if self.import.is_none(){self.error=Some("未找到可读取的 v0.4 用户配置。".into());}
                        }
                        if let Some(import)=&self.import {
                            ui.label(format!("找到 {} 路桥接。导入会添加不重复的桥接，并将旧 MCP 和 WebDAV 设置填入表单。",import.tabs.len()));
                            ui.horizontal(|ui|{
                                if ui.button("确认导入").clicked(){self.import_confirmed=true;}
                                if ui.button("取消").clicked(){self.import=None;}
                            });
                        }
                        if let Some(error) = &self.error {
                            ui.colored_label(ui.visuals().error_fg_color, error);
                        }
                    });
                ui.add_space(6.0);
                ui.separator();
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    if let Some(service) = &self.service
                        && ui.add(controls::button("停止服务")).clicked()
                    {
                        self.restart = None;
                        service.cancel.cancel();
                    }
                    let apply_text = if self.service.is_some() {
                        "保存并重启"
                    } else {
                        "保存并启动"
                    };
                    let (apply, save) = ui
                        .with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            let apply = ui
                                .add(
                                    controls::button(apply_text)
                                        .fill(egui::Color32::from_rgb(229, 239, 255)),
                                )
                                .clicked();
                            (apply, ui.add(controls::button("保存配置")).clicked())
                        })
                        .inner;
                    if save || apply {
                        match self.validated_form() {
                            Ok(config) => {
                                self.startup_port=None;
                                self.saved = config;
                                if let Some(storage) = frame.storage_mut() {
                                    self.save(storage);
                                    storage.flush();
                                }
                                self.error = None;
                                if apply {
                                    self.start(self.saved.clone(), runtime);
                                }
                            }
                            Err(error) => self.error = Some(error.into()),
                        }
                    }
                });
            });
        if modal.should_close() {
            self.open = false;
        }
        if !self.open {
            self.import = None;
        }
    }

    pub(crate) fn take_import(&mut self) -> Option<Vec<(bridge_core::BridgeConfig, bool)>> {
        if !std::mem::take(&mut self.import_confirmed) {
            return None;
        }
        let mut import = self.import.take()?;
        import.mcp.state_directory = self.saved.state_directory.clone();
        self.host = import.mcp.host.to_string();
        self.port = import.mcp.port.to_string();
        self.form = import.mcp;
        self.error = None;
        Some(import.tabs)
    }

    fn validated_form(&self) -> Result<Config, &'static str> {
        let host: Ipv4Addr = self
            .host
            .trim()
            .parse()
            .map_err(|_| "请输入有效的 IPv4 监听地址。")?;
        let mut config = Config {
            host,
            port: self
                .port
                .trim()
                .parse::<u16>()
                .ok()
                .filter(|port| *port != 0)
                .ok_or("端口必须在 1 到 65535 之间。")?,
            ..self.form.clone()
        };
        config.webdav.retain(|ep| !ep.url.trim().is_empty());
        config.validate()?;
        Ok(config)
    }
}
