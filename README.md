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

Verified on load: every published subcategory, category, pillar and topic score
is rebuilt from the indicators (largest difference 1e-13). The arithmetic is
exact. Equal weights across the ten topics are a choice of this tool: the World
Bank publishes no overall score per economy.

**Rank range** (header and league table): 5th-95th percentile of the rank over
5,000 random weight sets around equal weights. Show it whenever you show a rank.

## Ceilings, and why this matters

Maximum points differ by economy (missing Enterprise Survey data, no VAT,
landlocked/island trade rules). The workbook does not publish them; the 101
economy profile PDFs do. With the maxima CSV loaded:

- **ceiling** — the economy's own maximum per indicator (`model.ceiling()`).
  Printed maxima that are wrong (67 cells in 23 economies) are corrected in
  `bready_data_loader.py`.
- **not applicable** — indicators with a maximum of 0 for that economy are
  hidden from the simulator and gap report (`model.is_na()`).
- **frontier** — best value across the 101 economies, kept for reference only.
  Without the CSV the model falls back to it.

## Raw variables (rules version 6, audited 29 Dec 2026)

The "Raw variables" tab goes one step further down: the user types a real value
(days, cost, tax rate) or changes an answer, and the chain
raw variable -> indicator -> pillar -> topic -> composite is recalculated.

- **Answer rules** (753 indicators) are written from the scoring tables in the
  Methodology Handbook (2nd edition). The data only test them.
- **Number rules** (95 indicators): cut-offs are recovered from the 2025 data and
  checked against the 5th/95th percentiles the handbook prescribes. Trade time and
  cost cut-offs differ for coastal, island and landlocked economies.
- **How answers count:** even split = half, tied answers = median, "50% Skip Logic"
  = half, not asked = 0.
- **Follow-up questions** move with their first question (217 links).
- A rule is only used for an economy if it reproduces that economy's published
  score (within 2% of the indicator's maximum): 98.7-99.5% of indicators per economy.

Not connected: minimum wage level (needs GDP per capita), credit history data,
VAT refund in practice, green procurement incentives (part of the questions is not
published), market structure. Two "number of cases" indicators carry no points.

Known limits:

- Income per person (used for costs) is backed out from published cost scores, not
  taken from an official source. Replace it with World Bank figures before client use.
- 27% of the possible single-answer changes have no real economy with the same
  answers in 2025. They rest on the handbook table alone.
- In the World Bank workbook the score columns "Electronic Contracts" and
  "Electronic Signatures" (Trade) appear to be swapped. Same weight, so no effect.
- Other economies and all cut-offs stay at their 2025 values.

Check: `python raw_variables.py`

## Interpreting results

Pillar 1 (Regulatory Framework) is scored from the legal framework, so a
simulated change there is a recalculation. Pillar 2 (Public Services) needs
delivery, not just drafting. Pillar 3 (Operational Efficiency) comes from
firm surveys and administrative outcomes — treat any simulated change there
as an explicit assumption, never a prediction.

Source: B-READY 2025, World Bank Group. Data CC BY 4.0. This tool and its
composite rating are independent and not endorsed by the World Bank.
