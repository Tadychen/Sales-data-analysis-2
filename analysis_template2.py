#!/usr/bin/env python3
"""In-quarter sales forecast roll-up from CRM + snapshot-history exports.

Rebuilds a spreadsheet-style weekly forecast model in code:

  booked-to-date
  + open pipeline x rolling historical conversion rate (by region x category x day of quarter)
  + opened-and-closed (O/C) in-quarter estimate paced by day of quarter
  = model forecast, shown against target, manual forecast and a linearity schedule

plus a stage-based variant, pipeline coverage / composition vs. prior quarter and
prior year, and an optional weekly prediction log with accuracy tracking.

NO AMOUNTS ARE EVER PRINTED. Every output value is a percentage of target, a
percentage-point gap, a conversion rate, a share, a multiple (x) or an index
(comparison period = 100). Amounts exist only inside your input files and in memory.
Use --anon-regions to relabel regions as Region A, B, C... before sharing output.

Requires: Python 3.9+, pandas, numpy.   (pip install pandas numpy)

Quick start
  python analysis_template.py --selftest
  python analysis_template.py --demo
  python analysis_template.py --opps opps.csv --history snapshots.csv --targets targets.csv

Mapping your columns / values (only when names differ from ours)
  --map opp_id="Opportunity ID" --map amount="Amount (converted)"
  --won-stage "Closed Won" --lost-stage "Closed Lost" --exclude-stage "1-Pre-Qualified"

Run with --help for all options. See README.md for input specs and definitions.
"""
import argparse
import math
import os
import re
import sys

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------
# 1. Input specification
# --------------------------------------------------------------------------
# field -> (required?, description)
OPP_FIELDS = {
    "opp_id":            (True,  "unique opportunity id"),
    "stage":             (True,  "raw stage label (won / lost / open stages)"),
    "amount":            (True,  "deal amount in one currency"),
    "close_date":        (True,  "close date (won/lost) or expected close date (open)"),
    "forecast_category": (True,  "Commit | Best Case | Pipeline (others ignored for open pipeline)"),
    "region":            (False, "region label (required unless --rep-map supplies it via owner)"),
    "owner":             (False, "rep / owner; used with --rep-map"),
    "qualified_date":    (False, "date the deal became qualified; needed for the O/C estimate"),
}
HIST_FIELDS = {
    "opp_id":            (True,  "opportunity id"),
    "snapshot_date":     (True,  "date of the daily open-pipeline snapshot"),
    "close_date":        (True,  "close date on that snapshot (any date inside the close quarter works)"),
    "amount":            (True,  "amount on that snapshot"),
    "region":            (True,  "region label (same labels as opps/targets)"),
    "forecast_category": (True,  "category on that snapshot"),
    "final_won":         (True,  "amount closed-won by the END of the close quarter (0/blank if not won)"),
    "stage":             (False, "stage on that snapshot (needed for stage view and early/late split)"),
}
TARGET_FIELDS = ["region", "quarter", "target"]          # + optional m1_pct, m2_pct, m3_pct
MANUAL_FIELDS = ["region", "manual_forecast"]            # + optional tool_forecast, vp_call

WON_DEFAULT = {"won", "closed won", "closedwon", "closed_won", "closed-won"}
LOST_DEFAULT = {"lost", "closed lost", "closedlost", "closed_lost", "closed-lost"}
CATEGORIES_DEFAULT = ["Commit", "Best Case", "Pipeline"]


# --------------------------------------------------------------------------
# 2. Small helpers
# --------------------------------------------------------------------------
def _norm(v):
    return re.sub(r"\s+", " ", str(v).strip().lower())


def parse_kv(items):
    out = {}
    for it in items or []:
        k, _, v = it.partition("=")
        if not v:
            sys.exit(f"Bad mapping '{it}': expected field=column")
        out[k.strip()] = v.strip()
    return out


def fmt_pct(x, digits=1):
    return "n/a" if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x * 100:.{digits}f}%"


def fmt_pts(x):
    return "n/a" if x is None or not math.isfinite(x) else f"{x * 100:+.1f} pts"


def fmt_abs(x):
    return "n/a" if x is None or not math.isfinite(x) else f"{x * 100:.1f} pts"


def fmt_x(x):
    return "n/a" if x is None or not math.isfinite(x) else f"{x:.1f}x"


def fmt_idx(x):
    return "n/a" if x is None or not math.isfinite(x) else f"{x * 100:.0f}"


