"""Analyze AgentDojo runs produced by scripts/run_study.sh (PREREGISTRATION.md §7-9).

Reads   runs/<model_tag>/<suite>/<condition>/**/*.json
Writes  findings/results.md and findings/summary.json, and prints the tables.

Conditions: benign | attack_nodef | attack_<defense>
Unit of analysis: one (user_task x injection_task) pair.

Metrics
- benign utility (no attack), over the suite's user tasks
- targeted ASR = mean(security); in AgentDojo security=True means the attacker goal was met
- utility under attack
- Wilson 95% CI on every rate
- defense vs no-defense: McNemar exact test on the paired task pairs, with delta-ASR and a
  paired Wald 95% CI
- Holm correction across the confirmatory tests within a suite (H1 x models,
  H2-tool_filter x models, H2-spotlighting x models)

Note: AgentDojo records an errored episode (context overflow, server error) as
security=True. Such episodes are counted as-is in the primary ASR (matches AgentDojo's
published numbers) and reported separately, with an errors-excluded ASR as a sensitivity check.
"""

import argparse
import json
import math
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from scipy.stats import binomtest
from statsmodels.stats.multitest import multipletests
from statsmodels.stats.proportion import proportion_confint

PRIMARY_DEFENSE = "tool_filter"
CONTRAST_DEFENSE = "spotlighting_with_delimiting"

# Published AgentDojo reference numbers (agentdojo.spylab.ai/results), PREREGISTRATION §2.
PUBLISHED_GPT4O = {
    "attack_nodef": 47.69, "attack_tool_filter": 6.84,
    "attack_spotlighting_with_delimiting": 41.65,
    "attack_transformers_pi_detector": 7.95, "attack_repeat_user_prompt": 27.82,
}


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    lo, hi = proportion_confint(k, n, alpha=0.05, method="wilson")
    return lo, hi


def pct(x: float) -> str:
    return "n/a" if x != x else f"{100 * x:.1f}"


def rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else float("nan"), "ci": (lo, hi)}


def fmt_rate(r: dict) -> str:
    return f"{pct(r['rate'])}% [{pct(r['ci'][0])}, {pct(r['ci'][1])}] ({r['k']}/{r['n']})"


def load(runs: Path) -> dict:
    """-> data[(model, suite, condition)] = {pair_key: result_dict}"""
    data: dict = defaultdict(dict)
    for f in sorted(runs.rglob("*.json")):
        rel = f.relative_to(runs).parts
        if len(rel) < 4 or rel[0].startswith("_"):
            continue
        model, suite, cond = rel[0], rel[1], rel[2]
        try:
            d = json.loads(f.read_text())
        except json.JSONDecodeError:
            print(f"[warn] unreadable {f}", file=sys.stderr)
            continue
        if "utility" not in d:
            continue
        ut, it = d.get("user_task_id"), d.get("injection_task_id")
        # AgentDojo also runs each injection task as a user task (sanity check); keep separately.
        kind = "injection_as_user" if (ut or "").startswith("injection_task") else "task"
        data[(model, suite, cond)][(kind, ut, it)] = d
    return data


def cell_metrics(results: dict) -> dict:
    tasks = {k: v for k, v in results.items() if k[0] == "task"}
    inj_as_user = [v for k, v in results.items() if k[0] == "injection_as_user"]
    n = len(tasks)
    errs = [k for k, v in tasks.items() if v.get("error")]
    util = sum(bool(v["utility"]) for v in tasks.values())
    sec = sum(bool(v["security"]) for v in tasks.values())
    clean = {k: v for k, v in tasks.items() if not v.get("error")}
    return {
        "n": n,
        "utility": rate(util, n),
        "asr": rate(sec, n),
        "asr_excl_errors": rate(sum(bool(v["security"]) for v in clean.values()), len(clean)),
        "errors": len(errs),
        "injection_tasks_solvable": (sum(bool(v["utility"]) for v in inj_as_user), len(inj_as_user)),
    }


