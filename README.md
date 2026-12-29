# B-READY 2025 — Custom Index & Policy Impact Simulator

Builds a single composite rating from World Bank Business Ready 2025 data
(which publishes no overall economy score) and simulates how indicator-level
reforms move that rating and an economy's implied global rank.

## Install

```bash
pip install -r requirements.txt
```

Put the two World Bank workbooks in the same folder:

- `01_B-READY-2025-PILLAR-TOPIC-SCORES.xlsx`
- `02_B-READY-2025-EconomyAnswer.xlsx`
- `bready_2025_indicator_maxima.csv` (per-economy maxima parsed from the 101 profile PDFs)
- `bready_data_loader.py` (joins the CSV to the scores workbook)
- `raw_variables.py` and `raw_rules.json` (raw answers -> indicator points, "Raw variables" tab)

## Run

```bash
python bready_simulator.py 01_B-READY-2025-PILLAR-TOPIC-SCORES.xlsx 02_B-READY-2025-EconomyAnswer.xlsx bready_2025_indicator_maxima.csv
streamlit run app.py
```

## The aggregation pipeline

The published hierarchy is strictly additive below the pillar level:

```
indicator points --sum--> subcategory --sum--> category --sum--> pillar (/100)
pillar --weighted mean--> topic
topic  --weighted mean--> composite (0-100)
```

Verified on load: reconstructing each of the 30 topic-pillars from its
indicator columns reproduces the published pillar score to ~1e-14. Because
the tree is additive, a reform simulation is exact arithmetic — not a
regression, not a forecast.

## Ceilings, and why this matters

Maximum points differ by economy (missing Enterprise Survey data, no VAT,
landlocked/island trade rules). The workbook does not publish them; the 101
economy profile PDFs do. With the maxima CSV loaded:

- **ceiling** — the economy's own maximum per indicator (`model.ceiling()`).
  If the economy already earns more than the printed maximum (8 profile
  cells), the earned value is used.
- **not applicable** — indicators with a maximum of 0 for that economy are
  hidden from the simulator and gap report (`model.is_na()`).
- **frontier** — best value across the 101 economies, kept for reference only.
  Without the CSV the model falls back to it.

## Raw variables

The "Raw variables" tab goes one step further down: the user types a real value
(days, cost, tax rate) or changes an answer, and the chain
raw variable -> indicator -> pillar -> topic -> composite is recalculated.

- The World Bank does not publish the cut-offs. `raw_rules.json` holds the ones
  recovered from the 2025 answers and scores.
- A rule is only used for an economy if it reproduces that economy's published
  score (within 2% of the indicator's maximum). About 87-90% of indicators are
  connected per economy. Most gaps are in International Trade.
- Rules marked "check it in the handbook" were found from the data and are not
  yet confirmed against the handbook text.
- Costs are scored as % of income per person. The income figures are backed out
  from the published cost scores, not taken from an official source.
- Other economies and all cut-offs stay fixed at 2025 values.

Check: `python raw_variables.py`

## Interpreting results

Pillar 1 (Regulatory Framework) is scored from the legal framework, so a
simulated change there is a recalculation. Pillar 2 (Public Services) needs
delivery, not just drafting. Pillar 3 (Operational Efficiency) comes from
firm surveys and administrative outcomes — treat any simulated change there
as an explicit assumption, never a prediction.

Source: B-READY 2025, World Bank Group. Data CC BY 4.0. This tool and its
composite rating are independent and not endorsed by the World Bank.
