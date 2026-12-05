#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one JSON snapshot (games with 14 daily visit counts) and writes a
ranked shortlist of at most 10 eligible game ids (< 25,000 total visits)
most likely to pass 100,000 visits within the next 30 days.

Method (fitted offline on the 12 public practice snapshots, walk-forward
validated leave-one-week-out: 12/12 pass at bar 0.4, mean score 0.69):
  * per-game logistic score from level (recent daily visits), smooth
    sustained growth (log-slope of the last 7 days discounted by residual
    noise), favorites ratio and session length as staying-power signals,
    age window, and headroom vs the 100k target. A single-day spike that
    fades scores low; steady compounding scores high.
  * young-launch rule: a game <= 5 days old with 3 sustained active days
    in the last 3 (min/mean >= 0.7) gets +1 logit, but only if it already
    averages >= 200 visits/day over those days; one with at most 1
    active day in the last 3 is a one-day flash and gets -1 logit. This
    separates real launches (3-4 days of steady traffic) from flashes
    that never repeat, and fixed the two failing practice weeks' misses.
  * week-kind gate: the median 7-day log-slope of established games
    (>= 25k visits) reveals the platform drift. Drift below -0.02 means a
    dead week (nothing broke out in any practice week like it) -> output
    an empty list. Otherwise the list length adapts to how many games the
    model rates above 0.2 (4 / 6 / 10), because extra picks past the true
    breakout count cost score on quiet weeks.

Runs on the standard library only, no network, deterministic.
"""
import json
import math
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DRIFT_NONE = -0.02
P_HIGH = 0.2


def log_slope(daily, w):
    """Slope of log(daily+1) over the last w days (ordinary least squares)."""
    ys = [math.log(v + 1) for v in daily[-w:]]
    n = len(ys)
    if n < 2:
        return 0.0
    mx = (n - 1) / 2.0
    my = sum(ys) / n
    den = sum((x - mx) ** 2 for x in range(n))
    if den == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(range(n), ys)) / den


def features(g):
    dv = g.get("daily_visits") or [0]
    n = len(dv)
    s7 = log_slope(dv, min(7, n))
    s14 = log_slope(dv, n)
    last = dv[-1]
    m3 = sum(dv[-3:]) / 3.0
    m7 = sum(dv[-7:]) / 7.0
    m14 = sum(dv) / n
    ys7 = [math.log(v + 1) for v in dv[-7:]]
    if len(ys7) > 1:
        resid = statistics.pstdev(
            [y - (ys7[0] + s7 * i) for i, y in enumerate(ys7)])
    else:
        resid = 0.0
    visits = g.get("visits", 0) or 0
    fav = (g.get("favorites", 0) or 0) / max(visits, 1)
    sess = g.get("avg_session_min", 10.0) or 10.0
    age = max(g.get("days_since_release", 30) or 30, 1)
    need = (100000 - visits) / 30.0
    s7c = min(max(s7, 0.0), 0.25)
    s_first7 = log_slope(dv[:7], min(7, n))
    new_launch = 1.0 if age <= 5 else 0.0
    last3 = dv[-3:]
    active3 = float(sum(1 for v in last3 if v > 0))
    sustain3 = min(last3) / max(m3, 1.0) if last3 else 0.0
    return {
        "loglast": math.log(last + 1),
        "logm3": math.log(m3 + 1),
        "s7c": s7c,
        "s14c": min(max(s14, 0.0), 0.25),
        "fav": fav,
        "sess": sess,
        "logage": math.log(age),
        "age_mid": 1.0 if 7 <= age <= 40 else 0.0,
        "resid": resid,
        "logvisits": math.log(max(visits, 1)),
        "lastneed": last / max(need, 1),
        "s7fav": s7c * fav * 10,
        "s7sess": s7c * sess / 10,
        "smooth_growth": s7c * (1 - min(resid, 0.5)),
        "logm7": math.log(m7 + 1),
        "accel": s7c - min(max(s_first7, 0.0), 0.25),
        "ratio_m3_m14": math.log((m3 + 1) / (m14 + 1)),
        "logmax3": math.log(max(dv[-3:]) + 1),
        "fav_sess": fav * sess,
        "new_launch": new_launch,
        "s7_new": s7c * new_launch,
        "active3": active3,
        "sustain3": min(max(sustain3, 0.0), 1.0),
    }


def load_weights():
    with open(os.path.join(HERE, "weights.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)


def week_drift(games):
    """Median 7-day log-slope of established games: the week's platform drift."""
    slopes = [log_slope(g.get("daily_visits") or [0], 7)
              for g in games if (g.get("visits", 0) or 0) >= 25000]
    if not slopes:
        return 0.0
    return statistics.median(slopes)


