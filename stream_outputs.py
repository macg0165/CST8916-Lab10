"""Read the Stream Analytics job's blob outputs for the dashboard.

AI DISCLOSURE: This entire file was written with the help of an AI assistant
(Claude, by Anthropic).

The job writes two outputs to the same container:
  traffic/{date}/{time}  events per device type in fixed 10-second windows
  alerts/{date}/{time}   traffic spikes: windows whose event count crossed the threshold

The app signs in with managed identity (DefaultAzureCredential). In App Service,
give the app's identity the "Storage Blob Data Reader" role on the storage
account. Locally, `az login` with an account that has the same role.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from azure.core.exceptions import (
    AzureError,
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
)

log = logging.getLogger(__name__)

# AI-assisted code: configuration, with this lab's Azure resources as defaults.
ACCOUNT_URL = os.environ.get(
    "STORAGE_ACCOUNT_URL", "https://clickstreamoutput.blob.core.windows.net"
).strip()
CONTAINER = os.environ.get("STORAGE_CONTAINER", "clickstreamanalytics").strip()
TRAFFIC_PREFIX = os.environ.get("TRAFFIC_BLOB_PREFIX", "traffic/").strip()
ALERTS_PREFIX = os.environ.get("ALERTS_BLOB_PREFIX", "alerts/").strip()

WINDOW_SECONDS = 10        # The job's TumblingWindow(second, 10).
MAX_BLOBS = 24             # Newest blobs read per output on each refresh.
MAX_TRAFFIC_WINDOWS = 30   # Five minutes of 10-second windows.
MAX_SPIKES = 20
CACHE_SECONDS = 10         # Stream Analytics writes at most every few seconds.


# AI-assisted code: create the blob client only when first needed, so the store
# and live dashboard still work if storage is not set up yet.
_container_client = None
_client_lock = threading.Lock()


def _container():
    global _container_client
    with _client_lock:
        if _container_client is None:
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient

            service = BlobServiceClient(
                ACCOUNT_URL,
                credential=DefaultAzureCredential(exclude_interactive_browser_credential=True),
                connection_timeout=5,
                read_timeout=10,
            )
            _container_client = service.get_container_client(CONTAINER)
        return _container_client


# AI-assisted code: parse Stream Analytics JSON output. A blob can be a JSON
# array, line-separated JSON, or an array the job has not closed yet.
def parse_records(text):
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        return [row for row in (data if isinstance(data, list) else [data]) if isinstance(row, dict)]
    except json.JSONDecodeError:
        pass
    decoder, records, index = json.JSONDecoder(), [], 0
    while index < len(text):
        while index < len(text) and text[index] in "[],\r\n\t ":
            index += 1
        if index >= len(text):
            break
        try:
            row, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            break  # An incomplete final record; keep what parsed.
        if isinstance(row, dict):
            records.append(row)
    return records


def _field(row, name):
    """Case-insensitive lookup: job settings can change output column casing."""
    if name in row:
        return row[name]
    lowered = name.lower()
    return next((value for key, value in row.items() if key.lower() == lowered), None)


_FRACTION = re.compile(r"(\.\d{6})\d+")


def _parse_time(value):
    """Parse '2026-11-20T09:00:10.0000000Z' (7 fractional digits) as UTC."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(_FRACTION.sub(r"\1", value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# AI-assisted code: download the newest blobs under a prefix. Unchanged blobs
# (same ETag) are reused from memory instead of downloaded again.
_blob_cache = {}


def _read_prefix(prefix):
    container = _container()
    blobs = sorted(container.list_blobs(name_starts_with=prefix),
                   key=lambda blob: blob.last_modified, reverse=True)[:MAX_BLOBS]
    records = []
    for blob in blobs:
        cached = _blob_cache.get(blob.name)
        if not cached or cached[0] != blob.etag:
            text = container.download_blob(blob.name).readall().decode("utf-8-sig")
            cached = (blob.etag, parse_records(text))
            _blob_cache[blob.name] = cached
        records.extend(cached[1])
    current = {blob.name for blob in blobs}
    for name in [name for name in _blob_cache if name.startswith(prefix) and name not in current]:
        del _blob_cache[name]
    return records


# AI-assisted code: shape each output for the dashboard.
def summarize_traffic(records):
    """Group rows into windows: [{window_start, window_end, total, devices}], oldest first."""
    windows = {}
    for row in records:
        end, count = _parse_time(_field(row, "windowEnd")), _count(_field(row, "eventCount"))
        if end is None or count is None:
            continue
        device = str(_field(row, "device_type") or "unknown").strip().lower() or "unknown"
        # Stream Analytics can deliver a row twice; one row per window and device.
        windows.setdefault(end, {})[device] = count
    latest = sorted(windows)[-MAX_TRAFFIC_WINDOWS:]
    return [{
        "window_start": (end - timedelta(seconds=WINDOW_SECONDS)).isoformat(),
        "window_end": end.isoformat(),
        "total": sum(windows[end].values()),
        "devices": windows[end],
    } for end in latest]


def summarize_spikes(records):
    """One row per alert window: [{window_end, event_count}], newest first."""
    spikes = {}
    for row in records:
        end, count = _parse_time(_field(row, "windowEnd")), _count(_field(row, "eventCount"))
        if end is not None and count is not None:
            spikes[end] = count
    return [{"window_end": end.isoformat(), "event_count": spikes[end]}
            for end in sorted(spikes, reverse=True)[:MAX_SPIKES]]


def _error_message(error):
    if isinstance(error, ClientAuthenticationError):
        return ("Could not sign in to Azure Storage. Check the app's managed identity, "
                "or run `az login` when testing locally.")
    if isinstance(error, ResourceNotFoundError):
        return f"Container '{CONTAINER}' was not found in {ACCOUNT_URL}."
    if isinstance(error, HttpResponseError) and error.status_code == 403:
        return ("Access denied. Give the app's identity the Storage Blob Data Reader "
                "role on the storage account; role changes can take a few minutes.")
    return "Could not read the Stream Analytics output from Azure Storage."


def _load(prefix, summarize):
    try:
        return {"items": summarize(_read_prefix(prefix)), "error": None}
    except (AzureError, ValueError, ImportError) as error:
        log.error("Reading %s failed (%s)", prefix, type(error).__name__)
        return {"items": [], "error": _error_message(error)}


# AI-assisted code: cache the combined result. The dashboard polls often, but
# the blobs only change when the job writes a new window.
_cache = {"at": 0.0, "value": None}
_cache_lock = threading.Lock()


def stream_analytics_snapshot():
    with _cache_lock:
        if _cache["value"] is None or time.monotonic() - _cache["at"] >= CACHE_SECONDS:
            _cache["value"] = {
                "traffic": _load(TRAFFIC_PREFIX, summarize_traffic),
                "spikes": _load(ALERTS_PREFIX, summarize_spikes),
                "window_seconds": WINDOW_SECONDS,
                "source": f"{ACCOUNT_URL}/{CONTAINER}",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
            _cache["at"] = time.monotonic()
        return _cache["value"]
