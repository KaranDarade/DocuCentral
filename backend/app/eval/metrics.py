"""Deterministic 70/30 split, field F1 scoring, temperature scaling, ECE, and Brier score."""

import hashlib
import math
from typing import Literal


def deterministic_split(sample_key: str) -> Literal["calibration", "holdout"]:
    """Assign 70% calibration / 30% holdout deterministically without random drift."""
    bucket = int.from_bytes(hashlib.sha256(sample_key.encode("utf-8")).digest()[:4], "big") % 100
    return "calibration" if bucket < 70 else "holdout"


def _clamp_prob(p: float) -> float:
    return min(0.9999, max(0.0001, p))


def apply_temperature(prob: float, temperature: float) -> float:
    """Scale confidence probability via logit temperature T."""
    p = _clamp_prob(prob)
    logit = math.log(p / (1.0 - p))
    scaled = logit / max(0.05, temperature)
    if scaled >= 0:
        return 1.0 / (1.0 + math.exp(-scaled))
    ez = math.exp(scaled)
    return ez / (1.0 + ez)


def fit_temperature_scaler(probs: list[float], outcomes: list[int]) -> float:
    """Fit scalar temperature T minimizing NLL on the 70% calibration split."""
    if not probs or len(probs) != len(outcomes):
        return 1.0

    best_t = 1.0
    best_nll = float("inf")
    for step in range(5, 81):  # T in [0.25 .. 4.00]
        t = step * 0.05
        nll = 0.0
        for p_raw, y in zip(probs, outcomes, strict=True):
            p_cal = _clamp_prob(apply_temperature(p_raw, t))
            nll -= math.log(p_cal) if y == 1 else math.log(1.0 - p_cal)
        if nll < best_nll:
            best_nll = nll
            best_t = t
    return round(best_t, 4)


def compute_ece_and_brier(
    probs: list[float], outcomes: list[int], *, n_bins: int = 10
) -> tuple[float, float]:
    """Compute Expected Calibration Error (ECE) and Brier Score cleanly."""
    n = len(probs)
    if n == 0 or n != len(outcomes):
        return 0.0, 0.0

    brier = sum((p - y) ** 2 for p, y in zip(probs, outcomes, strict=True)) / n
    ece = 0.0
    for b in range(n_bins):
        low = b / n_bins
        high = (b + 1) / n_bins
        bucket_idx = [
            i
            for i, p in enumerate(probs)
            if (p >= low and (p < high or (b == n_bins - 1 and p <= high)))
        ]
        if not bucket_idx:
            continue
        avg_conf = sum(probs[i] for i in bucket_idx) / len(bucket_idx)
        avg_acc = sum(outcomes[i] for i in bucket_idx) / len(bucket_idx)
        ece += (len(bucket_idx) / n) * abs(avg_conf - avg_acc)

    return round(ece, 6), round(brier, 6)


def normalize_compare(val: str | None) -> str:
    return " ".join((val or "").strip().lower().split())


def compute_field_f1(predicted: dict[str, str | None], expected: dict[str, str | None]) -> float:
    """Compute exact normalized field-level F1 across expected keys."""
    if not expected:
        return 1.0 if not predicted else 0.0

    tp = 0
    fp = 0
    fn = 0
    all_keys = set(expected.keys()) | set(predicted.keys())
    for k in all_keys:
        exp_val = normalize_compare(expected.get(k))
        pred_val = normalize_compare(predicted.get(k))
        if exp_val and pred_val:
            if exp_val == pred_val:
                tp += 1
            else:
                fp += 1
                fn += 1
        elif pred_val and not exp_val:
            fp += 1
        elif exp_val and not pred_val:
            fn += 1

    denom = 2 * tp + fp + fn
    return round((2 * tp / denom), 6) if denom > 0 else 1.0
