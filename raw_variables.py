"""
Raw variables -> indicator points, for all 101 economies.

`raw_rules.json` (version 6) holds one rule per indicator:

  * number rules: a line (or normal curve for effective tax rates) between a "zero points" and a
    "full points" value. Costs are first turned into % of income per person.
  * answer rules: the scoring table of the Methodology Handbook (2nd edition), written as a small
    tree of AND / OR / weighted parts. The data are used only to TEST these rules, not to build them.

How expert answers are scored
  even split = half; several tied answers = the median of their values;
  "50% Skip Logic" = half; not asked (skip logic) = 0.

Safety checks
  1. a rule is only used for an economy if it reproduces that economy's PUBLISHED score;
  2. follow-up questions move with their first question: if the first answer switches the
     follow-up off, the follow-up earns nothing, and a follow-up only counts if it is asked.

New points = published points + maximum x (rule with new values - rule with today's values),
kept between 0 and the economy's own maximum. With no change every score equals the published one.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

import pandas as pd

from bready_simulator import TOPIC_SHEETS, BReadyModel, Scenario

TOLERANCE = 0.02          # share of the indicator's maximum
SKIP = "Skip Logic"
_SD = 2 * 2.575835        # normal curve: the two cut-offs sit at 0.5% and 99.5%


def _clean(x) -> str:
    return re.sub(r"\s+", " ", str(x)).strip()


def _number(x) -> Optional[float]:
    """Number in an answer. '-777' = no data. '...50% Skip Logic: 30' -> 30."""
    s = _clean(x)
    m = re.search(r"Logic: ([\d.]+)$", s, re.I)
    try:
        v = float(m.group(1)) if m else float(s)
    except ValueError:
        return None
    return None if v == -777 or math.isnan(v) else v


def _skipped(x) -> bool:
    return _clean(x).lower().startswith("skip logic")


def _median(xs: List[float]) -> float:
    s, n = sorted(xs), len(xs)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def credit(answer: str, val: Dict[str, float]) -> float:
    """Points share of one answer. `val` maps every option (lower case) to 0-1."""
    a, half = _clean(answer).lower(), 1.0
    if a.startswith("even split"):
        return 0.5 * max(val.values())
    if "50% skip logic" in a:
        half = 0.5
        a = ("multiple modes: " + a.split(":", 1)[1] if a.startswith("multiple modes") else
             re.sub(r"(single mode; )?;? ?50% skip logic:?\s*", "", a).strip(" ;:."))
    if a.startswith("multiple modes"):
        rest, hit = a.split(":", 1)[1], []
        for o in sorted(val, key=len, reverse=True):
            k = o.rstrip(".")
            if k and re.search(r"(^|\W)" + re.escape(k) + r"(\W|$)", rest):
                hit.append(val[o])
                rest = rest.replace(k, " ", 1)
        return half * _median(hit) if hit else 0.0
    for k in (a, a.rstrip("."), a + "."):
        if k in val:
            return half * val[k]
    return 0.0


def _vars(n: dict) -> List[str]:
    """All variable codes in a rule tree."""
    if "v" in n:
        return [n["v"]]
    if "num" in n:
        return list(n["num"])
    if "asked" in n:
        return [n["asked"]]
    if "if" in n:
        return _vars(n["if"]) + _vars(n["then"])
    return [v for k in ("and", "or", "sum", "avg") for z in n.get(k, []) for v in _vars(z)]


class RawVariables:
    def __init__(self, model: BReadyModel, rules_path: str = "raw_rules.json"):
        if not model.maxima_path:
            raise RuntimeError("Raw variables need the per-economy maxima CSV.")
        self.model = model
        with open(rules_path, encoding="utf-8") as f:
            r = json.load(f)
        if "geography" not in r:
            raise RuntimeError("raw_rules.json is an old version. Upload the file that came with this code.")
        self.version = r["version"]
        self.income: Dict[str, float] = r["income_per_person_lcu"]
        self.geography: Dict[str, str] = r["geography"]
        self.parents: Dict[str, list] = r["parents"]         # follow-up -> [first question, answers that skip it]
        self.nvars, self.avars = r["number_vars"], r["answer_vars"]
        self.options = {v: {o.lower(): 0.0 for o in x["options"]} for v, x in self.avars.items()}
        self.rules: List[dict] = []
        cols = {(t, c.key): c for t in TOPIC_SHEETS for c in model._cols(t, "indicator")}
        for kind, group in (("number", r["number_rules"]), ("answer", r["answer_rules"])):
            for x in group:
                x["kind"], x["column"] = kind, cols[(x["topic"], x["col"])]
                if "internet" in x:
                    i = x["internet"]
                    codes = [i["connection"][0]] + [s[0] for s in i["service"]]
                elif kind == "number":
                    codes = [v for c in x["comps"] for v in c["vars"]]
                else:
                    codes = [v for n in x["nodes"] for v in _vars(n)]
                    for n in x["nodes"]:
                        self._expand(n)
                x["all_vars"] = list(dict.fromkeys(codes))
                self.rules.append(x)
        # numbers whose mere existence is scored (notice period, severance, leave): they can also be "none"
        self.can_be_absent = {n["asked"] for x in self.rules for n in x.get("nodes", []) if "asked" in n}
        self._load_answers()
        self._ok: Dict[str, List[dict]] = {}
        self._by_var: Dict[str, Dict[str, List[dict]]] = {}

    def _expand(self, n: dict) -> None:
        """Give every answer option a value (0 unless the rule says otherwise)."""
        if "v" in n:
            n["val"] = {**self.options.get(n["v"], {}), **n["val"]}
        for k in ("and", "or", "sum", "avg"):
            for z in n.get(k, []):
                self._expand(z)
        for k in ("if", "then"):
            if k in n:
                self._expand(n[k])

    def _load_answers(self) -> None:
        used = {v for x in self.rules for v in x["all_vars"]} | {"T_1_2_3", "UI_7_1_10_R2"}
        used |= {v for x in self.rules for v in x.get("zero_if", [])[:1]}
        used |= {p for p, _ in self.parents.values()}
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
            v["V_ENV"] = "No" if _skipped(v.get("T_1_2_3", SKIP)) else "Yes"

    def observed(self, var: str) -> Tuple[float, float]:
        """Lowest and highest value reported by the 101 economies."""
        xs = [x for x in (_number(v.get(var)) for v in self.values.values()) if x is not None]
        return (min(xs), max(xs)) if xs else (0.0, float("inf"))

    # ------------------------------------------------------------ rules
    def cutoffs(self, comp: dict, economy: str) -> Tuple[float, float]:
        """(zero points, full points). Trade times and costs differ for coastal / island / landlocked."""
        return tuple(comp["geo"][self.geography[economy]]) if "geo" in comp else (comp["zero"], comp["full"])

    def _number_share(self, rule: dict, vals: dict, economy: str) -> Optional[float]:
        if "internet" in rule:
            return self._internet_share(rule["internet"], vals, economy)
        if "zero_if" in rule and _clean(vals.get(rule["zero_if"][0], "")).lower() in rule["zero_if"][1]:
            return 0.0                              # no practice (e.g. fewer than 11 arbitration cases)
        total = 0.0
        for c in rule["comps"]:
            raw = [vals.get(v) for v in c["vars"]]
            xs = [_number(v) for v in raw]
            if xs[0] is None or ("mean" in c["kind"] and None in xs):
                continue                            # no practice / not asked = 0 points for this part
            x = sum(v or 0 for v in xs)
            if "mean" in c["kind"]:
                x /= len(xs)
            if c["kind"].startswith("gni"):
                x = x / self.income[economy] * 100
            z, f = self.cutoffs(c, economy)
            if c["kind"] == "cdf":
                k = (x - (z + f) / 2) / ((z - f) / _SD)
                s = round(1 - 0.5 * (1 + math.erf(k / math.sqrt(2))), 2)
            else:
                s = min(1.0, max(0.0, (x - z) / (f - z)))
            if rule.get("half") and "50% skip" in _clean(raw[0]).lower():
                s *= 0.5
            total += c["weight"] * s
        return total

    def _internet_share(self, p: dict, vals: dict, economy: str) -> Optional[float]:
        """Handbook 3.3.1: half connection cost, half monthly cost in three speed tiers."""
        def part(code, z, f):
            v = _number(vals.get(code))
            if v is None:
                return None
            s = min(1.0, max(0.0, (z - v / self.income[economy] * 100) / (z - f)))
            return s * (0.5 if "50% skip" in _clean(vals.get(code)).lower() and code == p["connection"][0] else 1)
        low, mid, high = (part(*s) for s in p["service"])
        have = [x for x in (low, mid, high) if x is not None]
        n = len(have) if high is not None else 3 if low is not None else 2
        service = sum(have) / n if have else 0.0
        if _clean(vals.get(p["billed"], "")).lower() == "no":
            return service
        con = part(*p["connection"])
        return 0.5 * (1.0 if con is None else con) + 0.5 * service

    def _node(self, n: dict, vals: dict, economy: str) -> float:
        if "v" in n:
            return credit(vals.get(n["v"], "nan"), n["val"])
        if "and" in n:
            return min(self._node(z, vals, economy) for z in n["and"])
        if "or" in n:
            return max(self._node(z, vals, economy) for z in n["or"])
        if "sum" in n:
            return sum(w * self._node(z, vals, economy) for z, w in zip(n["sum"], n["w"]))
        if "if" in n:
            return self._node(n["then"], vals, economy) if self._node(n["if"], vals, economy) > 0 else 0.0
        if "avg" in n:          # e.g. a tax that does not exist drops out of the average
            xs = [self._node(z, vals, economy) for z in n["avg"] if not _skipped(vals.get(z["v"], SKIP))]
            return sum(xs) / len(xs) if xs else 0.0
        if "asked" in n:
            a = _clean(vals.get(n["asked"], SKIP))
            return 0.0 if _skipped(a) or a in ("-777", "nan") else 1.0
        xs = [_number(vals.get(v)) for v in n["num"]]
        if None in xs:
            return n["none"]
        x, a, b = sum(xs), n["a"], n["b"]
        if n["scale"] == "gni":
            x = x / self.income[economy] * 100
        if n["op"] == "lin":
            return min(1.0, max(0.0, (x - a) / (b - a)))
        return float({"ge": x >= a, "le": x <= a, "between": b is not None and a <= x <= b}[n["op"]])

    def share(self, rule: dict, vals: dict, economy: str) -> Optional[float]:
        """Share of the indicator's maximum (0-1), or None if there is no data."""
        if rule["kind"] == "number":
            return self._number_share(rule, vals, economy)
        return min(1.0, sum(w * self._node(n, vals, economy) for n, w in zip(rule["nodes"], rule["w"])))

    def connected(self, economy: str) -> List[dict]:
        """Rules that reproduce this economy's published points."""
        if economy not in self._ok:
            m, out, idx = self.model, [], defaultdict(list)
            for r in self.rules:
                c = r["column"]
                mx = m.ceiling(economy, c.topic, c)
                if mx <= 0 or m.is_na(economy, c.topic, c):
                    continue
                s = self.share(r, self.values[economy], economy)
                pub = float(m.frames[c.topic].loc[economy, c.key])
                if s is not None and abs(s - pub / mx) <= TOLERANCE:
                    out.append(r)
                    for v in r["all_vars"]:
                        idx[v].append(r)
            self._ok[economy], self._by_var[economy] = out, idx
        return self._ok[economy]

    # ------------------------------------------------------------ what-if
    def complete(self, economy: str, changes: Dict[str, object]) -> Tuple[Dict[str, str], List[str]]:
        """Apply follow-up logic. Returns (all changes incl. automatic ones, messages)."""
        now = self.values[economy]
        changes = {k: v for k, v in changes.items()         # today's own answers are not changes
                   if _clean(v).lower() != _clean(now.get(k, "nan")).lower()}
        new = {k: _clean(v) for k, v in changes.items()}
        notes: List[str] = []
        text = lambda v: {**self.nvars, **self.avars}.get(v, {"text": v})["text"][:90]
        get = lambda v: new.get(v, now.get(v, SKIP))
        for _ in range(4):                          # chains: first question -> follow-up -> follow-up
            moved = False
            for child, (par, off) in self.parents.items():
                blocked = _clean(get(par)).lower() in off or (_skipped(get(par)) and par in self.parents)
                if not blocked:
                    continue
                if child in changes and not _skipped(changes[child]) and par not in changes:
                    good = [o for o in self.avars.get(par, {}).get("options", []) if o.lower() not in off]
                    if good:                        # the follow-up needs the first answer: change it too
                        new[par], moved = good[0], True
                        notes.append(f"Also changed: \"{text(par)}\" -> {good[0]}, because the follow-up "
                                     f"question is only asked then.")
                        continue
                if not _skipped(get(child)):
                    if child in changes or par in new:
                        new[child], moved = SKIP, True
                        notes.append(f"No longer asked: \"{text(child)}\".")
            if not moved:
                break
        for child, (par, off) in self.parents.items():
            if par in new and _clean(new[par]).lower() not in off and _clean(now.get(par, "")).lower() in off \
                    and _skipped(get(child)) and self._by_var.get(economy, {}).get(child):
                notes.append(f"Now asked, but still counted as 0 until you answer it: \"{text(child)}\" (code {child}).")
        return new, list(dict.fromkeys(notes))

    def new_points(self, economy: str, changes: Dict[str, object]) -> List[dict]:
        """Indicators affected by {variable code: new value}, with points before and after."""
        self.connected(economy)
        changes, _ = self.complete(economy, changes)
        now = self.values[economy]
        new = {**now, **changes}
        hit_rules = {id(r): r for v in changes for r in self._by_var[economy].get(v, [])}
        rows = []
        for r in sorted(hit_rules.values(), key=lambda r: (r["topic"], r["col"])):
            c = r["column"]
            mx = self.model.ceiling(economy, c.topic, c)
            pub = float(self.model.frames[c.topic].loc[economy, c.key])
            a, b = self.share(r, now, economy), self.share(r, new, economy)
            if b is None:
                continue
            pts = pub if a == b else min(mx, max(0.0, pub + mx * (b - a)))
            rows.append({"topic": c.topic, "pillar": c.pillar, "indicator": c.label,
                         "variables": [v for v in r["all_vars"] if v in changes],
                         "today": pub, "new": pts, "maximum": mx})
        return rows

    def scenario(self, economy: str, changes: Dict[str, object], name="Raw variable reform") -> Scenario:
        s = Scenario(name, economy)
        for x in self.new_points(economy, changes):
            if abs(x["new"] - x["today"]) > 1e-9:
                s.set(x["topic"], x["indicator"], x["new"])
        return s

    # ------------------------------------------------------------ lists for the app
    def _gain(self, economy: str, changes: dict) -> float:
        return sum(x["new"] - x["today"] for x in self.new_points(economy, changes))

    def limits(self, economy: str, var: str) -> List[Tuple[float, float]]:
        """(zero points at, full points at) for a number variable, one pair per rule that uses it."""
        out, inc = [], self.income[economy] / 100

        def walk(n):
            if "num" in n and var in n["num"]:
                k = inc if n["scale"] == "gni" else 1
                a, b = n["a"], n["b"]
                out.append((a, b) if n["op"] == "lin" else (None, a * k if b is None else b * k))
            for k in ("and", "or", "sum", "avg"):
                for z in n.get(k, []):
                    walk(z)
            for k in ("if", "then"):
                if k in n:
                    walk(n[k])
        for r in self._by_var[economy].get(var, []):
            if "internet" in r:
                p = r["internet"]
                out += [(s[1] * inc, s[2] * inc) for s in [p["connection"]] + p["service"] if s[0] == var]
            elif r["kind"] == "number":
                for c in r["comps"]:
                    if var in c["vars"]:
                        z, f = self.cutoffs(c, economy)
                        k = inc if c["kind"].startswith("gni") else 1
                        out.append((z * k, f * k))
            else:
                for n in r["nodes"]:
                    walk(n)
        return out

    def best_value(self, economy: str, var: str):
        """Best single new value for one variable, everything else unchanged (None if no gain)."""
        self.connected(economy)
        tries = ([x for pair in self.limits(economy, var) for x in pair if x is not None]
                 if var in self.nvars else self.avars[var]["options"])
        gain = {o: self._gain(economy, {var: o}) for o in tries}
        return max(gain, key=gain.get) if gain and max(gain.values()) > 1e-6 else None

    def _needs(self, n: dict, vals: dict, economy: str, want: str) -> List[tuple]:
        """Cheapest set of (code, answer) that brings a part of a rule to full marks."""
        if self._node(n, vals, economy) >= 1 - 1e-9:
            return []
        if "v" in n:
            return [(n["v"], max(n["val"], key=n["val"].get))]
        if "or" in n:
            ways = [self._needs(z, vals, economy, want) for z in n["or"]]
            own = [w for w in ways if want in [v for v, _ in w]]
            return min(own or ways, key=len)
        if "num" in n:
            return [(n["num"][0], n["a"] if n["op"] != "lin" else n["b"])]
        if "asked" in n:
            return [(n["asked"], None)]
        kids = n.get("and") or n.get("sum") or n.get("avg") or [n["if"], n["then"]]
        return [x for z in kids for x in self._needs(z, vals, economy, want)]

    def together_with(self, rule: dict, var: str, economy: str) -> List[tuple]:
        """Other answers that must also change before `var` earns points (handbook "AND" rules)."""
        found = []

        def walk(n):
            if var in _vars(n):
                if "and" in n or "if" in n:
                    need = self._needs(n, self.values[economy], economy, var)
                    if var in [v for v, _ in need] and all(a is not None for _, a in need):
                        found.append(need)
                for k in ("and", "or", "sum", "avg"):
                    for z in n.get(k, []):
                        walk(z)
        for n in rule.get("nodes", []):
            walk(n)
        return list(dict.fromkeys(min(found, key=len))) if found else []

    def _other_geography(self, rule: dict, var: str, economy: str) -> bool:
        """True for the coastal / island / landlocked version of a question meant for other economies."""
        if rule["topic"] != "International Trade" or rule["kind"] == "number" or not _skipped(
                self.values[economy].get(var, SKIP)):
            return False
        asked = lambda n: any(not _skipped(self.values[economy].get(v, SKIP)) for v in _vars(n))
        for n in rule["nodes"]:
            if "or" in n and any(asked(z) for z in n["or"]):
                if not any(asked(z) for z in n["or"] if var in _vars(z)):
                    return True
        return False

    def _answer_text(self, var: str, answer: str) -> str:
        return next((o for o in self.avars.get(var, {}).get("options", []) if o.lower() == str(answer)), str(answer))

    def table(self, economy: str, topic: str) -> pd.DataFrame:
        """Raw variables of one topic that can be changed for this economy."""
        rows, seen = [], set()
        for r in self.connected(economy):
            if r["topic"] != topic:
                continue
            for v in r["all_vars"]:
                if v in seen or self._other_geography(r, v, economy):
                    continue
                seen.add(v)
                number = v in self.nvars
                best = self.best_value(economy, v)
                gain = self._gain(economy, {v: best}) / 30 if best is not None else 0.0
                partners: List[str] = []
                if not number and gain <= 1e-9 and r["kind"] == "answer":
                    group = {c: self._answer_text(c, a) for c, a in self.together_with(r, v, economy)}
                    if len(group) > 1:
                        g = self._gain(economy, group) / 30
                        if g > 1e-9:
                            gain, best, partners = g, group[v], [x for x in group if x != v]
                lim = self.limits(economy, v) if number else []
                rows.append({
                    "code": v, "variable": (self.nvars if number else self.avars)[v]["text"],
                    "type": "number" if number else "answer", "pillar": r["column"].pillar,
                    "indicator": r["column"].label, "today": self.values[economy].get(v), "best": best,
                    "zero points at": lim[0][0] if lim else None,
                    "full points at": lim[0][1] if lim else None,
                    "limits": lim,
                    "overall gain": round(max(gain, 0.0), 3),
                    "source": self.nvars[v]["source"] if number else "Experts",
                    "first question": self.parents.get(v, [None])[0],
                    "together with": partners,
                })
        cols = ["code", "variable", "type", "pillar", "indicator", "today", "best", "zero points at",
                "full points at", "limits", "overall gain", "source", "first question", "together with"]
        return (pd.DataFrame(rows, columns=cols)
                .sort_values("overall gain", ascending=False, kind="stable").reset_index(drop=True))

    def coverage(self, economy: str) -> pd.DataFrame:
        """Connected indicators per topic, out of those that carry points for the economy."""
        ok = pd.Series([r["topic"] for r in self.connected(economy)]).value_counts()
        rows = []
        for t in TOPIC_SHEETS:
            n = sum(not self.model.is_na(economy, t, c) and self.model.ceiling(economy, t, c) > 0
                    for c in self.model._cols(t, "indicator"))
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
