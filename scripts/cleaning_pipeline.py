#!/usr/bin/env python3
"""Cell cleaning, conservative deduplication, and report-ready audit records."""
from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from cleaning_core import (
    SpecStore, UnitConverter, canonical_date, decimal_to_text, infer_numeric_locale,
    norm_key, norm_space, number_for_json, parse_numeric_cell, repair_mojibake, sha256_text,
    split_header_unit,
)


# ---------------------------------------------------------------------------
# Low-level state/event helpers
# ---------------------------------------------------------------------------

def raw_to_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, float):
        return repr(raw)
    return str(raw)


def safe_raw(raw: Any) -> Any:
    if raw is None or isinstance(raw, (str, int, bool)):
        return raw
    if isinstance(raw, float):
        return raw if abs(raw) != float("inf") and raw == raw else str(raw)
    return str(raw)


def _event(events: List[Dict[str, Any]], ctx: Dict[str, Any], action: str,
           raw: Any = None, result: Any = None, rule_source: Optional[str] = None,
           reason: Optional[str] = None, **extra: Any) -> None:
    ev: Dict[str, Any] = {
        "table": ctx.get("table"), "source_row": ctx.get("source_row"),
        "record_id": ctx.get("record_id"), "column": ctx.get("column"),
        "logical_field": ctx.get("logical_field"), "metric": ctx.get("metric"),
        "action": action, "raw": safe_raw(raw), "result": safe_raw(result),
        "rule_source": rule_source or (ctx.get("spec_sources") or [None])[0],
        "reason": reason,
    }
    if extra:
        ev.update(extra)
    events.append(ev)


def _new_state(raw: Any, typ: str, logical_field: str, metric: Optional[str] = None) -> Dict[str, Any]:
    return {
        "raw": safe_raw(raw), "raw_text": raw_to_text(raw), "clean": None, "type": typ,
        "logical_field": logical_field, "metric": metric, "missing_class": None,
        "flags": [], "actions": [], "changed": False, "parse_error": False,
        "out_of_range": False, "converted": False, "rounded": False,
        "source_unit": None, "target_unit": None, "value_decimal": None,
        "uncertainty": None, "force_drop_row": False, "quality": "valid",
    }


def _token_sets(policy: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, set]:
    explicit = set()
    for x in spec.get("missing_codes", []) or []:
        if str(x).strip() in ("0", "0.0", "+0", "-0", "0.00"):
            # A declared zero sentinel is never honored silently: true zero is preserved.
            continue
        explicit.add(norm_space(x).casefold())
        explicit.add(norm_key(x))
    def s(name: str) -> set:
        return {str(x).casefold() for x in policy.get(name, [])}
    return {
        "explicit": explicit,
        "explicit_map": policy.get("_explicit_missing_map", {}),
        "missing": s("missing_tokens"),
        "not_measured": s("not_measured_tokens"),
        "below": s("below_detection_tokens"),
        "above": s("above_limit_tokens"),
        "sentinels": {str(x) for x in (spec.get("sentinel_values") or [])},
        "default_sentinels": {str(x) for x in policy.get("default_sentinels", [])},
    }


_CENSOR_LT_RE = re.compile(r"^(?:<=|<|≤)\s*(.*)$")
_CENSOR_GT_RE = re.compile(r"^(?:>=|>|≥)\s*(.*)$")


