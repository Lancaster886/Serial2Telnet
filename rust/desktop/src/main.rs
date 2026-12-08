#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod controls;
mod desktop_files;
mod legacy;
use serial_mcp as mcp;
mod mcp_settings;
mod terminal;
#[cfg(windows)]
mod window_icons;

use std::{
    net::{Ipv4Addr, SocketAddrV4},
    time::Duration,
};

use bridge_core::{Bridge, BridgeConfig, BridgeState, DataBits, FlowControl, Parity, StopBits};
use controls::{BORDER, HEIGHT, ICON, INK, Icon, action};
use eframe::egui;
use egui::{Color32, RichText};
use mcp_settings::McpSettings;
use terminal::Terminal;
use tokio::runtime::{Builder, Handle, Runtime};

const TITLE: &str = "串口 Telnet 桥接器";
const SETTINGS_KEY: &str = "bridges-v1";
const SURFACE: Color32 = Color32::from_rgb(247, 249, 252);
const CHROME: Color32 = Color32::from_rgb(238, 242, 246);
const ACCENT: Color32 = Color32::from_rgb(54, 115, 207);
const ONLINE: Color32 = Color32::from_rgb(38, 128, 93);
const MUTED: Color32 = Color32::from_rgb(88, 105, 123);
const TERMINAL: Color32 = Color32::from_rgb(19, 28, 40);
const REFRESH_INTERVAL: Duration = Duration::from_millis(50);
const BAUD_RATES: [u32; 8] = [
    9_600, 19_200, 38_400, 57_600, 115_200, 230_400, 460_800, 921_600,
];

fn main() -> eframe::Result {
    let settings_path = desktop_files::settings_path().map_err(|error| {
        tinyfiledialogs::message_box_ok(
            TITLE,
            &error.to_string(),
            tinyfiledialogs::MessageBoxIcon::Error,
        );
        eframe::Error::AppCreation(error.into())
    })?;
    let viewport = egui::ViewportBuilder::default()
        .with_app_id("serial-telnet-bridge-rust")
        .with_inner_size([1200.0, 736.0])
        .with_min_inner_size([655.0, 390.0]);
    #[cfg(not(windows))]
    let viewport = viewport.with_icon(
        eframe::icon_data::from_png_bytes(include_bytes!("../../../assets/app-icon.png"))
            .expect("the project icon is a PNG"),
    );
    // An empty icon disables eframe's default icon setter so it won't overwrite the ICO.
    #[cfg(windows)]
    let viewport = viewport.with_icon(egui::IconData::default());
    #[cfg(windows)]
    let icons = window_icons::WindowIcons::load()
        .map_err(|error| eframe::Error::AppCreation(error.into()))?;

    eframe::run_native(
        TITLE,
        eframe::NativeOptions {
            viewport,
            persistence_path: Some(settings_path),
            ..Default::default()
        },
        Box::new(|context| {
            #[cfg(windows)]
            icons.set(context)?;
            Ok(Box::new(Desktop::new(context)?))
        }),
    )
}

struct Desktop {
    tabs: Vec<Tab>,
    active: usize,
    next_id: u64,
    ports: Vec<String>,
    port_error: Option<String>,
    mcp: McpSettings,
    runtime: Runtime,
}