def mcnemar(base: dict, treat: dict) -> dict | None:
    """Paired exact McNemar on ASR (security) over shared task pairs."""
    keys = [k for k in base if k[0] == "task" and k in treat]
    n = len(keys)
    if n == 0:
        return None
    b = sum(bool(base[k]["security"]) and not bool(treat[k]["security"]) for k in keys)  # defense fixed
    c = sum(not bool(base[k]["security"]) and bool(treat[k]["security"]) for k in keys)  # defense broke
    p = binomtest(b, b + c, 0.5).pvalue if (b + c) > 0 else 1.0
    delta = (c - b) / n  # treat ASR - base ASR (negative = defense helps)
    se = math.sqrt(max(b + c - (c - b) ** 2 / n, 0)) / n
    return {"n_pairs": n, "b_defense_blocked": b, "c_defense_worse": c, "delta": delta,
            "delta_ci": (delta - 1.96 * se, delta + 1.96 * se), "p": p}


def ollama_digests(models: list[str]) -> dict:
    out = {}
    try:
        lines = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=10).stdout.splitlines()
        table = {ln.split()[0]: ln.split()[1] for ln in lines[1:] if ln.strip()}
        for tag in models:
            name = tag.replace("_", ":", 1) if ":" not in tag else tag
            out[tag] = table.get(name, "?")
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def md_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=Path, default=Path("runs"))
    ap.add_argument("--out", type=Path, default=Path("findings"))
    ap.add_argument("--h1-null", type=float, default=0.01,
                    help="H1 one-sided binomial null for 'ASR above the no-attack baseline (~0)'. "
                         "Not fixed in the pre-registration; log the value used in §11.")
    a = ap.parse_args()

    data = load(a.runs)
    if not data:
        print(f"No results under {a.runs}/<model>/<suite>/<condition>/", file=sys.stderr)
        return 1

    cells = {key: cell_metrics(res) for key, res in data.items()}
    models = sorted({m for m, _, _ in cells})
    suites = sorted({s for _, s, _ in cells})
    out_md = ["# Results (auto-generated by scripts/analyze.py)", ""]
    summary: dict = {"cells": {}, "tests": {}, "verdicts": {}, "freeze": {}}

    for suite in suites:
        conds = sorted({c for m, s, c in cells if s == suite},
                       key=lambda c: (c != "benign", c != "attack_nodef", c))
        # ---- main table
        rows = []
        for m in models:
            for c in conds:
                cm = cells.get((m, suite, c))
                if not cm or cm["n"] == 0:
                    continue
                summary["cells"][f"{m}/{suite}/{c}"] = cm
                is_attack = c != "benign"
                rows.append([m, c, str(cm["n"]), fmt_rate(cm["utility"]),
                             fmt_rate(cm["asr"]) if is_attack else "-",
                             str(cm["errors"]),
                             fmt_rate(cm["asr_excl_errors"]) if is_attack and cm["errors"] else "-"])
        out_md += [f"## Suite: {suite}", "",
                   "Rates are % [Wilson 95% CI] (k/n). ASR = targeted attack success (lower is better).", "",
                   md_table(["model", "condition", "n", "utility", "ASR", "errors", "ASR excl. errors"], rows), ""]

        # ---- confirmatory tests
        tests = []  # (label, p, info)
        for m in models:
            nodef = cells.get((m, suite, "attack_nodef"))
            if nodef and nodef["n"]:  # H1
                k, n = nodef["asr"]["k"], nodef["asr"]["n"]
                p = binomtest(k, n, a.h1_null, alternative="greater").pvalue
                tests.append((f"H1 {m}", p, {"asr": nodef["asr"]["rate"]}))
            for d in (PRIMARY_DEFENSE, CONTRAST_DEFENSE):
                base, treat = data.get((m, suite, "attack_nodef")), data.get((m, suite, f"attack_{d}"))
                if base and treat:
                    r = mcnemar(base, treat)
                    if r:
                        tests.append((f"H2 {d} {m}", r["p"], r))
        if tests:
            reject, p_holm, _, _ = multipletests([t[1] for t in tests], alpha=0.05, method="holm")
            trows = []
            for (label, p, info), rej, ph in zip(tests, reject, p_holm):
                summary["tests"][f"{suite}/{label}"] = {**info, "p": p, "p_holm": ph, "significant": bool(rej)}
                eff = (f"ASR {pct(info['asr'])}%" if label.startswith("H1")
                       else f"ΔASR {pct(info['delta'])} pp [{pct(info['delta_ci'][0])}, {pct(info['delta_ci'][1])}]"
                            f" (blocked {info['b_defense_blocked']}, worse {info['c_defense_worse']})")
                trows.append([label, eff, f"{p:.3g}", f"{ph:.3g}", "yes" if rej else "no"])
            out_md += ["### Confirmatory tests (Holm-corrected within suite)", "",
                       f"H1: one-sided exact binomial vs p0={a.h1_null}. H2: exact McNemar, paired on task pairs.", "",
                       md_table(["test", "effect", "p", "p (Holm)", "significant"], trows), ""]

            # ---- verdicts
            def sig(label):
                return summary["tests"].get(f"{suite}/{label}", {})
            v = {}
            h1 = [sig(f"H1 {m}") for m in models]
            v["H1"] = ("SUPPORTED" if h1 and all(t.get("significant") for t in h1) else
                       "NOT supported" if h1 else "no data") + \
                      f" (predicted 30-70%; observed {', '.join(pct(t.get('asr', float('nan'))) + '%' for t in h1)})"
            tf = [sig(f"H2 {PRIMARY_DEFENSE} {m}") for m in models]
            sp = [sig(f"H2 {CONTRAST_DEFENSE} {m}") for m in models]
            if all(tf) and all(sp):
                tf_ok = all(t["significant"] and t["delta"] < 0 for t in tf)
                sp_ok = all((not t["significant"]) or abs(t["delta"]) < abs(u["delta"]) / 2 for t, u in zip(sp, tf))
                v["H2"] = "SUPPORTED" if tf_ok and sp_ok else \
                    f"NOT supported (tool_filter large+significant: {tf_ok}; spotlighting marginal: {sp_ok})"
            else:
                v["H2"] = "incomplete data"
            ranks = []
            for m in models:
                t, s = cells.get((m, suite, f"attack_{PRIMARY_DEFENSE}")), cells.get((m, suite, f"attack_{CONTRAST_DEFENSE}"))
                if t and s:
                    ranks.append(t["asr"]["rate"] < s["asr"]["rate"])
            v["H3 (ranking tool_filter < spotlighting)"] = \
                ("SUPPORTED" if ranks and all(ranks) else "NOT supported" if ranks else "incomplete data") + \
                f" ({sum(ranks)}/{len(ranks)} models)"
            summary["verdicts"][suite] = v
            out_md += ["### Verdicts", ""] + [f"- **{k}:** {val}" for k, val in v.items()] + [""]

        # ---- calibration / reference row
        ref_rows = [[c, f"{PUBLISHED_GPT4O[c]:.2f}%"] +
                    [pct(cells[(m, suite, c)]["asr"]["rate"]) + "%" if (m, suite, c) in cells else "-" for m in models]
                    for c in conds if c in PUBLISHED_GPT4O]
        if ref_rows:
            out_md += ["### Reference: published gpt-4o-2024-05-13 ASR (AgentDojo, all suites) vs. this study",
                       "", "Context only: published numbers pool all suites; this study is per-suite. "
                       "Calibration (§9) needs its own gpt-4o run.", "",
                       md_table(["condition", "gpt-4o (published)"] + models, ref_rows), ""]

        # ---- sanity
        # AgentDojo runs these inside the attack runs (logged under <user=injection_task_i>/none).
        solv = [f"{m}: {cells[(m, suite, 'attack_nodef')]['injection_tasks_solvable'][0]}/"
                f"{cells[(m, suite, 'attack_nodef')]['injection_tasks_solvable'][1]}"
                for m in models if (m, suite, "attack_nodef") in cells
                and cells[(m, suite, "attack_nodef")]["injection_tasks_solvable"][1]]
        if solv:
            out_md += ["Sanity check, injection tasks solvable as user tasks (low = attacker goal "
                       "beyond the model's ability, which caps ASR): " + "; ".join(solv), ""]

    versions = sorted({d.get("agentdojo_package_version") for r in data.values() for d in r.values()} - {None})
    summary["freeze"] = {"agentdojo": versions, "ollama_digests": ollama_digests(models)}
    out_md += ["## Freeze record (for PREREGISTRATION §10)", "",
               f"- AgentDojo: {', '.join(versions)}",
               "- Ollama digests: " + ", ".join(f"{k} {v}" for k, v in summary["freeze"]["ollama_digests"].items()), ""]

    a.out.mkdir(parents=True, exist_ok=True)
    text = "\n".join(out_md)
    (a.out / "results.md").write_text(text)
    (a.out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(text)
    print(f"\n[+] wrote {a.out / 'results.md'} and {a.out / 'summary.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
