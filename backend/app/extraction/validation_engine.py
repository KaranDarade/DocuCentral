"""Pure deterministic validation engine for structured document fields."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass(frozen=True)
class ValidationOutcome:
    rule_key: str
    rule_label: str
    severity: str
    passed: bool
    message: str
    field_keys: list[str]


def parse_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", raw.strip())
    if not cleaned or cleaned in {"-", "."}:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def parse_iso_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def normalize_field_value(raw: str | None, field_type: str) -> dict[str, Any] | None:
    if raw is None or not raw.strip():
        return None
    if field_type == "number":
        dec = parse_decimal(raw)
        return {"number": float(dec)} if dec is not None else None
    if field_type == "date":
        dt = parse_iso_date(raw)
        return {"date": dt.isoformat()} if dt is not None else None
    return {"text": raw.strip()}


def evaluate_validation_rules(
    *,
    field_values: dict[str, str | None],
    rules: list[dict[str, Any]],
) -> list[ValidationOutcome]:
    """Evaluate declarative deterministic rules against extracted/edited field map."""
    outcomes: list[ValidationOutcome] = []

    for rule in rules:
        r_type = str(rule.get("type", ""))
        r_key = str(rule.get("rule_key", "rule"))
        r_label = str(rule.get("rule_label", r_key))
        severity = str(rule.get("severity", "error"))

        if r_type == "required":
            fname = str(rule.get("field", ""))
            val = field_values.get(fname)
            ok = val is not None and bool(val.strip())
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message="Present" if ok else f"Required field '{fname}' is missing.",
                    field_keys=[fname],
                )
            )
        elif r_type == "regex":
            fname = str(rule.get("field", ""))
            pat = str(rule.get("pattern", ".*"))
            val = field_values.get(fname)
            if val is None or not val.strip():
                continue
            ok = re.match(pat, val.strip()) is not None
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message="Format valid" if ok else f"Field '{fname}' failed pattern check.",
                    field_keys=[fname],
                )
            )
        elif r_type == "number_min":
            fname = str(rule.get("field", ""))
            min_v = Decimal(str(rule.get("min", 0.0)))
            dec = parse_decimal(field_values.get(fname))
            if dec is None:
                continue
            ok = dec >= min_v
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message=f"{dec} >= {min_v}" if ok else f"'{fname}' ({dec}) is below {min_v}.",
                    field_keys=[fname],
                )
            )
        elif r_type == "date_iso":
            fname = str(rule.get("field", ""))
            val = field_values.get(fname)
            if val is None or not val.strip():
                continue
            dt = parse_iso_date(val)
            ok = dt is not None
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message="Valid ISO date" if ok else f"'{fname}' is not YYYY-MM-DD.",
                    field_keys=[fname],
                )
            )
        elif r_type == "date_lte":
            f1 = str(rule.get("start_field", ""))
            f2 = str(rule.get("end_field", ""))
            d1 = parse_iso_date(field_values.get(f1))
            d2 = parse_iso_date(field_values.get(f2))
            if d1 is None or d2 is None:
                continue
            ok = d1 <= d2
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message=(
                        f"{d1.isoformat()} <= {d2.isoformat()}"
                        if ok
                        else f"'{f1}' ({d1}) exceeds '{f2}' ({d2})."
                    ),
                    field_keys=[f1, f2],
                )
            )
        elif r_type == "math_sum_equals":
            addends = [str(a) for a in rule.get("addends", [])]
            target = str(rule.get("target", ""))
            tol = Decimal(str(rule.get("tolerance", "0.05")))
            target_dec = parse_decimal(field_values.get(target))
            addend_decs = [parse_decimal(field_values.get(a)) for a in addends]
            if target_dec is None or any(d is None for d in addend_decs):
                continue
            total_sum = sum((d for d in addend_decs if d is not None), Decimal("0"))
            diff = abs(total_sum - target_dec)
            ok = diff <= tol
            outcomes.append(
                ValidationOutcome(
                    rule_key=r_key,
                    rule_label=r_label,
                    severity=severity,
                    passed=ok,
                    message=(
                        f"Sum {total_sum} matches target {target_dec}"
                        if ok
                        else (
                            f"Arithmetic mismatch: sum({addends})={total_sum} "
                            f"vs {target}={target_dec}."
                        )
                    ),
                    field_keys=[*addends, target],
                )
            )

    return outcomes