def classify_token(raw: Any, spec: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    """Classify a raw token as blank/token/sentinel/censored or candidate value."""
    text = raw_to_text(raw)
    t = repair_mojibake(text).strip()
    if t == "":
        return {"class": "missing_blank", "text": t}
    k = norm_space(t).casefold()
    nk = norm_key(t)
    sets = _token_sets(policy, spec)
    explicit = sets["explicit"]
    if k in explicit or (nk and nk in explicit):
        is_numeric = False
        try:
            Decimal(t.replace(",", "."))
            is_numeric = True
        except Exception:
            pass
        return {"class": "sentinel_missing" if is_numeric else "missing_token", "text": t}
    explicit_map = sets.get("explicit_map") or {}
    mapped = explicit_map.get(k) or explicit_map.get(nk)
    if mapped:
        if mapped == "left_censored":
            mm = _CENSOR_LT_RE.match(t)
            bound = None
            if mm:
                pp = parse_numeric_cell(mm.group(1), "dot")
                if pp.get("ok"):
                    bound = pp["value"]
            return {"class": "left_censored", "text": t, "limit": bound,
                    "meaning": "below_detection_limit", "explicit_dictionary_group": mapped}
        if mapped in ("not_detected", "not_measured", "missing_token", "sentinel_missing", "invalid_token"):
            return {"class": mapped, "text": t, "explicit_dictionary_group": mapped}
    # Default and explicit numeric sentinels are matched numerically, not as substrings.
    probe = parse_numeric_cell(t, "dot")
    if probe.get("ok"):
        dv = probe["value"]
        for sent in sets["sentinels"]:
            sp = parse_numeric_cell(str(sent), "dot")
            if sp.get("ok") and sp["value"] == dv:
                return {"class": "sentinel_missing", "text": t, "sentinel": str(sent), "numeric_probe": probe}
        # Default sentinels apply only when no declared numeric range includes the value.
        # A physically valid negative reading is never silently erased merely because
        # it resembles a common missing code.
        min_v = spec.get("min")
        max_v = spec.get("max")
        min_inc = bool(spec.get("min_inclusive", True))
        max_inc = bool(spec.get("max_inclusive", True))
        in_declared_range = False
        if min_v is not None or max_v is not None:
            lo = _to_decimal_bound(min_v) if min_v is not None else None
            hi = _to_decimal_bound(max_v) if max_v is not None else None
            low_ok = lo is None or dv > lo or (dv == lo and min_inc)
            high_ok = hi is None or dv < hi or (dv == hi and max_inc)
            in_declared_range = low_ok and high_ok
        for sent in sets["default_sentinels"]:
            sp = parse_numeric_cell(str(sent), "dot")
            if sp.get("ok") and sp["value"] == dv and not in_declared_range:
                return {"class": "sentinel_missing", "text": t, "sentinel": str(sent), "numeric_probe": probe}
    if k in sets["not_measured"] or nk in {norm_key(x) for x in sets["not_measured"]}:
        return {"class": "not_measured", "text": t}
    if k in ("nd", "n.d.", "not detected", "non-detect", "non detect", "未检出") or nk in (norm_key("not detected"),):
        bound = None
        return {"class": "not_detected", "text": t, "limit": bound, "meaning": "not_detected"}
    if k in sets["below"] or nk in {norm_key(x) for x in sets["below"]}:
        # A token such as "<LOD" may carry no numeric bound.
        bound = None
        mm = _CENSOR_LT_RE.match(t)
        if mm:
            p = parse_numeric_cell(mm.group(1), "dot")
            if p.get("ok"):
                bound = p["value"]
        return {"class": "left_censored", "text": t, "limit": bound, "meaning": "below_detection_limit"}
    if k in sets["above"]:
        return {"class": "right_censored", "text": t, "meaning": "above_reporting_limit"}
    if k in sets["missing"] or nk in {norm_key(x) for x in sets["missing"] if x}:
        return {"class": "missing_token", "text": t}
    mm = _CENSOR_LT_RE.match(t)
    if mm:
        p = parse_numeric_cell(mm.group(1), "dot")
        return {"class": "left_censored", "text": t, "limit": p.get("value") if p.get("ok") else None,
                "meaning": "below_reporting_limit"}
    mm = _CENSOR_GT_RE.match(t)
    if mm:
        p = parse_numeric_cell(mm.group(1), "dot")
        return {"class": "right_censored", "text": t, "limit": p.get("value") if p.get("ok") else None,
                "meaning": "above_reporting_limit"}
    # Plain non-detects are left-censored (missing for numeric summaries, never zero).
    if k in ("nd", "n.d.", "bdl", "bld", "non-detect", "not detected", "未检出"):
        return {"class": "left_censored", "text": t, "limit": None, "meaning": "below_detection_limit"}
    return {"class": "candidate", "text": t}


def _clean_string(raw: Any, spec: Dict[str, Any], policy: Dict[str, Any], events: List[Dict[str, Any]], ctx: Dict[str, Any]) -> Dict[str, Any]:
    typ = "string"
    st = _new_state(raw, typ, ctx["logical_field"], ctx.get("metric"))
    if raw is None:
        st.update(clean=None, missing_class="missing_blank", quality="missing")
        return st
    original_text = raw_to_text(raw)
    repaired = repair_mojibake(original_text)
    normalized = unicodedata.normalize("NFKC", repaired)
    s = re.sub(r"\s+", " ", normalized.replace("\u00a0", " ")).strip()
    # Free text such as a note may legitimately contain words like "missing" or "none".
    # For string columns only blank storage or explicitly declared missing codes are missing.
    explicit = {norm_space(x).casefold() for x in (spec.get("missing_codes") or [])}
    explicit |= {norm_key(x) for x in (spec.get("missing_codes") or [])}
    if s == "" or norm_space(s).casefold() in explicit or (norm_key(s) and norm_key(s) in explicit):
        st.update(clean=None, missing_class="missing_blank" if s == "" else "missing_token", quality="missing")
        return st
    value: Any = s
    mapping = spec.get("value_mapping")
    if isinstance(mapping, dict):
        mk = norm_space(s).casefold()
        if mk in mapping:
            mapped = mapping[mk]
            if mapped is None or str(mapped).strip() == "":
                st.update(clean=None, missing_class="missing_token", quality="missing")
                return st
            if str(mapped) != s:
                value = mapped
                st["changed"] = True
                st["actions"].append("category_mapped")
                _event(events, ctx, "category_map", raw, mapped, reason="dictionary value_mapping")
            else:
                value = mapped
        else:
            st["flags"].append("unmapped_category")
            st["uncertainty"] = "Category value not present in explicit mapping; retained without guessing."
    elif s == "":
        st.update(clean=None, missing_class="missing_blank", quality="missing")
        return st
    st["clean"] = value
    # A raw numeric JSON scalar for an identifier remains text; formatting it changes representation, not value.
    changed = (raw_to_text(raw) != str(value)) if isinstance(raw, (int, float)) else (s != repaired or repaired != original_text or str(value) != s)
    if s != repaired or repaired != original_text or (isinstance(raw, str) and raw != str(value)):
        st["changed"] = True
        if "category_mapped" not in st["actions"]:
            st["actions"].append("normalize_text")
            _event(events, ctx, "normalize_text", raw, value, reason="Unicode/whitespace/mojibake storage normalization")
    return st


def _clean_boolean(raw: Any, spec: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    st = _new_state(raw, "boolean", spec.get("name", "boolean"))
    text = norm_space(raw).casefold()
    if text in ("", "na", "n/a", "nan", "null", "none", "--", "—"):
        st.update(clean=None, missing_class="missing_blank", quality="missing")
    elif text in ("true", "t", "yes", "y", "1", "是"):
        st.update(clean=True, changed=(raw is not True))
    elif text in ("false", "f", "no", "n", "0", "否"):
        st.update(clean=False, changed=(raw is not False))
    else:
        st.update(clean=None, flags=["invalid_boolean"], parse_error=True, quality="invalid")
    return st


def _round_decimal(value: Decimal, decimals: int, mode: Optional[str]) -> Tuple[Decimal, str]:
    rounding = ROUND_HALF_UP
    if mode:
        m = norm_key(mode)
        if any(t in m for t in ("even", "bank", "halfeven")) or m in ("halfeven",):
            rounding = ROUND_HALF_EVEN
    quant = Decimal(1).scaleb(-int(decimals))
    return value.quantize(quant, rounding=rounding), ("ROUND_HALF_EVEN" if rounding == ROUND_HALF_EVEN else "ROUND_HALF_UP")


def _to_decimal_bound(v: Any) -> Optional[Decimal]:
    if isinstance(v, Decimal):
        return v
    p = parse_numeric_cell(v, "dot")
    return p["value"] if p.get("ok") else None


def _clean_numeric(raw: Any, spec: Dict[str, Any], locale: str, converter: UnitConverter,
                   policy: Dict[str, Any], events: List[Dict[str, Any]], ctx: Dict[str, Any],
                   header_unit: Optional[str] = None, row_unit: Optional[str] = None,
                   unit_column_present: bool = False) -> Dict[str, Any]:
    logical = ctx["logical_field"]
    st = _new_state(raw, "numeric", logical, ctx.get("metric"))
    cls = classify_token(raw, spec, policy)
    if cls["class"] != "candidate":
        if cls["class"] == "invalid_token":
            st.update(clean=None, missing_class="invalid_token", parse_error=True,
                      flags=["invalid_token_declared_by_dictionary"], quality="invalid")
            st["actions"].append("parse_error_no_guess")
            _event(events, ctx, "parse_error", raw, None,
                   reason="token classified as invalid_or_unparseable by explicit dictionary")
            return st
        st.update(clean=None, missing_class=cls["class"], quality="missing")
        if "limit" in cls:
            st["limit"] = decimal_to_text(cls["limit"]) if isinstance(cls["limit"], Decimal) else cls.get("limit")
        if cls["class"] in ("left_censored", "right_censored", "not_detected"):
            st["flags"].append(cls.get("meaning", "censored"))
            st["actions"].append("keep_censored_not_imputed")
            if cls["class"] in ("left_censored", "not_detected") and st.get("limit") is None:
                lod_v = spec.get("lod")
                if lod_v is not None:
                    st["limit"] = decimal_to_text(lod_v)
        elif cls["class"] == "sentinel_missing":
            st["actions"].append("sentinel_to_missing")
        elif cls["class"] in ("missing_token", "not_measured", "missing_blank"):
            st["actions"].append("missing_preserved")
        return st
    token = cls["text"]
    parsed = parse_numeric_cell(token, locale)
    if not parsed.get("ok"):
        st.update(clean=None, parse_error=True, flags=["invalid_numeric_format"], quality="invalid")
        st["actions"].append("parse_error_no_guess")
        _event(events, ctx, "parse_error", raw, None, reason=parsed.get("reason"),
               parser_reason=parsed.get("reason"))
        return st
    value: Decimal = parsed["value"]
    if parsed.get("uncertainty") is not None:
        st["reported_uncertainty"] = decimal_to_text(parsed["uncertainty"])
        st["actions"].append("uncertainty_preserved_in_audit")
    if parsed.get("embedded_unit"):
        st["embedded_unit"] = parsed["embedded_unit"]
    if value == 0:
        st["true_zero"] = True
    # Determine source and target units.
    target_raw = spec.get("target_unit")
    target_label: Optional[str] = None
    if isinstance(target_raw, str) and target_raw.strip():
        target_label = repair_mojibake(target_raw).strip()
    source_raw: Optional[str] = None
    source_basis: Optional[str] = None
    if parsed.get("embedded_unit"):
        source_raw, source_basis = parsed["embedded_unit"], "embedded_in_cell"
    elif unit_column_present:
        if row_unit is not None and norm_space(row_unit) != "":
            source_raw, source_basis = row_unit, "row_unit_column"
        elif spec.get("source_unit"):
            source_raw, source_basis = str(spec["source_unit"]), "declared_source_unit"
        else:
            source_raw, source_basis = None, "unit_column_missing"
    elif header_unit:
        source_raw, source_basis = header_unit, "column_header"
    elif spec.get("source_unit"):
        source_raw, source_basis = str(spec["source_unit"]), "declared_source_unit"
    else:
        source_raw, source_basis = None, "not_applicable"
    st["source_basis"] = source_basis
    converted_value = value
    if target_label:
        if source_raw is None or norm_space(source_raw) == "":
            if unit_column_present and spec.get("source_unit"):
                # A per-row unit column exists; do not fabricate a unit from the target default.
                if norm_space(row_unit) == "" or row_unit is None:
                    st.update(clean=None, flags=["unit_unresolved"], quality="invalid")
                    st["uncertainty"] = "Unit column missing; target-unit conversion was not guessed."
                    st["actions"].append("unit_unresolved_no_conversion")
                    _event(events, ctx, "unit_unresolved", raw, None, reason="unit column empty or absent for this row",
                           declared_target_unit=target_label)
                    return st
            elif spec.get("source_unit"):
                source_raw = str(spec["source_unit"])
                source_basis = "declared_source_unit"
            else:
                # A wide measured column with a declared canonical target unit and no
                # per-row/header unit is interpreted as already expressed in that target
                # unit. A per-row unit column never takes this shortcut.
                source_raw = target_label
                source_basis = "bare_wide_cell_already_in_declared_target_unit"
        # Validate explicit allowed source units only as a warning: recognized physical aliases remain safe.
        src_label, src_info = converter.identify(source_raw)
        st["source_unit"] = src_label
        st["target_unit"] = target_label
        # Explicit case/dictionary unit factor overrides (e.g. a workorder-authorized
        # ppb -> mg/L dilute-water factor) take precedence over the generic unit table.
        conv: Optional[Dict[str, Any]] = None
        dst_key_for_custom = converter.identify(target_label)[0].casefold()
        for cm in spec.get("custom_unit_maps", []) or []:
            try:
                csrc = converter.identify(cm.get("source", ""))[0].casefold()
                cdst = converter.identify(cm.get("target", ""))[0].casefold()
                if csrc != src_label.casefold() or cdst != dst_key_for_custom:
                    continue
                fac = Decimal(str(cm.get("factor", "1")))
                off = Decimal(str(cm.get("offset", "0")))
                with localcontext() as ctxd:
                    ctxd.prec = max(converter.precision, 40)
                    custom_val = value * fac + off
                identity = (src_label.casefold() == converter.identify(target_label)[0].casefold() and fac == 1 and off == 0)
                conv = {
                    "ok": True, "value": custom_val, "factor": decimal_to_text(fac),
                    "offset": decimal_to_text(off), "dimension": "explicit_case_factor",
                    "source_label": src_label, "target_label": converter.identify(target_label)[0],
                    "identity": identity, "inexact_division": False,
                    "formula": f"new = old * {decimal_to_text(fac)} + {decimal_to_text(off)} (declared by case rule)",
                }
                break
            except Exception:
                continue
        if conv is None:
            conv = converter.convert(value, source_raw, target_label)
        if not conv.get("ok"):
            reason = conv.get("reason", "unit_conversion_failed")
            st.update(clean=None, flags=["unit_unresolved" if reason == "unknown_unit" else "unit_mismatch"],
                      quality="invalid")
            st["uncertainty"] = f"Unit conversion not performed ({reason}): source={src_label!r}, target={target_label!r}."
            st["actions"].append("unit_conversion_refused")
            _event(events, ctx, "unit_conversion_refused", raw, None, reason=reason,
                   source_unit=src_label, target_unit=target_label, dimension_source=conv.get("source_dimension"),
                   dimension_target=conv.get("target_dimension"))
            return st
        converted_value = conv["value"]
        if not conv.get("identity"):
            st["converted"] = True
            st["changed"] = True
            st["actions"].append("unit_converted")
            _event(events, ctx, "unit_convert", raw, decimal_to_text(converted_value),
                   reason="explicit target unit for field/metric",
                   raw_numeric=decimal_to_text(value), source_unit=conv.get("source_label"),
                   target_unit=conv.get("target_label"), factor=conv.get("factor"), offset=conv.get("offset"),
                   dimension=conv.get("dimension"), formula=conv.get("formula"),
                   inverse={"description": "base = value * factor + offset; target = (base - target_offset)/target_factor",
                            "source_to_base_factor": conv.get("factor") if conv.get("dimension") != "temperature" else "affine",
                            "exact_symbolic_result": decimal_to_text(converted_value),
                            "inexact_division_under_decimal_context": conv.get("inexact_division", False)})
            if conv.get("inexact_division"):
                st["flags"].append("repeating_decimal_under_context")
        else:
            # Same unit symbol; no numeric edit.
            st["target_unit"] = target_label
        st["unit_output"] = target_label
    else:
        # No target: record the original unit label but do not silently relabel/convert.
        if source_raw:
            label, info = converter.identify(source_raw)
            st["source_unit"] = label
            if info is None:
                st["flags"].append("unit_label_unrecognized_no_conversion_requested")
    # QC bounds (in target unit when declared).
    if not st.get("flags") or st.get("quality") != "invalid":
        min_v = _to_decimal_bound(spec.get("min")) if spec.get("min") is not None else None
        max_v = _to_decimal_bound(spec.get("max")) if spec.get("max") is not None else None
        qc_unit = spec.get("qc_unit") or spec.get("unit")
        bound_unit = qc_unit if isinstance(qc_unit, str) and qc_unit.strip() else None
        if bound_unit and target_label:
            label_b, info_b = converter.identify(bound_unit)
            label_t, info_t = converter.identify(target_label)
            if label_b != label_t:
                if min_v is not None:
                    c = converter.convert(min_v, bound_unit, target_label)
                    if c.get("ok"):
                        min_v = c["value"]
                    else:
                        st["flags"].append("qc_bound_unit_unconvertible")
                        min_v = None
                if max_v is not None:
                    c = converter.convert(max_v, bound_unit, target_label)
                    if c.get("ok"):
                        max_v = c["value"]
                    else:
                        st["flags"].append("qc_bound_unit_unconvertible")
                        max_v = None
        min_inc = bool(spec.get("min_inclusive", True))
        max_inc = bool(spec.get("max_inclusive", True))
        low_out = min_v is not None and (converted_value < min_v or (converted_value == min_v and not min_inc))
        high_out = max_v is not None and (converted_value > max_v or (converted_value == max_v and not max_inc))
        if low_out or high_out:
            st["out_of_range"] = True
            side = "low" if low_out else "high"
            st["flags"].append(f"qc_out_of_range_{side}")
            boundary = min_v if low_out else max_v
            action = spec.get("outlier_action") or policy.get("default_outlier_action", "flag")
            # Normalize again defensively.
            act = str(action).strip().casefold().replace("-", "_")
            aliases = {"retain": "flag", "keep": "flag", "retain_flag": "flag", "flag_only": "flag",
                       "exclude": "exclude_value", "null": "exclude_value", "invalidate": "exclude_value",
                       "set_null": "exclude_value", "set_missing": "exclude_value",
                       "exclude_row": "drop_row", "remove_row": "drop_row", "drop": "drop_row",
                       "clamp": "cap", "clip": "cap", "winsorize": "cap"}
            act = aliases.get(act, act)
            if act not in ("flag", "exclude_value", "drop_row", "cap"):
                if "impute" in act or act in ("mean", "median"):
                    st["flags"].append("imputation_not_permitted")
                else:
                    st["flags"].append("unknown_outlier_action_defaulted_to_flag")
                act = "flag"
            _event(events, ctx, "qc_out_of_range", raw, decimal_to_text(converted_value),
                   reason=f"value {side} of declared QC bound",
                   side=side, value=decimal_to_text(converted_value), bound=decimal_to_text(boundary) if boundary is not None else None,
                   min=decimal_to_text(min_v) if min_v is not None else None, max=decimal_to_text(max_v) if max_v is not None else None,
                   unit=target_label, decision=act)
            if act == "exclude_value":
                st["actions"].append("qc_exclude_value_set_null")
                st["clean"] = None
                st["value_decimal"] = None
                st["quality"] = "invalid"
                st["changed"] = True
                st["uncertainty"] = "Explicit QC rule masks this out-of-range value as missing; no imputation."
                return st
            if act == "drop_row":
                st["actions"].append("qc_drop_row")
                st["force_drop_row"] = True
                st["quality"] = "invalid_qc_drop_row"
            elif act == "cap":
                new_v = boundary if boundary is not None else converted_value
                st["actions"].append("qc_capped")
                st["changed"] = True
                st["uncertainty"] = "Explicit QC rule capped the value to its declared boundary."
                _event(events, ctx, "qc_cap", decimal_to_text(converted_value), decimal_to_text(new_v),
                       reason="explicit outlier action cap", side=side, bound=decimal_to_text(new_v),
                       unit=target_label)
                converted_value = new_v
            else:
                st["actions"].append("qc_flagged_value_retained")
                st["quality"] = "valid_flagged"
                st["uncertainty"] = "Value is outside the explicit QC range and was retained with a flag; not imputed."
    # Explicit rounding only.
    if st.get("quality") != "invalid" and spec.get("decimals") is not None:
        before = converted_value
        try:
            rounded, mode_name = _round_decimal(converted_value, int(spec["decimals"]), spec.get("rounding"))
            if rounded != before:
                st["changed"] = True
                st["rounded"] = True
                st["actions"].append("rounded_by_declared_precision")
                _event(events, ctx, "round_decimal", decimal_to_text(before), decimal_to_text(rounded),
                       reason=f"explicit {int(spec['decimals'])} decimal-place rule", rounding_mode=mode_name)
            converted_value = rounded
        except Exception as exc:
            st["flags"].append("rounding_failed_preserved_exact")
            st["uncertainty"] = f"Rounding rule could not be applied ({exc}); exact converted value retained."
    # Representation normalization is a change only if raw text is not already the canonical number.
    if st.get("clean") is not None:
        # This branch is only reached after a successful numeric parse above.
        pass
    if not st.get("actions") or (st.get("clean") is not None):
        pass
    if not st.get("force_drop_row"):
        st["clean"] = number_for_json(converted_value) if st.get("quality") != "invalid" else None
        if st.get("quality") != "invalid":
            st["value_decimal"] = decimal_to_text(converted_value)
            # Preserve significant trailing zeros for the CSV projection (e.g. 1.20 -> 1.20).
            st["display"] = format(converted_value, "f")
    else:
        st["clean"] = number_for_json(converted_value)
        st["value_decimal"] = decimal_to_text(converted_value)
        st["display"] = format(converted_value, "f")
    canonical_raw = decimal_to_text(value)
    raw_trim = repair_mojibake(raw_to_text(raw)).strip()
    # Log numeric representation normalization only when raw spelling was not already canonical.
    if not st.get("changed") and raw_trim != canonical_raw and not (raw_trim == "" and cls["class"] != "candidate"):
        st["changed"] = True
        st["actions"].append("numeric_representation_normalized")
        _event(events, ctx, "numeric_normalize", raw, decimal_to_text(converted_value),
               reason="canonical decimal representation; numeric value unchanged by normalization",
               locale=locale, parsed_decimal=canonical_raw,
               representation_only=(decimal_to_text(converted_value) == canonical_raw))
    elif st.get("converted") or st.get("rounded") or st.get("out_of_range"):
        st["changed"] = True
    return st


def _clean_date(raw: Any, spec: Dict[str, Any], policy: Dict[str, Any], events: List[Dict[str, Any]],
                ctx: Dict[str, Any], locale_hint: Optional[str] = None) -> Dict[str, Any]:
    typ = spec.get("type", "date")
    st = _new_state(raw, typ, ctx["logical_field"], ctx.get("metric"))
    cls = classify_token(raw, spec, policy)
    if cls["class"] != "candidate":
        st.update(clean=None, missing_class=cls["class"], quality="missing")
        return st
    if spec.get("excel_serial"):
        probe_num = parse_numeric_cell(cls["text"], "dot")
        if probe_num.get("ok"):
            try:
                base = datetime(1899, 12, 30)
                dt = base + timedelta(days=float(probe_num["value"]))
                res = {"ok": True, "value": dt.date().isoformat() if typ != "datetime" else dt.isoformat(),
                       "format": "Excel 1900-date serial (origin 1899-12-30)", "has_timezone": False}
            except Exception:
                res = {"ok": False, "reason": "invalid_excel_serial"}
        else:
            res = {"ok": False, "reason": "invalid_excel_serial"}
    else:
        res = canonical_date(cls["text"], spec.get("date_formats"), kind="datetime" if typ == "datetime" else "date",
                             locale_hint=spec.get("date_order") or locale_hint)
    if not res.get("ok"):
        retain_raw = bool(policy.get("_retain_unparseable_raw")) or norm_key(str(spec.get("date_invalid_action") or spec.get("invalid_date_action") or "")) in ("retainraw", "keepraw", "retainoriginal")
        if retain_raw:
            st.update(clean=repair_mojibake(norm_space(raw)).strip(), parse_error=True,
                      flags=[res.get("reason", "date_parse_error"), "raw_retained_by_rule"],
                      quality="invalid_retained_raw")
            st["actions"].append("retain_unparseable_raw_by_rule")
            st["uncertainty"] = f"Date could not be normalized ({res.get('reason')}); explicit workorder says retain original token, so the non-ISO raw value remains in the cleaned cell and is flagged."
        else:
            st.update(clean=None, parse_error=True, flags=[res.get("reason", "date_parse_error")], quality="invalid")
            st["actions"].append("date_not_guessed")
            st["uncertainty"] = f"Date was not normalized: {res.get('reason')}; original token is retained in audit and cleaned value is null."
        _event(events, ctx, "date_parse_error", raw, None, reason=res.get("reason"))
        return st
    st["clean"] = res["value"]
    target_tz = spec.get("target_timezone")
    if typ == "datetime" and target_tz and res.get("has_timezone"):
        try:
            dt = datetime.fromisoformat(str(st["clean"]).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                tzname = str(target_tz).strip()
                if tzname.upper() in ("UTC", "Z", "GMT"):
                    tz = timezone.utc
                    label = "UTC"
                else:
                    try:
                        from zoneinfo import ZoneInfo
                        tz = ZoneInfo(tzname)
                    except Exception:
                        tz = timezone(timedelta(hours=float(tzname)))
                    label = tzname
                converted_dt = dt.astimezone(tz)
                new_val = converted_dt.isoformat(timespec="seconds") if not converted_dt.microsecond else converted_dt.isoformat()
                if new_val != st["clean"]:
                    old_val = st["clean"]
                    st["clean"] = new_val
                    st["changed"] = True
                    st["actions"].append("datetime_converted_declared_timezone")
                    _event(events, ctx, "datetime_timezone_convert", old_val, new_val,
                           reason=f"explicit target timezone {target_tz}", target_timezone=label)
        except Exception as exc:
            st["flags"].append("timezone_conversion_failed_preserved_iso")
            st["uncertainty"] = f"Declared timezone conversion could not be applied ({exc}); original ISO offset retained."
    st["format"] = res.get("format")
    st["has_timezone"] = res.get("has_timezone")
    raw_s = norm_space(raw)
    if raw_s != res["value"]:
        st["changed"] = True
        st["actions"].append("date_normalized_iso")
        _event(events, ctx, "date_normalize", raw, res["value"], reason="declared/recognized unambiguous date format",
               source_format=res.get("format"))
    return st


def _clean_unit_text(raw: Any, spec: Dict[str, Any], policy: Dict[str, Any], converter: UnitConverter,
                     events: List[Dict[str, Any]], ctx: Dict[str, Any]) -> Dict[str, Any]:
    st = _new_state(raw, "unit", ctx["logical_field"], ctx.get("metric"))
    if raw is None:
        st.update(clean=None, missing_class="missing_blank", quality="missing")
        return st
    cls = classify_token(raw, spec, policy)
    if cls["class"] != "candidate":
        st.update(clean=None, missing_class=cls["class"], quality="missing")
        return st
    repaired = norm_space(raw)
    label, info = converter.identify(repaired)
    st["clean"] = label
    st["unit_recognized"] = info is not None
    st["unit_info"] = info
    if info is None:
        st["flags"].append("unrecognized_unit_label")
    if label != raw_to_text(raw).strip():
        st["changed"] = True
        st["actions"].append("unit_label_normalized")
        _event(events, ctx, "unit_label_normalize", raw, label,
               reason="Unicode micro-sign/whitespace normalization of unit label; numeric value not changed")
    return st


# ---------------------------------------------------------------------------
# Column/table context
# ---------------------------------------------------------------------------

METRIC_NAMES = {"metric", "measure", "measurement", "measurand", "parameter", "analyte", "variable", "field", "indicator", "test", "item", "quantity", "measurementname"}
VALUE_NAMES = {"value", "result", "measurementvalue", "numericvalue", "reading", "mean", "measurementresult", "numericresult", "reportedvalue", "val"}
UNIT_NAMES = {"unit", "units", "uom", "unitofmeasure", "measurementunit"}
KEY_NAMES = {"id", "sampleid", "specimenid", "subjectid", "participantid", "patientid", "recordid", "measurementid", "observationid", "batchid", "lotid", "stationid", "siteid", "replicateid", "replicate", "rep", "trialid", "timepoint", "timestamp", "date", "time", "metric"}


def _role_for(header: str, spec: Optional[Dict[str, Any]]) -> Optional[str]:
    if spec and spec.get("role"):
        return spec["role"]
    nk = norm_key(header)
    if nk in {norm_key(x) for x in METRIC_NAMES}:
        return "metric"
    if nk in {norm_key(x) for x in VALUE_NAMES}:
        return "value"
    if nk in {norm_key(x) for x in UNIT_NAMES}:
        return "unit"
    if nk in {"primarykey", "samplenumber", "specimen", "sample", "samplecode"}:
        return "identifier"
    return None


def _infer_type(values: Sequence[Any], header: str, spec: Optional[Dict[str, Any]], role: Optional[str],
                is_long_value: bool, locale: str, converter: UnitConverter) -> str:
    if spec and spec.get("type") in ("numeric", "string", "date", "datetime", "boolean"):
        return spec["type"]
    if is_long_value:
        return "numeric"
    if role in ("identifier", "primary_key", "metric", "unit"):
        return "string"
    low = norm_space(header).casefold()
    if any(t in low for t in ("timestamp", "datetime", "created_at", "updated_at", "collected_at", "sampled_at", "observed_at", "时间戳")):
        return "datetime"
    if re.search(r"(?:\bdate\b|\bday\b|日期|采样日|测定日)", low) or low in ("time", "date", "timestamp"):
        return "date" if "time" not in low or "date" in low else "datetime"
    nonmissing = []
    for raw in values[:500]:
        if raw is None or raw_to_text(raw).strip() == "":
            continue
        cls = classify_token(raw, spec or {}, {"missing_tokens": ["na", "n/a", "nan", "null", "none"], "not_measured_tokens": [], "below_detection_tokens": [], "above_limit_tokens": [], "default_sentinels": ["-999", "-9999", "-99999"]})
        if cls["class"] != "candidate":
            continue
        nonmissing.append(raw_to_text(raw))
    if len(nonmissing) >= 1:
        num_ok = sum(1 for x in nonmissing if parse_numeric_cell(x, locale).get("ok"))
        date_like = sum(1 for x in nonmissing if re.match(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T ].*)?$", x.strip()))
        if date_like / len(nonmissing) >= 0.8 and len(nonmissing) >= 2:
            return "date"
        if num_ok / len(nonmissing) >= 0.6:
            return "numeric"
    return "string"


def _infer_date_locale(values: Sequence[Any]) -> Optional[str]:
    dmy = mdy = 0
    for raw in values[:500]:
        s = norm_space(raw)
        m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 and b <= 12:
            dmy += 1
        elif b > 12 and a <= 12:
            mdy += 1
    if dmy and not mdy:
        return "DMY"
    if mdy and not dmy:
        return "MDY"
    return None


def build_table_context(raw: Dict[str, Any], store: SpecStore, converter: UnitConverter) -> Dict[str, Any]:
    col_infos: List[Dict[str, Any]] = []
    used: Dict[str, int] = {}
    for raw_h in raw["headers_raw"]:
        base, embedded_unit = split_header_unit(raw_h, converter)
        spec = store.lookup(raw_h) or store.lookup(base, base)
        canonical = spec["name"] if spec else norm_space(base)
        canonical = canonical or "column"
        if canonical in used:
            used[canonical] += 1
            canonical = f"{canonical}__{used[canonical]}"
        else:
            used[canonical] = 1
        role = _role_for(base, spec) or _role_for(raw_h, spec)
        col_infos.append({
            "column": canonical, "raw_header": raw_h, "header_base": base,
            "embedded_unit": embedded_unit, "spec": spec,
            "role": role, "type": None, "locale": None, "date_locale": None,
        })
    # Column values.
    for ci in col_infos:
        vals = [r.get(ci["raw_header"]) for r in raw["rows_raw"]]
        ci["locale"] = infer_numeric_locale(vals, raw.get("delimiter"))
        ci["date_locale"] = _infer_date_locale(vals)
    by_role = defaultdict(list)
    for ci in col_infos:
        if ci["role"]:
            by_role[ci["role"]].append(ci)
    metric_ci = None
    value_ci = None
    unit_ci = None
    for role, target in (("metric", "metric"), ("value", "value"), ("unit", "unit")):
        candidates = by_role.get(role, [])
        if candidates:
            ci = candidates[0]
            # A spec explicitly naming "metric"/"value"/"unit" role wins; otherwise name/role already matched.
            if target == "metric":
                metric_ci = ci
            elif target == "value":
                value_ci = ci
            else:
                unit_ci = ci
    is_long = False
    if metric_ci and value_ci:
        # Confirm that metric values resolve to at least one declared metric spec, or roles were explicit.
        resolved = 0
        observed = set()
        for r in raw["rows_raw"][:500]:
            mv = norm_space(r.get(metric_ci["raw_header"]))
            if mv and mv not in observed:
                observed.add(mv)
                if store.lookup(mv) is not None:
                    resolved += 1
        explicit_roles = bool(metric_ci["spec"] and metric_ci["spec"].get("role") == "metric") and bool(value_ci["spec"] and value_ci["spec"].get("role") == "value")
        if resolved > 0 or explicit_roles or not store.field_specs():
            is_long = True
    # Determine types for ordinary columns. Dynamic long value type is decided per row spec.
    for ci in col_infos:
        vals = [r.get(ci["raw_header"]) for r in raw["rows_raw"]]
        if is_long and ci is value_ci:
            ci["type"] = "numeric"
            ci["is_long_value"] = True
        elif is_long and ci is unit_ci:
            ci["type"] = "unit"
            ci["is_long_unit"] = True
        else:
            ci["type"] = _infer_type(vals, ci["header_base"], ci["spec"], ci["role"], False, ci["locale"], converter)
    return {
        "columns": [c["column"] for c in col_infos], "col_infos": col_infos,
        "is_long": is_long, "metric_col": metric_ci["column"] if (is_long and metric_ci) else None,
        "value_col": value_ci["column"] if (is_long and value_ci) else None,
        "unit_col": unit_ci["column"] if (is_long and unit_ci) else None,
        "metric_ci": metric_ci, "value_ci": value_ci, "unit_ci": unit_ci,
    }


def _metric_spec_for_row(metric_display: Any, store: SpecStore, fallback: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    mtext = norm_space(metric_display) if metric_display is not None else ""
    ms = store.lookup(mtext) if mtext else None
    if ms is not None:
        return dict(ms), ms
    return dict(fallback or {}), None


def clean_raw_table(raw: Dict[str, Any], store: SpecStore, converter: UnitConverter,
                    policy: Dict[str, Any], warnings: List[Dict[str, Any]],
                    uncertainties: List[Dict[str, Any]]) -> Dict[str, Any]:
    table_name = raw["name"]
    ctx_table = build_table_context(raw, store, converter)
    col_infos: List[Dict[str, Any]] = ctx_table["col_infos"]
    columns: List[str] = ctx_table["columns"]
    by_column = {c["column"]: c for c in col_infos}
    events: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []
    table_notes = list(raw.get("notes", []))
    for note in table_notes:
        if note.get("action") in ("mojibake_repaired", "encoding_fallback", "encoding_detection", "text_normalized", "control_chars_removed", "decoded_bytes", "encoding_replacement"):
            # Actual per-table representation events are added later by orchestrator from snapshot notes.
            pass
    # Explicitly resolve declared primary keys against actual canonical column names.
    resolved_pk: Optional[List[str]] = None
    pk_path: Optional[str] = None
    for decl in store.primary_key_declarations:
        vals = decl.get("value") or []
        mapped: List[str] = []
        for v in vals:
            s = store.lookup(str(v))
            target = s["name"] if s else None
            if target in columns:
                mapped.append(target)
                continue
            # match canonical column name or raw header
            found = None
            for ci in col_infos:
                if norm_key(v) in (norm_key(ci["column"]), norm_key(ci["raw_header"]), norm_key(ci["header_base"])):
                    found = ci["column"]
                    break
            if found:
                mapped.append(found)
        if mapped and len(mapped) == len(vals):
            if resolved_pk is None:
                resolved_pk, pk_path = mapped, decl.get("path")
    # Role/naming-based inferred key (used only when no explicit declaration resolves).
    inferred: List[str] = []
    role_pk = [ci["column"] for ci in col_infos if ci["role"] == "primary_key"]
    if role_pk:
        inferred = list(dict.fromkeys(role_pk))
    else:
        for ci in col_infos:
            if ci["role"] in ("identifier", "time"):
                if ci["column"] not in inferred:
                    inferred.append(ci["column"])
        name_candidates: List[str] = []
        for ci in col_infos:
            nk = norm_key(ci["column"])
            if nk in {norm_key(x) for x in KEY_NAMES} or re.search(r"(?:collectedat|sampledat|createdat|updatedat|timestamp|timepoint)$", nk):
                if ci["column"] not in name_candidates:
                    name_candidates.append(ci["column"])
        general_ids = {"id", "recordid", "measurementid", "observationid", "rowid", "index", "serialno", "serialnumber"}
        specific = [c for c in name_candidates if norm_key(c) not in general_ids]
        chosen_names = specific if specific else name_candidates
        if inferred:
            # With explicit identifier roles, add only time-like names (not every *_id column).
            for c in chosen_names:
                ci_match = next((ci for ci in col_infos if ci["column"] == c), None)
                nk = norm_key(c)
                is_time = bool(re.search(r"(?:date|time|timestamp|collectedat|sampledat|createdat|updatedat|timepoint)$", nk))
                if is_time and c not in inferred:
                    inferred.append(c)
        else:
            inferred = chosen_names
    if ctx_table["is_long"]:
        special = ctx_table["metric_col"]
        if special and special not in inferred:
            inferred.append(special)
    if resolved_pk:
        key_columns, key_basis = resolved_pk, "explicit_dictionary_or_rules:" + str(pk_path)
    else:
        key_columns, key_basis = inferred, "inferred_from_identifiers_and_long_format"
    for ci in col_infos:
        if ci["column"] in key_columns and ci["type"] == "numeric":
            # Identifier columns remain text to preserve leading zeros.
            ci["type"] = "string"
            ci["role"] = ci["role"] or "identifier"
    # Row loop.
    seen_metrics_missing: set = set()
    for row_idx, raw_row in enumerate(raw["rows_raw"], start=1):
        record_id = f"{table_name}:{row_idx}"
        metric_display_for_row: Optional[str] = None
        metric_canonical_for_row: Optional[str] = None
        row_unit_raw: Optional[str] = None
        if ctx_table["is_long"]:
            mi = ctx_table["metric_ci"]
            mv = raw_row.get(mi["raw_header"])
            # Resolve metric before value cells; clean in its original column turn below.
            repaired = unicodedata.normalize("NFKC", repair_mojibake(raw_to_text(mv))).strip()
            metric_display_for_row = re.sub(r"\s+", " ", repaired)
            ms = store.lookup(metric_display_for_row) if metric_display_for_row else None
            metric_canonical_for_row = ms["name"] if ms else metric_display_for_row
            if ctx_table["unit_ci"]:
                row_unit_raw = raw_to_text(raw_row.get(ctx_table["unit_ci"]["raw_header"]))
        data: "OrderedDict[str, Any]" = OrderedDict()
        states: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        for ci in col_infos:
            col = ci["column"]
            raw_val = raw_row.get(ci["raw_header"])
            # Dynamic long-table value column: use per-metric rule.
            if ctx_table["is_long"] and col == ctx_table["value_col"]:
                spec, matched = _metric_spec_for_row(metric_display_for_row, store, ci["spec"])
                if matched is None:
                    # Fall back to field-level value spec if any.
                    if not ci["spec"]:
                        spec = {}
                    if metric_display_for_row and metric_display_for_row not in seen_metrics_missing and store.field_specs():
                        seen_metrics_missing.add(metric_display_for_row)
                        warnings.append({"code": "metric_spec_not_found", "table": table_name,
                                         "metric": metric_display_for_row,
                                         "message": "No explicit per-metric rule; field-level defaults used."})
                metric_label = metric_canonical_for_row or metric_display_for_row or "<missing_metric>"
                logical = f"{col}[{metric_label}]"
                ctx = {"table": table_name, "record_id": record_id, "source_row": row_idx, "column": col,
                       "logical_field": logical, "metric": metric_label,
                       "spec_sources": spec.get("sources", [])}
                st = _clean_numeric(raw_val, spec, ci["locale"], converter, policy, events, ctx,
                                    header_unit=ci["embedded_unit"], row_unit=row_unit_raw,
                                    unit_column_present=bool(ctx_table["unit_col"]))
                # Keep a reference to dynamic spec for report/unit metadata.
                st["metric_spec_found"] = matched is not None
                st["column_spec"] = spec
                # Even if the numeric cell is missing/invalid, a recognized row unit can still be
                # projected to the metric's declared canonical unit label. No numeric conversion
                # or imputation is implied for a null value.
                if ctx_table["unit_col"] and not st.get("unit_output") and row_unit_raw:
                    tgt = spec.get("target_unit")
                    if isinstance(tgt, str) and tgt.strip():
                        _, src_info = converter.identify(row_unit_raw)
                        if src_info is not None:
                            st["unit_output"] = repair_mojibake(tgt).strip()
                # Update metric-typed unit output later in unit column cell.
                states[col] = st
                data[col] = st.get("clean")
                continue
            spec = ci["spec"] or {}
            logical = col
            ctx = {"table": table_name, "record_id": record_id, "source_row": row_idx, "column": col,
                   "logical_field": logical, "metric": metric_canonical_for_row if (ctx_table["is_long"] and col == ctx_table["metric_col"]) else None,
                   "spec_sources": spec.get("sources", [])}
            # Unit column of a long table: recognize label; target label is assigned after value conversion.
            if ctx_table["is_long"] and col == ctx_table["unit_col"]:
                st = _clean_unit_text(raw_val, spec, policy, converter, events, ctx)
                states[col] = st
                data[col] = st.get("clean")
                continue
            typ = ci["type"]
            if typ == "numeric":
                st = _clean_numeric(raw_val, spec, ci["locale"], converter, policy, events, ctx,
                                    header_unit=ci["embedded_unit"], row_unit=None,
                                    unit_column_present=False)
            elif typ in ("date", "datetime"):
                st = _clean_date(raw_val, spec, policy, events, ctx, locale_hint=ci["date_locale"])
            elif typ == "boolean":
                st = _clean_boolean(raw_val, spec, policy)
            else:
                st = _clean_string(raw_val, spec, policy, events, ctx)
            # Record field-level metadata for reporting.
            st["field_spec"] = spec
            st["column_type"] = typ
            states[col] = st
            data[col] = st.get("clean")
        # For long tables, propagate target unit label from value cell into unit column output.
        if ctx_table["is_long"] and ctx_table["unit_col"]:
            vcol = ctx_table["value_col"]
            ucol = ctx_table["unit_col"]
            vst = states.get(vcol, {})
            ust = states.get(ucol, {})
            if vst.get("unit_output"):
                old_label = data.get(ucol)
                new_label = vst["unit_output"]
                data[ucol] = new_label
                if norm_space(old_label) != norm_space(new_label):
                    ust["changed"] = True
                    ust["actions"].append("unit_label_set_to_declared_target")
                    # Log under the value cell's conversion context, not as an extra numeric conversion.
                    _event(events, {"table": table_name, "record_id": record_id, "source_row": row_idx,
                                    "column": ucol, "logical_field": ucol, "metric": vst.get("metric")},
                           "unit_label_set_target", old_label, new_label,
                           reason="row value converted to the metric's declared target unit")
                ust["clean"] = new_label
                if not ust.get("quality") == "missing":
                    ust["quality"] = "valid"
                    ust["missing_class"] = None
            # If value was unresolved due to missing unit, keep row missing class on unit column.
            if vst.get("flags") and "unit_unresolved" in vst["flags"] and ust.get("quality") != "missing":
                ust["flags"].append("unit_unresolved_for_value")
        force_drop = any(s.get("force_drop_row") for s in states.values())
        rec = {
            "record_id": record_id, "table": table_name, "source_row": row_idx,
            "data": data, "states": states, "order": 0,
            "force_drop_qc": force_drop, "outcome": "removed_qc_invalid" if force_drop else "candidate",
            "kept_record_id": None, "drop_reason": "explicit_qc_drop_row_rule" if force_drop else None,
            "duplicate_group": None, "quality_flags": [],
        }
        if force_drop:
            drop_fields = [c for c, s in states.items() if s.get("force_drop_row")]
            _event(events, {"table": table_name, "record_id": record_id, "source_row": row_idx,
                            "column": drop_fields[0], "logical_field": drop_fields[0],
                            "metric": states.get(ctx_table.get("value_col") or "", {}).get("metric")},
                   "row_drop_qc", json.dumps([states[c].get("raw") for c in drop_fields], ensure_ascii=False),
                   None, reason="explicit per-metric outlier action drop_row", fields=drop_fields)
        records.append(rec)
    # Source-level representation notes.
    rep_events: List[Dict[str, Any]] = []
    for note in table_notes:
        if note.get("action") in ("mojibake_repaired", "text_normalized", "control_chars_removed", "bom_removed",
                                  "decoded_bytes", "encoding_fallback", "encoding_detected", "encoding_replacement"):
            rep_events.append({"table": table_name, "action": note.get("action"), **{k: v for k, v in note.items() if k != "action"}})
    return {
        "name": table_name, "path": raw.get("path"), "raw": raw,
        "columns": columns, "col_infos": col_infos, "kind": "long" if ctx_table["is_long"] else "wide",
        "metric_col": ctx_table["metric_col"], "value_col": ctx_table["value_col"], "unit_col": ctx_table["unit_col"],
        "records": records, "events": events, "representation_events": rep_events,
        "key_columns": key_columns, "key_basis": key_basis,
        "n_raw_rows": len(raw["rows_raw"]), "delimiter": raw.get("delimiter"),
        "raw_notes": table_notes, "shape_errors": raw.get("shape_errors", []),
    }


# ---------------------------------------------------------------------------
# Cross-table grouping and deduplication
# ---------------------------------------------------------------------------

def _norm_key_value(value: Any, typ: str) -> Tuple[str, str]:
    if value is None:
        return "", ""
    if typ == "numeric":
        p = parse_numeric_cell(value, "dot")
        if p.get("ok"):
            c = decimal_to_text(p["value"])
            return c, c
    s = unicodedata.normalize("NFKC", str(value)).casefold()
    strict = re.sub(r"\s+", " ", s).strip()
    loose = re.sub(r"[\s_\-–—/]+", "", strict)
    # Numeric-looking identifiers such as 001 / 1.0 are compared numerically in the loose view.
    if re.fullmatch(r"[+-]?\d+(?:\.0+)?", loose):
        try:
            dv = Decimal(loose)
            if dv == dv.to_integral_value():
                loose = str(int(dv))
        except Exception:
            pass
    return strict, loose


def _cell_signature(st: Dict[str, Any]) -> Any:
    if st.get("type") == "numeric":
        if st.get("value_decimal") is not None:
            return ["number", st.get("value_decimal")]
        cls = st.get("missing_class")
        if cls in ("left_censored", "right_censored"):
            return ["censored", cls, st.get("limit")]
        if st.get("parse_error") or st.get("out_of_range") or st.get("flags") and any(f.startswith("unit_") for f in st.get("flags", [])):
            return ["invalid", st.get("quality"), tuple(sorted(st.get("flags", [])))]
        return ["missing", cls or st.get("quality")]
    if st.get("clean") is None:
        return ["missing", st.get("missing_class") or st.get("quality")]
    return ["value", st.get("type"), json.dumps(st.get("clean"), ensure_ascii=False, sort_keys=True)]


def _row_signature(rec: Dict[str, Any], columns: Sequence[str]) -> Tuple[Any, ...]:
    return tuple(_cell_signature(rec["states"].get(c, {})) for c in columns)


def _row_completeness(rec: Dict[str, Any], columns: Sequence[str]) -> Tuple[int, int, int]:
    nonmissing = sum(1 for c in columns if rec["data"].get(c) is not None)
    invalid = sum(1 for c in columns if rec["states"].get(c, {}).get("parse_error") or rec["states"].get(c, {}).get("quality") == "invalid")
    changed = sum(1 for c in columns if rec["states"].get(c, {}).get("changed"))
    return nonmissing, invalid, changed


def _is_annotation_column(col: str, spec: Optional[Dict[str, Any]]) -> bool:
    """Free-text notes are provenance, not measured observations for duplicate conflicts."""
    if spec and spec.get("role") in ("primary_key", "identifier", "metric", "unit", "value"):
        return False
    nk = norm_key(col)
    if nk in ("note", "notes", "comment", "comments", "remark", "remarks", "memo", "description",
              "sourcenote", "sourcenotes", "qcnote", "auditnote", "explanation", "备注", "说明", "注释"):
        return True
    return bool(re.search(r"(?:^|_)(?:note|notes|comment|comments|remark|remarks|memo|annotation)$", col.casefold()))


def _policy_words(val: Any) -> str:
    if isinstance(val, str):
        return norm_key(val)
    if isinstance(val, dict):
        return norm_key(json.dumps(val, ensure_ascii=False))
    if isinstance(val, list):
        return norm_key(" ".join(str(x) for x in val))
    return ""


def _select_survivor(cands: List[Dict[str, Any]], columns: Sequence[str], keep_policy: str,
                     source_priority: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    kp = norm_key(keep_policy)
    if kp in ("last", "latest", "keep last", "keep_last", "lastrow", "mostrecent", "latestrow"):
        return max(cands, key=lambda r: r.get("order", 0))
    if kp in ("first", "earliest", "keep first", "keep_first", "firstrow", "oldest", "earliestrow"):
        return min(cands, key=lambda r: r.get("order", 0))
    if source_priority:
        priorities = {norm_key(x): i for i, x in enumerate(source_priority)}
    else:
        priorities = {}
    def score(rec: Dict[str, Any]):
        nonmissing, invalid, changed = _row_completeness(rec, columns)
        prio = priorities.get(norm_key(rec.get("table", "")), len(priorities) + 1000)
        # Lower tuple wins.
        if kp in ("prefersource", "sourcepriority", "sourceorder"):
            return (prio, -nonmissing, invalid, rec.get("order", 0), changed)
        if "leastchanged" in kp or "minimalfix" in kp:
            return (-nonmissing, invalid, changed, rec.get("order", 0), prio)
        # most_complete (default), earliest/first tie-breakers: complete -> valid -> earlier first.
        return (-nonmissing, invalid, rec.get("order", 0), changed, prio)
    return min(cands, key=score)


def _group_records(tables: List[Dict[str, Any]], profile: Dict[str, Any], store: SpecStore,
                   policy: Dict[str, Any], warnings: List[Dict[str, Any]],
                   uncertainties: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    # Build groups by identical ordered schema.
    relation = norm_key(str(profile.get("relation", "")))
    groups: List[Dict[str, Any]] = []
    if relation == "concatall":
        all_cols: List[str] = []
        for t in tables:
            for c in t["columns"]:
                if c not in all_cols:
                    all_cols.append(c)
        if tables:
            groups.append({"name": profile.get("primary_name") or tables[0]["name"], "columns": all_cols,
                           "tables": tables, "kind": "concat_all"})
    else:
        by_schema: "OrderedDict[Tuple[str, ...], List[Dict[str, Any]]]" = OrderedDict()
        for t in tables:
            annotation_for_t = {ci["column"] for ci in t.get("col_infos", []) if _is_annotation_column(ci["column"], ci.get("spec"))}
            core_schema = tuple(c for c in t["columns"] if c not in annotation_for_t)
            # Only optional annotation columns differ -> same scientific table schema.
            # If every column is annotation-like, keep the full schema as its key.
            schema_key = core_schema if core_schema else tuple(t["columns"])
            by_schema.setdefault(schema_key, []).append(t)
        for schema, ts in by_schema.items():
            name = ts[0]["name"] if len(ts) == 1 else "+".join(x["name"] for x in ts)
            union_cols: List[str] = []
            for t in ts:
                for c in t["columns"]:
                    if c not in union_cols:
                        union_cols.append(c)
            groups.append({"name": name, "columns": union_cols, "tables": ts, "kind": "concat" if len(ts) > 1 else "single"})
    output_groups: List[Dict[str, Any]] = []
    all_dup_groups: List[Dict[str, Any]] = []
    global_order = 0
    profile_keys = profile.get("primary_key") or profile.get("primary_keys")
    for gidx, g in enumerate(groups, start=1):
        columns: List[str] = list(g["columns"])
        # Resolve explicit key for this group.
        explicit_raw = profile_keys
        key_basis = "profile.primary_key"
        if not explicit_raw:
            # Prefer a declaration fully resolvable across the group.
            for decl in store.primary_key_declarations:
                vals = decl.get("value") or []
                mapped = []
                for v in vals:
                    sp = store.lookup(str(v))
                    tgt = sp["name"] if sp else None
                    if tgt not in columns:
                        found = None
                        for t in g["tables"]:
                            for ci in t["col_infos"]:
                                if norm_key(v) in (norm_key(ci["column"]), norm_key(ci["raw_header"]), norm_key(ci["header_base"])):
                                    found = ci["column"]
                                    break
                            if found:
                                break
                        tgt = found
                    if tgt in columns:
                        mapped.append(tgt)
                if len(mapped) == len(vals) and mapped:
                    explicit_raw = mapped
                    key_basis = "explicit_dictionary_or_rules:" + str(decl.get("path"))
                    break
        if explicit_raw:
            vals = explicit_raw if isinstance(explicit_raw, list) else re.split(r"[,;+|]+", str(explicit_raw))
            key_columns = []
            for v in vals:
                v = str(v).strip()
                if not v:
                    continue
                sp = store.lookup(v)
                cand = sp["name"] if sp and sp["name"] in columns else None
                if not cand:
                    for t in g["tables"]:
                        for ci in t["col_infos"]:
                            if norm_key(v) in (norm_key(ci["column"]), norm_key(ci["raw_header"]), norm_key(ci["header_base"])):
                                cand = ci["column"]
                                break
                        if cand:
                            break
                if cand and cand not in key_columns:
                    key_columns.append(cand)
            if not key_columns:
                key_basis = "no_resolvable_explicit_key"
        else:
            # Inferred keys from first table; include long metric column.
            first = g["tables"][0]
            key_columns = list(first.get("key_columns", []))
            key_basis = first.get("key_basis", "inferred")
            if len(g["tables"]) > 1:
                # If tables differ in inferred keys, intersect is not safe; use first and report.
                key_basis += "+cross_table_same_schema"
        if norm_key(str(profile.get("dedupe", "true"))) in ("false", "0", "none", "off", "no"):
            key_columns = []
            key_basis = "dedupe_disabled_by_profile"
        # Assign deterministic source order across tables.
        candidate_records: List[Dict[str, Any]] = []
        row_map: List[Dict[str, Any]] = []
        for t in g["tables"]:
            for rec in t["records"]:
                rec["order"] = global_order
                global_order += 1
                # ensure schema keys even for concat_all
                for c in columns:
                    if c not in rec["states"]:
                        pst = _new_state(None, "string", c)
                        pst["synthetic_missing_column"] = True
                        pst["quality"] = "not_applicable_column_absent_in_source_table"
                        rec["states"][c] = pst
                    if c not in rec["data"]:
                        rec["data"][c] = None
                if rec["order"] not in [x["order"] for x in candidate_records]:
                    candidate_records.append(rec)
        # Build map column -> type from tables.
        col_type: Dict[str, str] = {}
        annotation_cols: set = set()
        for t in g["tables"]:
            for ci in t["col_infos"]:
                col_type.setdefault(ci["column"], ci["type"])
                if _is_annotation_column(ci["column"], ci.get("spec")):
                    annotation_cols.add(ci["column"])
        # Exclude explicit row-drop QC records from dedupe/output but keep them in row map.
        active: List[Dict[str, Any]] = []
        for rec in candidate_records:
            if rec.get("force_drop_qc"):
                rec["outcome"] = "removed_qc_invalid"
                rec["kept_record_id"] = None
                rec["drop_reason"] = rec.get("drop_reason") or "explicit_qc_drop_row_rule"
                row_map.append({"record_id": rec["record_id"], "table": rec["table"], "source_row": rec["source_row"],
                                "outcome": rec["outcome"], "kept_record_id": None, "group_id": None, "reason": rec["drop_reason"]})
            else:
                active.append(rec)
        # Group candidates by normalized key, strict/loose levels.
        groups_by_key: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        incomplete_key_records: List[Dict[str, Any]] = []
        for rec in active:
            if not key_columns:
                # Full-row equivalence fallback.
                sig = _row_signature(rec, columns)
                kstr = "fullrow:" + sha256_text(json.dumps(sig, ensure_ascii=False, default=str))
                rec["_key_display"] = {}
                rec["_key_match_basis"] = "all_columns_normalized"
            else:
                strict_parts, loose_parts = [], []
                any_missing = False
                for kc in key_columns:
                    st = rec["states"].get(kc, {})
                    val = rec["data"].get(kc)
                    if val is None:
                        any_missing = True
                    strict, loose = _norm_key_value(val, st.get("type", col_type.get(kc, "string")))
                    strict_parts.append(strict)
                    loose_parts.append(loose)
                if any_missing:
                    rec["outcome"] = "kept_incomplete_key"
                    rec["kept_record_id"] = rec["record_id"]
                    rec["drop_reason"] = "incomplete_primary_key_not_grouped"
                    rec["quality_flags"] = list(dict.fromkeys(rec.get("quality_flags", []) + ["incomplete_key"]))
                    incomplete_key_records.append(rec)
                    continue
                kstr = "|".join(loose_parts)
                rec["_key_display"] = {k: rec["data"].get(k) for k in key_columns}
                rec["_key_strict"] = tuple(strict_parts)
                rec["_key_loose"] = tuple(loose_parts)
                rec["_key_match_basis"] = "exact_key_tokens"
            groups_by_key.setdefault(kstr, []).append(rec)
        kept_records: List[Dict[str, Any]] = []
        # Incomplete-key records stay independently.
        for rec in incomplete_key_records:
            kept_records.append(rec)
            row_map.append({"record_id": rec["record_id"], "table": rec["table"], "source_row": rec["source_row"],
                            "outcome": rec["outcome"], "kept_record_id": rec["record_id"], "group_id": None, "reason": rec["drop_reason"]})
        keep_policy_raw = None
        for k in ("keep_policy", "keep", "tie_breaker", "keeppolicy", "tiebreaker"):
            if k in profile:
                keep_policy_raw = profile[k]
                break
        if keep_policy_raw is None:
            for k, v in store.global_rules.items():
                if k in ("keeppolicy", "dedupepolicy", "duplicatepolicy", "tiebreaker", "keep", "retainpriority"):
                    if any(tok in norm_key(k) for tok in ("keep", "tie")):
                        keep_policy_raw = v
                        break
        keep_policy = str(keep_policy_raw or policy.get("default_keep_policy", "most_complete_earliest"))
        conflict_raw = profile.get("conflict_policy") or profile.get("on_conflict")
        if conflict_raw is None:
            for k, v in store.global_rules.items():
                if norm_key(k) in ("conflictpolicy", "onconflict"):
                    conflict_raw = v
                    break
        conflict_policy = norm_key(str(conflict_raw or policy.get("default_conflict_action", "provisional_best_flagged")))
        source_priority = profile.get("source_priority")
        group_seq = 0
        dup_groups_this: List[Dict[str, Any]] = []
        # Process in original order; kept_records should be sorted by original order at end.
        for kstr, members in groups_by_key.items():
            if len(members) == 1:
                rec = members[0]
                rec["outcome"] = "kept"
                rec["kept_record_id"] = rec["record_id"]
                kept_records.append(rec)
                row_map.append({"record_id": rec["record_id"], "table": rec["table"], "source_row": rec["source_row"],
                                "outcome": "kept", "kept_record_id": rec["record_id"], "group_id": None, "reason": None})
                continue
            group_seq += 1
            group_id = f"{sanitize_group_id(g['name'])}-D{group_seq:04d}"
            # Notes/comments often describe a fault or source and may legitimately differ
            # between otherwise identical storage copies. They do not turn a duplicate
            # measurement into a conflicting observation.
            obs_columns = [c for c in columns if c not in annotation_cols and c not in key_columns]
            if not obs_columns:
                obs_columns = [c for c in columns if c not in key_columns] if key_columns else list(columns)
            signatures = {json.dumps(_row_signature(r, obs_columns), ensure_ascii=False, sort_keys=True, default=str) for r in members}
            conflict = len(signatures) > 1
            conflict_selection_policy = keep_policy
            if conflict and conflict_policy in ("keepfirst", "first", "earliest"):
                conflict_selection_policy = "first"
            elif conflict and conflict_policy in ("keeplast", "last", "latest"):
                conflict_selection_policy = "last"
            elif conflict and conflict_policy in ("prefersource", "sourcepriority"):
                conflict_selection_policy = "prefer_source"
            survivor = _select_survivor(members, columns, conflict_selection_policy, source_priority)
            dropped = [r for r in members if r is not survivor]
            # Strict vs loose key evidence.
            if key_columns:
                strict_set = {r.get("_key_strict") for r in members}
                key_match_basis = "exact_normalized_tokens" if len(strict_set) == 1 else "approximate_identifier_tokens"
            else:
                key_match_basis = "all_columns_normalized"
            conflict_fields: List[str] = []
            if conflict:
                base_sig = _row_signature(survivor, obs_columns)
                for idx, c in enumerate(obs_columns):
                    if any(_cell_signature(r["states"].get(c, {})) != base_sig[idx] for r in members if r is not survivor):
                        conflict_fields.append(c)
            classification = "key_conflict" if conflict else ("approximate_duplicate" if key_match_basis == "approximate_identifier_tokens" else "exact_normalized_duplicate")
            review = False
            if conflict:
                if conflict_policy in ("quarantine", "hold", "holdall", "quarantineall", "review"):
                    review = True
                    for r in members:
                        r["outcome"] = "held_conflict_review"
                        r["kept_record_id"] = None
                        r["drop_reason"] = "same_key_conflicting_values_requires_review"
                        r["quality_flags"] = list(dict.fromkeys(r.get("quality_flags", []) + ["duplicate_conflict_held"]))
                        row_map.append({"record_id": r["record_id"], "table": r["table"], "source_row": r["source_row"],
                                        "outcome": r["outcome"], "kept_record_id": None, "group_id": group_id,
                                        "reason": r["drop_reason"]})
                    survivor_id = None
                    dropped_ids = [r["record_id"] for r in members]
                else:
                    review = True
                    survivor["outcome"] = "kept_provisional_conflict"
                    survivor["kept_record_id"] = survivor["record_id"]
                    survivor["quality_flags"] = list(dict.fromkeys(survivor.get("quality_flags", []) + ["duplicate_conflict_provisional_survivor"]))
                    kept_records.append(survivor)
                    row_map.append({"record_id": survivor["record_id"], "table": survivor["table"], "source_row": survivor["source_row"],
                                    "outcome": survivor["outcome"], "kept_record_id": survivor["record_id"], "group_id": group_id,
                                    "reason": "same_key_conflicting_values; provisional survivor selected by policy and flagged for review"})
                    for r in dropped:
                        r["outcome"] = "removed_duplicate_conflict"
                        r["kept_record_id"] = survivor["record_id"]
                        r["drop_reason"] = "same_key_conflicting_values_provisional_survivor:" + survivor["record_id"]
                        row_map.append({"record_id": r["record_id"], "table": r["table"], "source_row": r["source_row"],
                                        "outcome": r["outcome"], "kept_record_id": survivor["record_id"], "group_id": group_id,
                                        "reason": r["drop_reason"]})
                    survivor_id = survivor["record_id"]
                    dropped_ids = [r["record_id"] for r in dropped]
                uncertainties.append({"code": "duplicate_key_conflict", "group_id": group_id,
                                      "message": "Multiple rows share the declared key but differ after cleaning; original values are preserved in the ledger and the group requires review.",
                                      "key": members[0].get("_key_display")})
                conflict_values = {}
                for c in conflict_fields:
                    conflict_values[c] = [{"record_id": r["record_id"], "raw": r["states"][c].get("raw"), "clean": r["data"].get(c)} for r in members]
                _event(all_events_ref, {"table": g["name"], "record_id": survivor_id or members[0]["record_id"],
                                         "source_row": members[0]["source_row"], "column": conflict_fields[0] if conflict_fields else None,
                                         "logical_field": conflict_fields[0] if conflict_fields else None, "metric": None},
                       "duplicate_conflict_detected", [r["record_id"] for r in members], survivor_id,
                       reason="same normalized key, different cleaned observations", group_id=group_id,
                       conflict_fields=conflict_fields, conflict_values=conflict_values)
            else:
                survivor["outcome"] = "kept"
                survivor["kept_record_id"] = survivor["record_id"]
                kept_records.append(survivor)
                row_map.append({"record_id": survivor["record_id"], "table": survivor["table"], "source_row": survivor["source_row"],
                                "outcome": "kept", "kept_record_id": survivor["record_id"], "group_id": group_id,
                                "reason": classification})
                for r in dropped:
                    r["outcome"] = "removed_duplicate"
                    r["kept_record_id"] = survivor["record_id"]
                    r["drop_reason"] = f"{classification}; survivor selected by {keep_policy}"
                    row_map.append({"record_id": r["record_id"], "table": r["table"], "source_row": r["source_row"],
                                    "outcome": r["outcome"], "kept_record_id": survivor["record_id"], "group_id": group_id,
                                    "reason": r["drop_reason"]})
                survivor_id = survivor["record_id"]
                dropped_ids = [r["record_id"] for r in dropped]
            for r in members:
                r["duplicate_group"] = group_id
            # Dropped rows must not be in kept_records.
            kept_ids = {r["record_id"] for r in kept_records}
            kept_records = [r for r in kept_records if r["record_id"] in kept_ids and (not conflict or conflict_policy not in ("quarantine", "hold", "holdall", "quarantineall", "review") or r["record_id"] == survivor_id)]
            for r in dropped:
                if r["outcome"] in ("removed_duplicate", "removed_duplicate_conflict"):
                    _event(all_events_ref, {"table": g["name"], "record_id": r["record_id"], "source_row": r["source_row"],
                                             "column": None, "logical_field": None, "metric": None},
                           "duplicate_drop", r["record_id"], r["kept_record_id"],
                           reason=r["drop_reason"], group_id=group_id, classification=classification)
            dg = {
                "group_id": group_id, "group_kind": classification, "key_columns": key_columns,
                "key_display": survivor.get("_key_display", {}), "key_match_basis": key_match_basis,
                "members": [r["record_id"] for r in members],
                "kept": survivor_id,
                "dropped": dropped_ids,
                "conflict": conflict, "conflict_fields": conflict_fields,
                "conflict_policy": conflict_policy if conflict else None,
                "keep_policy": keep_policy, "review_required": review,
                "reason": ("identical cleaned observations; duplicate storage record removed by explicit policy"
                           if not conflict else
                           ("conflicting observations under the same key held for review" if survivor_id is None else
                            "conflicting observations under the same key; provisional survivor retained and flagged for review")),
            }
            if conflict:
                dg["conflict_values"] = conflict_values
            dup_groups_this.append(dg)
            all_dup_groups.append(dg)
        kept_records.sort(key=lambda r: r.get("order", 0))
        retained_ids = {r["record_id"] for r in kept_records}
        # Apply outcomes to all records (including QC-dropped).
        for rec in candidate_records:
            if rec["record_id"] in retained_ids:
                if rec["outcome"] in ("candidate",):
                    rec["outcome"] = "kept"
                    rec["kept_record_id"] = rec["record_id"]
            elif rec["outcome"] == "candidate":
                rec["outcome"] = "not_retained"
        input_rows = len(candidate_records)
        removed_qc = sum(1 for r in candidate_records if r["outcome"] == "removed_qc_invalid")
        removed_dup = sum(1 for r in candidate_records if r["outcome"] in ("removed_duplicate", "removed_duplicate_conflict"))
        held_conflict = sum(1 for r in candidate_records if r["outcome"] == "held_conflict_review")
        retained_rows = len(kept_records)
        # Keep all events from tables plus dedup events appended later in orchestrator.
        group_obj = {
            "name": g["name"], "columns": columns, "kind": g["kind"],
            "metric_col": g["tables"][0].get("metric_col") if len(g["tables"]) == 1 else None,
            "value_col": g["tables"][0].get("value_col") if len(g["tables"]) == 1 else None,
            "unit_col": g["tables"][0].get("unit_col") if len(g["tables"]) == 1 else None,
            "tables": [t["name"] for t in g["tables"]], "records": kept_records,
            "all_records": candidate_records, "row_map": row_map, "duplicate_groups": dup_groups_this,
            "key_columns": key_columns, "key_basis": key_basis,
            "row_flow": {
                "input_rows": input_rows, "removed_qc_invalid_rows": removed_qc,
                "removed_duplicate_rows": removed_dup, "held_conflict_rows": held_conflict,
                "retained_rows": retained_rows,
            },
            "by_source": {t["name"]: {"input_rows": t["n_raw_rows"], "records": sum(1 for r in candidate_records if r["table"] == t["name"])} for t in g["tables"]},
        }
        output_groups.append(group_obj)
        # Add table events in deterministic source order; duplicate events were appended to shared list.
        for t in g["tables"]:
            for ev in t["events"]:
                ev["group"] = g["name"]
                all_events_ref.append(ev)
    return output_groups, all_dup_groups


def sanitize_group_id(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    return (s or "GROUP")[:40].upper()


# A module-level sink is avoided for concurrency; _group_records is called after
# assigning this to the orchestrator's event list. It is documented as internal.
all_events_ref: List[Dict[str, Any]] = []


def build_groups(tables: List[Dict[str, Any]], profile: Dict[str, Any], store: SpecStore,
                 policy: Dict[str, Any], warnings: List[Dict[str, Any]],
                 uncertainties: List[Dict[str, Any]], event_sink: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    global all_events_ref
    previous = all_events_ref
    all_events_ref = event_sink
    try:
        return _group_records(tables, profile, store, policy, warnings, uncertainties)
    finally:
        all_events_ref = previous
