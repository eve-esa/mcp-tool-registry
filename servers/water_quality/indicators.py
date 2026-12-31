"""Turbidity and algae levels, comparison with a baseline, and plain-language findings.

Pure functions on the scene statistics of sentinel2.py: no network calls.
"""

from __future__ import annotations

from datetime import date as Date
from statistics import median

from sentinel2 import MIN_BASELINE_SCENES, MIN_WATER_SHARE

# "higher" and "lower": the step from the baseline median must be larger than 0.05 and than 1.5 times the normal
# spread of the baseline images. Both numbers are our own choice. On 54 normal images of 4 lakes this gave 9 false
# "higher" (19 with the 0.05 step alone), and it still saw all 6 muddy images after the Po flood of May 2023.
INDEX_STEP = 0.05
SPREAD_FACTOR = 1.5
# WHO (2003) Guidelines for safe recreational water environments, Vol. 1, ch. 8:
# chlorophyll-a with cyanobacteria dominance, 10 µg/L = relatively low and
# 50 µg/L = moderate probability of adverse health effects.
WHO_CHL_LOW = 10.0
WHO_CHL_MODERATE = 50.0
# The chlorophyll-a curve (Mishra & Mishra 2012) was fitted on turbid, productive water. It already
# gives 14 µg/L at NDCI 0 and ~25 µg/L at NDCI 0.1, so below a clear bloom level it cannot say
# "low" or "moderate" against the WHO steps. It is used only from NDCI 0.1 up; below that the
# tool reports the NDCI class and no µg/L number.
NDCI_DETECTION = 0.1
NDCI_NO_BLOOM_SIGNAL = "no clear bloom signal"
INDICATORS_BASIS = (
    "Fixed rules on two optical indicators from one satellite image, turbidity (NDTI) and algae (NDCI). "
    "'strongly elevated' when the algae level or the turbidity level is high (median of the water pixels); "
    "'elevated' when either level is moderate; otherwise 'normal'. The 90th percentile (p90) and the change "
    "against the baseline are reported but do not change this summary: the top 10% of water pixels is often "
    "shore, boats or noise rather than a bloom, and a rise inside the low range is still clear water. This "
    "describes what the water looks like from space. It is not bathing advice: whether bathing is safe "
    "depends mostly on bacteria, which satellites cannot see. Check the official bathing-water results."
)


def chl_from_ndci(ndci: float) -> float | None:
    """Approximate chlorophyll-a (µg/L) from NDCI, Mishra & Mishra (2012) fit.

    The fit was calibrated on turbid, productive waters where clear water was never sampled.
    It already gives 14 µg/L at NDCI 0, above the WHO 10 µg/L step, so below NDCI_DETECTION
    (0.1, ~25 µg/L) it returns None rather than a number that could be read against WHO.
    """
    if ndci < NDCI_DETECTION:
        return None
    ndci = min(ndci, 0.6)
    return round(14.039 + 86.115 * ndci + 194.325 * ndci**2, 1)


def algae_level(ndci: float) -> str:
    """WHO 2003 steps on the chlorophyll-a estimate, used only at a clear bloom level (NDCI >= 0.1).

    Below that there is no µg/L number, so the level is "low" meaning "no clear bloom signal in
    NDCI". It is an NDCI class, not a WHO "relatively low" statement.
    """
    chl = chl_from_ndci(ndci)
    if chl is None:
        return "low"
    if chl >= WHO_CHL_MODERATE:
        return "high"
    if chl >= WHO_CHL_LOW:
        return "moderate"
    return "low"


def who_guidance(chl: float | None) -> str | None:
    """WHO 2003 wording for a chlorophyll-a estimate; None when there is no estimate."""
    if chl is None:
        return None
    if chl >= WHO_CHL_MODERATE:
        return "moderate probability of adverse health effects (WHO 2003, 50 µg/L, if cyanobacteria dominate)"
    if chl >= WHO_CHL_LOW:
        return "relatively low probability of adverse health effects (WHO 2003, 10 µg/L, if cyanobacteria dominate)"
    return "below the WHO 10 µg/L step"


def turbidity_level(ndti: float) -> str:
    # Heuristic bands: clear water is usually well below -0.15, sediment-laden water near or above 0.
    if ndti >= 0.0:
        return "high"
    if ndti >= -0.15:
        return "moderate"
    return "low"


