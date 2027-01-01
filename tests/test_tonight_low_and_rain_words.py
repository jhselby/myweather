"""v0.7.257: the briefing's tonight lines use the overnight low; rain wording follows NWS cutoffs."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from weather_collector.processors.forecast_text import _build_precip_narrative

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("p,words", [(19, None), (20, "slight chance of rain"), (24, "slight chance of rain"),
                                     (25, "chance of rain"), (34, "chance of rain"), (50, "chance of rain"),
                                     (70, "chance of rain"), (71, "rain likely"), (90, "rain")])
def test_rain_words(p, words):
    got = _build_precip_narrative([p] * 12, ["Rain"] * 12, list(range(6, 18)), [48] * 12)
    assert (got.lower() if got else got) == words  # the caller sets the capitals


def _brief(derived):
    js = """
const fs = require('fs'); global.window = global; global.observedPrecipDesc = () => null;
global.document = {getElementById: () => null, addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => []};
let src = fs.readFileSync(process.argv[1], 'utf8');
src = src.replace('function generateBriefing(data) {', 'global.__gen = generateBriefing; function generateBriefing(data) {');
(0, eval)(src);
const b = global.__gen({derived: JSON.parse(process.argv[2]), current: {}, hourly: {}, daily: {}});
console.log(JSON.stringify({tonight: b.tonight, watch: b.watchRows, today: b.todayRows}));
"""
    r = subprocess.run(["node", "-e", js, str(ROOT / "js/briefing.js"), json.dumps(derived)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    b = json.loads(r.stdout)
    row = lambda rows, k: next((x["value"] for x in rows if x["label"] == k), None)
    return b["tonight"], row(b["watch"], "Frost risk"), row(b["today"], "High / Low")


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_tonight_uses_overnight_low():
    assert _brief({"today_high": 40, "today_low": 27.1, "tonight_low": 31.2}) == ("Low 31°, frost likely", "Low tonight 31°", "40° / 27°")
    # cold morning, mild night: no frost line
    assert _brief({"today_high": 45, "today_low": 28, "tonight_low": 43}) == ("Low 43°", None, "45° / 28°")
    # older data without the overnight low
    assert _brief({"today_high": 40, "today_low": 27.1})[0] == "Low 27°, frost likely"
