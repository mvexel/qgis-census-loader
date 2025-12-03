"""Census API client used by the plugin."""

from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import requests

BASE_URL = "https://api.census.gov/data"


class CensusApiError(Exception):
    """Raised when the Census API returns an error."""


def _records_from_rows(rows: Sequence[Sequence[str]]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Convert a rows-based response into records."""
    if not rows:
        return [], []
    header = rows[0]
    records = [dict(zip(header, row)) for row in rows[1:]]
    return list(header), records


class CensusApiClient:
    """Lightweight helper wrapper around the Census developer API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        timeout: int = 30,
        max_retries: int = 3,
        log_callback: Optional[Callable[[str], None]] = None,
    ):
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.log_callback = log_callback
        self._session = requests.Session()

    def update_api_key(self, api_key: Optional[str]) -> None:
        """Update the API key without rebuilding the client."""
        self.api_key = api_key

    # ------------------------------------------------------------------ #
    # Helpers
    def _clean_dataset(self, dataset: str) -> str:
        dataset = (dataset or "").strip()
        return dataset.strip("/")

    def _build_path(self, year: str, dataset: str, suffix: Optional[str] = None) -> str:
        dataset = self._clean_dataset(dataset)
        components = [str(year).strip(), dataset]
        if suffix:
            components.append(suffix.strip("/"))
        return "/".join(components)

    def _request(self, path: str, params: Optional[Dict[str, str]] = None) -> Dict:
        url = f"{BASE_URL}/{path}"
        query = dict(params or {})
        if self.api_key:
            query.setdefault("key", self.api_key)

        last_exception = None
        for attempt in range(self.max_retries):
            try:
                response = self._session.get(url, params=query, timeout=self.timeout)
                response.raise_for_status()

                # Success - parse response
                try:
                    payload = response.json()
                except ValueError as exc:  # pragma: no cover - invalid API response
                    raise CensusApiError("Invalid JSON response from the Census API") from exc

                # Check for API errors in the response
                if isinstance(payload, dict) and "error" in payload:
                    error = payload["error"]
                    if isinstance(error, dict):
                        message = error.get("message") or error.get("description") or str(error)
                    else:
                        message = str(error)
                    raise CensusApiError(message)

                return payload

            except requests.exceptions.ConnectionError as exc:
                # Connection errors are retryable (ECONNRESET, network issues, etc.)
                last_exception = exc
                if attempt < self.max_retries - 1:
                    wait_time = 2 ** attempt  # Exponential backoff: 1s, 2s, 4s
                    if self.log_callback:
                        self.log_callback(
                            f"Connection error (attempt {attempt + 1}/{self.max_retries}): {exc}. "
                            f"Retrying in {wait_time}s..."
                        )
                    time.sleep(wait_time)
                    continue
                else:
                    raise CensusApiError(f"Connection failed after {self.max_retries} attempts: {exc}") from exc

            except requests.exceptions.Timeout as exc:
                # Timeouts are retryable
                last_exception = exc
                if attempt < self.max_retries - 1:
                    wait_time = 2 ** attempt
                    if self.log_callback:
                        self.log_callback(
                            f"Request timeout (attempt {attempt + 1}/{self.max_retries}). "
                            f"Retrying in {wait_time}s..."
                        )
                    time.sleep(wait_time)
                    continue
                else:
                    raise CensusApiError(f"Request timed out after {self.max_retries} attempts") from exc

            except requests.exceptions.HTTPError as exc:
                # HTTP errors (4xx, 5xx)
                # 5xx errors are retryable, 4xx are not
                if exc.response is not None and 500 <= exc.response.status_code < 600:
                    last_exception = exc
                    if attempt < self.max_retries - 1:
                        wait_time = 2 ** attempt
                        if self.log_callback:
                            self.log_callback(
                                f"Server error {exc.response.status_code} (attempt {attempt + 1}/{self.max_retries}). "
                                f"Retrying in {wait_time}s..."
                            )
                        time.sleep(wait_time)
                        continue
                    else:
                        raise CensusApiError(f"Server error after {self.max_retries} attempts: {exc}") from exc
                else:
                    # 4xx errors are not retryable (client errors)
                    raise CensusApiError(f"Request failed: {exc}") from exc

            except requests.RequestException as exc:
                # Other request exceptions - not retryable
                raise CensusApiError(str(exc)) from exc

        # Should never reach here, but just in case
        if last_exception:
            raise CensusApiError(f"Request failed after {self.max_retries} attempts") from last_exception
        raise CensusApiError("Request failed for unknown reason")

    # ------------------------------------------------------------------ #
    # Metadata
    def fetch_groups(self, year: str, dataset: str) -> List[Dict[str, str]]:
        """Return the available table groups for a dataset."""
        path = self._build_path(year, dataset, "groups.json")
        payload = self._request(path)
        groups = payload.get("groups", [])
        cleaned = []
        for group in groups:
            cleaned.append(
                {
                    "name": group.get("name"),
                    "description": group.get("description")
                    or group.get("title")
                    or group.get("name"),
                }
            )
        return sorted(cleaned, key=lambda item: item.get("name") or "")

    def fetch_group_variables(self, year: str, dataset: str, group_name: str) -> List[Dict[str, str]]:
        """Return metadata for the variables inside a table group."""
        path = self._build_path(year, dataset, f"groups/{group_name}.json")
        payload = self._request(path)
        variables = payload.get("variables", {})
        cleaned = []
        for var_name, descriptor in variables.items():
            if not var_name.startswith(group_name):
                continue
            cleaned.append(
                {
                    "name": var_name,
                    "label": descriptor.get("label", ""),
                    "concept": descriptor.get("concept", ""),
                    "predicateType": descriptor.get("predicateType", ""),
                }
            )
        cleaned.sort(key=lambda item: item["name"])
        return cleaned

    # ------------------------------------------------------------------ #
    # Geography helpers
    def fetch_geographies(
        self,
        year: str,
        dataset: str,
        level: str,
        state: Optional[str] = None,
        county: Optional[str] = None,
        tract: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Fetch identifiers and names for a geography level."""
        level = (level or "").lower()
        params: Dict[str, str] = {"get": "NAME"}
        if level == "state":
            params["for"] = "state:*"
        elif level == "county":
            if not state:
                raise CensusApiError("A state must be selected before listing counties.")
            params["for"] = "county:*"
            params["in"] = f"state:{state}"
        elif level == "tract":
            if not state or not county:
                raise CensusApiError("State and county are required before listing tracts.")
            params["for"] = "tract:*"
            params["in"] = f"state:{state}+county:{county}"
        elif level in {"block group", "block_group", "blockgroup"}:
            if not state or not county or not tract:
                raise CensusApiError("State, county, and tract are required before listing block groups.")
            params["for"] = "block group:*"
            params["in"] = f"state:{state}+county:{county}+tract:{tract}"
        else:
            raise CensusApiError(f"Unsupported geography level: {level}")
        path = self._build_path(year, dataset)
        raw_rows = self._request(path, params=params)
        _, records = _records_from_rows(raw_rows)
        results = []
        for record in records:
            name = record.get("NAME", "").strip()
            if level == "state":
                code = record.get("state")
            elif level == "county":
                code = record.get("county")
            elif level == "tract":
                code = record.get("tract")
            else:
                code = record.get("block group")
            results.append({"code": code, "name": name})
        return results

    # ------------------------------------------------------------------ #
    # Data fetch
    def fetch_data(
        self,
        year: str,
        dataset: str,
        variables: Sequence[str],
        predicates: Dict[str, str],
        extra_params: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[str], List[Dict[str, str]]]:
        """Download ACS data and return headers + row dictionaries."""
        params: Dict[str, str] = {}
        columns = ["NAME"] + list(variables)
        params["get"] = ",".join(columns)
        params.update(predicates)
        if extra_params:
            params.update(extra_params)
        path = self._build_path(year, dataset)
        rows = self._request(path, params=params)
        return _records_from_rows(rows)