impl Desktop {
    fn new(context: &eframe::CreationContext<'_>) -> std::io::Result<Self> {
        let runtime = Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;
        let stored: Option<Vec<BridgeConfig>> = context
            .storage
            .and_then(|storage| eframe::get_value(storage, SETTINGS_KEY));
        let legacy = if stored.is_none()
            || context
                .storage
                .is_some_and(|s| s.get_string("mcp-service-v1").is_none())
        {
            legacy::load()
        } else {
            None
        };
        let follows: Vec<bool> = context
            .storage
            .and_then(|s| eframe::get_value(s, "follow-v1"))
            .unwrap_or_else(|| {
                if stored.is_none() {
                    legacy
                        .as_ref()
                        .map(|l| l.tabs.iter().map(|(_, f)| *f).collect())
                        .unwrap_or_default()
                } else {
                    Vec::new()
                }
            });
        let mut configs = stored.unwrap_or_else(|| {
            legacy
                .as_ref()
                .map(|l| l.tabs.iter().map(|(c, _)| c.clone()).collect())
                .unwrap_or_default()
        });
        if configs.is_empty() {
            configs.push(default_config(7000));
        }
        let tabs: Vec<_> = configs
            .into_iter()
            .enumerate()
            .map(|(id, config)| {
                let mut t = Tab::new(id as u64, config);
                t.follow = follows.get(id).copied().unwrap_or(true);
                t
            })
            .collect();
        load_fonts(&context.egui_ctx);
        context.egui_ctx.set_theme(egui::Theme::Light);
        context.egui_ctx.style_mut(|style| {
            style.visuals.panel_fill = SURFACE;
            style.visuals.extreme_bg_color = Color32::WHITE;
            let widgets = &mut style.visuals.widgets;
            for visual in [
                &mut widgets.inactive,
                &mut widgets.hovered,
                &mut widgets.active,
                &mut widgets.open,
            ] {
                visual.corner_radius = 6.into();
                visual.bg_stroke = egui::Stroke::new(1.0_f32, BORDER);
                visual.expansion = 0.0;
            }
            widgets.inactive.weak_bg_fill = Color32::WHITE;
            widgets.hovered.bg_stroke.color = ACCENT;
            widgets.hovered.weak_bg_fill = CHROME;
            style.visuals.selection.stroke.color = ACCENT;
            for font in style.text_styles.values_mut() {
                font.size *= 0.96;
            }
            style.spacing.interact_size.y = 26.0;
            style.spacing.button_padding = egui::vec2(8.0, 4.0);
        });
        let mut desktop = Self {
            active: 0,
            next_id: tabs.len() as u64,
            tabs,
            ports: Vec::new(),
            port_error: None,
            mcp: McpSettings::with_legacy(
                context.storage,
                runtime.handle(),
                legacy.map(|l| l.mcp),
                mcp_settings::StartupOptions::parse(
                    std::env::args_os()
                        .skip(1)
                        .filter_map(|v| v.into_string().ok()),
                )?,
            ),
            runtime,
        };
        desktop.refresh_ports();
        desktop_files::log("桌面程序启动");
        Ok(desktop)
    }

    fn refresh_ports(&mut self) {
        match bridge_core::available_ports() {
            Ok(ports) => {
                self.ports = ports.into_iter().map(|port| port.port_name).collect();
                self.ports.sort();
                self.ports.dedup();
                self.port_error = None;
            }
            Err(error) => self.port_error = Some(format!("无法枚举串口：{error}")),
        }
    }

    fn new_tab(&mut self) {
        let port = (7000..=u16::MAX)
            .find(|port| {
                self.tabs
                    .iter()
                    .all(|tab| tab.config.listen.port() != *port)
            })
            .unwrap_or(7000);
        self.tabs.push(Tab::new(self.next_id, default_config(port)));
        self.next_id += 1;
        self.active = self.tabs.len() - 1;
    }

    fn refresh_tabs(&mut self) {
        let active_id = self.tabs[self.active].id;
        for tab in &mut self.tabs {
            tab.refresh();
        }
        self.tabs.retain(|tab| !tab.closing || tab.bridge.is_some());
        if self.tabs.is_empty() {
            self.new_tab();
        } else {
            self.active = self
                .tabs
                .iter()
                .position(|tab| tab.id == active_id)
                .unwrap_or(self.active.min(self.tabs.len() - 1));
        }
    }
}

impl eframe::App for Desktop {
    fn update(&mut self, context: &egui::Context, frame: &mut eframe::Frame) {
        self.refresh_tabs();
        self.mcp.refresh(self.runtime.handle());
        egui::TopBottomPanel::top("tabs")
            .frame(egui::Frame::new().fill(CHROME).inner_margin(egui::Margin {
                left: 18,
                right: 14,
                top: 7,
                bottom: 0,
            }))
            .show(context, |ui| {
                ui.horizontal(|ui| {
                    ui.allocate_ui_with_layout(
                        egui::vec2(ui.available_width() - 94.0, 35.0),
                        egui::Layout::left_to_right(egui::Align::Center),
                        |ui| {
                            egui::ScrollArea::horizontal()
                                .id_salt("bridge-tabs")
                                .auto_shrink([false, true])
                                .show(ui, |ui| {
                                    ui.horizontal(|ui| {
                                        for (index, tab) in self.tabs.iter_mut().enumerate() {
                                            let active = self.active == index;
                                            if tab.show_tab(ui, active) {
                                                self.active = index;
                                            }
                                        }
                                        if action(ui, Icon::Plus, "", "新建桥接", ICON).clicked()
                                        {
                                            self.new_tab();
                                        }
                                    });
                                });
                        },
                    );
                    if action(
                        ui,
                        Icon::Plug,
                        "MCP 设置",
                        &format!("MCP 服务：{}", self.mcp.status()),
                        ICON,
                    )
                    .clicked()
                    {
                        self.mcp.open();
                    }
                });
            });
        egui::TopBottomPanel::bottom("status")
            .frame(
                egui::Frame::new()
                    .fill(SURFACE)
                    .inner_margin(egui::Margin::symmetric(22, 8)),
            )
            .show(context, |ui| self.tabs[self.active].show_footer(ui));
        egui::CentralPanel::default()
            .frame(egui::Frame::new().fill(SURFACE).inner_margin(egui::Margin {
                left: 16,
                right: 16,
                top: 15,
                bottom: 0,
            }))
            .show(context, |ui| {
                if let Some(error) = &self.port_error {
                    ui.colored_label(ui.visuals().error_fg_color, error);
                }
                let tab = &mut self.tabs[self.active];
                let refresh = ui
                    .add_enabled_ui(!self.mcp.is_open(), |ui| {
                        ui.push_id(tab.id, |ui| {
                            tab.show(ui, &self.ports, self.runtime.handle())
                        })
                        .inner
                    })
                    .inner;
                if refresh {
                    self.refresh_ports();
                }
            });
        *self.mcp.bridges.write().unwrap() = self
            .tabs
            .iter()
            .filter_map(|tab| tab.bridge.as_ref().map(Bridge::connection))
            .collect();
        self.mcp.show(context, self.runtime.handle(), frame);
        if let Some(profiles) = self.mcp.take_import() {
            for (config, follow) in profiles {
                if self.tabs.iter().any(|t| t.config == config && !t.closing) {
                    continue;
                }
                let mut tab = Tab::new(self.next_id, config);
                tab.follow = follow;
                self.next_id += 1;
                self.tabs.push(tab);
            }
        }
        if self.mcp.is_active()
            || self
                .tabs
                .iter()
                .any(|tab| tab.bridge.is_some() || tab.closing)
        {
            context.request_repaint_after(REFRESH_INTERVAL);
        }
    }

