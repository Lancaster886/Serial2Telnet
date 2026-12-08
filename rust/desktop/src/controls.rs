use eframe::egui::{self, Color32, FontId, Pos2, Rect, Response, Sense, Stroke, Ui, pos2, vec2};

pub(crate) const BORDER: Color32 = Color32::from_rgb(201, 210, 221);
pub(crate) const INK: Color32 = Color32::from_rgb(51, 69, 91);
pub(crate) const ICON: Color32 = Color32::from_rgb(100, 116, 135);
pub(crate) const HEIGHT: f32 = 32.0;
pub(crate) const FIELD_FONT: f32 = 13.0;

pub(crate) fn text_field(value: &mut String, width: f32) -> egui::TextEdit<'_> {
    egui::TextEdit::singleline(value)
        .font(FontId::monospace(FIELD_FONT))
        .text_color(INK)
        .background_color(Color32::WHITE)
        .margin(egui::Margin::symmetric(12, 0))
        .vertical_align(egui::Align::Center)
        .min_size(vec2(width, HEIGHT))
        .desired_width(width - 24.0)
}

pub(crate) fn button(label: &str) -> egui::Button<'_> {
    egui::Button::new(egui::RichText::new(label).size(FIELD_FONT).color(INK))
        .min_size(vec2(52.0, HEIGHT))
        .corner_radius(6)
        .stroke(Stroke::new(1.0_f32, Color32::from_rgb(181, 196, 210)))
}

pub(crate) fn selector(id: &str, value: &str) -> egui::ComboBox {
    egui::ComboBox::from_id_salt(id)
        .width(116.0)
        .selected_text(
            egui::RichText::new(value)
                .size(FIELD_FONT)
                .color(Color32::from_rgb(83, 100, 121)),
        )
        .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside)
        .icon(|ui, rect, _, open| {
            let c = rect.center();
            let dy = if open { -2.0 } else { 2.0 };
            ui.painter().add(egui::Shape::line(
                vec![c + vec2(-4.0, -dy), c + vec2(0.0, dy), c + vec2(4.0, -dy)],
                Stroke::new(1.2_f32, ICON),
            ));
        })
}

#[derive(Clone, Copy)]
pub(crate) enum Icon {
    Close,
    Plus,
    Plug,
    Settings,
    Copy,
    Monitor,
    Terminal,
}

impl Icon {
    pub(crate) fn paint(self, ui: &Ui, rect: Rect, color: Color32) {
        let scale = rect.width() / 20.0;
        let p = |x, y| rect.min + vec2(x, y) * scale;
        let stroke = Stroke::new(1.55 * scale, color);
        let painter = ui.painter();
        let line = |points: &[Pos2]| painter.add(egui::Shape::line(points.to_vec(), stroke));
        match self {
            Self::Close => {
                line(&[p(4., 4.), p(16., 16.)]);
                line(&[p(16., 4.), p(4., 16.)]);
            }
            Self::Plus => {
                line(&[p(10., 4.), p(10., 16.)]);
                line(&[p(4., 10.), p(16., 10.)]);
            }
            Self::Plug => {
                line(&[p(7., 2.), p(7., 6.)]);
                line(&[p(13., 2.), p(13., 6.)]);
                line(&[
                    p(4., 6.),
                    p(16., 6.),
                    p(16., 9.),
                    p(14., 13.),
                    p(11., 14.),
                    p(11., 18.),
                    p(9., 18.),
                    p(9., 14.),
                    p(6., 13.),
                    p(4., 9.),
                    p(4., 6.),
                ]);
            }
            Self::Settings => {
                for (x, y) in [(12., 5.), (7., 10.), (14., 15.)] {
                    line(&[p(3., y), p(x - 2., y)]);
                    line(&[p(x + 2., y), p(17., y)]);
                    painter.circle_stroke(p(x, y), 2.0 * scale, stroke);
                }
            }
            Self::Copy => {
                painter.rect_stroke(
                    Rect::from_min_max(p(7., 6.), p(17., 18.)),
                    2,
                    stroke,
                    egui::StrokeKind::Middle,
                );
                line(&[p(12., 3.), p(5., 3.), p(3., 5.), p(3., 14.)]);
            }
            Self::Monitor => {
                painter.rect_stroke(
                    Rect::from_min_max(p(4., 2.), p(16., 11.)),
                    2,
                    stroke,
                    egui::StrokeKind::Middle,
                );
                line(&[p(10., 11.), p(10., 16.)]);
                line(&[p(4., 16.), p(16., 16.)]);
            }
            Self::Terminal => {
                line(&[p(3., 5.), p(8., 10.), p(3., 15.)]);
                line(&[p(10., 15.), p(16., 15.)]);
            }
        }
    }
}

/// Frameless design actions keep a larger keyboard/pointer target around the small glyph.
pub(crate) fn action(
    ui: &mut Ui,
    icon: Icon,
    label: &str,
    tooltip: &str,
    color: Color32,
) -> Response {
    let size = if matches!(icon, Icon::Close) {
        12.0
    } else {
        16.0
    };
    let text = ui
        .painter()
        .layout_no_wrap(label.to_owned(), FontId::proportional(12.5), color);
    let gap = if label.is_empty() { 0.0 } else { 7.0 };
    let (rect, response) =
        ui.allocate_exact_size(vec2(size + gap + text.size().x + 8.0, 26.0), Sense::click());
    response.widget_info(|| {
        egui::WidgetInfo::labeled(egui::WidgetType::Button, ui.is_enabled(), tooltip)
    });
    if response.hovered() || response.has_focus() {
        ui.painter()
            .rect_filled(rect, 4, color.gamma_multiply(0.14));
    }
    icon.paint(
        ui,
        Rect::from_center_size(
            pos2(rect.left() + 4.0 + size * 0.5, rect.center().y),
            vec2(size, size),
        ),
        color,
    );
    ui.painter().galley(
        pos2(
            rect.left() + 4.0 + size + gap,
            rect.center().y - text.size().y * 0.5,
        ),
        text,
        color,
    );
    response.on_hover_text(tooltip)
}

pub(crate) fn switch(ui: &mut Ui, value: &mut bool, label: &str, color: Color32) {
    let text = ui
        .painter()
        .layout_no_wrap(label.into(), FontId::proportional(12.5), color);
    let (rect, mut response) =
        ui.allocate_exact_size(vec2(35.0 + text.size().x, 26.0), Sense::click());
    if response.clicked() {
        *value = !*value;
        response.mark_changed();
    }
    response.widget_info(|| {
        egui::WidgetInfo::selected(egui::WidgetType::Checkbox, ui.is_enabled(), *value, label)
    });
    let track = Rect::from_center_size(pos2(rect.left() + 13.5, rect.center().y), vec2(27., 15.));
    ui.painter().rect_filled(
        track,
        8,
        if *value {
            Color32::from_rgb(82, 143, 228)
        } else {
            ICON
        },
    );
    if response.has_focus() || response.hovered() {
        ui.painter().rect_stroke(
            track.expand(1.),
            9,
            Stroke::new(1.0_f32, color),
            egui::StrokeKind::Outside,
        );
    }
    let x = if *value {
        track.right() - 7.5
    } else {
        track.left() + 7.5
    };
    ui.painter()
        .circle_filled(pos2(x, track.center().y), 4.5, Color32::WHITE);
    ui.painter().galley(
        pos2(track.right() + 8., rect.center().y - text.size().y * 0.5),
        text,
        Color32::WHITE,
    );
}
