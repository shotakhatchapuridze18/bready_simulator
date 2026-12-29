"""
Raw variables -> indicator points, for all 101 economies.

The World Bank publishes raw answers (days, costs, %, yes/no) and scores, but not the
cut-offs between them. `raw_rules.json` holds the rules recovered from the two workbooks:

  * number rules: straight line (or normal curve for effective tax rates) between a
    "zero points" and a "full points" value. Costs are first turned into % of income per person.
  * answer rules: how many points each answer is worth.

Safety: a rule is only used for an economy if it reproduces that economy's PUBLISHED score
for the indicator. Otherwise the indicator is shown as not connected.

New points = published points + (rule with new values - rule with today's values), kept
between 0 and the economy's own maximum. With no change, every score equals the published one.
"""
from __future__ import annotations

import json
import math
import re
from typing import Dict, List, Optional

import pandas as pd

from bready_simulator import TOPIC_SHEETS, BReadyModel, Scenario

TOLERANCE = 0.02          # share of the indicator's maximum
_SD = 2 * 2.575835        # normal curve: the two cut-offs sit at 0.5% and 99.5%


def _clean(x) -> str:
    return re.sub(r"\s+", " ", str(x)).strip()


def _number(x) -> Optional[float]:
    """Number in an answer. '-777' = no data. '...50% Skip Logic: 30' -> 30."""
    s = _clean(x)
    m = re.search(r"Logic: ([\d.]+)$", s)
    try:
        v = float(m.group(1)) if m else float(s)
    except ValueError:
        return None
    return None if v == -777 or math.isnan(v) else v