    fn save(&mut self, storage: &mut dyn eframe::Storage) {
        let configs: Vec<_> = self
            .tabs
            .iter()
            .filter(|tab| !tab.closing)
            .map(|tab| &tab.config)
            .collect();
        eframe::set_value(storage, SETTINGS_KEY, &configs);
        eframe::set_value(
            storage,
            "follow-v1",
            &self
                .tabs
                .iter()
                .filter(|t| !t.closing)
                .map(|t| t.follow)
                .collect::<Vec<_>>(),
        );
        self.mcp.save(storage);
    }
}

#[cfg(test)]
#[test]
fn serial_settings_allows_consecutive_edits_until_dismissed() {
    let runtime = Builder::new_current_thread().enable_all().build().unwrap();
    let mut tab = Tab::new(0, default_config(7000));
    let ctx = egui::Context::default();
    let mut render = |events| {
        ctx.run(
            egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(900.0, 610.0),
                )),
                events,
                ..Default::default()
            },
            |ctx| {
                egui::CentralPanel::default().show(ctx, |ui| tab.show(ui, &[], runtime.handle()));
            },
        )
    };
    let click = |pos, pressed| {
        vec![
            egui::Event::PointerMoved(pos),
            egui::Event::PointerButton {
                pos,
                button: egui::PointerButton::Primary,
                pressed,
                modifiers: egui::Modifiers::NONE,
            },
        ]
    };
    let text_position = |frame: &egui::FullOutput, label: &str| {
        frame.shapes.iter().find_map(|shape| match &shape.shape {
            egui::Shape::Text(text) if text.galley.text() == label => {
                Some(text.pos + text.galley.size() * 0.5)
            }
            _ => None,
        })
    };
    for label in ["串口设置", "7", "2", "偶校验", "RTS/CTS"] {
        render(vec![]);
        let frame = render(vec![]);
        let pos =
            text_position(&frame, label).unwrap_or_else(|| panic!("missing control: {label}"));
        render(click(pos, true));
        render(click(pos, false));
    }
    assert!(text_position(&render(vec![]), "偶校验").is_some());
    let outside = egui::pos2(250.0, 500.0);
    render(click(outside, true));
    render(click(outside, false));
    assert!(text_position(&render(vec![]), "偶校验").is_none());
    assert_eq!(tab.config.data_bits, DataBits::Seven);
    assert_eq!(tab.config.stop_bits, StopBits::Two);
    assert_eq!(tab.config.parity, Parity::Even);
    assert_eq!(tab.config.flow_control, FlowControl::Hardware);
}