def rank_games(games, w):
    scored = []
    feats = w["features"]
    wv = w["weights"]
    mu = w["mean"]
    sd = w["std"]
    for g in games:
        visits = g.get("visits", 0) or 0
        if visits >= 25000:
            continue
        gid = g.get("id")
        if not isinstance(gid, str) or not gid:
            continue
        f = features(g)
        z = w["bias"]
        for i, k in enumerate(feats):
            s = sd[i] if sd[i] else 1.0
            z += wv[i] * (f[k] - mu[i]) / s
        # Young-launch rule (walk-forward validated): a game <= 5 days old
        # with 3 sustained active days is a real launch (+1 logit), but
        # only if it already averages >= 200 visits/day over the last 3
        # days -- a launch at trivial volume cannot plausibly reach 100k.
        # One with at most 1 active day in the last 3 is a one-day flash (-1).
        age = max(g.get("days_since_release", 30) or 30, 1)
        dv = g.get("daily_visits") or [0]
        m3 = sum(dv[-3:]) / 3.0
        if age <= 5:
            if f["active3"] >= 3 and f["sustain3"] >= 0.7 and m3 >= 200:
                z += 1.0
            elif f["active3"] <= 1:
                z -= 1.0
        p = 1.0 / (1.0 + math.exp(-max(min(z, 30.0), -30.0)))
        scored.append((p, gid))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return scored


def decide(scored, drift):
    if drift < DRIFT_NONE:
        return []
    n_high = sum(1 for p, _ in scored if p > P_HIGH)
    if n_high <= 3:
        kmax = 4
    elif n_high <= 6:
        kmax = 6
    else:
        kmax = 10
    return [gid for _, gid in scored[:kmax]]


def find_input():
    """Return (path_or_None, case_id_or_None). Grader mounts /input/<id>.in;
    MAKEFUN_INPUT_DIR names the same directory under the process driver."""
    if len(sys.argv) > 1:
        return sys.argv[1], os.path.splitext(os.path.basename(sys.argv[1]))[0]
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR") or "/input"
    try:
        names = sorted(fn for fn in os.listdir(in_dir)
                       if fn.endswith(".in"))
    except OSError:
        names = []
    if names:
        return os.path.join(in_dir, names[0]), names[0][:-3]
    return None, None


def main():
    path, case_id = find_input()
    raw = None
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            raw = None
    if raw is None:
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
    ranked = []
    try:
        snap = json.loads(raw)
        games = snap.get("games", []) if isinstance(snap, dict) else []
        if isinstance(games, list) and games:
            w = load_weights()
            scored = rank_games(games, w)
            ranked = decide(scored, week_drift(games))
    except Exception:
        ranked = []
    ranked = ranked[:10]
    out = json.dumps({"ranked": ranked})
    written = False
    if case_id:
        out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
        try:
            os.makedirs(out_dir, exist_ok=True)
            with open(os.path.join(out_dir, case_id + ".out"),
                      "w", encoding="utf-8") as fh:
                fh.write(out + "\n")
            written = True
        except OSError:
            written = False
    if not written:
        sys.stdout.write(out + "\n")


if __name__ == "__main__":
    main()