class RawVariables:
    def __init__(self, model: BReadyModel, rules_path: str = "raw_rules.json"):
        if not model.maxima_path:
            raise RuntimeError("Raw variables need the per-economy maxima CSV.")
        self.model = model
        with open(rules_path, encoding="utf-8") as f:
            r = json.load(f)
        self.income: Dict[str, float] = r["income_per_person_lcu"]
        self.nvars, self.avars = r["number_vars"], r["answer_vars"]
        self.rules: List[dict] = []
        cols = {(t, c.key): c for t in TOPIC_SHEETS for c in model._cols(t, "indicator")}
        for kind, group in (("number", r["number_rules"]), ("answer", r["answer_rules"])):
            for x in group:
                x["kind"], x["column"] = kind, cols[(x["topic"], x["col"])]
                x["all_vars"] = (sorted({v for c in x["comps"] for v in c["vars"]})
                                 if kind == "number" else list(x["vars"]))
                if kind == "answer" and x["type"] == "add":
                    x["lookup"] = {(v, a): p for v, a, p in x["coef"]}
                self.rules.append(x)
        self._load_answers()
        self._ok: Dict[str, List[dict]] = {}

    def _load_answers(self) -> None:
        used = {v for x in self.rules for v in x["all_vars"]} | {"T_1_2_3"}
        parts = []
        for t in TOPIC_SHEETS:
            d = self.model.answers(t)
            d = d.rename(columns=lambda c: str(c).strip())
            d = d[d["Technical Variable Name"].isin(used)]
            parts.append(pd.DataFrame({"economy": d["Economy"].astype(str).str.strip(),
                                       "var": d["Technical Variable Name"],
                                       "value": d["Economy Response"].map(_clean)}))
        a = pd.concat(parts).drop_duplicates(["economy", "var"])
        self.values = {e: dict(zip(g["var"], g["value"])) for e, g in a.groupby("economy")}
        for v in self.values.values():       # the ETS question itself is not in the workbook
            v["V_ENV"] = "No" if v.get("T_1_2_3", "Skip Logic").lower() == "skip logic" else "Yes"

    # ------------------------------------------------------------ rules
    def _number_share(self, rule: dict, vals: dict, economy: str) -> Optional[float]:
        total = 0.0
        for c in rule["comps"]:
            xs = [_number(vals.get(v)) for v in c["vars"]]
            if xs[0] is None or ("mean" in c["kind"] and None in xs):
                return None
            x = sum(v or 0 for v in xs)
            if "mean" in c["kind"]:
                x /= len(xs)
            if c["kind"].startswith("gni"):
                x = x / self.income[economy] * 100
            z, f = c["zero"], c["full"]
            if c["kind"] == "cdf":
                k = (x - (z + f) / 2) / ((z - f) / _SD)
                s = round(1 - 0.5 * (1 + math.erf(k / math.sqrt(2))), 2)
            else:
                s = min(1.0, max(0.0, (x - z) / (f - z)))
            total += c["weight"] * s
        return total

    @staticmethod
    def _answer_share(rule: dict, vals: dict) -> Optional[float]:
        a = {v: _clean(vals.get(v, "nan")).lower() for v in rule["vars"]}
        if rule["type"] == "add":
            if any((v, x) not in rule["lookup"] for v, x in a.items()):
                return None
            s = rule["b0"] + sum(rule["lookup"][(v, x)] for v, x in a.items())
        else:
            s = rule["b0"]
            for op, terms, pts in rule["feat"]:
                hit = [a[v] == x for v, x in terms]
                s += pts * (all(hit) if op == "and" else any(hit))
        return min(1.0, max(0.0, s))

    def share(self, rule: dict, vals: dict, economy: str) -> Optional[float]:
        """Share of the indicator's maximum (0-1), or None if there is no data."""
        return (self._number_share(rule, vals, economy) if rule["kind"] == "number"
                else self._answer_share(rule, vals))

    def connected(self, economy: str) -> List[dict]:
        """Rules that reproduce this economy's published points."""
        if economy not in self._ok:
            m, out = self.model, []
            for r in self.rules:
                c = r["column"]
                mx = m.ceiling(economy, c.topic, c)
                if mx <= 0 or m.is_na(economy, c.topic, c):
                    continue
                s = self.share(r, self.values[economy], economy)
                pub = float(m.frames[c.topic].loc[economy, c.key])
                if s is not None and abs(s - pub / mx) <= TOLERANCE:
                    out.append(r)
            self._ok[economy] = out
        return self._ok[economy]

    # ------------------------------------------------------------ what-if
    def new_points(self, economy: str, changes: Dict[str, object]) -> List[dict]:
        """Indicators affected by {variable code: new value}, with points before and after."""
        now = self.values[economy]
        new = {**now, **{k: str(v) for k, v in changes.items()}}
        rows = []
        for r in self.connected(economy):
            hit = [v for v in r["all_vars"] if v in changes]
            if not hit:
                continue
            c = r["column"]
            mx = self.model.ceiling(economy, c.topic, c)
            pub = float(self.model.frames[c.topic].loc[economy, c.key])
            a, b = self.share(r, now, economy), self.share(r, new, economy)
            if b is None:
                continue
            pts = pub if a == b else min(mx, max(0.0, pub + mx * (b - a)))
            rows.append({"topic": c.topic, "pillar": c.pillar, "indicator": c.label,
                         "variables": hit, "today": pub, "new": pts, "maximum": mx})
        return rows

    def scenario(self, economy: str, changes: Dict[str, object], name="Raw variable reform") -> Scenario:
        s = Scenario(name, economy)
        for x in self.new_points(economy, changes):
            if abs(x["new"] - x["today"]) > 1e-9:
                s.set(x["topic"], x["indicator"], x["new"])
        return s

    # ------------------------------------------------------------ lists for the app
    def best_value(self, economy: str, var: str):
        """Best single new value for one variable, everything else unchanged."""
        if var in self.nvars:
            for r in self.connected(economy):
                for c in r["comps"] if r["kind"] == "number" else []:
                    if var in c["vars"]:
                        f = c["full"]
                        if c["kind"].startswith("gni"):
                            f = f / 100 * self.income[economy]
                        return f
            return None
        opts = self.avars[var]["options"]
        gain = {o: sum(x["new"] - x["today"] for x in self.new_points(economy, {var: o})) for o in opts}
        return max(gain, key=gain.get) if gain and max(gain.values()) > 1e-6 else None

    def table(self, economy: str, topic: str) -> pd.DataFrame:
        """Raw variables of one topic that can be changed for this economy."""
        rows, seen = [], set()
        for r in self.connected(economy):
            if r["topic"] != topic:
                continue
            for v in r["all_vars"]:
                if v in seen:
                    continue
                seen.add(v)
                number = r["kind"] == "number"
                today = self.values[economy].get(v)
                best = self.best_value(economy, v)
                gain = (sum((x["new"] - x["today"]) / 30 for x in self.new_points(economy, {v: best}))
                        if best is not None else 0.0)
                comp = next((c for c in r["comps"] if v in c["vars"]), None) if number else None
                k = self.income[economy] / 100 if number and comp["kind"].startswith("gni") else 1
                rows.append({
                    "code": v, "variable": (self.nvars if number else self.avars)[v]["text"],
                    "type": "number" if number else "answer", "pillar": r["column"].pillar,
                    "indicator": r["column"].label, "today": today, "best": best,
                    "zero points at": comp["zero"] * k if number else None,
                    "full points at": comp["full"] * k if number else None,
                    "grouped": bool(number and len(comp["vars"]) > 1),
                    "overall gain": round(max(gain, 0.0), 3),
                    "source": self.nvars[v]["source"] if number else "Experts",
                    "check": None if number else r["check"],
                })
        cols = ["code", "variable", "type", "pillar", "indicator", "today", "best", "zero points at",
                "full points at", "grouped", "overall gain", "source", "check"]
        return (pd.DataFrame(rows, columns=cols)
                .sort_values("overall gain", ascending=False, kind="stable").reset_index(drop=True))

    def coverage(self, economy: str) -> pd.DataFrame:
        """Connected indicators per topic, out of those that apply to the economy."""
        ok = pd.Series([r["topic"] for r in self.connected(economy)]).value_counts()
        rows = []
        for t in TOPIC_SHEETS:
            n = sum(not self.model.is_na(economy, t, c) for c in self.model._cols(t, "indicator"))
            rows.append({"topic": t, "connected": int(ok.get(t, 0)), "indicators": n})
        d = pd.DataFrame(rows)
        d["share"] = d.connected / d.indicators
        return d


if __name__ == "__main__":
    m = BReadyModel("01_B-READY-2025-PILLAR-TOPIC-SCORES.xlsx", "02_B-READY-2025-EconomyAnswer.xlsx",
                    maxima_path="bready_2025_indicator_maxima.csv")
    rv = RawVariables(m)
    for e in ("Georgia", "Armenia", "Azerbaijan"):
        c = rv.coverage(e)
        r = m.simulate(rv.scenario(e, {"tax8": 15}))
        print(f"{e}: {c.connected.sum()} of {c.indicators.sum()} indicators connected. Effective profit tax "
              f"{float(rv.values[e]['tax8']):.1f}% -> 15%: {r['baseline_score']:.2f} -> {r['simulated_score']:.2f}")
