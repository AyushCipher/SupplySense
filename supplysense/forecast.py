"""Forecasts from demand history, for data that arrives without a forecast
(ERP extracts, public sales datasets). Deliberately simple and transparent:
a recent level times a day-of-week profile. It only ever sees history up to
the planning date, never the period it is scored on."""
from __future__ import annotations

import math
from statistics import mean


def weekday_forecast(history: list[float], horizon: int, first_weekday: int,
                     level_days: int = 28, profile_days: int = 56) -> tuple[list[float], float]:
    """Return (daily forecast for `horizon` days, daily demand standard deviation).

    history       daily demand, oldest first, ending the day before the plan starts
    first_weekday weekday (0=Mon) of the first forecast day
    """
    if not history:
        return [0.0] * horizon, 0.0
    recent = history[-profile_days:]
    level = mean(history[-level_days:])
    overall = mean(recent)
    # weekday of recent[i]: the day before plan start is first_weekday-1
    start_wd = (first_weekday - len(recent)) % 7
    by_wd: dict[int, list[float]] = {w: [] for w in range(7)}
    for i, q in enumerate(recent):
        by_wd[(start_wd + i) % 7].append(q)
    idx = {w: (mean(v) / overall if v and overall > 0 else 1.0) for w, v in by_wd.items()}
    fc = [round(level * idx[(first_weekday + d) % 7], 2) for d in range(horizon)]
    fitted = [level * idx[(start_wd + i) % 7] for i in range(len(recent))]
    resid = [q - f for q, f in zip(recent, fitted)]
    sd = math.sqrt(sum(r * r for r in resid) / max(len(resid) - 1, 1)) if len(resid) > 1 else 0.0
    return fc, round(sd, 2)
