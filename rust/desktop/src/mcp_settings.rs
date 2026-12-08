use std::net::Ipv4Addr;

use eframe::egui;
use tokio::{
    runtime::{Handle, Runtime},
    sync::oneshot,
    task::JoinHandle,
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::mcp::{self, Bridges, Config};

const SETTINGS_KEY: &str = "mcp-service-v1";

pub(crate) struct McpSettings {
    pub(crate) bridges: Bridges,
    saved: Config,
    form: Config,
    host: String,
    open: bool,
    error: Option<String>,
    service: Option<Service>,
    restart: Option<Config>,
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
    pub(crate) fn new(storage: Option<&dyn eframe::Storage>, runtime: &Handle) -> Self {
        let saved: Config = storage
            .and_then(|storage| eframe::get_value(storage, SETTINGS_KEY))
            .unwrap_or_default();
        let mut settings = Self {
            bridges: Bridges::default(),
            form: saved.clone(),
            host: saved.host.to_string(),
            saved,
            open: false,
            error: None,
            service: None,
            restart: None,
        };
        if settings.saved.auto_start {
            settings.start(settings.saved.clone(), runtime);
        }
        settings
    }

    pub(crate) fn open(&mut self) {
        if !self.open {
            self.form = self.saved.clone();
            self.host = self.saved.host.to_string();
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
        let mut open = self.open;
        egui::Window::new("MCP 服务")
            .open(&mut open)
            .collapsible(false)
            .resizable(false)
            .show(ctx, |ui| {
                ui.strong(self.status());
                if let Some(service) = &self.service
                    && service.running
                    && !service.cancel.is_cancelled()
                {
                    let url = service.config.url();
                    ui.horizontal(|ui| {
                        ui.monospace(&url);
                        if ui.button("复制地址").clicked() {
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
                ui.separator();
                egui::Grid::new("mcp-config")
                    .spacing([10.0, 8.0])
                    .show(ui, |ui| {
                        ui.label("监听 IPv4");
                        ui.text_edit_singleline(&mut self.host);
                        ui.end_row();
                        ui.label("端口");
                        ui.add(
                            egui::DragValue::new(&mut self.form.port)
                                .range(1..=u16::MAX)
                                .speed(0),
                        );
                        ui.end_row();
                        ui.label("认证");
                        ui.checkbox(&mut self.form.auth_enabled, "启用 Bearer Token");
                        ui.end_row();
                        if self.form.auth_enabled {
                            ui.label("Token");
                            ui.horizontal(|ui| {
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.form.token)
                                        .desired_width(175.0)
                                        .password(true),
                                );
                                if ui.button("生成").clicked() {
                                    self.form.token = format!(
                                        "{}{}",
                                        Uuid::new_v4().simple(),
                                        Uuid::new_v4().simple()
                                    );
                                }
                                if ui
                                    .add_enabled(
                                        !self.form.token.is_empty(),
                                        egui::Button::new("复制"),
                                    )
                                    .clicked()
                                {
                                    ctx.copy_text(self.form.token.clone());
                                }
                            });
                            ui.end_row();
                        }
                    });
                ui.checkbox(&mut self.form.auto_start, "随桌面程序自动启动");
                ui.horizontal(|ui| {
                    let save = ui.button("保存配置").clicked();
                    let apply_text = if self.service.is_some() {
                        "保存并重启"
                    } else {
                        "保存并启动"
                    };
                    let apply = ui.button(apply_text).clicked();
                    if save || apply {
                        match self.validated_form() {
                            Ok(config) => {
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
                    if let Some(service) = &self.service
                        && ui.button("停止服务").clicked()
                    {
                        self.restart = None;
                        service.cancel.cancel();
                    }
                });
                if let Some(error) = &self.error {
                    ui.colored_label(ui.visuals().error_fg_color, error);
                }
            });
        self.open = open;
    }

    fn validated_form(&self) -> Result<Config, &'static str> {
        let host: Ipv4Addr = self
            .host
            .trim()
            .parse()
            .map_err(|_| "请输入有效的 IPv4 监听地址。")?;
        let config = Config {
            host,
            ..self.form.clone()
        };
        config.validate()?;
        Ok(config)
    }
}
