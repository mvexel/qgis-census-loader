"""Dock widget for the Census Data Loader plugin."""

import os
from qgis.PyQt import QtCore, QtWidgets, uic

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "census_data_loader_dockwidget_base.ui")
)


class CensusDataLoaderDockWidget(QtWidgets.QDockWidget, FORM_CLASS):
    """Main dock widget shown inside QGIS."""

    closingPlugin = QtCore.pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.statusLabel.setText("Ready")
        self.variablesList.setMinimumHeight(160)

    def closeEvent(self, event):  # pragma: no cover - Qt hook
        self.closingPlugin.emit()
        super().closeEvent(event)

    def set_status(self, message, is_error=False):
        """Update the status label."""
        self.statusLabel.setText(message)
        color = "#c03d33" if is_error else "#222222"
        self.statusLabel.setStyleSheet(f"color: {color};")