def describe(scene: dict) -> dict:
    ndti, ndci = scene["ndti"], scene["ndci"]
    chl_median, chl_p90 = chl_from_ndci(ndci["median"]), chl_from_ndci(ndci["p90"])
    return {
        "date": scene["date"],
        "water_area_ha": scene["water_area_ha"],
        "cloud_fraction_local": scene["cloud_fraction_local"],
        "water_share_of_usual": scene.get("water_share_of_usual"),
        "water_readable_share": scene.get("water_readable_share"),
        "sun_elevation_deg": scene.get("sun_elevation_deg"),
        "turbidity": {
            "ndti_median": ndti["median"],
            "ndti_p90": ndti["p90"],
            "level": turbidity_level(ndti["median"]),
            "level_basis": "heuristic NDTI bands: <-0.15 low, -0.15..0 moderate, >=0 high",
        },
        "algae": {
            "ndci_median": ndci["median"],
            "ndci_p90": ndci["p90"],
            "chl_a_ug_per_l_median_est": chl_median,
            "chl_a_ug_per_l_p90_est": chl_p90,
            "level": algae_level(ndci["median"]),
            "hotspot_level": algae_level(ndci["p90"]),
            "who_guidance": who_guidance(chl_median),
            "level_basis": (
                f"NDCI < {NDCI_DETECTION}: '{NDCI_NO_BLOOM_SIGNAL}' (level low), no µg/L value, because the "
                "chlorophyll-a curve already gives 14 µg/L at NDCI 0 and was fitted on turbid, productive water. "
                f"NDCI >= {NDCI_DETECTION}: chlorophyll-a estimate against the WHO 2003 recreational steps, "
                "10 µg/L = relatively low and 50 µg/L = moderate probability of adverse health effects "
                "(cyanobacteria dominant); tool levels: <50 moderate, >=50 high"
            ),
        },
        "sentinel2_items": scene["items"],
    }


def baseline(scenes: list[dict], period: str) -> dict:
    """Median and spread of the baseline scenes, or only a note when there are too few to compare with."""
    found = {"period": period, "scenes": len(scenes), "dates": [s["date"] for s in scenes]}
    if len(scenes) < MIN_BASELINE_SCENES:
        return {**found, "note": f"Too few clear images for a baseline (at least {MIN_BASELINE_SCENES} needed)."}
    ndti, ndci = [s["ndti"]["median"] for s in scenes], [s["ndci"]["median"] for s in scenes]
    ndci_med = round(median(ndci), 3)
    return {
        **found,
        "ndti_median": round(median(ndti), 3),
        "ndti_spread": spread(ndti),
        "ndci_median": ndci_med,
        "ndci_spread": spread(ndci),
        "chl_a_ug_per_l_est": chl_from_ndci(ndci_med),
    }


def chl_delta(ndci_now: float, ndci_before: float) -> float | None:
    now, before = chl_from_ndci(ndci_now), chl_from_ndci(ndci_before)
    return None if now is None or before is None else round(now - before, 1)


def spread(values: list[float]) -> float:
    """Robust standard deviation (from the median absolute deviation): one odd image does not widen it."""
    middle = median(values)
    return round(1.4826 * median(abs(v - middle) for v in values), 3)


def versus(value: float, middle: float, spread: float) -> str:
    """'higher' or 'lower' only for a step that is large against the normal scatter of the baseline."""
    limit = max(INDEX_STEP, SPREAD_FACTOR * spread)
    if value - middle > limit:
        return "higher"
    if value - middle < -limit:
        return "lower"
    return "similar"


def change(scene: dict, baseline: dict) -> dict | None:
    if "ndti_median" not in baseline:
        return None
    ndti, ndci = scene["ndti"]["median"], scene["ndci"]["median"]
    return {
        "ndti_delta": round(ndti - baseline["ndti_median"], 3),
        "ndci_delta": round(ndci - baseline["ndci_median"], 3),
        "chl_a_ug_per_l_delta_est": chl_delta(ndci, baseline["ndci_median"]),
        "turbidity_vs_baseline": versus(ndti, baseline["ndti_median"], baseline["ndti_spread"]),
        "algae_vs_baseline": versus(ndci, baseline["ndci_median"], baseline["ndci_spread"]),
    }


def summarise(described: dict, change: dict | None) -> tuple[str, str]:
    """One fixed-rule summary of the satellite indicators (see INDICATORS_BASIS), and why.

    The labels describe the indicators only. They are not a swimming verdict: two optical indices from
    one image cannot say whether bathing is safe.
    """
    algae, turb = described["algae"], described["turbidity"]
    severe = [
        reason
        for reason, hit in [
            ("algae level high (likely algal bloom)", algae["level"] == "high"),
            ("turbidity level high (very muddy water)", turb["level"] == "high"),
        ]
        if hit
    ]
    if severe:
        return "strongly elevated", "; ".join(severe)
    caution = [
        reason
        for reason, hit in [
            ("algae level moderate", algae["level"] == "moderate"),
            ("turbidity level moderate", turb["level"] == "moderate"),
        ]
        if hit
    ]
    if caution:
        return "elevated", "; ".join(caution)
    risen = [k for k in ("algae", "turbidity") if (change or {}).get(f"{k}_vs_baseline") == "higher"]
    if risen:
        return "normal", f"algae and turbidity low, but {' and '.join(risen)} higher than the baseline"
    return "normal", "algae and turbidity low"


def row(scene: dict, change: dict | None, period_end: Date) -> dict:
    """One compact line of the after-period series."""
    return {
        "date": scene["date"],
        "days_after_period": (Date.fromisoformat(scene["date"]) - period_end).days,
        "turbidity_level": turbidity_level(scene["ndti"]["median"]),
        "ndti_median": scene["ndti"]["median"],
        "turbidity_vs_baseline": change["turbidity_vs_baseline"] if change else None,
        "algae_level": algae_level(scene["ndci"]["median"]),
        "ndci_median": scene["ndci"]["median"],
        "algae_vs_baseline": change["algae_vs_baseline"] if change else None,
        "water_area_ha": scene["water_area_ha"],
    }