#[cfg(all(test, unix))]
#[test]
fn focused_terminal_writes_to_pty_and_desktop_drop_releases_bridge() {
    use serialport::{SerialPort, TTYPort};
    use std::io::Read;

    let (mut master, slave) = TTYPort::pair().unwrap();
    let device = slave.name().unwrap();
    drop(slave);
    let runtime = Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .unwrap();
    let mut tab = Tab::new(
        0,
        BridgeConfig::new(device.clone(), "127.0.0.1:0".parse().unwrap()),
    );
    tab.start(runtime.handle());
    let address = runtime.block_on(async {
        let bridge = tab.bridge.as_ref().unwrap();
        tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                match bridge.status().state {
                    BridgeState::Running(address) => break address,
                    BridgeState::Failed(error) => panic!("{error}"),
                    _ => tokio::time::sleep(Duration::from_millis(10)).await,
                }
            }
        })
        .await
        .unwrap()
    });
    // Drive the real terminal widget. Text must reach the PTY only after the
    // output area is clicked; Enter and the native copy shortcut are serial bytes.
    let ctx = egui::Context::default();
    let mut frame = |events| {
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(900.0, 610.0),
            )),
            events,
            ..Default::default()
        };
        let _ = ctx.run(input, |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| tab.show(ui, &[], runtime.handle()));
        });
    };
    frame(vec![egui::Event::Text("ignored".into())]);
    let pos = egui::pos2(200.0, 460.0);
    for pressed in [true, false] {
        frame(vec![
            egui::Event::PointerMoved(pos),
            egui::Event::PointerButton {
                pos,
                button: egui::PointerButton::Primary,
                pressed,
                modifiers: egui::Modifiers::NONE,
            },
        ]);
    }
    let key_press = |key| egui::Event::Key {
        key,
        physical_key: None,
        pressed: true,
        repeat: false,
        modifiers: egui::Modifiers::NONE,
    };
    frame(vec![
        egui::Event::Text("pwq".into()),
        key_press(egui::Key::Backspace),
        egui::Event::Paste("d".into()),
        key_press(egui::Key::Enter),
        egui::Event::Copy,
    ]);
    master.set_timeout(Duration::from_secs(2)).unwrap();
    let mut received = [0; 7];
    master.read_exact(&mut received).unwrap();
    assert_eq!(&received, b"pwq\x7fd\r\x03");
    drop(Desktop {
        tabs: vec![tab],
        active: 0,
        next_id: 1,
        ports: Vec::new(),
        port_error: None,
        mcp: McpSettings::new(None, runtime.handle()),
        runtime,
    });
    serialport::new(device, 115_200).open().unwrap();
    std::net::TcpListener::bind(address).unwrap();
}

impl Drop for Desktop {
    fn drop(&mut self) {
        // Request all stops first so their shutdown runs concurrently.
        for bridge in self.tabs.iter().filter_map(|tab| tab.bridge.as_ref()) {
            bridge.request_stop();
        }
        self.mcp.shutdown(&self.runtime);
        self.runtime.block_on(async {
            for bridge in self.tabs.iter_mut().filter_map(|tab| tab.bridge.as_mut()) {
                let _ = bridge.stop().await;
            }
        });
    }
}

fn default_config(port: u16) -> BridgeConfig {
    BridgeConfig::new(String::new(), SocketAddrV4::new(Ipv4Addr::LOCALHOST, port))
}

struct Tab {
    id: u64,
    config: BridgeConfig,
    address: String,
    port: String,
    bridge: Option<Bridge>,
    closing: bool,
    follow: bool,
    error: Option<String>,
    terminal: Terminal,
    cursor: u64,
}

impl Tab {
    fn new(id: u64, config: BridgeConfig) -> Self {
        Self {
            id,
            address: config.listen.ip().to_string(),
            port: config.listen.port().to_string(),
            config,
            bridge: None,
            closing: false,
            follow: true,
            error: None,
            terminal: Terminal::default(),
            cursor: 0,
        }
    }

    fn refresh(&mut self) {
        let Some(bridge) = &self.bridge else { return };
        let state = bridge.status().state;
        let finished = matches!(state, BridgeState::Stopped | BridgeState::Failed(_));
        let output = bridge.output_since(self.cursor);
        if output.start > self.cursor {
            self.terminal.skip(&format!(
                "[窗口来不及读取，跳过了 {} 字节]",
                output.start - self.cursor
            ));
        }
        self.cursor = output.end;
        if finished || !output.bytes.is_empty() {
            self.terminal.feed(&output.bytes, finished);
        }
        if let BridgeState::Failed(error) = state {
            self.error = Some(error);
        }
        if finished {
            desktop_files::log(&format!(
                "桥接结束 {}：{:?}",
                self.config.device, self.error
            ));
            self.bridge = None;
        }
    }

    fn start(&mut self, handle: &Handle) {
        if self.config.device.trim().is_empty() {
            self.error = Some("请选择或输入串口。".into());
            return;
        }
        let Ok(ip) = self.address.trim().parse() else {
            self.error = Some("请输入有效的 IPv4 监听地址。".into());
            return;
        };
        let Ok(port) = self.port.trim().parse::<u16>() else {
            self.error = Some("Telnet 端口必须在 0 到 65535 之间（0 为自动分配）。".into());
            return;
        };
        self.config.device = self.config.device.trim().to_owned();
        self.config.listen = SocketAddrV4::new(ip, port);
        self.error = None;
        self.terminal = Terminal::default();
        self.cursor = 0;
        desktop_files::log(&format!(
            "启动桥接 {} -> {}",
            self.config.device, self.config.listen
        ));
        self.bridge = Some(Bridge::start(self.config.clone(), handle));
    }

