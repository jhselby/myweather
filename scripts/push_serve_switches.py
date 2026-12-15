"""Publish weather_collector/data/urma_blend_serve.json (the serve switches + pp_cal table) to
gs://myweather-data/runtime_tables/urma_blend_serve.json, where the collector re-reads it every 10 min.

The repo file stays the source of truth: edit it, run `make push-serve-switches`, commit. A kill switch takes effect on the
next tick without a collector deploy. The digest flags any difference between the two copies.

    PYTHONPATH=. .venv/bin/python scripts/push_serve_switches.py
"""
import json
import sys

from weather_collector.gcs_io import BUCKET, get_client
from weather_collector.processors import urma_blend_shadow as u


def main():
    doc = json.loads(u.SERVE_PATH.read_text())
    reason = u._valid_serve(doc)
    if reason:
        sys.exit(f"refusing to publish: {reason}")
    blob = get_client().bucket(BUCKET).blob("runtime_tables/" + u.SERVE_TABLE)
    blob.cache_control = "no-cache, max-age=0"
    blob.upload_from_string(json.dumps(doc, indent=1), content_type="application/json")
    on = sorted(k for k, v in doc.items() if k.startswith("serve") and v is True)
    off = sorted(k for k, v in doc.items() if k.startswith("serve") and v is not True)
    print(f"published runtime_tables/{u.SERVE_TABLE} (generation {blob.generation}): {len(on)} on, off: {off or 'none'}")


if __name__ == "__main__":
    main()
