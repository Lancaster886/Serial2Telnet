"""Terminal export dialog with a pasteable address bar."""

from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget


class TerminalSaveDialog(QFileDialog):
    def __init__(self, parent: QWidget, directory: str, filename: str) -> None:
        super().__init__(parent, "保存终端文本")
        self.setOption(QFileDialog.Option.DontUseNativeDialog)
        self.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        self.setNameFilters(["文本文件 (*.txt)", "所有文件 (*)"])
        self.setDefaultSuffix("txt")
        self.setDirectory(directory)
        self.selectFile(filename)

        self.address = QLineEdit(self.directory().absolutePath())
        self.address.setPlaceholderText("粘贴文件夹路径，按回车打开")
        self.address.installEventFilter(self)
        go = QPushButton("前往")
        go.setAutoDefault(False)
        go.clicked.connect(self._go_to_address)
        row = QHBoxLayout()
        label = QLabel("地址 (&L)：")
        label.setBuddy(self.address)
        row.addWidget(label)
        row.addWidget(self.address, 1)
        row.addWidget(go)
        grid = self.layout()
        grid.addLayout(row, grid.rowCount(), 0, 1, grid.columnCount())
        self.feedback = QLabel()
        grid.addWidget(self.feedback, grid.rowCount(), 0, 1, grid.columnCount())
        self.feedback.hide()
        self.address.textChanged.connect(self.feedback.hide)
        self.directoryEntered.connect(self.address.setText)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._focus_address)
        self._focus_address()

    def _focus_address(self) -> None:
        self.address.setFocus()
        self.address.selectAll()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if (
            watched is getattr(self, "address", None)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            # Enter in the address field navigates; it must not trigger Save.
            self._go_to_address()
            return True
        return super().eventFilter(watched, event)

    def _go_to_address(self) -> None:
        text = self.address.text().strip().strip('"')
        target = Path(self.directory().absolutePath()) / text
        if text and target.is_dir():
            self.setDirectory(str(target))
        elif text and not text.endswith(("/", "\\")) and target.parent.is_dir() and target.suffix:
            self.setDirectory(str(target.parent))
            self.selectFile(target.name)
        else:
            self.feedback.setText("找不到该路径，请检查后重试。")
            self.feedback.show()
            return
        self.address.setText(self.directory().absolutePath())
        self.feedback.hide()
