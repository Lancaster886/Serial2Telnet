#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod mcp;
mod mcp_settings;
mod terminal;
#[cfg(windows)]
mod window_icons;

use std::{
    net::{Ipv4Addr, SocketAddrV4},
    time::Duration,
};

use bridge_core::{Bridge, BridgeConfig, BridgeState, DataBits, FlowControl, Parity, StopBits};
use eframe::egui;
use mcp_settings::McpSettings;
use terminal::Terminal;
use tokio::runtime::{Builder, Handle, Runtime};

const TITLE: &str = "串口 Telnet 桥接器";
const SETTINGS_KEY: &str = "bridges-v1";
const REFRESH_INTERVAL: Duration = Duration::from_millis(50);
const BAUD_RATES: [u32; 8] = [
    9_600, 19_200, 38_400, 57_600, 115_200, 230_400, 460_800, 921_600,
];

fn main() -> eframe::Result {
    let viewport = egui::ViewportBuilder::default()
        .with_app_id("serial-telnet-bridge-rust")
        .with_inner_size([900.0, 610.0])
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
        let mut configs: Vec<BridgeConfig> = context
            .storage
            .and_then(|storage| eframe::get_value(storage, SETTINGS_KEY))
            .unwrap_or_default();
        if configs.is_empty() {
            configs.push(default_config(7000));
        }
        let tabs: Vec<_> = configs
            .into_iter()
            .enumerate()
            .map(|(id, config)| Tab::new(id as u64, config))
            .collect();
        load_fonts(&context.egui_ctx);
        let mut desktop = Self {
            active: 0,
            next_id: tabs.len() as u64,
            tabs,
            ports: Vec::new(),
            port_error: None,
            mcp: McpSettings::new(context.storage, runtime.handle()),
            runtime,
        };
        desktop.refresh_ports();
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
        egui::TopBottomPanel::top("tabs").show(context, |ui| {
            ui.horizontal(|ui| {
                if ui.button("＋ 新建桥接").clicked() {
                    self.new_tab();
                }
                if ui.button("刷新串口").clicked() {
                    self.refresh_ports();
                }
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui
                        .button(format!("MCP 服务 · {}", self.mcp.status()))
                        .clicked()
                    {
                        self.mcp.open();
                    }
                });
            });
            egui::ScrollArea::horizontal()
                .id_salt("bridge-tabs")
                .show(ui, |ui| {
                    ui.horizontal(|ui| {
                        for (index, tab) in self.tabs.iter().enumerate() {
                            let name = if tab.config.device.is_empty() {
                                format!("桥接 {}", tab.id + 1)
                            } else {
                                format!("{} · {}", tab.config.device, tab.config.listen.port())
                            };
                            if ui.selectable_label(self.active == index, name).clicked() {
                                self.active = index;
                            }
                        }
                    });
                });
        });
        egui::CentralPanel::default().show(context, |ui| {
            if let Some(error) = &self.port_error {
                ui.colored_label(ui.visuals().error_fg_color, error);
            }
            let tab = &mut self.tabs[self.active];
            ui.add_enabled_ui(!self.mcp.is_open(), |ui| {
                ui.push_id(tab.id, |ui| {
                    tab.show(ui, &self.ports, self.runtime.handle())
                })
            });
        });
        *self.mcp.bridges.write().unwrap() = self
            .tabs
            .iter()
            .filter_map(|tab| tab.bridge.as_ref().map(Bridge::connection))
            .collect();
        self.mcp.show(context, self.runtime.handle(), frame);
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
        self.mcp.save(storage);
    }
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
        self.bridge = Some(Bridge::start(self.config.clone(), handle));
    }

    fn show(&mut self, ui: &mut egui::Ui, ports: &[String], handle: &Handle) {
        ui.add_enabled_ui(self.bridge.is_none() && !self.closing, |ui| {
            self.show_config(ui, ports)
        });
        ui.horizontal_wrapped(|ui| {
            ui.label("Telnet 监听地址");
            if ui
                .add(egui::TextEdit::singleline(&mut self.address).desired_width(130.0))
                .changed()
                && let Ok(address) = self.address.trim().parse()
            {
                self.config.listen.set_ip(address);
            }
            ui.label("端口");
            if ui
                .add(egui::TextEdit::singleline(&mut self.port).desired_width(60.0))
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
        ui.horizontal(|ui| {
            match &self.bridge {
                None if !self.closing => {
                    if ui.button("启动桥接").clicked() {
                        self.start(handle);
                    }
                }
                Some(bridge)
                    if matches!(
                        bridge.status().state,
                        BridgeState::Starting | BridgeState::Running(_)
                    ) =>
                {
                    if ui.button("停止桥接").clicked() {
                        bridge.request_stop();
                    }
                }
                _ => {
                    ui.add_enabled(false, egui::Button::new("正在停止…"));
                }
            }
            if ui
                .add_enabled(!self.closing, egui::Button::new("关闭此标签"))
                .clicked()
            {
                self.closing = true;
                if let Some(bridge) = &self.bridge {
                    bridge.request_stop();
                }
            }
            ui.separator();
            if let Some(bridge) = &self.bridge {
                let status = bridge.status();
                if let BridgeState::Running(address) = status.state {
                    let host = if address.ip().is_unspecified() {
                        "<本机IP>".into()
                    } else {
                        address.ip().to_string()
                    };
                    let command = format!("telnet {host} {}", address.port());
                    ui.monospace(&command);
                    if ui.button("复制命令").clicked() {
                        ui.ctx().copy_text(command);
                    }
                } else {
                    ui.label(if status.state == BridgeState::Starting {
                        "正在启动…"
                    } else {
                        "正在停止…"
                    });
                }
            } else {
                ui.label("已停止");
            }
        });
        if let Some(error) = &self.error {
            ui.colored_label(ui.visuals().error_fg_color, error);
        }
        ui.separator();
        ui.horizontal(|ui| {
            ui.strong("串口终端");
            if let Some(bridge) = &self.bridge {
                let status = bridge.status();
                ui.label(format!(
                    "RX {} B · TX {} B · {} 个客户端",
                    status.rx_bytes, status.tx_bytes, status.clients
                ));
            }
            ui.checkbox(&mut self.follow, "自动滚动");
            if ui.button("复制输出").clicked() {
                ui.ctx().copy_text(self.terminal.contents());
            }
            if ui.button("清空").clicked() {
                self.terminal.clear();
            }
        });
        let running = self
            .bridge
            .as_ref()
            .is_some_and(|b| matches!(b.status().state, BridgeState::Running(_)));
        let input_id = ui.make_persistent_id("terminal-input");
        let focused = running && ui.memory(|m| m.has_focus(input_id));
        ui.small(if focused {
            "正在输入 · Enter 回车 · Ctrl+C 中断 · Ctrl+V 粘贴"
        } else if running {
            "点击终端可直接输入"
        } else {
            "启动桥接后可点击终端直接输入"
        });
        let screen = egui::Frame::new()
            .fill(egui::Color32::from_rgb(19, 28, 40))
            .stroke(egui::Stroke::new(
                1.0_f32,
                if focused {
                    egui::Color32::from_rgb(85, 155, 240)
                } else {
                    egui::Color32::from_gray(62)
                },
            ))
            .corner_radius(6)
            .inner_margin(8)
            .show(ui, |ui| {
                let line_height = ui.text_style_height(&egui::TextStyle::Monospace);
                egui::ScrollArea::both()
                    .auto_shrink([false, false])
                    .stick_to_bottom(self.follow)
                    .show_rows(ui, line_height, self.terminal.count(), |ui, rows| {
                        for index in rows {
                            let line = self.terminal.line(index);
                            ui.add(
                                egui::Label::new(
                                    egui::RichText::new(if line.is_empty() { " " } else { line })
                                        .monospace()
                                        .color(egui::Color32::from_rgb(224, 235, 248)),
                                )
                                .extend()
                                .selectable(false),
                            );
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
    }

    fn show_config(&mut self, ui: &mut egui::Ui, ports: &[String]) {
        egui::Grid::new("config")
            .num_columns(4)
            .spacing([10.0, 7.0])
            .show(ui, |ui| {
                ui.label("串口");
                let selected = if self.config.device.is_empty() {
                    "请选择串口"
                } else {
                    &self.config.device
                };
                egui::ComboBox::from_id_salt("ports")
                    .width(156.0)
                    .selected_text(selected)
                    .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside)
                    .show_ui(ui, |ui| {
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
                ui.label("波特率");
                egui::ComboBox::from_id_salt("baud")
                    .selected_text(self.config.baud_rate.to_string())
                    .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside)
                    .show_ui(ui, |ui| {
                        for baud in BAUD_RATES {
                            if ui
                                .selectable_value(
                                    &mut self.config.baud_rate,
                                    baud,
                                    baud.to_string(),
                                )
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
                ui.end_row();
            });
        egui::CollapsingHeader::new("串口设置").show(ui, |ui| {
            egui::Grid::new("serial-settings")
                .num_columns(4)
                .show(ui, |ui| {
                    ui.label("数据位");
                    choose(
                        ui,
                        "data",
                        &mut self.config.data_bits,
                        &[
                            (DataBits::Five, "5"),
                            (DataBits::Six, "6"),
                            (DataBits::Seven, "7"),
                            (DataBits::Eight, "8"),
                        ],
                    );
                    ui.label("停止位");
                    choose(
                        ui,
                        "stop",
                        &mut self.config.stop_bits,
                        &[(StopBits::One, "1"), (StopBits::Two, "2")],
                    );
                    ui.end_row();
                    ui.label("校验");
                    choose(
                        ui,
                        "parity",
                        &mut self.config.parity,
                        &[
                            (Parity::None, "无"),
                            (Parity::Even, "偶校验"),
                            (Parity::Odd, "奇校验"),
                        ],
                    );
                    ui.label("流控");
                    choose(
                        ui,
                        "flow",
                        &mut self.config.flow_control,
                        &[
                            (FlowControl::None, "无"),
                            (FlowControl::Hardware, "RTS/CTS"),
                            (FlowControl::Software, "XON/XOFF"),
                        ],
                    );
                    ui.end_row();
                });
        });
    }
}

fn choose<T: Copy + PartialEq>(ui: &mut egui::Ui, id: &str, value: &mut T, choices: &[(T, &str)]) {
    let selected = choices
        .iter()
        .find(|(option, _)| option == value)
        .map_or("", |(_, label)| *label);
    egui::ComboBox::from_id_salt(id)
        .selected_text(selected)
        .show_ui(ui, |ui| {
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
