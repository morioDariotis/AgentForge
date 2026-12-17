"""Application palette for both native Qt roles and styled controls."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette

BACKGROUND = "#14181F"
PANEL = "#1B222C"
INPUT = "#202A36"
SELECTED = "#31445B"
BORDER = "#354454"
TEXT = "#E5E7EB"
SECONDARY = "#A0A8B5"
ACCENT = "#64A5F0"
ERROR = "#E57373"


def apply_theme(app):
    if app.property("agentForgeDark"):
        return
    app.setProperty("agentForgeDark", True)
    app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    app.setStyle("Fusion")
    font = app.font()
    font.setPointSizeF(max(10.5, font.pointSizeF()))
    app.setFont(font)
    palette = QPalette()
    role = QPalette.ColorRole
    for key, color in {
        role.Window: BACKGROUND, role.WindowText: TEXT, role.Base: INPUT, role.AlternateBase: PANEL,
        role.Text: TEXT, role.Button: INPUT, role.ButtonText: TEXT, role.Highlight: SELECTED,
        role.HighlightedText: TEXT, role.ToolTipBase: PANEL, role.ToolTipText: TEXT,
        role.PlaceholderText: SECONDARY, role.Link: ACCENT, role.BrightText: ERROR,
    }.items():
        palette.setColor(key, QColor(color))
    for key in (role.WindowText, role.Text, role.ButtonText, role.PlaceholderText):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(SECONDARY))
    app.setPalette(palette)
    app.setStyleSheet(f"""
        QWidget, QDialog, QMessageBox {{ background: {BACKGROUND}; color: {TEXT}; }}
        QWidget#sidebar, QStatusBar, QGroupBox, QMenu {{ background: {PANEL}; color: {TEXT}; }}
        QLabel#brand {{ font-size: 22px; font-weight: bold; padding: 10px 6px; }}
        QLabel[title="true"] {{ font-size: 26px; font-weight: bold; padding: 3px 0 8px; }}
        QLabel[formError="true"] {{ color: {ERROR}; }}
        QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPushButton,
        QListWidget, QTreeWidget, QTableWidget, QComboBox QAbstractItemView {{
            background: {INPUT}; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px;
            selection-background-color: {SELECTED}; selection-color: {TEXT};
        }}
        QWidget#sidebar QListWidget {{ background: {PANEL}; border: 0; }}
        QWidget#sidebar QListWidget::item {{ padding: 12px 9px; margin: 3px 0; border-radius: 6px; }}
        QListWidget#project-list::item {{ padding: 12px; margin: 3px; border-radius: 6px; }}
        QComboBox QAbstractItemView::item, QMenu::item {{ padding: 5px 8px; }}
        QAbstractItemView::item:selected, QAbstractItemView::item:hover, QMenu::item:selected {{
            background: {SELECTED}; color: {TEXT};
        }}
        QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{ padding: 5px 7px; }}
        QPushButton {{ padding: 7px 10px; }}
        QPushButton:hover, QComboBox:hover {{ background: {SELECTED}; color: {TEXT}; }}
        QPushButton:pressed, QPushButton:checked {{ background: #2A466B; color: {TEXT}; }}
        QPushButton[primary="true"] {{ background: #264D7D; color: {TEXT}; font-weight: bold; }}
        QPushButton[primary="true"]:hover {{ background: #315E94; }}
        QPushButton[primary="true"]:pressed {{ background: #203E62; }}
        QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled,
        QDoubleSpinBox:disabled {{ background: {PANEL}; color: {SECONDARY}; }}
        QPushButton:focus, QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,
        QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{ border: 1px solid {ACCENT}; }}
        QLineEdit[invalid="true"], QComboBox[invalid="true"] {{ border: 1px solid {ERROR}; }}
        QHeaderView::section, QTableCornerButton::section, QTabBar::tab {{
            background: {PANEL}; color: {TEXT}; padding: 5px; border: 1px solid {BORDER};
        }}
        QTabBar::tab:selected {{ background: {SELECTED}; }}
        QTabWidget::pane, QScrollArea, QGroupBox, QMenu, QToolTip {{ border: 1px solid {BORDER}; }}
        QToolTip {{ background: {PANEL}; color: {TEXT}; padding: 3px; }}
        QScrollBar {{ background: {PANEL}; border: 0; }}
        QScrollBar:vertical {{ width: 12px; }}
        QScrollBar:horizontal {{ height: 12px; }}
        QScrollBar::handle {{ background: #596575; border-radius: 4px; min-height: 24px; min-width: 24px; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: {PANEL}; }}
    """)
