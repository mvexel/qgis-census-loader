"""Settings dialog for the Census Data Loader plugin."""

import os
from qgis.PyQt import QtCore, QtWidgets, uic
from qgis.PyQt.QtCore import QSettings

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "settings_dialog_base.ui")
)


class SettingsDialog(QtWidgets.QDialog, FORM_CLASS):
    """Settings dialog for configuring plugin preferences."""

    SETTINGS_PREFIX = "/census_data_loader"
    SETTINGS_API_KEY = f"{SETTINGS_PREFIX}/api_key"
    SETTINGS_DOCK_POSITION = f"{SETTINGS_PREFIX}/dock_position"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self._load_settings()

    def _load_settings(self):
        """Load current settings from QSettings."""
        settings = QSettings()

        # Load API key
        api_key = settings.value(self.SETTINGS_API_KEY, "", type=str)
        self.apiKeyEdit.setText(api_key)

        # Load dock position (default to "Right")
        dock_position = settings.value(self.SETTINGS_DOCK_POSITION, "Right", type=str)
        index = self.dockPositionCombo.findText(dock_position)
        if index >= 0:
            self.dockPositionCombo.setCurrentIndex(index)

    def accept(self):
        """Save settings when OK is clicked."""
        settings = QSettings()

        # Save API key
        api_key = self.apiKeyEdit.text().strip()
        settings.setValue(self.SETTINGS_API_KEY, api_key)

        # Save dock position
        dock_position = self.dockPositionCombo.currentText()
        settings.setValue(self.SETTINGS_DOCK_POSITION, dock_position)

        super().accept()
