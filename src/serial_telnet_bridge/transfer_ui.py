"""Small ordered WebDAV settings dialog."""

from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .transfer_config import DavEndpoint, load_endpoints, save_endpoints


class TransferDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("文件传输 · WebDAV")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        hint = QLabel("优先使用主 WebDAV，不可用时使用备用。\n"
                      "板端无法访问时探测串口协议，最后使用 Base64 分块传输。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        endpoints = load_endpoints()
        self.fields = []
        for index, title in enumerate(("主 WebDAV", "备用 WebDAV")):
            endpoint = endpoints[index] if index < len(endpoints) else DavEndpoint("")
            group = QGroupBox(title)
            form = QFormLayout(group)
            url = QLineEdit(endpoint.url)
            username = QLineEdit(endpoint.username)
            password = QLineEdit(endpoint.password)
            password.setEchoMode(QLineEdit.EchoMode.Password)
            for label, widget in (("服务地址", url), ("用户名", username), ("密码", password)):
                form.addRow(label, widget)
            self.fields.append((url, username, password))
            layout.addWidget(group)
        layout.addWidget(QLabel("中转文件自动清理；清理失败记录保留，可通过 file_cleanup 重试。"))
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.addStretch()
        save = QPushButton("保存")
        save.setObjectName("primaryButton")
        save.clicked.connect(self.save)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        buttons.addWidget(save)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def save(self):
        endpoints = [DavEndpoint(url.text().strip(), user.text(), password.text())
                     for url, user, password in self.fields if url.text().strip()]
        try:
            save_endpoints(endpoints)
        except (ValueError, OSError) as error:
            self.status.setText(str(error))
        else:
            self.status.setText("已保存，下次文件传输立即使用新配置。")
