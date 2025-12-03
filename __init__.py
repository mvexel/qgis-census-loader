"""Census Data Loader QGIS plugin entry point."""


def classFactory(iface):  # pragma: no cover - QGIS hook
    """Instantiate the plugin."""
    from .census_data_loader import CensusDataLoader

    return CensusDataLoader(iface)