    fn show_tab(&mut self, ui: &mut egui::Ui, active: bool) -> bool {
        let name = if self.config.device.is_empty() {
            format!("桥接 {}", self.id + 1)
        } else {
            self.config.device.clone()
        };
        let online = self
            .bridge
            .as_ref()
            .is_some_and(|b| matches!(b.status().state, BridgeState::Running(_)));
        let frame = egui::Frame::new()
            .fill(if active { SURFACE } else { CHROME })
            .stroke(egui::Stroke::new(
                1.0_f32,
                if active {
                    Color32::from_rgb(205, 214, 224)
                } else {
                    CHROME
                },
            ))
            .corner_radius(egui::CornerRadius {
                nw: 8,
                ne: 8,
                sw: 0,
                se: 0,
            })
            .inner_margin(egui::Margin {
                left: 14,
                right: 10,
                top: 4,
                bottom: 4,
            })
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.spacing_mut().item_spacing.x = 10.0;
                    let (dot, _) =
                        ui.allocate_exact_size(egui::Vec2::splat(8.0), egui::Sense::hover());
                    ui.painter().circle_filled(
                        dot.center(),
                        4.0,
                        if online { ONLINE } else { ICON },
                    );
                    let selected = ui
                        .add(
                            egui::Label::new(
                                RichText::new(name)
                                    .monospace()
                                    .size(14.0)
                                    .strong()
                                    .color(INK),
                            )
                            .sense(egui::Sense::click()),
                        )
                        .clicked();
                    ui.add_space(13.0);
                    if action(ui, Icon::Close, "", "关闭此桥接标签", ICON).clicked() {
                        self.closing = true;
                        if let Some(bridge) = &self.bridge {
                            bridge.request_stop();
                        }
                    }
                    selected
                })
                .inner
            });
        if active {
            let rect = frame.response.rect.intersect(ui.clip_rect());
            ui.painter().rect_filled(
                egui::Rect::from_min_max(
                    rect.left_bottom() + egui::vec2(12., -3.),
                    rect.right_bottom() - egui::vec2(12., 0.),
                ),
                2,
                ACCENT,
            );
        }
        frame.inner
    }

    fn show_footer(&self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            let (icon, _) = ui.allocate_exact_size(egui::Vec2::splat(17.0), egui::Sense::hover());
            Icon::Monitor.paint(ui, icon, MUTED);
            ui.label("Telnet");
            if let Some(BridgeState::Running(address)) =
                self.bridge.as_ref().map(|b| b.status().state)
            {
                ui.monospace(address.to_string());
                if action(ui, Icon::Copy, "", "复制 Telnet 连接命令", ICON).clicked() {
                    let host = if address.ip().is_unspecified() {
                        "<本机IP>".to_owned()
                    } else {
                        address.ip().to_string()
                    };
                    ui.ctx()
                        .copy_text(format!("telnet {host} {}", address.port()));
                }
            } else {
                ui.weak("未监听");
            }
            let data = match self.config.data_bits {
                DataBits::Five => 5,
                DataBits::Six => 6,
                DataBits::Seven => 7,
                DataBits::Eight => 8,
            };
            let parity = match self.config.parity {
                Parity::None => 'N',
                Parity::Even => 'E',
                Parity::Odd => 'O',
                Parity::Mark => 'M',
                Parity::Space => 'S',
            };
            let stop = match self.config.stop_bits {
                StopBits::One => "1",
                StopBits::OnePointFive => "1.5",
                StopBits::Two => "2",
            };
            let flow = match self.config.flow_control {
                FlowControl::None => "无流控",
                FlowControl::Hardware => "RTS/CTS",
                FlowControl::Software => "XON/XOFF",
                FlowControl::DsrDtr => "DSR/DTR",
            };
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                ui.colored_label(
                    MUTED,
                    format!(
                        "{}  ·  {data}{parity}{stop}  ·  {flow}",
                        self.config.baud_rate
                    ),
                );
            });
        });
    }

    fn show(&mut self, ui: &mut egui::Ui, ports: &[String], handle: &Handle) -> bool {
        let editable = self.bridge.is_none() && !self.closing;
        let mut refresh = false;
        ui.horizontal_wrapped(|ui| {
            ui.spacing_mut().item_spacing.x = 12.0;
            ui.add_space(7.0);
            ui.scope(|ui| {
                // The mockup keeps the serial settings legible while they are locked.
                ui.visuals_mut().disabled_alpha = 1.0;
                ui.add_enabled_ui(editable, |ui| refresh = self.show_config(ui, ports));
            });
            ui.add_space(7.0);
            let (divider, _) = ui.allocate_exact_size(egui::vec2(1.0, 24.0), egui::Sense::hover());
            ui.painter()
                .rect_filled(divider, 0, Color32::from_rgb(212, 220, 229));
            ui.add_space(7.0);
            let state = self.bridge.as_ref().map(|b| b.status().state);
            let (status, color) = match state {
                Some(BridgeState::Running(_)) => ("已连接", ONLINE),
                Some(BridgeState::Starting) => ("连接中", MUTED),
                Some(BridgeState::Stopping) => ("断开中", MUTED),
                _ => ("未连接", MUTED),
            };
            let (badge, _) = ui.allocate_exact_size(egui::vec2(68., 26.), egui::Sense::hover());
            ui.painter().rect_filled(
                badge,
                5,
                if color == ONLINE {
                    Color32::from_rgb(228, 242, 235)
                } else {
                    CHROME
                },
            );
            ui.painter()
                .circle_filled(badge.left_center() + egui::vec2(13., 0.), 4., color);
            ui.painter().text(
                badge.left_center() + egui::vec2(24., 0.),
                egui::Align2::LEFT_CENTER,
                status,
                egui::FontId::proportional(13.),
                color,
            );
            if let Some(bridge) = &self.bridge {
                if ui
                    .add_enabled(
                        !self.closing && !matches!(state, Some(BridgeState::Stopping)),
                        controls::button("断开"),
                    )
                    .clicked()
                {
                    bridge.request_stop();
                }
            } else if ui.add_enabled(editable, controls::button("连接")).clicked() {
                self.start(handle);
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                let button = action(ui, Icon::Settings, "串口设置", "串口设置", ICON);
                egui::Popup::from_toggle_button_response(&button)
                    .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside)
                    .show(|ui| {
                        ui.add_enabled_ui(editable, |ui| self.show_serial_settings(ui));
                        if !editable {
                            ui.weak("断开桥接后可修改串口设置");
                        }
                    });
            });
        });
        ui.add_space(10.0);
        ui.horizontal_wrapped(|ui| {
            ui.spacing_mut().item_spacing.x = 12.0;
            ui.add_space(7.0);
            ui.label("Telnet 监听地址");
            if ui
                .add(controls::text_field(&mut self.address, 138.0))
                .changed()
                && let Ok(address) = self.address.trim().parse()
            {
                self.config.listen.set_ip(address);
            }
            ui.label("端口");
            if ui
                .add(controls::text_field(&mut self.port, 76.0))
                .on_hover_text("0 为自动分配端口")
                .changed()
                && let Ok(port) = self.port.trim().parse()
            {
                self.config.listen.set_port(port);
            }
            if let Some(bridge) = &self.bridge
                && matches!(bridge.status().state, BridgeState::Running(_))
            {
                let listen = bridge.connection().config().listen;
                if self.address.trim().parse().ok() != Some(*listen.ip())
                    || self.port.trim().parse().ok() != Some(listen.port())
                {
                    ui.weak("停止后重新启动桥接以应用更改");
                }
            }
        });
        if let Some(error) = &self.error {
            ui.colored_label(ui.visuals().error_fg_color, error);
        }
        ui.add_space(7.0);
        let running = self
            .bridge
            .as_ref()
            .is_some_and(|b| matches!(b.status().state, BridgeState::Running(_)));
        let input_id = ui.make_persistent_id("terminal-input");
        let focused = running && ui.memory(|m| m.has_focus(input_id));
        egui::Frame::new()
            .fill(Color32::from_rgb(27, 39, 54))
            .corner_radius(egui::CornerRadius {
                nw: 9,
                ne: 9,
                sw: 0,
                se: 0,
            })
            .inner_margin(egui::Margin::symmetric(18, 8))
            .show(ui, |ui| {
                ui.set_min_width(ui.available_width());
                ui.visuals_mut().override_text_color = Some(Color32::from_rgb(227, 237, 248));
                ui.visuals_mut().widgets.inactive.weak_bg_fill = Color32::from_rgb(47, 65, 85);
                ui.horizontal(|ui| {
                    let (icon, _) =
                        ui.allocate_exact_size(egui::Vec2::splat(17.0), egui::Sense::hover());
                    Icon::Terminal.paint(ui, icon, Color32::from_rgb(145, 178, 214));
                    let title = ui
                        .add(
                            egui::Label::new(
                                RichText::new("串口终端")
                                    .size(13.0)
                                    .strong()
                                    .color(Color32::WHITE),
                            )
                            .sense(egui::Sense::click()),
                        )
                        .on_hover_text("右键：保存终端文本、打开日志目录或清空输出");
                    title.context_menu(|ui| {
                        if ui.button("保存终端文本…").clicked() {
                            if let Some(path) =
                                tinyfiledialogs::save_file_dialog("保存终端文本", "terminal.txt")
                                && let Err(e) = std::fs::write(path, self.terminal.contents())
                            {
                                self.error = Some(format!("保存失败：{e}"));
                            }
                            ui.close();
                        }
                        if ui.button("打开日志目录").clicked() {
                            if let Err(e) = desktop_files::open_logs() {
                                self.error = Some(format!("无法打开日志目录：{e}"));
                            }
                            ui.close();
                        }
                        if ui.button("清空输出").clicked() {
                            self.terminal.clear();
                            ui.close();
                        }
                    });
                    if let Some(bridge) = &self.bridge {
                        let s = bridge.status();
                        title.on_hover_text(format!(
                            "RX {} B · TX {} B · {} 个客户端",
                            s.rx_bytes, s.tx_bytes, s.clients
                        ));
                    }
                    ui.label(
                        RichText::new(if focused {
                            "正在输入 · Ctrl+C 中断"
                        } else if running {
                            "点击终端可直接输入"
                        } else {
                            "连接后可直接输入"
                        })
                        .size(12.0)
                        .color(Color32::from_rgb(148, 182, 215)),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if action(
                            ui,
                            Icon::Copy,
                            "复制输出",
                            "复制输出",
                            Color32::from_rgb(197, 209, 223),
                        )
                        .clicked()
                        {
                            ui.ctx().copy_text(self.terminal.contents());
                        }
                        ui.separator();
                        controls::switch(
                            ui,
                            &mut self.follow,
                            "自动滚动",
                            Color32::from_rgb(197, 209, 223),
                        );
                    });
                });
            });
        ui.add_space(-ui.spacing().item_spacing.y);
        let screen = egui::Frame::new()
            .fill(TERMINAL)
            .stroke(egui::Stroke::new(
                1.0_f32,
                if focused {
                    egui::Color32::from_rgb(85, 155, 240)
                } else {
                    Color32::from_rgb(40, 54, 71)
                },
            ))
            .corner_radius(egui::CornerRadius {
                nw: 0,
                ne: 0,
                sw: 9,
                se: 9,
            })
            .inner_margin(egui::Margin::symmetric(21, 17))
            .show(ui, |ui| {
                let line_height = 23.0;
                egui::ScrollArea::both()
                    .auto_shrink([false, false])
                    .stick_to_bottom(self.follow)
                    .show_rows(ui, line_height, self.terminal.count(), |ui, rows| {
                        for index in rows {
                            let line = self.terminal.line(index);
                            let font = egui::FontId::monospace(16.0);
                            let galley = ui.painter().layout_no_wrap(
                                line.to_owned(),
                                font,
                                Color32::from_rgb(224, 235, 248),
                            );
                            let (rect, _) = ui.allocate_exact_size(
                                egui::vec2(galley.size().x + 8.0, line_height),
                                egui::Sense::hover(),
                            );
                            if focused && index + 1 == self.terminal.count() {
                                let cursor =
                                    egui::text::CCursor::new(self.terminal.cursor_column());
                                let x = galley.pos_from_cursor(cursor).left();
                                ui.painter().rect_filled(
                                    egui::Rect::from_min_size(
                                        rect.min + egui::vec2(x, 0.0),
                                        egui::vec2(6.0, line_height),
                                    ),
                                    0.0,
                                    Color32::from_rgb(128, 179, 170),
                                );
                            }
                            ui.painter().galley(rect.min, galley, Color32::WHITE);
                        }
                    })
                    .inner_rect
            })
            .inner;
        if running && ui.is_enabled() {
            let response = ui
                .interact(screen, input_id, egui::Sense::click())
                .on_hover_cursor(egui::CursorIcon::Text);
            if response.clicked() {
                response.request_focus();
            }
            if response.has_focus() {
                ui.memory_mut(|m| {
                    m.set_focus_lock_filter(
                        input_id,
                        egui::EventFilter {
                            tab: true,
                            horizontal_arrows: true,
                            vertical_arrows: true,
                            escape: true,
                        },
                    )
                });
                if !response.gained_focus() && !egui::Popup::is_any_open(ui.ctx()) {
                    let bytes = ui.input_mut(|input| terminal::take_input(&mut input.events));
                    if !bytes.is_empty()
                        && let Some(bridge) = &self.bridge
                    {
                        if bytes.len() > 65536 {
                            self.error = Some("输入超过 64 KiB，未发送。".into());
                        } else if let Err(error) = bridge.queue_input(bytes) {
                            self.error = Some(format!("本次输入未发送：{error}"));
                        }
                    }
                }
            }
        } else {
            ui.memory_mut(|m| m.surrender_focus(input_id));
        }
        refresh
    }

    fn show_config(&mut self, ui: &mut egui::Ui, ports: &[String]) -> bool {
        let mut refresh = false;
        ui.spacing_mut().interact_size.y = HEIGHT;
        ui.spacing_mut().button_padding = egui::vec2(13.0, 0.0);
        ui.visuals_mut().widgets.inactive.weak_bg_fill = Color32::from_rgb(242, 245, 248);
        ui.label("串口");
        let selected = if self.config.device.is_empty() {
            "请选择串口"
        } else {
            &self.config.device
        };
        controls::selector("ports", selected).show_ui(ui, |ui| {
            if ui.button("刷新串口").clicked() {
                refresh = true;
            }
            if ports.is_empty() {
                ui.label("未发现串口");
            }
            for port in ports {
                if ui
                    .selectable_value(&mut self.config.device, port.clone(), port)
                    .clicked()
                {
                    ui.close();
                }
            }
            ui.separator();
            ui.label("手动输入串口路径");
            ui.add(
                egui::TextEdit::singleline(&mut self.config.device)
                    .desired_width(156.0)
                    .hint_text("COM4 / /dev/ttyUSB0"),
            );
        });
        ui.add_space(8.0);
        ui.label("波特率");
        controls::selector("baud", &self.config.baud_rate.to_string()).show_ui(ui, |ui| {
            for baud in BAUD_RATES {
                if ui
                    .selectable_value(&mut self.config.baud_rate, baud, baud.to_string())
                    .clicked()
                {
                    ui.close();
                }
            }
            ui.separator();
            ui.horizontal(|ui| {
                ui.label("自定义");
                ui.add(
                    egui::DragValue::new(&mut self.config.baud_rate)
                        .range(1..=u32::MAX)
                        .speed(0),
                );
            });
        });
        refresh
    }

    fn show_serial_settings(&mut self, ui: &mut egui::Ui) {
        egui::Grid::new("serial-settings")
            .num_columns(2)
            .show(ui, |ui| {
                ui.label("数据位");
                choose(
                    ui,
                    &mut self.config.data_bits,
                    &[
                        (DataBits::Five, "5"),
                        (DataBits::Six, "6"),
                        (DataBits::Seven, "7"),
                        (DataBits::Eight, "8"),
                    ],
                );
                ui.end_row();
                ui.label("停止位");
                choose(
                    ui,
                    &mut self.config.stop_bits,
                    &[
                        (StopBits::One, "1"),
                        (StopBits::OnePointFive, "1.5"),
                        (StopBits::Two, "2"),
                    ],
                );
                ui.end_row();
                ui.label("校验");
                choose(
                    ui,
                    &mut self.config.parity,
                    &[
                        (Parity::None, "无"),
                        (Parity::Even, "偶校验"),
                        (Parity::Odd, "奇校验"),
                        (Parity::Mark, "Mark"),
                        (Parity::Space, "Space"),
                    ],
                );
                ui.end_row();
                ui.label("流控");
                choose(
                    ui,
                    &mut self.config.flow_control,
                    &[
                        (FlowControl::None, "无"),
                        (FlowControl::Hardware, "RTS/CTS"),
                        (FlowControl::Software, "XON/XOFF"),
                        #[cfg(windows)]
                        (FlowControl::DsrDtr, "DSR/DTR"),
                    ],
                );
                ui.end_row();
            });
    }
}

fn choose<T: Copy + PartialEq>(ui: &mut egui::Ui, value: &mut T, choices: &[(T, &str)]) {
    ui.horizontal(|ui| {
        for &(option, label) in choices {
            ui.selectable_value(value, option, label);
        }
    });
}

fn load_fonts(context: &egui::Context) {
    #[cfg(windows)]
    let files = [std::path::PathBuf::from(
        std::env::var_os("WINDIR").unwrap_or_else(|| "C:\\Windows".into()),
    )
    .join("Fonts/msyh.ttc")];
    #[cfg(not(windows))]
    let files = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc".into(),
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc".into(),
    ];
    if let Some(data) = files
        .iter()
        .find_map(|file: &std::path::PathBuf| std::fs::read(file).ok())
    {
        let mut fonts = egui::FontDefinitions::default();
        let name = "system-cjk".to_owned();
        fonts
            .font_data
            .insert(name.clone(), egui::FontData::from_owned(data).into());
        for family in fonts.families.values_mut() {
            family.push(name.clone());
        }
        context.set_fonts(fonts);
    }
}
