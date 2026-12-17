[README2.md](https://github.com/user-attachments/files/36477143/README2.md)
# Sales-data-analysis-2
# In-Quarter Forecast Roll-Up: a rerunnable template

A small, dependency-light tool that rebuilds a weekly **in-quarter sales forecast** from three exports (CRM opportunities, a daily pipeline-snapshot history, and targets). It replaces a fragile spreadsheet of `SUMIFS` / `INDEX-MATCH` formulas with documented, testable code, so any team can rerun it on its own data every week.

```
playbook/analysis_template.py    the whole tool (pandas + numpy only)
README.md                        this guide
```

## Why the output is safe to share

The script **never prints an amount**. Every number it prints is a percentage of target, a percentage-point gap, a conversion rate, a share, a multiple (`x`) or an index (comparison period = 100). Amounts exist only in your input files and in memory. Add `--anon-regions` to relabel regions as Region A, B, C and `--hide-n` to hide row counts. This repository contains no data and no results.

Your input files will contain real deals, rep names and targets. Keep them out of version control (add `*.csv` to `.gitignore`).

## What it produces

| # | Section | What it answers |
|---|---|---|
| 1 | Forecast by forecast category | Booked + (open Commit / Best Case / Pipeline x historical conversion) + O/C = model forecast, as % of target |
| 2 | Forecast by sales stage | The same roll-up using stage instead of category, as a cross-check |
| 3 | Views compared | Model vs manager forecast, forecasting-tool projection and leadership call, in points of target |
| 4 | Linearity and pacing | Booked vs a month-by-month target schedule, and vs the typical share booked by this day in past quarters |
| 5 | Pipeline coverage and composition | Coverage of the remaining gap; pipeline index, late-stage share and large-deal share vs the same day last year and prior quarter |
| 6 | Accuracy (optional) | Forecast error by weeks-before-quarter-end, built from a weekly log |
| - | Data checks | Mapping errors, missing categories, lost deals not omitted, duplicates |

## Quick start

```bash
pip install pandas numpy
python playbook/analysis_template.py --selftest     # unit checks, should end SELFTEST PASSED
python playbook/analysis_template.py --demo         # runs on random built-in data
```

## Run it on your own data (weekly routine)

1. **Export opportunities** (open and closed deals, covering several past quarters plus the current one). Required columns: `opp_id, stage, amount, close_date, forecast_category`, plus `region` (or `owner` with a rep map). Add `qualified_date` to enable the opened-and-closed estimate. Details in [Input files](#input-files).
2. **Export the snapshot history** (one row per open opportunity per daily snapshot, with its eventual outcome). Use the SQL pattern below. Keep at least `--lookback` (default 4) completed quarters.
3. **Prepare targets**: one row per region and quarter, as `region, quarter, target`, with optional `m1_pct, m2_pct, m3_pct`.
4. **Optional files**: a manual / tool / leadership forecast file, and a rep-to-region map.
5. **Map your names** if your column or stage names differ: `--map amount="Amount (converted)"`, `--won-stage "Closed Won"`, `--lost-stage "Closed Lost"`, `--exclude-stage "1-Pre-Qualified"`.
6. **Run it**:
   ```bash
   python playbook/analysis_template.py \
     --opps opps.csv --history snapshots.csv --targets targets.csv \
     --manual manual.csv --as-of 2025-11-14 --fy-start-month 1 \
     --snapshot-log forecast_log.csv --out forecast.md
   ```
7. **Read the data checks first.** Every row should be zero. Fix mapping errors and blank categories at the source, then rerun.
8. **Sanity-check section 1 against section 2 and section 4.** The category and stage views should land within a few points of each other, and the run-rate cross-check in section 4 should be in the same neighbourhood. A big disagreement means a data problem, not a forecast.
9. **Keep the log.** `--snapshot-log` appends this week's ratios (percentages only). After a few quarters the accuracy table tells you how far to trust each view at each point in the quarter.

## Input files

### Opportunities (`--opps`)

| Field | Required | Meaning |
|---|---|---|
| `opp_id` | yes | unique id |
| `stage` | yes | raw stage label. Stages named won / lost (see `--won-stage`, `--lost-stage`) are closed; stages in `--exclude-stage` (default `1-Pre-Qualified`) are left out of pipeline; everything else is open pipeline |
| `amount` | yes | deal amount, one currency |
| `close_date` | yes | actual close date (closed) or expected close date (open) |
| `forecast_category` | yes | Commit, Best Case, Pipeline (others are ignored; closed-lost should be Omitted) |
| `region` | yes* | region label. *Not needed if `owner` and `--rep-map` provide it |
| `owner` | no | rep, used with `--rep-map` |
| `qualified_date` | no | date the deal became qualified. Without it the O/C estimate is skipped |

Stage labels that begin with a number (`4-Solution Design`) enable the early/late split and sorted stage view. Early stages default to numbers 2,3,4 (`--early-stages`).

### Snapshot history (`--history`)

One row per open opportunity per daily snapshot.

| Field | Required | Meaning |
|---|---|---|
| `opp_id` | yes | opportunity id |
| `snapshot_date` | yes | date of the snapshot |
| `close_date` | yes | close date on that snapshot (any date inside the quarter it was forecast to close) |
| `amount` | yes | amount on that snapshot |
| `region` | yes | same labels as opps and targets |
| `forecast_category` | yes | category on that snapshot |
| `final_won` | yes | amount closed-won by the **end of that close quarter**; 0 or blank if the deal did not close-won in it |
| `stage` | no | stage on that snapshot; needed for the stage view and early/late split |

Rows whose snapshot falls in a different quarter than the close date (pipeline for future quarters) are dropped automatically.

### Targets (`--targets`)

`region, quarter, target [, m1_pct, m2_pct, m3_pct]`. The `quarter` label must match the label the script computes (shown in an error if not; override with `--quarter`). It is `Y<year>-Q<n>` where year is the year in which the fiscal quarter starts after shifting for `--fy-start-month`. `m1_pct`..`m3_pct` are the monthly shares of the quarter target and should sum to 1; the default is equal thirds.

### Optional files

- `--manual`: `region, manual_forecast [, tool_forecast, vp_call]`, amounts in the same currency.
- `--rep-map`: `owner, region`. Reps missing from it are counted as mapping errors.

### Snapshot SQL pattern

Adapt table and column names to your warehouse. The aim is one row per open opportunity per daily snapshot, joined to what finally happened.

```sql
WITH quarter_end_won AS (
  SELECT opportunity_id,
         <quarter key of close_date>     AS close_quarter_key,
         SUM(amount)                     AS final_won
  FROM   <closed_won_table>              -- won deals, final amount at end of quarter
  GROUP  BY 1, 2
)
SELECT s.opportunity_id, s.snapshot_date, s.close_date, s.amount,
       s.region, s.forecast_category, s.stage,
       COALESCE(w.final_won, 0)          AS final_won
FROM   <daily_open_pipeline_snapshot> s
LEFT JOIN quarter_end_won w
       ON  w.opportunity_id   = s.opportunity_id
       AND w.close_quarter_key = <quarter key of s.close_date>
WHERE  s.snapshot_date >= <start of oldest quarter in the look-back>
  AND  s.stage NOT IN (<pre-qualified stage>, <lost stage>)
  AND  <quarter key of s.snapshot_date> = <quarter key of s.close_date>;
```

If your snapshot job only started recently, fewer history quarters means noisier conversion rates; the report says how many quarters it used.

## How the forecast is built (definitions)

Everything is computed per region, then rolled up by summing regions. `day` is the day of the fiscal quarter at the as-of date.

1. **Booked QTD** = sum of won amounts with close date in the current quarter.
2. **Open pipeline by category** = sum of open (not won, lost or excluded) amounts closing this quarter, by forecast category.
3. **Conversion rate** (rolling look-back) = `sum(final_won) / sum(amount)` over snapshot rows from the last `--lookback` completed quarters, for the same region, category and day of quarter. If the exact day is missing, the nearest day within three days is used; otherwise 0 and a note is printed. Rates can exceed 100% because the final amount can grow after the snapshot.
4. **Projection** = open amount x conversion rate, summed over categories. Booked + projections is the "booked plus pipeline" forecast.
5. **Opened-and-closed (O/C) in-quarter**, the part of the quarter's bookings from deals not yet in pipeline. A deal counts as O/C when it was qualified in the same quarter it closed. For comparable prior quarters (same position in the fiscal year, `--oc-lookback-years` back):
   - `remaining_share(day)` = share of historical O/C bookings that closed on or after this day.
   - `paced = closed_so_far / (1 - remaining_share) x remaining_share` (closed so far, scaled up by the share still to come). If no share has elapsed yet, the historical average total is used.
   - **Cap** (`--oc-cap min`, default): `remaining = min(paced, historic_min - closed_so_far)`, floored at zero, where `historic_min` is the smallest O/C total seen in comparable prior quarters. If nothing has closed yet the cap itself is used. `--oc-cap none` removes the cap.
6. **Model forecast** = booked + projections + O/C. **% to target** = forecast / target. **Gap** = forecast % minus 100%.
7. **Linearity**: required share by date = shares of finished months + current month's share x (day of month / days in month). Compared with booked % of target.
8. **Run-rate cross-check** = booked / typical share of the quarter's bookings already closed by this day (average over the look-back).
9. **Coverage** = open pipeline (modelled categories) / remaining gap to target (target minus booked). **Pipeline index** = this quarter's open pipeline / the same-day pipeline of the comparison quarter x 100. **Large-N share** = share of pipeline in deals at or above the Nth threshold from `--large-thresholds`.

The cap in step 5 is deliberately conservative: it assumes this quarter's O/C total will not exceed the worst comparable quarter. Check this assumption for your business, since it suppresses upside in a growing team. Use `--oc-cap none` to see the uncapped number.

## Validation checklist

Run through this before trusting a new setup:

- [ ] `--selftest` ends with `SELFTEST PASSED`.
- [ ] Data checks are all zero (or each non-zero line is explained).
- [ ] The quarter label printed in the targets error matches your targets file.
- [ ] Booked QTD equals the number your finance or CRM dashboard shows, as % of target.
- [ ] For one region, recompute one conversion rate by hand from the snapshot CSV (filter by region, category, day; sum `final_won` / sum `amount`).
- [ ] Recompute one O/C figure by hand with the formula in step 5.
- [ ] Compare the model with your existing spreadsheet for the same as-of date. Small differences are expected (nearest-day rate fallback, floating-point); large ones need explaining.
- [ ] Section 1 (category) and section 2 (stage) agree within a few points.

## Known limitations

- Conversion by category depends on how consistently reps update the category. Garbage in, garbage out; the data checks catch only blanks.
- One look-back window applies to every region; small regions have noisy rates. Consider combining small regions or a longer look-back (`--lookback 6`).
- The O/C estimate assumes seasonality repeats by position in the fiscal year and needs at least one comparable prior quarter per region.
- Snapshot history with gaps (missed days) lowers precision. The tool tolerates three missing days.
- Currency: one currency throughout. Convert before exporting.
- Deal-size thresholds are in your currency and your units. Pick them relative to your own median won deal.
- Accuracy tracking needs completed quarters in the log, so it fills in slowly.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `missing required columns` | column names differ: use `--map field=your_column` |
| `no rows for quarter` | quarter label in targets differs from the computed one: use `--quarter` or check `--fy-start-month` |
| Forecast far too low | won stages not recognised (add `--won-stage`), or categories spelled differently (`--categories`) |
| Conversion rates 0% | history `close_date` or `snapshot_date` unparsable, or `final_won` blank everywhere |
| O/C is zero | no `qualified_date`, or no comparable prior quarters, or the cap is already reached |
| Region missing from output | region not in the targets file for that quarter |

## Extending

- Add a dimension (segment, product) by adding it to the grouping keys in `conversion_table` and `build_model`.
- Add a metric by writing a function that takes the prepared frames and returns rows for `md_table`.
- Keep the rule: **print ratios only**. `--selftest` fails if a currency symbol or a large bare number appears in the report.
