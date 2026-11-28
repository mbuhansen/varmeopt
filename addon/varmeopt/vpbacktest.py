"""Efterprøvning af VP-prognosen mod faktisk varmepumpeforbrug."""

from __future__ import annotations

from datetime import datetime
from typing import Any

MIN_DAYS = 7


def _finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
    )


class VPForecastBacktest:
    """Mål fejl ved 0, 30, ..., 24 timers horisont."""

    def __init__(self) -> None:
        self.summary: dict[str, Any] = {
            "dage": 0,
            "halvtimer": 0,
            "mae_kwh": None,
            "bias_kwh": None,
            "horisonter": [],
        }
        self.note = "samler de første dage"

    def nightly(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        actual: dict[int, dict[str, Any]] = {}
        for row in rows:
            if (row.get("dækning") or 0) < 0.95:
                continue
            skete = row.get("skete") or {}
            value = skete.get("vp_el_kwh")
            if _finite(value) and value >= 0:
                sources = skete.get("kilde_min") or {}
                source = (
                    max(sources, key=sources.get)
                    if isinstance(sources, dict) and sources
                    else None
                )
                actual[int(row["t"])] = {"kwh": float(value), "kilde": source}

        errors: dict[int, list[float]] = {}
        source_right: dict[int, list[bool]] = {}
        per_day: dict[str, set[int]] = {}
        for row in rows:
            seen = row.get("så") or {}
            forecast = seen.get("vp_prognose")
            if not isinstance(forecast, list):
                continue
            origin = int(row["t"])
            for item in forecast:
                if not isinstance(item, list) or len(item) < 3:
                    continue
                minutes, predicted, source = item
                if not _finite(minutes) or not _finite(predicted):
                    continue
                horizon = int(minutes)
                target = origin + horizon * 60
                measured = actual.get(target)
                if measured is None:
                    continue
                error = measured["kwh"] - float(predicted)
                errors.setdefault(horizon, []).append(error)
                if isinstance(source, str) and measured["kilde"] is not None:
                    source_right.setdefault(horizon, []).append(
                        source == measured["kilde"]
                    )
                day = datetime.fromtimestamp(target).strftime("%Y-%m-%d")
                per_day.setdefault(day, set()).add(target)

        horizons = []
        all_errors = []
        for horizon in sorted(errors):
            values = errors[horizon]
            mae = sum(abs(v) for v in values) / len(values)
            bias = sum(values) / len(values)
            right = source_right.get(horizon)
            horizons.append({
                "minutter": horizon,
                "mae_kwh": round(mae, 3),
                "bias_kwh": round(bias, 3),
                "halvtimer": len(values),
                "kilde_andel": (
                    round(sum(right) / len(right), 3)
                    if right
                    else None
                ),
            })
            all_errors.extend(values)

        days = sum(1 for targets in per_day.values() if len(targets) >= 24)
        mae = (
            sum(abs(v) for v in all_errors) / len(all_errors)
            if all_errors
            else None
        )
        bias = sum(all_errors) / len(all_errors) if all_errors else None
        self.summary = {
            "dage": days,
            "halvtimer": len(all_errors),
            "mae_kwh": round(mae, 3) if mae is not None else None,
            "bias_kwh": round(bias, 3) if bias is not None else None,
            "horisonter": horizons,
        }
        if not all_errors:
            self.note = "samler data til VP-backtesten"
        elif days < MIN_DAYS:
            self.note = f"VP-backtest: {days} af {MIN_DAYS} hele dage"
        else:
            sign = "over" if (bias or 0) > 0 else "under"
            self.note = (
                f"VP-backtest: MAE {mae:.2f} kWh, "
                f"{abs(bias):.2f} kWh {sign} i gennemsnit"
            )
        return self.summary

    def to_status(self) -> dict[str, Any]:
        return dict(self.summary)