def recovery(rows: list[dict]) -> dict:
    """When turbidity came back to the baseline after a period.

    Suspended sediment is the flood signal. Algae are left out because they often rise in
    summer on their own, so they would keep a recovered river looking "affected".
    """
    first = rows[0]
    if first["turbidity_vs_baseline"] is None:
        return {"status": "unknown", "note": "Too few clear images before the event to compare with."}
    if first["turbidity_vs_baseline"] != "higher":
        return {
            "status": "no_effect_seen",
            "note": f"Turbidity was not above the baseline on the first clear image after the event "
            f"({first['date']}, day {first['days_after_period']}).",
        }
    higher = [row["turbidity_vs_baseline"] == "higher" for row in rows]
    for i in range(1, len(rows)):
        # One image near the baseline can be chance, so the next clear image has to agree
        if higher[i] or higher[i + 1 : i + 2] == [True]:
            continue
        before = next(rows[k] for k in range(i - 1, -1, -1) if higher[k])
        row, confirmed = rows[i], i + 1 < len(rows)
        later = [r["date"] for r, h in zip(rows[i:], higher[i:], strict=True) if h]
        note = (
            f"Turbidity was above the baseline until at least {before['date']} (day {before['days_after_period']} "
            f"after the event) and back to it on {row['date']} (day {row['days_after_period']}), "
            + ("confirmed by the next clear image." if confirmed else "but no later clear image confirms it yet.")
            + " Clouds hide the days in between."
        )
        if later:
            note += f" It was above the baseline again on {', '.join(later)}."
        return {
            "status": "recovered" if confirmed else "possibly_recovered",
            "last_elevated_date": before["date"],
            "last_elevated_day": before["days_after_period"],
            "back_to_baseline_date": row["date"],
            "back_to_baseline_day": row["days_after_period"],
            "higher_again_dates": later,
            "note": note,
        }
    last = next(row for row, h in zip(reversed(rows), reversed(higher), strict=True) if h)
    return {
        "status": "not_recovered",
        "last_elevated_date": last["date"],
        "last_elevated_day": last["days_after_period"],
        "note": f"Turbidity was still above the baseline on {last['date']} (day {last['days_after_period']}), and no "
        "two clear images in a row were back to it. Use a larger after_days to look further.",
    }


def findings(described: dict, change: dict | None) -> list[str]:
    notes = []
    algae, turb = described["algae"], described["turbidity"]
    muddy = turb["level"] == "high" or bool(change and change["turbidity_vs_baseline"] == "higher")
    if muddy and algae["level"] != "low":
        # NDCI also rises with suspended sediment, so a chlorophyll signal in muddy water is ambiguous.
        notes.append(
            f"Estimated chlorophyll-a is ~{algae['chl_a_ug_per_l_median_est']} µg/L, but the water is muddy and "
            "sediment also raises this index, so an algal bloom cannot be confirmed from this image."
        )
    elif algae["level"] == "high":
        notes.append(
            f"Chlorophyll-a is very high (~{algae['chl_a_ug_per_l_median_est']} µg/L): a likely algal bloom. "
            "If it is cyanobacteria (blue-green algae), WHO (2003) rates this level a moderate probability "
            "of adverse health effects for swimmers."
        )
    elif algae["level"] == "moderate":
        notes.append(
            f"Chlorophyll-a is elevated (~{algae['chl_a_ug_per_l_median_est']} µg/L, hotspots "
            f"~{algae['chl_a_ug_per_l_p90_est']} µg/L): algae are present. WHO (2003) advises avoiding "
            "visible scum or green, discoloured water."
        )
    elif algae["hotspot_level"] != "low":
        notes.append(
            f"Chlorophyll-a is low in most of the water. The highest 10% of water pixels reach "
            f"~{algae['chl_a_ug_per_l_p90_est']} µg/L; on its own this is often shore pixels or noise, not a bloom."
        )
    else:
        notes.append("No clear bloom signal in the open water.")
    if turb["level"] == "high":
        notes.append("The water carries a lot of suspended sediment (muddy water).")
    if change and change["turbidity_vs_baseline"] == "higher":
        notes.append(
            "Turbidity is higher than in the baseline images. This often follows heavy rain or floods, "
            "which also wash in runoff and sewer overflows."
        )
    if change and change["algae_vs_baseline"] == "higher" and not muddy:
        notes.append("The chlorophyll index is higher than in the baseline images: algae may be growing.")
    share = described["water_share_of_usual"]
    if share is not None and share < MIN_WATER_SHARE:
        notes.append(
            f"Only {share:.0%} of the usual water area is visible in this image: cloud "
            "or shadow may hide the rest, dense algae may be classified as vegetation, or the water level is low."
        )
    return notes
