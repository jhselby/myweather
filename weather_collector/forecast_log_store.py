"""forecast_log.json, parsed once per collector tick.

The log is ~350 MB of JSON (14 days of 10-min snapshots). Four steps read it each tick: cross_run_spread, the
confidence layer, the snapshot writer (which appends and re-uploads) and the pair-log joiner (which must see the new
snapshot). Each used to download and parse its own copy. Now: get() parses on first use, put() uploads and keeps the new
document, reset() drops it (collector.main calls it at the start and end of a tick so the warm process does not hold
~1.5 GB between ticks).

Readers get the shared object: they must not modify it.

A read error RAISES (only a missing blob counts as an empty log). gcs_io.load_json returns its default on any error, and
the snapshot writer would then have uploaded a one-snapshot log over 14 days of history.
"""
import json

from .gcs_io import BUCKET, get_client, upload_json

PATH = "forecast_log.json"
_doc = None


def get():
    global _doc
    if _doc is None:
        blob = get_client().bucket(BUCKET).get_blob(PATH)
        _doc = json.loads(blob.download_as_bytes()) if blob is not None else {"snapshots": []}
    return _doc


def put(doc):
    global _doc
    upload_json(doc, PATH, PATH)
    _doc = doc


def reset():
    global _doc
    _doc = None