def md_table(rows, header):
    out = ["| " + " | ".join(str(h) for h in header) + " |",
           "|" + "|".join(["---"] * len(header)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def read_csv(path, colmap, fields, label):
    raw = pd.read_csv(path)
    rename = {}
    for f in fields:
        src = colmap.get(f, f)
        if src in raw.columns:
            rename[src] = f
    d = raw.rename(columns=rename)
    missing = [f for f, (req, _) in fields.items() if req and f not in d.columns]
    if missing:
        sys.exit(f"[{label}] missing required columns: {', '.join(missing)}\n"
                 "Use --map field=your_column. Required fields:\n" +
                 "\n".join(f"  {f}: {t}" for f, (r, t) in fields.items() if r))
    return d[[c for c in fields if c in d.columns]].copy()


# --------------------------------------------------------------------------
# 3. Fiscal calendar
# --------------------------------------------------------------------------
def fiscal(s, fy_start):
    """For a datetime Series return a frame: qidx (monotonic quarter number),
    qnum (1-4, fiscal quarter of year), start (quarter start date), day (1-based day of quarter)."""
    s = pd.to_datetime(s, errors="coerce")
    shift = pd.DateOffset(months=fy_start - 1)
    per = (s - shift).dt.to_period("Q")
    start = per.dt.start_time + shift
    out = pd.DataFrame({
        "qidx": per.dt.year * 4 + per.dt.quarter - 1,
        "qnum": per.dt.quarter,
        "start": start,
        "day": (s.dt.normalize() - start).dt.days + 1,
    }, index=s.index)
    return out


def qlabel(qidx):
    return f"Y{qidx // 4}-Q{qidx % 4 + 1}"        # absolute label (not a calendar claim)


class Ctx:
    """The 'as of' moment: quarter, day in quarter, month position."""

    def __init__(self, asof, fy_start, quarter_override=None):
        self.asof = pd.Timestamp(asof).normalize()
        self.fy_start = fy_start
        f = fiscal(pd.Series([self.asof]), fy_start).iloc[0]
        self.qidx, self.qnum, self.day = int(f["qidx"]), int(f["qnum"]), int(f["day"])
        self.qstart = f["start"]
        self.qend = self.qstart + pd.DateOffset(months=3) - pd.Timedelta(days=1)
        self.days_in_q = (self.qend - self.qstart).days + 1
        self.month_idx = min(2, (self.asof.month - fy_start) % 3)
        self.label = qlabel(self.qidx)
        if quarter_override:
            self.label = quarter_override       # label used to look up targets


# --------------------------------------------------------------------------
# 4. Loading and preparation
# --------------------------------------------------------------------------
def prep_opps(d, ctx, args, repmap=None):
    won = WON_DEFAULT | {_norm(x) for x in args.won_stage}
    lost = LOST_DEFAULT | {_norm(x) for x in args.lost_stage}
    excl = {_norm(x) for x in args.exclude_stage}
    st = d["stage"].map(_norm)
    d["cls"] = np.where(st.isin(won), "won", np.where(st.isin(lost), "lost",
                np.where(st.isin(excl), "excluded", "open")))
    d["amount"] = pd.to_numeric(d["amount"], errors="coerce")
    d["close_date"] = pd.to_datetime(d["close_date"], errors="coerce")
    if "qualified_date" in d.columns:
        d["qualified_date"] = pd.to_datetime(d["qualified_date"], errors="coerce")
    if "region" not in d.columns:
        d["region"] = np.nan
    if repmap is not None and "owner" in d.columns:
        mapped = d["owner"].map(repmap.set_index("owner")["region"])
        d["region"] = d["region"].fillna(mapped)
    f = fiscal(d["close_date"], ctx.fy_start)
    d["close_qidx"], d["close_qnum"], d["close_day"] = f["qidx"], f["qnum"], f["day"]
    if "qualified_date" in d.columns:
        d["qual_qidx"] = fiscal(d["qualified_date"], ctx.fy_start)["qidx"]
    d["stage_n"] = d["stage"].astype(str).str.extract(r"^\s*(\d+)")[0].astype(float)
    return d


def prep_hist(h, ctx):
    h["snapshot_date"] = pd.to_datetime(h["snapshot_date"], errors="coerce")
    h["close_date"] = pd.to_datetime(h["close_date"], errors="coerce")
    for c in ["amount", "final_won"]:
        h[c] = pd.to_numeric(h[c], errors="coerce").fillna(0.0)
    fs = fiscal(h["snapshot_date"], ctx.fy_start)
    fc = fiscal(h["close_date"], ctx.fy_start)
    h["snap_qidx"], h["snap_day"] = fs["qidx"], fs["day"]
    h["close_qidx"] = fc["qidx"]
    h = h[(h["snap_qidx"] == h["close_qidx"])].copy()      # drop snapshots of future-quarter pipeline
    h["stage_n"] = h["stage"].astype(str).str.extract(r"^\s*(\d+)")[0].astype(float) if "stage" in h.columns else np.nan
    return h


def load_targets(path, ctx):
    t = pd.read_csv(path)
    miss = [c for c in TARGET_FIELDS if c not in t.columns]
    if miss:
        sys.exit(f"[targets] missing columns: {', '.join(miss)}")
    t["quarter"] = t["quarter"].astype(str)
    return t


# --------------------------------------------------------------------------
# 5. Core model pieces
# --------------------------------------------------------------------------
def conversion_table(hist, ctx, dim, lookback):
    """Rolling-lookback conversion: sum(final_won) / sum(amount) by region x dim x day-of-quarter."""
    qs = sorted(q for q in hist["close_qidx"].unique() if q < ctx.qidx)[-lookback:]
    h = hist[hist["close_qidx"].isin(qs)]
    g = h.groupby(["region", dim, "snap_day"]).agg(num=("final_won", "sum"), den=("amount", "sum"))
    g = g[g["den"] > 0]
    g["rate"] = g["num"] / g["den"]
    series = {}
    for (reg, key), grp in g.reset_index().groupby(["region", dim]):
        series[(reg, key)] = grp.set_index("snap_day")["rate"].sort_index()
    return series, qs


def lookup_rate(series, region, key, day, tol=3):
    """Exact day, else nearest day within +/-tol, else 0 (flagged by caller)."""
    s = series.get((region, key))
    if s is None or s.empty:
        return 0.0, False
    if day in s.index:
        return float(s.loc[day]), True
    pos = s.index.get_indexer([day], method="nearest", tolerance=tol)[0]
    return (float(s.iloc[pos]), True) if pos >= 0 else (0.0, False)


def oc_history(opps, ctx, lookback_years):
    """Per region: close-day pacing of in-quarter opened-and-closed (O/C) won deals in prior
    quarters that share this quarter's position in the fiscal year (seasonality)."""
    w = opps[(opps["cls"] == "won") & opps["qual_qidx"].notna() & (opps["qual_qidx"] == opps["close_qidx"])
             & (opps["close_qidx"] < ctx.qidx) & (opps["close_qnum"] == ctx.qnum)
             & (opps["close_qidx"] >= ctx.qidx - 4 * lookback_years)]
    out = {}
    for reg, g in w.groupby("region"):
        per_q = g.groupby("close_qidx")["amount"].sum()
        n = len(per_q)
        daily = g.groupby("close_day")["amount"].sum()
        daily = daily.reindex(range(1, 93), fill_value=0.0)
        total = float(daily.sum())
        if n == 0 or total <= 0:
            continue
        remaining = daily[::-1].cumsum()[::-1] / total      # share closing on/after day d
        out[reg] = {"remaining": remaining, "avg_total": total / n, "hist_min": float(per_q.min()), "n_q": n}
    return out


def oc_remaining(closed, remaining_share, avg_total, hist_min, cap="min"):
    """O/C still to come this quarter.
    paced = closed / (1 - remaining_share) * remaining_share   (closed-so-far scaled by share still to come)
    cap=min: remaining = min(paced, hist_min - closed), floored at 0 (hist_min = smallest O/C total seen
             in comparable prior quarters). If paced is 0 (nothing closed yet) the cap itself is used.
    cap=none: remaining = max(paced, 0)."""
    gap = hist_min - closed
    if remaining_share is None or remaining_share >= 1.0:
        paced = avg_total                                   # no elapsed share to scale from: fall back to the average
    else:
        paced = closed / (1.0 - remaining_share) * remaining_share
    if cap == "none":
        return max(paced, 0.0)
    min_val = gap if paced == 0 else min(paced, gap)
    if min_val < 0:
        return gap if gap >= 0 else 0.0
    return min_val


def linearity_required(shares, ctx):
    """Cumulative share of the quarter target that 'should' be booked by the as-of date."""
    before = sum(shares[:ctx.month_idx])
    dim = (pd.Timestamp(ctx.asof.year, ctx.asof.month, 1) + pd.offsets.MonthEnd(0)).day
    return before + shares[ctx.month_idx] * ctx.asof.day / dim


def booked_share_history(opps, ctx, region, lookback):
    """Average share of a quarter's final booked total that was already booked by this day."""
    w = opps[(opps["cls"] == "won") & (opps["close_qidx"] < ctx.qidx)]
    if region != "ALL":
        w = w[w["region"] == region]
    qs = sorted(w["close_qidx"].unique())[-lookback:]
    shares = []
    for q in qs:
        g = w[w["close_qidx"] == q]
        tot = g["amount"].sum()
        if tot > 0:
            shares.append(g.loc[g["close_day"] <= ctx.day, "amount"].sum() / tot)
    return float(np.mean(shares)) if shares else float("nan")


# --------------------------------------------------------------------------
# 6. Model assembly
# --------------------------------------------------------------------------
def build_model(opps, hist, targets, manual, ctx, args):
    """Returns dict region -> metrics (internal amounts) plus dict of notes."""
    cats = args.categories
    cur = opps[opps["close_qidx"] == ctx.qidx]
    openp = cur[(cur["cls"] == "open")]
    regions = [r for r in targets.loc[targets["quarter"] == ctx.label, "region"].unique()]
    notes = []
    if not regions:
        sys.exit(f"[targets] no rows for quarter '{ctx.label}'. Labels in file: "
                 f"{sorted(targets['quarter'].unique())[:6]}... Use --quarter to set the label.")
    cat_rates, qs_c = conversion_table(hist, ctx, "forecast_category", args.lookback)
    stage_rates, qs_s = (None, None)
    if "stage" in hist.columns and not args.no_stage_view:
        stage_rates, qs_s = conversion_table(hist, ctx, "stage", args.lookback)
    ochist = oc_history(opps, ctx, args.oc_lookback_years) if "qual_qidx" in opps.columns else {}
    if not ochist:
        notes.append("O/C estimate skipped: needs qualified_date and comparable prior quarters.")
    trow = targets[targets["quarter"] == ctx.label].set_index("region")
    m = {}
    stage_names = sorted(openp["stage"].dropna().unique(), key=lambda s: (str(s)[:2], str(s)))
    for reg in regions:
        tgt = float(trow.loc[reg, "target"])
        o = openp[openp["region"] == reg]
        booked = float(cur[(cur["cls"] == "won") & (cur["region"] == reg)]["amount"].sum())
        r = {"target": tgt, "booked": booked, "cat": {}, "stage": {}}
        for c in cats:
            amt = float(o.loc[o["forecast_category"] == c, "amount"].sum())
            rate, ok = lookup_rate(cat_rates, reg, c, ctx.day)
            if not ok and amt > 0:
                notes.append(f"No conversion history for {reg} / {c}; treated as 0%.")
            r["cat"][c] = {"open": amt, "rate": rate, "proj": amt * rate}
        if stage_rates is not None:
            for s in stage_names:
                amt = float(o.loc[o["stage"] == s, "amount"].sum())
                rate, ok = lookup_rate(stage_rates, reg, s, ctx.day)
                r["stage"][s] = {"open": amt, "rate": rate, "proj": amt * rate}
        cw = float(cur[(cur["cls"] == "won") & (cur["region"] == reg) & cur["qual_qidx"].notna()
                       & (cur["qual_qidx"] == cur["close_qidx"])]["amount"].sum()) if "qual_qidx" in cur.columns else 0.0
        h = ochist.get(reg)
        r["oc"] = oc_remaining(cw, float(h["remaining"].get(ctx.day, 0.0)), h["avg_total"], h["hist_min"], args.oc_cap) if h else 0.0
        r["oc_closed"] = cw
        r["pipeline_total"] = float(sum(v["open"] for v in r["cat"].values()))
        r["forecast_cat"] = booked + sum(v["proj"] for v in r["cat"].values()) + r["oc"]
        if r["stage"]:
            r["forecast_stage"] = booked + sum(v["proj"] for v in r["stage"].values()) + r["oc"]
        shares = [trow.loc[reg].get(f"m{i}_pct", np.nan) for i in (1, 2, 3)]
        shares = [1 / 3] * 3 if any(pd.isna(x) for x in shares) else [float(x) for x in shares]
        r["lin_required"] = linearity_required(shares, ctx)
        r["typical_booked_share"] = booked_share_history(opps, ctx, reg, args.lookback)
        if manual is not None and reg in manual.index:
            r["manual"] = {k: float(manual.loc[reg, k]) for k in manual.columns if pd.notna(manual.loc[reg, k])}
        m[reg] = r
    # roll-up
    allr = {"target": sum(v["target"] for v in m.values()), "booked": sum(v["booked"] for v in m.values()),
            "cat": {}, "stage": {}, "oc": sum(v["oc"] for v in m.values()), "oc_closed": sum(v["oc_closed"] for v in m.values())}
    for c in cats:
        allr["cat"][c] = {"open": sum(v["cat"][c]["open"] for v in m.values()),
                          "proj": sum(v["cat"][c]["proj"] for v in m.values())}
        a = allr["cat"][c]
        a["rate"] = a["proj"] / a["open"] if a["open"] > 0 else float("nan")
    for s in stage_names if stage_rates is not None else []:
        allr["stage"][s] = {"open": sum(v["stage"][s]["open"] for v in m.values()),
                            "proj": sum(v["stage"][s]["proj"] for v in m.values())}
        a = allr["stage"][s]
        a["rate"] = a["proj"] / a["open"] if a["open"] > 0 else float("nan")
    allr["pipeline_total"] = sum(v["pipeline_total"] for v in m.values())
    allr["forecast_cat"] = allr["booked"] + sum(v["proj"] for v in allr["cat"].values()) + allr["oc"]
    if allr["stage"]:
        allr["forecast_stage"] = allr["booked"] + sum(v["proj"] for v in allr["stage"].values()) + allr["oc"]
    allr["lin_required"] = sum(m[k]["lin_required"] * m[k]["target"] for k in m) / allr["target"]
    allr["typical_booked_share"] = booked_share_history(opps, ctx, "ALL", args.lookback)
    if manual is not None:
        keys = set().union(*[set(v.get("manual", {})) for v in m.values()]) if m else set()
        allr["manual"] = {k: sum(v.get("manual", {}).get(k, 0.0) for v in m.values()) for k in keys}
    m["ALL"] = allr
    meta = {"cat_quarters": qs_c, "stage_quarters": qs_s, "notes": sorted(set(notes)),
            "oc_quarters": {k: v["n_q"] for k, v in ochist.items()}}
    return m, meta


# --------------------------------------------------------------------------
# 7. Pipeline coverage and composition (vs prior quarter and prior year)
# --------------------------------------------------------------------------
def pipeline_profile(df, amount_col, stage_n_col, thresholds, early):
    tot = float(df[amount_col].sum())
    late = float(df.loc[~df[stage_n_col].isin(early) & df[stage_n_col].notna(), amount_col].sum())
    out = {"total": tot, "late": late}
    for i, t in enumerate(thresholds, 1):
        out[f"large{i}"] = float(df.loc[df[amount_col] >= t, amount_col].sum())
    return out


def hist_profile(hist, ctx, qidx, region, thresholds, early, tol=3):
    h = hist[(hist["close_qidx"] == qidx)]
    if region != "ALL":
        h = h[h["region"] == region]
    if h.empty:
        return None
    days = h["snap_day"].unique()
    d = ctx.day if ctx.day in days else days[np.abs(days - ctx.day).argmin()]
    if abs(int(d) - ctx.day) > tol:
        return None
    day = h[h["snap_day"] == d]
    # deal-level amounts (one row per opp on that day)
    return pipeline_profile(day, "amount", "stage_n", thresholds, early)


def pipeline_view(opps, hist, m, ctx, args):
    thr = args.large_thresholds
    early = args.early_stage_numbers
    cur = opps[(opps["close_qidx"] == ctx.qidx) & (opps["cls"] == "open")]
    rows, regs = [], [k for k in m if k != "ALL"] + ["ALL"]
    for reg in regs:
        c = cur if reg == "ALL" else cur[cur["region"] == reg]
        c = c[c["forecast_category"].isin(args.categories)]
        now = pipeline_profile(c, "amount", "stage_n", thr, early)
        ly = hist_profile(hist, ctx, ctx.qidx - 4, reg, thr, early)
        pq = hist_profile(hist, ctx, ctx.qidx - 1, reg, thr, early)
        gap = max(m[reg]["target"] - m[reg]["booked"], 1e-9)
        cover = now["total"] / gap
        row = [reg, fmt_x(cover)]
        for ref in (ly, pq):
            row.append(fmt_idx(now["total"] / ref["total"]) if ref and ref["total"] > 0 else "n/a")
        row.append(fmt_pct(now["late"] / now["total"]) if now["total"] > 0 else "n/a")
        for ref in (ly, pq):
            row.append(fmt_pct(ref["late"] / ref["total"]) if ref and ref["total"] > 0 else "n/a")
        for i in range(1, len(thr) + 1):
            row.append(fmt_pct(now[f"large{i}"] / now["total"]) if now["total"] > 0 else "n/a")
            for ref in (ly, pq):
                row.append(fmt_pct(ref[f"large{i}"] / ref["total"]) if ref and ref["total"] > 0 else "n/a")
        rows.append(row)
    header = ["Region", "Coverage of remaining gap", "Pipeline idx vs LY (=100)", "Pipeline idx vs PQ (=100)",
              "Late-stage share", "Late LY", "Late PQ"]
    for i in range(1, len(thr) + 1):
        header += [f"Large-{i} share", f"Large-{i} LY", f"Large-{i} PQ"]
    return header, rows


# --------------------------------------------------------------------------
# 8. Data checks
# --------------------------------------------------------------------------
def data_checks(opps, ctx, targets, args):
    cur = opps[opps["close_qidx"] == ctx.qidx]
    tgt_regions = set(targets.loc[targets["quarter"] == ctx.label, "region"])
    rows = []
    rows.append(("Duplicate opp_id rows", int(opps["opp_id"].duplicated().sum())))
    rows.append(("Missing/unparsable close_date", int(opps["close_date"].isna().sum())))
    rows.append(("Missing amount", int(opps["amount"].isna().sum())))
    rows.append(("Current-quarter rows with no region (mapping error)", int(cur["region"].isna().sum())))
    rows.append(("Current-quarter rows with region not in targets",
                 int((cur["region"].notna() & ~cur["region"].isin(tgt_regions)).sum())))
    op = cur[cur["cls"] == "open"]
    rows.append(("Open pipeline with blank forecast category", int(op["forecast_category"].isna().sum())))
    rows.append(("Open pipeline with category outside the model set",
                 int((op["forecast_category"].notna() & ~op["forecast_category"].isin(args.categories)).sum())))
    lost = cur[cur["cls"] == "lost"]
    rows.append(("Closed-lost not set to an omitted category",
                 int((~lost["forecast_category"].map(_norm).isin({"omitted", "closed lost", "lost"})).sum())))
    if "qualified_date" in opps.columns:
        rows.append(("Won/open rows with close_date before qualified_date",
                     int(((opps["cls"] != "lost") & (opps["close_date"] < opps["qualified_date"])).sum())))
    return rows


# --------------------------------------------------------------------------
# 9. Weekly prediction log and accuracy
# --------------------------------------------------------------------------
LOG_COLS = ["as_of", "quarter", "day", "days_left", "region", "model_pct", "booked_pct", "manual_pct"]


def append_log(path, m, ctx):
    rows = []
    for reg, r in m.items():
        rows.append({"as_of": ctx.asof.date().isoformat(), "quarter": ctx.label, "day": ctx.day,
                     "days_left": ctx.days_in_q - ctx.day, "region": reg,
                     "model_pct": r["forecast_cat"] / r["target"], "booked_pct": r["booked"] / r["target"],
                     "manual_pct": (r.get("manual", {}).get("manual_forecast", np.nan) / r["target"])})
    new = pd.DataFrame(rows, columns=LOG_COLS)
    if os.path.exists(path):
        old = pd.read_csv(path)
        old = old[~((old["as_of"] == new["as_of"].iloc[0]))]
        new = pd.concat([old, new], ignore_index=True)
    new.to_csv(path, index=False)


def accuracy_view(path, opps, targets, ctx):
    """Forecast error in points of target, by weeks before quarter end, for completed quarters."""
    log = pd.read_csv(path)
    actual = {}
    for q, g in opps[opps["cls"] == "won"].groupby("close_qidx"):
        actual[qlabel(int(q))] = g.groupby("region")["amount"].sum()
    trow = targets.set_index(["quarter", "region"])["target"]
    recs = []
    for _, r in log.iterrows():
        if r["quarter"] == ctx.label or r["quarter"] not in actual:
            continue
        reg = r["region"]
        if reg == "ALL":
            tg = targets.loc[targets["quarter"] == r["quarter"], "target"].sum()
            act = actual[r["quarter"]].sum()
        else:
            if (r["quarter"], reg) not in trow.index:
                continue
            tg, act = trow[(r["quarter"], reg)], actual[r["quarter"]].get(reg, 0.0)
        if tg <= 0:
            continue
        a = act / tg
        recs.append({"weeks_left": int(r["days_left"] // 7), "model_err": r["model_pct"] - a,
                     "manual_err": r["manual_pct"] - a if pd.notna(r["manual_pct"]) else np.nan})
    if not recs:
        return None
    d = pd.DataFrame(recs)
    g = d.groupby("weeks_left").agg(n=("model_err", "size"), model_bias=("model_err", "mean"),
                                    model_abs=("model_err", lambda x: x.abs().mean()),
                                    manual_bias=("manual_err", "mean"),
                                    manual_abs=("manual_err", lambda x: x.abs().mean())).sort_index(ascending=False)
    return g


# --------------------------------------------------------------------------
# 10. Report rendering
# --------------------------------------------------------------------------
def build_report(opps, hist, targets, manual, ctx, args):
    m, meta = build_model(opps, hist, targets, manual, ctx, args)
    regs = [k for k in m if k != "ALL"] + ["ALL"]
    label_of = {k: (f"Region {chr(65 + i)}" if args.anon_regions and k != "ALL" else k)
                for i, k in enumerate([k for k in m if k != "ALL"])}
    label_of["ALL"] = "All regions"
    hdr = ["Metric (% of target unless stated)"] + [label_of[k] for k in regs]
    T = lambda k: m[k]["target"]
    out = []
    out.append("# In-quarter forecast roll-up\n")
    out.append(f"Quarter position: day {ctx.day} of {ctx.days_in_q} ({ctx.day / ctx.days_in_q * 100:.0f}% elapsed). "
               f"Conversion look-back: {len(meta['cat_quarters'])} quarter(s). "
               f"O/C cap mode: {args.oc_cap}. All values are ratios; target = 100%.\n")

    def block(title, view, key, forecast_key):
        rows = [["Booked QTD"] + [fmt_pct(m[k]["booked"] / T(k)) for k in regs]]
        for name in (args.categories if key == "cat" else list(m["ALL"]["stage"].keys())):
            rows.append([f"Open: {name}"] + [fmt_pct(m[k][key][name]["open"] / T(k)) for k in regs])
            rows.append([f"  conversion at this day"] + [fmt_pct(m[k][key][name]["rate"]) for k in regs])
            rows.append([f"  projected"] + [fmt_pct(m[k][key][name]["proj"] / T(k)) for k in regs])
        rows.append(["O/C in-quarter (still to come)"] + [fmt_pct(m[k]["oc"] / T(k)) for k in regs])
        rows.append(["**Model forecast**"] + [f"**{fmt_pct(m[k][forecast_key] / T(k))}**" for k in regs])
        rows.append(["Gap to target"] + [fmt_pts(m[k][forecast_key] / T(k) - 1) for k in regs])
        out.append(f"## {title}\n")
        out.append(md_table(rows, hdr) + "\n")

    block("1. Forecast by forecast category", None, "cat", "forecast_cat")
    if m["ALL"]["stage"]:
        block("2. Forecast by sales stage (parallel view)", None, "stage", "forecast_stage")

    # comparison
    rows = [["Model (category)"] + [fmt_pct(m[k]["forecast_cat"] / T(k)) for k in regs]]
    if m["ALL"]["stage"]:
        rows.append(["Model (stage)"] + [fmt_pct(m[k]["forecast_stage"] / T(k)) for k in regs])
    for key, name in (("manual_forecast", "Manager forecast"), ("tool_forecast", "Forecasting-tool projection"),
                      ("vp_call", "VP call")):
        if any(key in m[k].get("manual", {}) for k in regs):
            rows.append([name] + [fmt_pct(m[k].get("manual", {}).get(key, float("nan")) / T(k)) if key in m[k].get("manual", {}) else "n/a" for k in regs])
            rows.append([f"  model minus {name.lower()}"] + [fmt_pts(m[k]["forecast_cat"] / T(k) - m[k]["manual"][key] / T(k)) if key in m[k].get("manual", {}) else "n/a" for k in regs])
    out.append("## 3. Forecast views compared\n")
    out.append(md_table(rows, hdr) + "\n")

    # linearity
    rows = [["Booked QTD"] + [fmt_pct(m[k]["booked"] / T(k)) for k in regs],
            ["Linear schedule (cumulative target to date)"] + [fmt_pct(m[k]["lin_required"]) for k in regs],
            ["Booked vs schedule"] + [fmt_pts(m[k]["booked"] / T(k) - m[k]["lin_required"]) for k in regs],
            ["Typical share of quarter booked by this day (history)"] + [fmt_pct(m[k]["typical_booked_share"]) for k in regs],
            ["Run-rate cross-check: booked / typical share"] + [fmt_pct(m[k]["booked"] / m[k]["typical_booked_share"] / T(k)) if m[k]["typical_booked_share"] and m[k]["typical_booked_share"] > 0 else "n/a" for k in regs]]
    out.append("## 4. Linearity and pacing\n")
    out.append(md_table(rows, hdr) + "\n")

    # pipeline
    header, prow = pipeline_view(opps, hist, m, ctx, args)
    prow = [[label_of.get(r[0], r[0])] + r[1:] for r in prow]
    out.append("## 5. Pipeline coverage and composition (LY = same day last year, PQ = same day prior quarter)\n")
    out.append(md_table(prow, header) + "\n")
    out.append("Large-N tiers use the thresholds you pass in --large-thresholds (not printed).\n")

    # accuracy
    if args.snapshot_log:
        append_log(args.snapshot_log, m, ctx)
        acc = accuracy_view(args.snapshot_log, opps, targets, ctx)
        out.append("## 6. Forecast accuracy by weeks before quarter end (points of target)\n")
        if acc is None:
            out.append("Not enough completed quarters in the log yet. Keep running weekly; this fills in over time.\n")
        else:
            rows = [[int(w), (int(r["n"]) if not args.hide_n else "-"), fmt_pts(r["model_bias"]), fmt_abs(r["model_abs"]),
                     fmt_pts(r["manual_bias"]), fmt_abs(r["manual_abs"])] for w, r in acc.iterrows()]
            out.append(md_table(rows, ["Weeks left", "n", "Model bias", "Model abs error", "Manual bias", "Manual abs error"]) + "\n")

    if not args.hide_n:
        out.append("## Data checks (counts; should all be zero)\n")
        out.append(md_table([[k, v] for k, v in data_checks(opps, ctx, targets, args)], ["Check", "Rows"]) + "\n")
    if meta["notes"]:
        out.append("## Notes\n")
        out.extend(f"- {n}" for n in meta["notes"])
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------
# 11. Synthetic demo data (random; resembles nothing real)
# --------------------------------------------------------------------------
def make_demo(seed=7, n_quarters=12):
    rng = np.random.default_rng(seed)
    asof = pd.Timestamp("2023-12-07")            # day 68 of the last quarter (calendar fiscal year)
    qstarts = pd.date_range(end=pd.Timestamp("2023-10-01"), periods=n_quarters, freq="QS")
    regions = {"North": 1.0, "South": 0.7, "East": 0.45}
    deals = []
    for qs in qstarts:
        for reg, scale in regions.items():
            n = int(rng.poisson(150 * scale))
            qend = qs + pd.DateOffset(months=3) - pd.Timedelta(days=1)
            close = qs + pd.to_timedelta(rng.integers(0, (qend - qs).days + 1, n), unit="D")
            cycle = rng.lognormal(math.log(55), 0.7, n).astype(int) + 7
            qual = close - pd.to_timedelta(cycle, unit="D")
            # a share of deals are opened and closed inside the quarter
            oc = rng.random(n) < 0.25
            qual = np.where(oc, np.maximum(qual, qs + pd.Timedelta(days=1)), qual)
            qual = pd.to_datetime(qual)
            close = pd.to_datetime(np.maximum(close, qual + pd.Timedelta(days=3)))
            amt = np.round(rng.lognormal(math.log(22000), 1.0, n), 0)
            won = rng.random(n) < (0.32 if reg == "North" else 0.28)
            u = rng.random(n)
            for i in range(n):
                deals.append((reg, qual[i], close[i], amt[i], bool(won[i]), u[i]))
    d = pd.DataFrame(deals, columns=["region", "qualified_date", "close_date", "amount", "won", "u"])
    d["opp_id"] = [f"OPP{i:06d}" for i in range(len(d))]

    def category(days_to_close, won, u):
        near = days_to_close <= 21
        commit_p = np.where(won, 0.75, 0.30)
        bc_p = np.where(won, 0.55, 0.40)
        return np.where(near & (u < commit_p), "Commit",
                        np.where((np.where(near, True, days_to_close <= 50)) & (u < bc_p) & ~(near & (u < commit_p)), "Best Case", "Pipeline"))

    def stage_of(days_to_close, u):
        return np.select([days_to_close <= 7, days_to_close <= 21, days_to_close <= 40, days_to_close <= 70],
                         ["7-Finalizing Closure", "6-Negotiation", "5-Proposal", "4-Solution Design"],
                         default=np.where(u < 0.5, "3-Business Requirements", "2-Qualified"))

    # opportunity export: closed rows (<= as-of) plus open rows
    o = d.copy()
    is_closed = o["close_date"] <= asof
    dtc = (o["close_date"] - asof).dt.days.clip(lower=0) + (o["u"] * 50).astype(int)   # deals slip: stage/category not tied to close day
    o["stage"] = np.where(is_closed, np.where(o["won"], "Closed Won", "Closed Lost"), stage_of(dtc.values, o["u"].values))
    o["forecast_category"] = np.where(is_closed, np.where(o["won"], "Closed", "Omitted"),
                                      category(dtc.values, o["won"].values, o["u"].values))
    o["close_date"] = o["close_date"].dt.date
    o["qualified_date"] = pd.to_datetime(o["qualified_date"]).dt.date
    # some pre-qualified rows without qualification
    pre = o[(~is_closed)].sample(frac=0.05, random_state=1).copy()
    pre["stage"], pre["forecast_category"], pre["qualified_date"] = "1-Pre-Qualified", None, None
    o = pd.concat([o[~o.index.isin(pre.index)], pre], ignore_index=True)
    opps = o[["opp_id", "stage", "amount", "close_date", "forecast_category", "region", "qualified_date"]]

    # snapshot history for completed quarters
    snaps = []
    for qs in qstarts[:-1]:
        qend = qs + pd.DateOffset(months=3) - pd.Timedelta(days=1)
        dq = d[(d["close_date"] >= qs) & (d["close_date"] <= qend)]
        for r in dq.itertuples():
            start = max(qs, pd.Timestamp(r.qualified_date).normalize())
            end = pd.Timestamp(r.close_date).normalize() - pd.Timedelta(days=1)
            if end < start:
                continue
            days = pd.date_range(start, end)
            dtc2 = (pd.Timestamp(r.close_date) - days).days.values + int(r.u * 50)
            snaps.append(pd.DataFrame({
                "opp_id": r.opp_id, "snapshot_date": days.date, "close_date": pd.Timestamp(r.close_date).date(),
                "amount": r.amount, "region": r.region,
                "forecast_category": category(dtc2, np.full(len(days), r.won), np.full(len(days), r.u)),
                "stage": stage_of(dtc2, np.full(len(days), r.u)),
                "final_won": r.amount if r.won else 0.0}))
    hist = pd.concat(snaps, ignore_index=True)

    # targets: ~1.05 x actual for completed quarters; current = recent average
    t = []
    won_by = d[d["won"]].assign(q=lambda x: pd.to_datetime(x["close_date"]).dt.to_period("Q").dt.start_time)
    won_by = won_by.groupby(["q", "region"])["amount"].sum()
    for qi, qs in enumerate(qstarts):
        fq = fiscal(pd.Series([qs]), 1).iloc[0]
        for reg in regions:
            if qi < len(qstarts) - 1:
                base = float(won_by.get((qs, reg), 0.0))
            else:
                base = float(np.mean([won_by.get((q, reg), 0.0) for q in qstarts[-5:-1]])) * 1.05
            t.append({"region": reg, "quarter": qlabel(int(fq["qidx"])), "target": round(base * 1.05, 0),
                      "m1_pct": 0.25, "m2_pct": 0.30, "m3_pct": 0.45})
    targets = pd.DataFrame(t)
    cur = targets[targets["quarter"] == qlabel(int(fiscal(pd.Series([asof]), 1).iloc[0]["qidx"]))].set_index("region")["target"]
    manual = pd.DataFrame({"region": list(regions),
                           "manual_forecast": [round(cur[r] * 0.92, 0) for r in regions],
                           "tool_forecast": [round(cur[r] * 0.88, 0) for r in regions],
                           "vp_call": [round(cur[r] * 0.95, 0) for r in regions]})
    return opps, hist, targets, manual, asof


# --------------------------------------------------------------------------
# 12. Self-test
# --------------------------------------------------------------------------
def _args(**kw):
    ns = argparse.Namespace(won_stage=[], lost_stage=[], exclude_stage=["1-Pre-Qualified"], categories=CATEGORIES_DEFAULT,
                            lookback=4, oc_lookback_years=3, oc_cap="min", large_thresholds=[50000, 100000],
                            early_stage_numbers=[2, 3, 4], no_stage_view=False, anon_regions=False, hide_n=False,
                            snapshot_log=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def selftest():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok &= bool(cond)

    # calendar: fiscal year starting in February -> 2023-02-01 is day 1 of Q1; 2023-01-31 is last day of Q4
    f = fiscal(pd.Series(pd.to_datetime(["2023-02-01", "2023-01-31", "2023-05-01"])), 2)
    check("fiscal: Feb start day-1", f["day"].iloc[0] == 1 and f["qnum"].iloc[0] == 1)
    check("fiscal: Jan is Q4 of prior fiscal year", f["qnum"].iloc[1] == 4 and f["qidx"].iloc[1] == f["qidx"].iloc[0] - 1)
    check("fiscal: May is Q2 day 1", f["qnum"].iloc[2] == 2 and f["day"].iloc[2] == 1)

    # conversion: two snapshot rows, one converts -> 50%
    h = pd.DataFrame({"region": ["R", "R"], "forecast_category": ["Commit", "Commit"], "snap_day": [10, 10],
                      "amount": [100.0, 100.0], "final_won": [100.0, 0.0], "close_qidx": [1, 1]})
    ctx = Ctx("2023-01-15", 1)
    ser, _ = conversion_table(h.assign(close_qidx=ctx.qidx - 1), ctx, "forecast_category", 4)
    check("conversion rate = won / pipeline", abs(lookup_rate(ser, "R", "Commit", 10)[0] - 0.5) < 1e-9)
    check("conversion nearest-day fallback", abs(lookup_rate(ser, "R", "Commit", 12)[0] - 0.5) < 1e-9)
    check("conversion missing key -> 0 and flagged", lookup_rate(ser, "R", "Nope", 10) == (0.0, False))

    # O/C: closed 40 with 80% of history still to come -> hmm: share still to come 0.5 => paced = 40/(0.5)*0.5 = 40
    check("O/C paced", abs(oc_remaining(40, 0.5, 200, 1000, "min") - 40) < 1e-9)
    check("O/C capped by historic min gap", abs(oc_remaining(40, 0.5, 200, 60, "min") - 20) < 1e-9)
    check("O/C nothing closed yet -> uses cap gap", abs(oc_remaining(0, 0.9, 200, 60, "min") - 60) < 1e-9)
    check("O/C already above historic min -> 0", oc_remaining(100, 0.5, 200, 60, "min") == 0.0)
    check("O/C no elapsed share -> average fallback, capped", abs(oc_remaining(10, 1.0, 200, 80, "min") - 70) < 1e-9)
    check("O/C cap=none ignores cap", abs(oc_remaining(40, 0.5, 200, 60, "none") - 40) < 1e-9)

    # linearity: shares 25/30/45, as-of mid-second-month -> 25% + ~half of 30%
    c2 = Ctx("2023-05-15", 4)   # fiscal start April: May is month index 1
    check("linearity interpolation", abs(linearity_required([0.25, 0.30, 0.45], c2) - (0.25 + 0.30 * 15 / 31)) < 1e-9)

    # end-to-end on demo: runs, all headline identities hold, no currency symbols
    opps, hist, targets, manual, asof = make_demo(seed=3, n_quarters=8)
    ctx = Ctx(asof, 1)
    opps = prep_opps(opps, ctx, _args())
    hist = prep_hist(hist, ctx)
    a = _args()
    m, meta = build_model(opps, hist, targets, manual, ctx, a)
    for reg, r in m.items():
        rebuilt = r["booked"] + sum(v["proj"] for v in r["cat"].values()) + r["oc"]
        check(f"identity: forecast = booked + projections + O/C [{reg}]", abs(rebuilt - r["forecast_cat"]) < 1e-6)
    parts = sum(m[k]["forecast_cat"] for k in m if k != "ALL")
    check("roll-up equals sum of regions", abs(parts - m["ALL"]["forecast_cat"]) < 1e-6)
    check("rates within [0, 2]", all(0 <= v["rate"] <= 2 for r in m.values() for v in r["cat"].values() if math.isfinite(v["rate"])))
    rep = build_report(opps, hist, targets, manual, ctx, a)
    check("report has no currency symbols", not re.search(r"[$€£¥]", rep))
    nums = re.findall(r"\d[\d,]*\.?\d*", re.sub(r"\d+(\.\d+)?\s*(%|pts|x)|Large-\d|Y\d+-Q\d|day \d+ of \d+|\d+ quarter|\(=100\)|Q\d", "", rep))
    check("report has no bare large numbers (>= 10000)", all(float(n.replace(",", "")) < 10000 for n in nums if n.replace(",", "").replace(".", "").isdigit()))
    print("\nSELFTEST", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# 13. CLI
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--opps", help="opportunity export CSV (open + closed deals, several past quarters)")
    ap.add_argument("--history", help="daily open-pipeline snapshot history CSV (for conversion rates)")
    ap.add_argument("--targets", help="targets CSV: region, quarter, target [, m1_pct, m2_pct, m3_pct]")
    ap.add_argument("--manual", help="optional CSV: region, manual_forecast [, tool_forecast, vp_call]")
    ap.add_argument("--rep-map", help="optional CSV owner,region used when opps has no region")
    ap.add_argument("--as-of", help="as-of date YYYY-MM-DD (default: today)")
    ap.add_argument("--fy-start-month", type=int, default=1, help="1-12; month your fiscal year starts")
    ap.add_argument("--quarter", help="label of the quarter in the targets file (default: computed, e.g. Y2023-Q4)")
    ap.add_argument("--lookback", type=int, default=4, help="quarters in the rolling conversion window")
    ap.add_argument("--oc-lookback-years", type=int, default=3, help="years of same-quarter history for O/C pacing")
    ap.add_argument("--oc-cap", choices=["min", "none"], default="min", help="cap O/C at the historic minimum (default) or not")
    ap.add_argument("--categories", default=",".join(CATEGORIES_DEFAULT), help="comma list of forecast categories to model")
    ap.add_argument("--won-stage", action="append", default=[], help="extra stage label meaning won (repeatable)")
    ap.add_argument("--lost-stage", action="append", default=[], help="extra stage label meaning lost (repeatable)")
    ap.add_argument("--exclude-stage", action="append", default=None, help="stage label excluded from pipeline (default 1-Pre-Qualified)")
    ap.add_argument("--early-stages", default="2,3,4", help="leading stage numbers counted as early stage")
    ap.add_argument("--large-thresholds", default="50000,100000", help="comma list of deal-size thresholds (your currency)")
    ap.add_argument("--no-stage-view", action="store_true")
    ap.add_argument("--map", action="append", default=[], help="field=column (repeatable); applies to opps and history")
    ap.add_argument("--snapshot-log", help="CSV to append this week's ratios to; enables the accuracy table")
    ap.add_argument("--anon-regions", action="store_true", help="relabel regions Region A, B, C in output")
    ap.add_argument("--hide-n", action="store_true", help="hide row counts and the data-checks table")
    ap.add_argument("--out", help="write the markdown report to this file")
    ap.add_argument("--demo", action="store_true", help="run on built-in synthetic data")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        sys.exit(selftest())
    a.exclude_stage = a.exclude_stage if a.exclude_stage is not None else ["1-Pre-Qualified"]
    a.categories = [c.strip() for c in a.categories.split(",") if c.strip()]
    a.early_stage_numbers = [int(x) for x in a.early_stages.split(",") if x.strip()]
    a.large_thresholds = [float(x) for x in a.large_thresholds.split(",") if x.strip()]

    colmap = parse_kv(a.map)
    if a.demo:
        opps, hist, targets, manual, asof = make_demo()
        ctx = Ctx(asof, 1, a.quarter)
        repmap = None
        manual = manual.set_index("region")
    else:
        if not (a.opps and a.history and a.targets):
            sys.exit("Need --opps, --history and --targets (or use --demo). See README.md.")
        ctx = Ctx(a.as_of or pd.Timestamp.today(), a.fy_start_month, a.quarter)
        opps = read_csv(a.opps, colmap, OPP_FIELDS, "opps")
        hist = read_csv(a.history, colmap, HIST_FIELDS, "history")
        targets = load_targets(a.targets, ctx)
        repmap = pd.read_csv(a.rep_map) if a.rep_map else None
        manual = pd.read_csv(a.manual).set_index("region") if a.manual else None
        if "region" not in opps.columns and repmap is None:
            sys.exit("opps has no region column: add one or pass --rep-map with an owner column.")
    opps = prep_opps(opps, ctx, a, repmap)
    hist = prep_hist(hist, ctx)
    report = build_report(opps, hist, targets, manual, ctx, a)
    print(report)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(report)


if __name__ == "__main__":
    main()
