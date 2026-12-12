"""Pure deterministic validation engine for structured document fields."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

_CURRENCY_PREFIX_RE = re.compile(r"^[\s$\u20ac\u00a3\u00a5]+")
_STRICT_NUMERIC_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class ValidationOutcome:
    rule_key: str
    rule_label: str
    severity: str
    passed: bool
    message: str
    field_keys: list[str]


def parse_decimal(raw: str | None) -> Decimal | None:
    """Parse monetary or numeric strings strictly while rejecting malformed text, NaN, and Inf."""
    if raw is None:
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    without_currency = _CURRENCY_PREFIX_RE.sub("", trimmed).strip()
    if not _STRICT_NUMERIC_RE.fullmatch(without_currency):
        return None
    cleaned = without_currency.replace(",", "")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return dec


def parse_iso_date(raw: str | None) -> date | None:
    """Parse strict YYYY-MM-DD ISO dates cleanly."""
    if raw is None:
        return None
    trimmed = raw.strip()
    if not _STRICT_ISO_DATE_RE.fullmatch(trimmed):
        return None
    try:
        return date.fromisoformat(trimmed)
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


def validate_field_updates_against_schema(
    *,
    proposed_values: dict[str, str | None],
    edited_keys: set[str],
    field_specs: dict[str, dict[str, Any]],
    enforce_required: bool,
) -> list[str]:
    """Validate field values against document-type schema constraints before persistence."""
    errors: list[str] = []
    for key, spec in field_specs.items():
        label = str(spec.get("label") or key)
        ftype = str(spec.get("type") or "string").lower()
        required = bool(spec.get("required", False))
        raw_val = proposed_values.get(key)
        stripped = raw_val.strip() if isinstance(raw_val, str) else ""

        if enforce_required and required and not stripped:
            errors.append(f"Field '{label}' ({key}) is required.")
            continue

        if key in edited_keys and ftype == "number" and not stripped:
            errors.append(
                f"Numeric field '{label}' ({key}) cannot be blank; provide a valid number."
            )
            continue

        if stripped:
            if ftype == "number" and parse_decimal(stripped) is None:
                errors.append(
                    f"Field '{label}' ({key}) must be a valid finite number (got invalid input)."
                )
            elif ftype == "date" and parse_iso_date(stripped) is None:
                errors.append(f"Field '{label}' ({key}) must use YYYY-MM-DD date format.")
            elif ftype == "boolean" and stripped.lower() not in {
                "true",
                "false",
                "1",
                "0",
                "yes",
                "no",
            }:
                errors.append(f"Field '{label}' ({key}) must be a boolean value.")

    return errors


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
            raw_val = field_values.get(fname)
            if raw_val is None or not raw_val.strip():
                continue
            min_v = Decimal(str(rule.get("min", 0.0)))
            dec = parse_decimal(raw_val)
            if dec is None:
                outcomes.append(
                    ValidationOutcome(
                        rule_key=r_key,
                        rule_label=r_label,
                        severity=severity,
                        passed=False,
                        message=f"'{fname}' is not a valid finite number.",
                        field_keys=[fname],
                    )
                )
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
            raw1 = field_values.get(f1)
            raw2 = field_values.get(f2)
            if not (raw1 and raw1.strip() and raw2 and raw2.strip()):
                continue
            d1 = parse_iso_date(raw1)
            d2 = parse_iso_date(raw2)
            if d1 is None or d2 is None:
                outcomes.append(
                    ValidationOutcome(
                        rule_key=r_key,
                        rule_label=r_label,
                        severity=severity,
                        passed=False,
                        message=f"Invalid YYYY-MM-DD date in '{f1}' or '{f2}'.",
                        field_keys=[f1, f2],
                    )
                )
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
            raw_target = field_values.get(target)
            raw_addends = [field_values.get(a) for a in addends]
            target_dec = parse_decimal(raw_target)
            addend_decs = [parse_decimal(rv) for rv in raw_addends]

            has_malformed_nonempty = bool(
                (raw_target and raw_target.strip() and target_dec is None)
                or any(
                    rv and rv.strip() and dec is None
                    for rv, dec in zip(raw_addends, addend_decs, strict=True)
                )
            )
            if has_malformed_nonempty:
                outcomes.append(
                    ValidationOutcome(
                        rule_key=r_key,
                        rule_label=r_label,
                        severity=severity,
                        passed=False,
                        message=(
                            "Cannot verify arithmetic: invalid numeric input in "
                            f"{[*addends, target]}."
                        ),
                        field_keys=[*addends, target],
                    )
                )
                continue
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
