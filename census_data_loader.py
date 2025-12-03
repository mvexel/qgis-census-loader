"""Main plugin implementation for the Census Data Loader."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl

from qgis.PyQt import QtCore, QtWidgets
from qgis.PyQt.QtCore import QSettings, QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QMessageBox
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsFeature,
    QgsFields,
    QgsField,
    QgsMessageLog,
    QgsProject,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
    QgsTask,
)

from .census_api import CensusApiClient, CensusApiError
from .census_data_loader_dockwidget import CensusDataLoaderDockWidget
from .settings_dialog import SettingsDialog
from .tiger_downloader import TigerDownloadError, TigerDownloader


@dataclass(frozen=True)
class GeoSelection:
    """Represents a requested geography slice."""

    level: str
    state: Optional[str]
    county: Optional[str]
    tract: Optional[str]
    block: Optional[str]

    def key(self) -> Tuple[str, str, str, str, str]:
        """Return a hashable key for comparisons."""
        return (
            self.level or "",
            self.state or "",
            self.county or "",
            self.tract or "",
            self.block or "",
        )


@dataclass(frozen=True)
class SelectionJob:
    """Wraps a selection and a descriptive label for task logging."""

    selection: GeoSelection
    label: str


class _LogBridge(QtCore.QObject):
    """Ensure log messages are emitted on the main thread."""

    logRequested = QtCore.pyqtSignal(str, str)

    def __init__(self):
        super().__init__()
        self.logRequested.connect(self._write_log)

    @QtCore.pyqtSlot(str, str)
    def _write_log(self, message: str, level_name: str):
        level = getattr(Qgis, level_name, Qgis.Info)
        QgsMessageLog.logMessage(message, "Census Data Loader", level)


class CensusDataLoader:
    """QGIS plugin entry point."""

    SETTINGS_PREFIX = "/census_data_loader"
    SETTINGS_API_KEY = f"{SETTINGS_PREFIX}/api_key"
    SETTINGS_DATASET = f"{SETTINGS_PREFIX}/dataset"
    SETTINGS_YEAR = f"{SETTINGS_PREFIX}/year"
    SETTINGS_GROUP = f"{SETTINGS_PREFIX}/group"
    SETTINGS_DOCK_POSITION = f"{SETTINGS_PREFIX}/dock_position"

    DATASETS = [
        ("ACS 5-year Data Profiles (DP)", "acs/acs5/profile"),
        ("ACS 5-year Detailed Tables", "acs/acs5"),
        ("ACS 5-year Subject Tables", "acs/acs5/subject"),
    ]
    YEARS = [str(year) for year in range(2022, 2014, -1)]
    LEVELS = [
        ("States", "state"),
        ("Counties", "county"),
        ("Tracts", "tract"),
        ("Block groups", "block group"),
    ]
    DEFAULT_GROUPS = ["DP02", "DP03", "DP04", "DP05"]

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.menu = "&Census Data Loader"
        self.action: Optional[QtWidgets.QAction] = None
        self.settings_action: Optional[QtWidgets.QAction] = None
        self.dockwidget: Optional[CensusDataLoaderDockWidget] = None
        self._widget_initialized = False
        self.client = CensusApiClient(log_callback=lambda msg: self._log(msg))
        self._log_bridge = _LogBridge()
        self.tiger_downloader = TigerDownloader(log_callback=lambda msg: self._log(msg))

        # Local caches for metadata lookups
        self.state_cache: List[Dict[str, str]] = []
        self.county_cache: Dict[str, List[Dict[str, str]]] = {}
        self.tract_cache: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        self.block_cache: Dict[Tuple[str, str, str], List[Dict[str, str]]] = {}
        self.group_cache: List[Dict[str, str]] = []
        self.geo_selections: List[GeoSelection] = []
        self.current_task: Optional[QgsTask] = None
        self._last_progress_logged = -10.0
        self._last_task_message = ""
        self._last_loaded_group: Optional[str] = None
        self.variable_metadata: Dict[str, Dict[str, str]] = {}

    # ------------------------------------------------------------------ #
    # QGIS plugin hooks
    def initGui(self):
        """Wire the plugin into QGIS."""
        icon_path = os.path.join(self.plugin_dir, "icon.png")
        self.action = QtWidgets.QAction(QIcon(icon_path), "Census Data Loader", self.iface.mainWindow())
        self.action.triggered.connect(self.show_dockwidget)
        self.iface.addPluginToMenu(self.menu, self.action)
        self.iface.addToolBarIcon(self.action)

        self.settings_action = QtWidgets.QAction("Settings", self.iface.mainWindow())
        self.settings_action.triggered.connect(self.show_settings)
        self.iface.addPluginToMenu(self.menu, self.settings_action)

    def unload(self):
        """Remove menu entries and toolbar icons."""
        if self.dockwidget:
            self.dockwidget.closingPlugin.disconnect(self._on_dockwidget_closed)
            self.iface.removeDockWidget(self.dockwidget)
            self.dockwidget.deleteLater()
            self.dockwidget = None
        if self.action:
            self.iface.removePluginMenu(self.menu, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action = None
        if self.settings_action:
            self.iface.removePluginMenu(self.menu, self.settings_action)
            self.settings_action = None

    # ------------------------------------------------------------------ #
    # UI lifecycle
    def show_dockwidget(self):
        """Show the dock widget and ensure it is initialized."""
        if not self.dockwidget:
            self.dockwidget = CensusDataLoaderDockWidget()
            self.dockwidget.closingPlugin.connect(self._on_dockwidget_closed)
        if not self._widget_initialized:
            self._configure_widget()
            self._widget_initialized = True

        # Get dock position from settings
        settings = QSettings()
        dock_position = settings.value(self.SETTINGS_DOCK_POSITION, "Right", type=str)
        area = QtCore.Qt.RightDockWidgetArea if dock_position == "Right" else QtCore.Qt.LeftDockWidgetArea

        self.iface.addDockWidget(area, self.dockwidget)
        self.dockwidget.show()

    def show_settings(self):
        """Show the settings dialog."""
        dialog = SettingsDialog(self.iface.mainWindow())
        if dialog.exec_():
            # Settings were saved, refresh the API key
            self._apply_settings()

    def _apply_settings(self):
        """Apply settings to the current UI state."""
        if not self.dockwidget:
            return

        settings = QSettings()

        # Update API key in client
        api_key = settings.value(self.SETTINGS_API_KEY, "", type=str)
        self.client.update_api_key(api_key or None)

    def _on_dockwidget_closed(self):
        """Track when the dock widget is closed."""
        # Keep the widget instance for faster reopening.
        if self.dockwidget:
            self.dockwidget.hide()

    def _configure_widget(self):
        """Attach handlers and populate dropdowns."""
        assert self.dockwidget is not None
        self.dockwidget.levelCombo.clear()
        for title, code in self.LEVELS:
            self.dockwidget.levelCombo.addItem(title, code)

        self.dockwidget.datasetCombo.clear()
        for label, path in self.DATASETS:
            self.dockwidget.datasetCombo.addItem(label, path)
        self.dockwidget.datasetCombo.lineEdit().setPlaceholderText("e.g. acs/acs5/profile")

        self.dockwidget.yearCombo.clear()
        self.dockwidget.yearCombo.addItems(self.YEARS)

        self._restore_settings()
        self._wire_signals()
        self._refresh_selection_list()
        self._load_groups()
        self._load_states()
        self._apply_settings()

    def _wire_signals(self):
        assert self.dockwidget is not None
        self.dockwidget.datasetCombo.currentTextChanged.connect(self._on_dataset_changed)
        self.dockwidget.yearCombo.currentTextChanged.connect(self._on_year_changed)
        self.dockwidget.groupCombo.currentIndexChanged.connect(self._on_group_changed)
        self.dockwidget.levelCombo.currentIndexChanged.connect(self._on_level_changed)
        self.dockwidget.stateCombo.currentIndexChanged.connect(self._on_state_changed)
        self.dockwidget.countyCombo.currentIndexChanged.connect(self._on_county_changed)
        self.dockwidget.tractCombo.currentIndexChanged.connect(self._on_tract_changed)
        self.dockwidget.refreshGeographiesButton.clicked.connect(self._reload_geographies)
        self.dockwidget.addSelectionButton.clicked.connect(self._add_selection_from_ui)
        self.dockwidget.removeSelectionButton.clicked.connect(self._remove_selected_selections)
        self.dockwidget.clearSelectionsButton.clicked.connect(self._clear_all_selections)
        self.dockwidget.downloadButton.clicked.connect(self._download_data)
        self.dockwidget.variableSearchEdit.textChanged.connect(self._apply_variable_search)
        self.dockwidget.selectAllVariablesButton.clicked.connect(self._select_all_variables)
        self.dockwidget.clearVariablesButton.clicked.connect(self._clear_all_variables)

    # ------------------------------------------------------------------ #
    # Settings
    def _restore_settings(self):
        """Restore settings from QGIS."""
        assert self.dockwidget is not None
        settings = QSettings()
        dataset = settings.value(self.SETTINGS_DATASET, self.DATASETS[0][1], type=str)
        year = settings.value(self.SETTINGS_YEAR, self.YEARS[0], type=str)
        group = settings.value(self.SETTINGS_GROUP, self.DEFAULT_GROUPS[0], type=str)

        idx = self.dockwidget.datasetCombo.findData(dataset)
        if idx != -1:
            self.dockwidget.datasetCombo.setCurrentIndex(idx)
        else:
            self.dockwidget.datasetCombo.setEditText(dataset)

        year_idx = self.dockwidget.yearCombo.findText(year)
        if year_idx != -1:
            self.dockwidget.yearCombo.setCurrentIndex(year_idx)
        else:
            self.dockwidget.yearCombo.setEditText(year)

        self._pending_group_value = group

    # ------------------------------------------------------------------ #
    # Selection handling
    def _selection_from_widget(self) -> GeoSelection:
        assert self.dockwidget is not None
        return GeoSelection(
            level=self._current_level(),
            state=self.dockwidget.stateCombo.currentData(),
            county=self.dockwidget.countyCombo.currentData(),
            tract=self.dockwidget.tractCombo.currentData(),
            block=self.dockwidget.blockCombo.currentData(),
        )

    def _selection_exists(self, selection: GeoSelection) -> bool:
        return any(stored.key() == selection.key() for stored in self.geo_selections)

    def _add_selection_from_ui(self):
        try:
            selection = self._selection_from_widget()
            self._build_geo_predicates(selection)
        except ValueError as exc:
            self._set_status(str(exc), Qgis.Warning)
            return
        if self._selection_exists(selection):
            self._set_status("Selection already added.", Qgis.Info)
            return
        if self.geo_selections and self.geo_selections[0].level != selection.level:
            self._set_status("All selections must use the same target level. Clear existing selections first.", Qgis.Warning)
            return
        self.geo_selections.append(selection)
        self._refresh_selection_list()

    def _remove_selected_selections(self):
        if not self.dockwidget:
            return
        rows = sorted(
            {self.dockwidget.selectedAreasList.row(item) for item in self.dockwidget.selectedAreasList.selectedItems()},
            reverse=True,
        )
        for row in rows:
            if 0 <= row < len(self.geo_selections):
                self.geo_selections.pop(row)
        self._refresh_selection_list()

    def _clear_all_selections(self):
        self.geo_selections.clear()
        self._refresh_selection_list()

    def _refresh_selection_list(self):
        if not self.dockwidget:
            return
        self.dockwidget.selectedAreasList.clear()
        for selection in self.geo_selections:
            label = self._selection_label(selection)
            self.dockwidget.selectedAreasList.addItem(label)

    def _selection_label(self, selection: GeoSelection) -> str:
        level_title = next((title for title, code in self.LEVELS if code == selection.level), selection.level.title())
        components: List[str] = []
        state_code = selection.state
        if not state_code or state_code == "*":
            components.append("All states")
        else:
            state_name = self._friendly_name(self.state_cache, state_code) or f"State {state_code}"
            components.append(state_name)
        if selection.county:
            if selection.county == "*":
                components.append("All counties")
            else:
                counties = self.county_cache.get(state_code or "", [])
                county_name = self._friendly_name(counties, selection.county) or f"County {selection.county}"
                components.append(county_name)
        if selection.tract:
            if selection.tract == "*":
                components.append("All tracts")
            else:
                components.append(f"Tract {selection.tract}")
        if selection.block:
            if selection.block == "*":
                components.append("All block groups")
            else:
                components.append(f"Block group {selection.block}")
        return f"{level_title}: " + " / ".join(components)

    # ------------------------------------------------------------------ #
    # Metadata loading
    def _current_dataset(self) -> str:
        assert self.dockwidget is not None
        dataset = self.dockwidget.datasetCombo.currentData()
        return (dataset or self.dockwidget.datasetCombo.currentText() or "").strip()

    def _current_year(self) -> str:
        assert self.dockwidget is not None
        return (self.dockwidget.yearCombo.currentText() or "").strip()

    def _load_groups(self):
        """Load table groups for the current dataset/year."""
        if not self.dockwidget:
            return
        dataset = self._current_dataset()
        year = self._current_year()
        if not dataset or not year:
            return

        self.dockwidget.groupCombo.blockSignals(True)
        self.dockwidget.groupCombo.clear()
        self.dockwidget.groupCombo.addItem("Loading…", None)
        self.dockwidget.groupCombo.blockSignals(False)
        try:
            groups = self.client.fetch_groups(year, dataset)
            self.group_cache = groups
        except CensusApiError as exc:
            self.group_cache = []
            self._set_status(f"Failed to load groups: {exc}", Qgis.Warning)
            self.dockwidget.groupCombo.clear()
            return

        self.dockwidget.groupCombo.blockSignals(True)
        self.dockwidget.groupCombo.clear()
        preferred = [g for g in groups if g["name"] in self.DEFAULT_GROUPS]
        remaining = [g for g in groups if g["name"] not in self.DEFAULT_GROUPS]
        for group in preferred + remaining:
            label = f"{group['name']} – {group['description']}"
            self.dockwidget.groupCombo.addItem(label, group["name"])
        self.dockwidget.groupCombo.blockSignals(False)

        target_group = getattr(self, "_pending_group_value", None)
        if target_group:
            idx = self.dockwidget.groupCombo.findData(target_group)
            if idx != -1:
                self.dockwidget.groupCombo.setCurrentIndex(idx)
            self._pending_group_value = None
        elif self.dockwidget.groupCombo.count():
            self.dockwidget.groupCombo.setCurrentIndex(0)

        # Manually trigger a variable load in case the index did not change
        self._on_group_changed(self.dockwidget.groupCombo.currentIndex())

    def _load_states(self):
        if not self.dockwidget:
            return
        dataset = self._current_dataset()
        year = self._current_year()
        if not dataset or not year:
            return
        try:
            self.state_cache = self.client.fetch_geographies(year, dataset, "state")
        except CensusApiError as exc:
            self._set_status(f"Failed to load states: {exc}", Qgis.Critical)
            self._populate_combo(self.dockwidget.stateCombo, "Select a state", [])
            return
        self._populate_combo(
            self.dockwidget.stateCombo,
            "Select a state",
            self.state_cache,
            all_label="All states",
        )
        self._populate_combo(self.dockwidget.countyCombo, "Select a county", [])
        self._populate_combo(self.dockwidget.tractCombo, "Select a tract", [])
        self._populate_combo(self.dockwidget.blockCombo, "Select a block group", [])

    def _load_counties(self, state_code: str):
        if not state_code or state_code == "*":
            self._populate_combo(self.dockwidget.countyCombo, "Select a county", [])
            return
        if state_code in self.county_cache:
            counties = self.county_cache[state_code]
        else:
            try:
                counties = self.client.fetch_geographies(
                    self._current_year(), self._current_dataset(), "county", state=state_code
                )
                self.county_cache[state_code] = counties
            except CensusApiError as exc:
                self._set_status(f"Failed to load counties: {exc}", Qgis.Warning)
                counties = []
        state_name = self._friendly_name(self.state_cache, state_code)
        all_label = f"All counties in {state_name}" if state_name else "All counties"
        self._populate_combo(self.dockwidget.countyCombo, "Select a county", counties, all_label=all_label)

    def _load_tracts(self, state_code: str, county_code: str):
        combo = self.dockwidget.tractCombo
        if not county_code or county_code == "*":
            self._populate_combo(combo, "Select a tract", [])
            return
        key = (state_code, county_code)
        if key in self.tract_cache:
            tracts = self.tract_cache[key]
        else:
            try:
                tracts = self.client.fetch_geographies(
                    self._current_year(),
                    self._current_dataset(),
                    "tract",
                    state=state_code,
                    county=county_code,
                )
                self.tract_cache[key] = tracts
            except CensusApiError as exc:
                self._set_status(f"Failed to load tracts: {exc}", Qgis.Warning)
                tracts = []
        county_name = self._friendly_name(self.county_cache.get(state_code, []), county_code)
        all_label = f"All tracts in {county_name}" if county_name else "All tracts"
        self._populate_combo(combo, "Select a tract", tracts, all_label=all_label)

    def _load_block_groups(self, state_code: str, county_code: str, tract_code: str):
        combo = self.dockwidget.blockCombo
        if not tract_code or tract_code == "*":
            self._populate_combo(combo, "Select a block group", [])
            return
        key = (state_code, county_code, tract_code)
        if key in self.block_cache:
            blocks = self.block_cache[key]
        else:
            try:
                blocks = self.client.fetch_geographies(
                    self._current_year(),
                    self._current_dataset(),
                    "block group",
                    state=state_code,
                    county=county_code,
                    tract=tract_code,
                )
                self.block_cache[key] = blocks
            except CensusApiError as exc:
                self._set_status(f"Failed to load block groups: {exc}", Qgis.Warning)
                blocks = []
        prefix = f"tract {tract_code}"
        all_label = f"All block groups in {prefix}"
        self._populate_combo(combo, "Select a block group", blocks, all_label=all_label)

    def _populate_combo(
        self,
        combo: QtWidgets.QComboBox,
        placeholder: str,
        items: List[Dict[str, str]],
        all_label: Optional[str] = None,
    ):
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(placeholder, None)
        if items:
            if all_label:
                combo.addItem(all_label, "*")
            for entry in items:
                label = entry.get("name", "")
                code = entry.get("code")
                combo.addItem(label, code)
        combo.blockSignals(False)
        combo.setEnabled(bool(items))

    def _friendly_name(self, items: List[Dict[str, str]], code: Optional[str]) -> Optional[str]:
        if not code:
            return None
        for entry in items:
            if entry.get("code") == code:
                return entry.get("name")
        return None

    # ------------------------------------------------------------------ #
    # Signal handlers
    def _on_dataset_changed(self, _value):
        if not self.dockwidget:
            return
        QSettings().setValue(self.SETTINGS_DATASET, self._current_dataset())
        self.state_cache = []
        self.county_cache.clear()
        self.tract_cache.clear()
        self.block_cache.clear()
        self._clear_all_selections()
        self._last_loaded_group = None
        self._load_groups()
        self._load_states()

    def _on_year_changed(self, value):
        if not value:
            return
        QSettings().setValue(self.SETTINGS_YEAR, value)
        self.county_cache.clear()
        self.tract_cache.clear()
        self.block_cache.clear()
        self._clear_all_selections()
        self._last_loaded_group = None
        self._load_groups()
        self._load_states()

    def _on_group_changed(self, _index):
        if not self.dockwidget:
            return
        group = self.dockwidget.groupCombo.currentData()
        if group and group != self._last_loaded_group:
            QSettings().setValue(self.SETTINGS_GROUP, group)
            self._load_variables(group)

    def _on_level_changed(self, _index):
        if not self.dockwidget:
            return
        level = self._current_level()
        if self.geo_selections:
            self._clear_all_selections()
        # All geography dropdowns are always available for filtering
        # They act as optional filters to narrow down the target level selection
        # Keep them enabled but don't enforce requirements
        pass

    def _on_state_changed(self, _index):
        if not self.dockwidget:
            return
        state_code = self.dockwidget.stateCombo.currentData()
        if not state_code or state_code == "*":
            self._populate_combo(self.dockwidget.countyCombo, "Select a county", [])
            self._populate_combo(self.dockwidget.tractCombo, "Select a tract", [])
            self._populate_combo(self.dockwidget.blockCombo, "Select a block group", [])
            return
        self._load_counties(state_code)

    def _on_county_changed(self, _index):
        if not self.dockwidget:
            return
        state_code = self.dockwidget.stateCombo.currentData()
        county_code = self.dockwidget.countyCombo.currentData()
        if not state_code or not county_code or county_code == "*":
            self._populate_combo(self.dockwidget.tractCombo, "Select a tract", [])
            self._populate_combo(self.dockwidget.blockCombo, "Select a block group", [])
            return
        self._load_tracts(state_code, county_code)

    def _on_tract_changed(self, _index):
        if not self.dockwidget:
            return
        state_code = self.dockwidget.stateCombo.currentData()
        county_code = self.dockwidget.countyCombo.currentData()
        tract_code = self.dockwidget.tractCombo.currentData()
        if not state_code or not county_code or not tract_code or tract_code == "*":
            self._populate_combo(self.dockwidget.blockCombo, "Select a block group", [])
            return
        self._load_block_groups(state_code, county_code, tract_code)

    def _reload_geographies(self):
        self.state_cache = []
        self.county_cache.clear()
        self.tract_cache.clear()
        self.block_cache.clear()
        self._load_states()

    # ------------------------------------------------------------------ #
    # Variables list
    @staticmethod
    def _parse_variable_label(raw_label: str) -> str:
        """Parse and format a Census variable label by replacing !! separators with readable text."""
        if not raw_label:
            return ""
        # Replace !! with > to show hierarchy
        parts = raw_label.split("!!")
        # Clean up parts - remove empty strings
        parts = [p.strip() for p in parts if p.strip()]
        return " > ".join(parts)

    def _load_variables(self, group_name: str):
        assert self.dockwidget is not None
        try:
            metadata = self.client.fetch_group_variables(
                self._current_year(), self._current_dataset(), group_name
            )
        except CensusApiError as exc:
            self._set_status(f"Failed to fetch variables: {exc}", Qgis.Warning)
            self.dockwidget.variablesList.clear()
            return
        self.dockwidget.variablesList.clear()
        self.dockwidget.variableSearchEdit.clear()
        # Store metadata for later use in determining field types
        self.variable_metadata = {desc["name"]: desc for desc in metadata}
        for descriptor in metadata:
            item = QtWidgets.QListWidgetItem()
            raw_label = descriptor["label"] or descriptor["name"]
            formatted_label = self._parse_variable_label(raw_label)
            item.setText(f"{descriptor['name']} – {formatted_label}")
            item.setData(QtCore.Qt.UserRole, descriptor["name"])
            item.setData(QtCore.Qt.UserRole + 1, formatted_label.lower())  # Store lowercase for searching
            item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
            item.setCheckState(QtCore.Qt.Unchecked)
            self.dockwidget.variablesList.addItem(item)
        self._apply_variable_search()
        self._last_loaded_group = group_name

    def _apply_variable_search(self):
        """Filter variables list based on search text."""
        if not self.dockwidget:
            return
        search_text = self.dockwidget.variableSearchEdit.text().lower().strip()
        total_count = self.dockwidget.variablesList.count()
        visible_count = 0

        for idx in range(total_count):
            item = self.dockwidget.variablesList.item(idx)
            if not item:
                continue
            # Search in both variable name and formatted label
            item_text = item.text().lower()
            if not search_text or search_text in item_text:
                item.setHidden(False)
                visible_count += 1
            else:
                item.setHidden(True)

        # Update count label
        if search_text:
            self.dockwidget.variableCountLabel.setText(f"{visible_count} of {total_count}")
        else:
            self.dockwidget.variableCountLabel.setText(f"{total_count} variables")

    def _select_all_variables(self):
        """Check all visible variables."""
        if not self.dockwidget:
            return
        for idx in range(self.dockwidget.variablesList.count()):
            item = self.dockwidget.variablesList.item(idx)
            if item and not item.isHidden():
                item.setCheckState(QtCore.Qt.Checked)

    def _clear_all_variables(self):
        """Uncheck all variables."""
        if not self.dockwidget:
            return
        for idx in range(self.dockwidget.variablesList.count()):
            item = self.dockwidget.variablesList.item(idx)
            if item:
                item.setCheckState(QtCore.Qt.Unchecked)

    def _collect_selected_variables(self) -> List[str]:
        assert self.dockwidget is not None
        selected: List[str] = []
        for idx in range(self.dockwidget.variablesList.count()):
            item = self.dockwidget.variablesList.item(idx)
            if item and item.checkState() == QtCore.Qt.Checked:
                code = item.data(QtCore.Qt.UserRole)
                if code:
                    selected.append(code)
        custom_text = self.dockwidget.customVariablesEdit.text().strip()
        if custom_text:
            for part in re.split(r"[,\s]+", custom_text):
                code = part.strip()
                if code:
                    selected.append(code)
        seen: Dict[str, bool] = {}
        deduped: List[str] = []
        for code in selected:
            if code not in seen:
                deduped.append(code)
                seen[code] = True
        return deduped

    # ------------------------------------------------------------------ #
    # Download handling
    def _current_level(self) -> str:
        assert self.dockwidget is not None
        return self.dockwidget.levelCombo.currentData() or "state"

    def _build_geo_predicates(self, selection: Optional[GeoSelection] = None) -> Dict[str, str]:
        if selection is None:
            assert self.dockwidget is not None
            selection = self._selection_from_widget()
        level = selection.level
        state = selection.state
        county = selection.county
        tract = selection.tract
        block = selection.block

        if level == "state":
            if not state or state == "*":
                return {"for": "state:*"}
            return {"for": f"state:{state}"}
        if level == "county":
            if not state or state == "*":
                raise ValueError("Select a state before requesting counties.")
            if not county or county == "*":
                return {"for": "county:*", "in": f"state:{state}"}
            return {"for": f"county:{county}", "in": f"state:{state}"}
        if level == "tract":
            if not state or state == "*":
                raise ValueError("Select a state before requesting tracts.")
            if not county or county == "*":
                raise ValueError("Select a county before requesting tracts.")
            if not tract or tract == "*":
                return {"for": "tract:*", "in": f"state:{state}+county:{county}"}
            return {"for": f"tract:{tract}", "in": f"state:{state}+county:{county}"}
        if level == "block group":
            if not state or state == "*":
                raise ValueError("Select a state before requesting block groups.")
            # Block groups require a specific county to avoid massive downloads
            if not county or county == "*":
                raise ValueError("Select a specific county before requesting block groups (state-level would be too large).")
            # Allow "all tracts" when requesting block groups within a county
            if not tract or tract == "*":
                # Fetch all block groups across all tracts in the county
                return {"for": "block group:*", "in": f"state:{state}+county:{county}"}
            # Specific tract selected
            if not block or block == "*":
                return {
                    "for": "block group:*",
                    "in": f"state:{state}+county:{county}+tract:{tract}",
                }
            return {
                "for": f"block group:{block}",
                "in": f"state:{state}+county:{county}+tract:{tract}",
            }
        raise ValueError(f"Unsupported level: {level}")

    def _parse_custom_query(self) -> Dict[str, str]:
        assert self.dockwidget is not None
        raw = self.dockwidget.customQueryEdit.toPlainText().strip()
        if not raw:
            return {}
        joined = raw.replace("\n", "&")
        params: Dict[str, str] = {}
        for key, value in parse_qsl(joined, keep_blank_values=True):
            if key:
                params[key] = value
        return params

    def _tiger_download_targets(self, level: str, selections: List[GeoSelection]) -> List[Optional[str]]:
        level = level or self._current_level()
        if self.tiger_downloader.is_national(level):
            return [None]
        codes = sorted({sel.state for sel in selections if sel.state and sel.state not in {"*", ""}})
        return codes

    def _confirm_large_tiger_download(self, level: str, year: str, selections: List[GeoSelection]) -> bool:
        if not self.dockwidget:
            return True
        try:
            targets = self._tiger_download_targets(level, selections)
        except TigerDownloadError as exc:
            self._set_status(str(exc), Qgis.Warning)
            return False
        total_size = 0
        unknown = False
        for state_code in targets:
            size = self.tiger_downloader.estimate_size(level, year, state_code)
            if size:
                total_size += size
            else:
                unknown = True
        threshold_bytes = 150 * 1024 * 1024
        if total_size and total_size > threshold_bytes:
            mb = total_size / (1024 * 1024)
            message = f"This download will fetch approximately {mb:.1f} MB of TIGER/Line data."
            if unknown:
                message += " Some files have unknown sizes."
            message += "\nDo you want to continue?"
            answer = QMessageBox.question(
                self.dockwidget,
                "Large TIGER download",
                message,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            return answer == QMessageBox.Yes
        return True

    def _download_data(self):
        print("DEBUG: _download_data called")
        if not self.dockwidget:
            print("DEBUG: No dockwidget, returning")
            return
        if self.current_task:
            print("DEBUG: Task already running, returning")
            self._set_status("A download is already running.", Qgis.Warning)
            return
        print("DEBUG: Collecting variables and settings")
        dataset = self._current_dataset()
        year = self._current_year()
        group = self.dockwidget.groupCombo.currentData()
        variables = self._collect_selected_variables()
        print(f"DEBUG: dataset={dataset}, year={year}, group={group}, variables count={len(variables)}")

        if not dataset or not year:
            self._set_status("Dataset and year are required.", Qgis.Warning)
            return
        if not group:
            self._set_status("Pick a table group first.", Qgis.Warning)
            return
        if not variables:
            self._set_status("Select at least one variable to download.", Qgis.Warning)
            return

        selections = list(self.geo_selections) if self.geo_selections else [self._selection_from_widget()]
        level = selections[0].level if selections else self._current_level()
        if any(sel.level != level for sel in selections):
            self._set_status("All selections must target the same geography level.", Qgis.Warning)
            return

        selection_jobs = [SelectionJob(selection=sel, label=self._selection_label(sel)) for sel in selections]
        load_tiger = self.dockwidget.loadTigerCheckBox.isChecked()
        if load_tiger and not self._confirm_large_tiger_download(level, year, selections):
            return

        QSettings().setValue(self.SETTINGS_GROUP, group)
        extra_params = self._parse_custom_query()
        api_key = QSettings().value(self.SETTINGS_API_KEY, "", type=str).strip() or None
        context = {
            "dataset": dataset,
            "year": year,
            "group": group,
            "variables": variables,
            "selection_jobs": selection_jobs,
            "extra_params": extra_params,
            "level": level,
            "api_key": api_key,
            "load_tiger": load_tiger,
            "variable_metadata": self.variable_metadata,
        }

        description = f"ACS {group} download"
        print(f"DEBUG: Creating task with description: {description}")

        try:
            task = QgsTask.fromFunction(
                description,
                self._run_download_task,
                on_finished=self._on_task_finished,
                flags=QgsTask.CanCancel,
                context=context,
            )
            print(f"DEBUG: Task created: {task}")
        except Exception as e:
            print(f"DEBUG: EXCEPTION creating task: {e}")
            import traceback
            traceback.print_exc()
            self._set_status(f"Failed to create task: {e}", Qgis.Critical)
            return

        try:
            task.progressChanged.connect(self._on_task_progress)
            print(f"DEBUG: Adding task to task manager")
            task_id = QgsApplication.taskManager().addTask(task)
            print(f"DEBUG: Task added with ID: {task_id}")
        except Exception as e:
            print(f"DEBUG: EXCEPTION adding task: {e}")
            import traceback
            traceback.print_exc()
            self._set_status(f"Failed to add task: {e}", Qgis.Critical)
            return

        self.current_task = task
        self._last_task_message = ""
        self.dockwidget.downloadButton.setEnabled(False)
        self._log(
            f"Starting download: dataset={dataset}, year={year}, group={group}, selections={len(selection_jobs)}, "
            f"variables={len(variables)}, tiger={'on' if load_tiger else 'off'}"
        )
        self._set_status("Download started…", Qgis.Info)

    def _run_download_task(self, task: QgsTask, context: Dict) -> Dict:
        try:
            self._set_task_status("Preparing download…")
            # Direct write to QGIS message log (bypassing the bridge)
            QgsMessageLog.logMessage("TASK STARTED - _run_download_task called", "Census Data Loader", Qgis.Critical)
            print("DEBUG: _run_download_task STARTED", flush=True)
            self._log("Task started - initializing Census API client")
            print("DEBUG: After first log", flush=True)
            client = CensusApiClient(api_key=context.get("api_key"), log_callback=lambda msg: self._log(msg))
            QgsMessageLog.logMessage("Client initialized", "Census Data Loader", Qgis.Critical)
            print("DEBUG: Client initialized", flush=True)
            dataset = context["dataset"]
            year = context["year"]
            variables = context["variables"]
            extra_params = context["extra_params"]
            selection_jobs: List[SelectionJob] = context["selection_jobs"]
            level = context["level"]
            load_tiger = context["load_tiger"]

            aggregated_rows: List[Dict[str, str]] = []
            headers: List[str] = []
            data_weight = 70 if load_tiger else 100
            total = max(len(selection_jobs), 1)

            # Batch variables into groups of 10 to avoid connection resets
            max_vars_per_request = 10
            variable_batches = []
            for i in range(0, len(variables), max_vars_per_request):
                variable_batches.append(variables[i:i + max_vars_per_request])

            self._log(f"Beginning data fetch for {len(selection_jobs)} selection(s), {len(variable_batches)} variable batch(es)")
            self._set_task_status(f"Fetching data for {len(selection_jobs)} area(s)…")
            for idx, job in enumerate(selection_jobs, start=1):
                if task.isCanceled():
                    return None
                task.setProgress(data_weight * (idx - 1) / total)
                selection = job.selection
                predicates = self._build_geo_predicates(selection)
                self._log(f"Fetching {job.label} with predicates {predicates}")
                self._set_task_status(f'Fetching "{job.label}" ({idx}/{total})')

                # Fetch data in batches
                job_rows: List[Dict[str, str]] = []
                job_headers: List[str] = []

                for batch_idx, var_batch in enumerate(variable_batches, start=1):
                    if task.isCanceled():
                        return None
                    self._log(f"{job.label}: fetching batch {batch_idx}/{len(variable_batches)} ({len(var_batch)} variables)")
                    try:
                        batch_headers, batch_rows = client.fetch_data(year, dataset, var_batch, predicates, extra_params)
                    except CensusApiError as exc:
                        raise CensusApiError(f"{job.label}: {exc}") from exc

                    if batch_idx == 1:
                        # First batch - keep all columns including NAME and geo columns
                        job_headers = batch_headers
                        job_rows = batch_rows
                    else:
                        # Subsequent batches - merge only the variable columns (skip NAME and geo columns)
                        # Find which columns are new (variables, not geo identifiers or NAME)
                        geo_and_name_cols = {"NAME", "state", "county", "tract", "block group"}
                        new_cols = [col for col in batch_headers if col not in geo_and_name_cols]

                        # Add new column headers
                        job_headers.extend(new_cols)

                        # Merge rows by matching on GEOID-like fields
                        if len(batch_rows) != len(job_rows):
                            raise CensusApiError(f"Row count mismatch in batch {batch_idx}: expected {len(job_rows)}, got {len(batch_rows)}")

                        for job_row, batch_row in zip(job_rows, batch_rows):
                            for col in new_cols:
                                job_row[col] = batch_row.get(col, "")

                if not headers:
                    headers = job_headers
                elif headers != job_headers:
                    raise CensusApiError("Inconsistent columns returned by the Census API.")
                aggregated_rows.extend(job_rows)
                self._log(f"{job.label}: fetched {len(job_rows)} rows with {len(job_headers)} total columns.")
                task.setProgress(data_weight * (idx / total))

            if not aggregated_rows:
                raise CensusApiError("No rows returned for the selected geography.")

            self._set_task_status("Processing data…")
            self._augment_rows_with_geoid(headers, aggregated_rows, level)

            tiger_layers: List[Dict[str, object]] = []
            if load_tiger:
                self._set_task_status("Preparing geometry download…")
                all_geoids, geoids_by_state = self._group_geoids_by_state(aggregated_rows)
                if not all_geoids:
                    raise TigerDownloadError("Unable to build GEOIDs for TIGER join.")
                # Create downloader with logging callback
                downloader = TigerDownloader(log_callback=lambda msg: self._log(msg))
                if downloader.is_national(level):
                    targets = [(None, all_geoids)]
                else:
                    targets = sorted(geoids_by_state.items())
                total_tiger = max(len(targets), 1)
                for idx, (state_code, geoids) in enumerate(targets, start=1):
                    if task.isCanceled():
                        return None
                    state_name = "nation" if state_code is None else f"state {state_code}"
                    self._set_task_status(f"Downloading geometry for {state_name} ({idx}/{total_tiger})")
                    self._log(
                        f"Downloading TIGER layer for level={level}, "
                        f"state={'all' if state_code is None else state_code}, features={len(geoids)}"
                    )
                    uri, base = downloader.get_layer_uri(level, year, state_code)
                    tiger_layers.append({"uri": uri, "state_code": state_code, "geoids": sorted(geoids)})
                    progress = data_weight + (30 * idx / total_tiger)
                    task.setProgress(progress)
            else:
                self._log("TIGER download skipped for this run.")

            self._set_task_status("Finalizing layer…")
            task.setProgress(100)
            print(f"DEBUG: Task completing successfully")
            return {"headers": headers, "rows": aggregated_rows, "tiger_layers": tiger_layers, "context": context}
        except Exception as exc:
            print(f"DEBUG: Task EXCEPTION: {exc}")
            import traceback
            traceback.print_exc()
            self._log(f"Task failed with exception: {exc}", Qgis.Critical)
            raise

    def _on_task_finished(self, exception, result=None):
        print(f"DEBUG: _on_task_finished called with exception={exception}, result={result is not None}")
        self._reset_task_state()

        if exception is not None:
            print(f"DEBUG: Task failed with exception: {exception}")
            self._set_status(f"Download failed: {exception}", Qgis.Critical)
            return

        if result is None:
            self._set_status("Download canceled.", Qgis.Warning)
            return

        rows = result.get("rows") or []
        headers = result.get("headers") or []
        context = result.get("context") or {}

        if not rows:
            self._set_status("No rows returned for the selected geography.", Qgis.Warning)
            return

        dataset = context.get("dataset", "")
        year = context.get("year", "")
        group = context.get("group", "")
        level = context.get("level", "")
        variable_metadata = context.get("variable_metadata", {})

        layer_name = self._build_layer_name(year, dataset, group, level)
        attribute_layer = self._create_attribute_layer(layer_name, headers, rows, variable_metadata)
        self._set_status(f"Loaded {len(rows)} records into '{layer_name}'.", Qgis.Success)

        if context.get("load_tiger"):
            tiger_layers = result.get("tiger_layers") or []
            self._create_tiger_layers_from_info(attribute_layer, tiger_layers)
            self._log(f"Created {len(tiger_layers)} TIGER layer(s) joined to '{layer_name}'.")

    def _on_task_progress(self, progress: float):
        if not self.dockwidget:
            return
        message = self._last_task_message or "Working…"
        self.dockwidget.set_status(f"{message} {progress:.0f}%", False)
        if progress - self._last_progress_logged >= 5:
            self._log(f"Task progress: {progress:.0f}% ({message})")
            self._last_progress_logged = progress

    def _set_task_status(self, message: str):
        """Store a status message from a background task."""
        self._last_task_message = message

    def _reset_task_state(self):
        self.current_task = None
        self._last_progress_logged = -10.0
        self._last_task_message = ""
        if self.dockwidget:
            self.dockwidget.downloadButton.setEnabled(True)

    def _build_layer_name(self, year: str, dataset: str, group: str, level: Optional[str] = None) -> str:
        resolved_level = (level or self._current_level()).replace(" ", "_")
        dataset_slug = dataset.split("/")[-1]
        return f"{dataset_slug}_{group}_{year}_{resolved_level}"

    def _get_field_type(self, field_name: str, variable_metadata: Dict[str, Dict[str, str]]) -> QVariant.Type:
        """Determine the appropriate QVariant type for a field based on Census API metadata."""
        # Geographic identifier fields should be strings
        if field_name in {"NAME", "state", "county", "tract", "block group", "GEOID"}:
            return QVariant.String

        # Check if we have metadata for this variable
        if field_name in variable_metadata:
            predicate_type = variable_metadata[field_name].get("predicateType", "").lower()
            if predicate_type == "int":
                return QVariant.Int
            elif predicate_type in {"float", "decimal"}:
                return QVariant.Double
            # Census API also uses "string" for string fields
            elif predicate_type == "string":
                return QVariant.String

        # Default to string if we don't have metadata or can't determine type
        return QVariant.String

    def _convert_value(self, value: Optional[str], field_type: QVariant.Type):
        """Convert a string value from the Census API to the appropriate Python type."""
        if value is None or value == "" or value == "null":
            return None

        try:
            if field_type == QVariant.Int:
                return int(value)
            elif field_type == QVariant.Double:
                return float(value)
            else:
                return value
        except (ValueError, TypeError):
            # If conversion fails, return None
            return None

    def _create_attribute_layer(
        self,
        layer_name: str,
        headers: Sequence[str],
        rows: List[Dict[str, str]],
        variable_metadata: Optional[Dict[str, Dict[str, str]]] = None
    ) -> QgsVectorLayer:
        layer = QgsVectorLayer("None", layer_name, "memory")
        provider = layer.dataProvider()
        fields = QgsFields()
        variable_metadata = variable_metadata or {}

        for header in headers:
            # Determine the appropriate field type based on variable metadata
            field_type = self._get_field_type(header, variable_metadata)
            fields.append(QgsField(header, field_type))
        provider.addAttributes(fields)
        layer.updateFields()
        features: List[QgsFeature] = []
        for row in rows:
            feature = QgsFeature()
            feature.setFields(fields)
            # Convert values to appropriate types
            attributes = []
            for column in headers:
                value = row.get(column)
                field_type = self._get_field_type(column, variable_metadata)
                converted_value = self._convert_value(value, field_type)
                attributes.append(converted_value)
            feature.setAttributes(attributes)
            features.append(feature)
        provider.addFeatures(features)
        layer.updateExtents()
        QgsProject.instance().addMapLayer(layer)
        return layer

    def _create_tiger_layers_from_info(
        self,
        attribute_layer: QgsVectorLayer,
        tiger_layers: List[Dict[str, object]],
    ):
        if not tiger_layers:
            return
        for info in tiger_layers:
            uri = info.get("uri")
            if not uri:
                continue
            state_code = info.get("state_code")
            geoids = set(info.get("geoids") or [])
            layer_name = attribute_layer.name() if not state_code else f"{attribute_layer.name()}_{state_code}"
            tiger_layer = QgsVectorLayer(uri, layer_name, "ogr")
            if not tiger_layer.isValid():
                self._set_status(f"TIGER layer {layer_name} could not be loaded.", Qgis.Warning)
                continue
            self._apply_subset_filter(tiger_layer, "GEOID", geoids)
            self._join_layers(tiger_layer, attribute_layer, "GEOID")
            QgsProject.instance().addMapLayer(tiger_layer)

    @staticmethod
    def _augment_rows_with_geoid(headers: List[str], rows: List[Dict[str, str]], level: str):
        level = level or "state"
        if "GEOID" not in headers:
            headers.append("GEOID")
        if level == "state":
            components = ["state"]
        elif level == "county":
            components = ["state", "county"]
        elif level == "tract":
            components = ["state", "county", "tract"]
        else:
            components = ["state", "county", "tract", "block group"]
        for row in rows:
            geoid_parts = [row.get(part, "") for part in components]
            row["GEOID"] = "".join(geoid_parts)

    @staticmethod
    def _group_geoids_by_state(rows: List[Dict[str, str]]) -> Tuple[set, Dict[str, set]]:
        all_geoids: set = set()
        geoids_by_state: Dict[str, set] = {}
        for row in rows:
            geoid = row.get("GEOID")
            state_code = row.get("state")
            if not geoid or not state_code:
                continue
            all_geoids.add(geoid)
            geoids_by_state.setdefault(state_code, set()).add(geoid)
        return all_geoids, geoids_by_state

    def _apply_subset_filter(self, layer: QgsVectorLayer, field_name: str, geoids: set):
        if not geoids:
            return
        if len(geoids) > 500:
            # Avoid building enormous IN clauses; leave the layer intact.
            return
        quoted = ",".join(f"'{geoid}'" for geoid in sorted(geoids))
        layer.setSubsetString(f"\"{field_name}\" IN ({quoted})")

    def _join_layers(self, target_layer: QgsVectorLayer, source_layer: QgsVectorLayer, target_field: str):
        join_info = QgsVectorLayerJoinInfo()
        join_info.setJoinLayerId(source_layer.id())
        join_info.setJoinLayer(source_layer)
        join_info.setJoinFieldName("GEOID")
        join_info.setTargetFieldName(target_field)
        join_info.setUsingMemoryCache(True)
        join_info.setPrefix("acs_")
        target_layer.addJoin(join_info)

    # ------------------------------------------------------------------ #
    # Logging helpers
    def _set_status(self, message: str, level: Qgis = Qgis.Info):
        if self.dockwidget:
            self.dockwidget.set_status(message, level in {Qgis.Warning, Qgis.Critical})
        self._log(message, level)

    def _log(self, message: str, level: Qgis = Qgis.Info):
        level_name = level.name if hasattr(level, "name") else str(level)
        self._log_bridge.logRequested.emit(message, level_name)
