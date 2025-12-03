"""Download and cache TIGER/Line shapefiles for the plugin."""

from __future__ import annotations

import os
import tempfile
from typing import Dict, Optional, Tuple

import requests


class TigerDownloadError(Exception):
    """Raised when TIGER shapefiles cannot be downloaded or opened."""


class TigerDownloader:
    """Utility class that fetches TIGER shapefiles and returns file URIs."""

    BASE_URL = "https://www2.census.gov/geo/tiger/TIGER{year}/{folder}/"
    CONFIG = {
        "state": {"folder": "STATE", "pattern": "tl_{year}_us_state.zip", "scope": "national"},
        "county": {"folder": "COUNTY", "pattern": "tl_{year}_us_county.zip", "scope": "national"},
        "tract": {"folder": "TRACT", "pattern": "tl_{year}_{state}_tract.zip", "scope": "state"},
        "block group": {"folder": "BG", "pattern": "tl_{year}_{state}_bg.zip", "scope": "state"},
    }

    def __init__(self, log_callback=None):
        self.cache_dir = tempfile.mkdtemp(prefix="census_tiger_")
        self.cache: Dict[Tuple[str, str, Optional[str]], str] = {}
        self.size_cache: Dict[Tuple[str, str, Optional[str]], Optional[int]] = {}
        self.log_callback = log_callback

    def _log(self, message: str):
        """Log a message if a callback is provided."""
        if self.log_callback:
            self.log_callback(message)

    # ------------------------------------------------------------------ #
    def is_national(self, level: str) -> bool:
        config = self.CONFIG.get(level.lower())
        if not config:
            raise TigerDownloadError(f"Unsupported TIGER level '{level}'.")
        return config["scope"] == "national"

    def get_layer_uri(self, level: str, year: str, state_code: Optional[str]) -> Tuple[str, str]:
        """Return an OGR URI pointing at the requested TIGER layer."""
        level_key = level.lower()
        if level_key not in self.CONFIG:
            raise TigerDownloadError(f"Unsupported TIGER level '{level}'.")
        normalized_year = str(year)
        state_fragment = state_code if state_code else None
        key = (level_key, normalized_year, state_fragment)
        if key not in self.cache:
            self.cache[key] = self._download_zip(level_key, normalized_year, state_fragment)
        zip_path = self.cache[key]
        base_name = os.path.splitext(os.path.basename(zip_path))[0]
        uri = f"/vsizip/{zip_path}/{base_name}.shp"
        return uri, base_name

    def estimate_size(self, level: str, year: str, state_code: Optional[str]) -> Optional[int]:
        """Return the remote file size in bytes, if available."""
        level_key = level.lower()
        normalized_year = str(year)
        state_fragment = state_code if state_code else None
        key = (level_key, normalized_year, state_fragment)
        if key in self.size_cache:
            return self.size_cache[key]
        url, _ = self._build_url_and_filename(level_key, normalized_year, state_fragment)
        self._log(f"Checking TIGER file size: {url}")
        try:
            response = requests.head(url, timeout=30)
            response.raise_for_status()
            size = int(response.headers.get("Content-Length", "0") or 0)
            if size:
                self._log(f"TIGER file size: {size / (1024 * 1024):.1f} MB")
        except (requests.RequestException, ValueError) as exc:
            self._log(f"Could not determine TIGER file size: {exc}")
            size = None
        self.size_cache[key] = size
        return size

    # ------------------------------------------------------------------ #
    def _download_zip(self, level: str, year: str, state_code: Optional[str]) -> str:
        url, filename = self._build_url_and_filename(level, year, state_code)
        destination = os.path.join(self.cache_dir, filename)
        if os.path.exists(destination):
            self._log(f"TIGER file already cached: {filename}")
            return destination

        self._log(f"Downloading TIGER shapefile from {url}")
        try:
            response = requests.get(url, stream=True, timeout=120)
            response.raise_for_status()
        except requests.RequestException as exc:  # pragma: no cover - network passthrough
            raise TigerDownloadError(f"Failed to download {url}: {exc}") from exc

        # Get file size for progress tracking
        total_size = int(response.headers.get("Content-Length", 0))
        if total_size:
            self._log(f"TIGER file size: {total_size / (1024 * 1024):.1f} MB")

        downloaded = 0
        last_logged_percent = -10
        with open(destination, "wb") as handler:
            for chunk in response.iter_content(1 << 15):
                if chunk:
                    handler.write(chunk)
                    downloaded += len(chunk)

                    # Log progress every 10%
                    if total_size > 0:
                        percent = (downloaded / total_size) * 100
                        if percent - last_logged_percent >= 10:
                            self._log(f"TIGER download progress: {percent:.0f}% ({downloaded / (1024 * 1024):.1f} MB / {total_size / (1024 * 1024):.1f} MB)")
                            last_logged_percent = percent

        self._log(f"TIGER download complete: {filename} ({downloaded / (1024 * 1024):.1f} MB)")
        return destination

    def _build_url_and_filename(self, level: str, year: str, state_code: Optional[str]) -> Tuple[str, str]:
        config = self.CONFIG[level]
        if config["scope"] == "state":
            if not state_code or state_code in {"*", ""}:
                raise TigerDownloadError("A state selection is required for this TIGER download.")
            state_fragment = state_code.zfill(2)
            filename = config["pattern"].format(year=year, state=state_fragment)
        else:
            filename = config["pattern"].format(year=year, state="us")
        url = f"{self.BASE_URL.format(year=year, folder=config['folder'])}{filename}"
        return url, filename
