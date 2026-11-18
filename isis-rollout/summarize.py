#!/usr/bin/env python3
"""Print a markdown summary table of every rollout step in data/.

Times are relative to the start of the config push (t=0). Convergence comes
from the 5 s poll: "+N" is the start time of the first poll (begun after the
push finished) that found every polled router complete. A poll takes 0.3-5 s
to cover its routers, and the previous poll found them incomplete, so the
fabric converged somewhere between the previous poll's start and the end of
this one.
"""
import csv
import json
import statistics as st
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"


def load(step):
    ev = json.loads((step / "events.json").read_text())
    t0 = ev["enable_start"]
    rows = []
    for name in ("samples.csv", "conv.csv"):
        with open(step / name) as f:
            r = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(f)]
        for x in r:
            x["rel"] = x["t"] - t0
        rows.append(r)
    return ev, t0, rows[0], rows[1]


def win(samples, a, b):
    return [s for s in samples if a <= s["rel"] < b]


def main():
    print("| step | already in domain | push (s) | first complete poll (s) | VM busy before | "
          "peak VM busy | isisd peak, changed | isisd peak, existing | second wave (4-10 s) | "
          "busiest single isisd | VM busy after (60 s+) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for step in sorted(p for p in DATA.iterdir() if p.is_dir()):
        ev, t0, S, C = load(step)
        plane_style = "chg_isisd" in S[0]
        chg = "chg_isisd" if plane_style else "isisd_cores"
        ext = "exist_isisd" if plane_style else None
        mx1 = "chg_isisd_max1" if plane_style else "isisd_max_router_cores"
        base, burst, after = win(S, -60, 0), win(S, 0, 20), win(S, 60, 1e9)
        conv = ev.get("converged")
        cells = [
            step.name,
            str(ev.get("existing_count", 0)),
            f"{ev['enable_end'] - t0:.1f}",
            f"+{conv - t0:.1f}" if conv else "not converged",
            f"{st.mean(s['host_busy_pct'] for s in base):.1f}%",
            f"{max(s['host_busy_pct'] for s in burst):.1f}%",
            f"{max(s[chg] for s in burst):.2f}",
            f"{max(s[ext] for s in burst):.2f}" if ext else "-",
            f"{max(s[ext] for s in win(S, 4, 10)):.2f}" if ext else "-",
            f"{max(s[mx1] for s in burst):.2f}",
            f"{st.mean(s['host_busy_pct'] for s in after):.1f}%",
        ]
        print("| " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
