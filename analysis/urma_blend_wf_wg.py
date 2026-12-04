"""Walk-forward wg (gust) corrections scored against URMA 10 m gust, open directions only.

wg is served as raw NBM at 6-47h (v0.7.141), the known gap vs URMA gust. ECMWF has no gust archive,
so candidates use only HRRR l1 and raw NBM, fit on the prior 14 valid days (FIT_GAP_DAYS hold-back),
scored on the next day, same rows per band as served and raw NBM:
  C1  raw NBM minus its trailing mean bias
  C2  raw NBM times trailing truth/NBM ratio
  C3  HRRR/NBM weight (grid 0..1) fit on bias-removed error, bias added back from the blend
Gain vs served and vs raw NBM through analysis/ship_rule.py.

    PYTHONPATH=. .venv/bin/python -m analysis.urma_blend_wf_wg
"""
import collections
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis import terminal_blend_field_fit as tb  # noqa: E402
from analysis.ship_rule import holdout_start, FIT_GAP_DAYS, day_block_gain, record, verdict  # noqa: E402
from analysis.urma_blend_wf import LOG, WIN, MIN_N  # noqa: E402
from analysis.urma_blend_wf_ws import urma_wind, ET  # noqa: E402
from analysis._truth import wind_open  # noqa: E402

OPEN_ONLY = os.environ.get("WS_ALL_DIRS") != "1"
WGRID = np.linspace(0, 1, 11)


def load():
    U = urma_wind("GUST")
    rx = re.compile(r'"field": ?"wg"')
    out = []
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            if OPEN_ONLY and not wind_open(r):
                continue
            vt = r.get("valid_time") or ""
            ap = r.get("applied_layer")
            sv = r.get("forecast_" + ap) if ap else None
            if sv is None:
                sv = r.get("forecast")
            if sv is None or r.get("forecast_l1") is None or r.get("forecast_raw_nbm") is None or len(vt) < 13:
                continue
            k = datetime.strptime(vt[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
            if k not in U:
                continue
            lead = int(r["lead_h"])
            band = next((b for b, lo, hi in tb.BANDS if lo <= lead < hi), None)
            if band is None:
                continue
            out.append((vt[:10], band, float(sv), float(r["forecast_l1"]), float(r["forecast_raw_nbm"]), U[k]))
    return out


def run():
    data = load()
    print(f"rows {len(data):,}" + (" (open directions only)" if OPEN_ONLY else " (all directions)"))
    byband = collections.defaultdict(list)
    for r in data:
        byband[r[1]].append(r)
    for b, _, _ in tb.BANDS:
        rows = byband[b]
        days = sorted({r[0] for r in rows})
        per = collections.defaultdict(dict)
        info = []
        for D in days:
            d0 = datetime.strptime(D, "%Y-%m-%d")
            fit_days = {d for d in days if d0 - timedelta(days=WIN + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d") < d0 - timedelta(days=FIT_GAP_DAYS)}
            if len(fit_days) < WIN - 2:
                continue
            fit = np.array([r[2:] for r in rows if r[0] in fit_days])   # sv, hr, nb, truth
            test = np.array([r[2:] for r in rows if r[0] == D])
            if len(fit) < MIN_N or len(test) == 0:
                continue
            n = len(test)
            srv = float(np.abs(test[:, 0] - test[:, 3]).sum())
            nbm = float(np.abs(test[:, 2] - test[:, 3]).sum())
            bias = float((fit[:, 2] - fit[:, 3]).mean())
            c1 = float(np.abs(test[:, 2] - bias - test[:, 3]).sum())
            ratio = float(fit[:, 3].sum() / max(fit[:, 2].sum(), 1e-6))
            c2 = float(np.abs(test[:, 2] * ratio - test[:, 3]).sum())
            bh, bn = float((fit[:, 1] - fit[:, 3]).mean()), bias
            ef = np.stack([fit[:, 1] - fit[:, 3] - bh, fit[:, 2] - fit[:, 3] - bn], 1)
            w = float(WGRID[int(np.abs(ef @ np.stack([WGRID, 1 - WGRID])).sum(0).argmin())])
            blend = w * (test[:, 1] - bh) + (1 - w) * (test[:, 2] - bn)
            c3 = float(np.abs(blend - test[:, 3]).sum())
            for nm, v in (("C1 NBM-bias", c1), ("C2 NBM*ratio", c2), ("C3 HRRR/NBM+bias", c3)):
                per[nm + " vs served"][D] = (srv, v, n)
                per[nm + " vs NBM"][D] = (nbm, v, n)
            per["raw NBM vs served"][D] = (srv, nbm, n)
            info.append((bias, ratio, w))
        print(f"\n== wg {b}h vs URMA gust, walk-forward {WIN}d ==")
        if info:
            print(f"  mean NBM bias {np.mean([i[0] for i in info]):+.2f} mph, ratio {np.mean([i[1] for i in info]):.2f}, HRRR w {np.mean([i[2] for i in info]):.2f}")
        for name, pd in per.items():
            g = day_block_gain(pd, holdout_only=False)
            gh = day_block_gain({d: v for d, v in pd.items() if d >= holdout_start("wg", b, "served" in name)})
            print(f"  {name:<28} ALL     {verdict(g)}")
            print(f"  {'':<28} HOLDOUT {verdict(gh)}")
            if os.environ.get("URMA_WF_RECORD") == "1":
                record("urma_blend_wf_wg", f"wg {b}h {name} (URMA gust)", gh,
                       note="walk-forward 14d, truth=URMA GUST idw" + (", open directions only" if OPEN_ONLY else ""))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__)
    else:
        run()
