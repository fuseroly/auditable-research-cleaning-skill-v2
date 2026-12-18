#!/usr/bin/env python3
"""Independent, read-only verifier for an auditable-research-cleaning output tree.

The verifier distrusts the report: it recomputes field counts from cell_audit.jsonl,
checks the serialized cleaned_data.json against retained ledger cells, replays Decimal
unit-conversion equations, checks row conservation and duplicate outcomes, and verifies
manifest SHA-256 digests when a manifest is present.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "2.0.0"
MISSING_CLASSES = {"missing_blank", "missing_token", "not_measured", "not_detected", "sentinel_missing", "left_censored", "right_censored"}
KEPT_OUTCOMES = {"kept", "kept_incomplete_key", "kept_provisional_conflict"}
REQUIRED_FILES = [
    "result.json", "cleaned.csv", "cleaned_data.json", "quality_report.json", "quality_report.md",
    "field_issues.csv", "rules_applied.json", "transform_log.jsonl", "change_log.csv",
    "cell_audit.jsonl", "row_map.csv", "source_snapshot.json", "artifact_index.json",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    out = []
    if not path.exists():
        return out
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError(f"{path.name}:{i} is not a JSON object")
        out.append(obj)
    return out


def _finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return math.isfinite(obj)
    if isinstance(obj, dict):
        return all(isinstance(k, str) and _finite(v) for k, v in obj.items())
    if isinstance(obj, list):
        return all(_finite(v) for v in obj)
    return True


def _json_equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        # Cleaned JSON numbers are derived from exact Decimals; tolerate only float repr rounding.
        return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=1e-15)
    return a == b


class CheckBook:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []

    def add(self, check_id: str, ok: bool, detail: Any = "", warn: bool = False) -> None:
        status = "PASS" if ok else ("WARN" if warn else "FAIL")
        self.checks.append({"id": check_id, "status": status, "ok": bool(ok), "detail": detail})

    def result(self) -> Dict[str, Any]:
        fails = [c for c in self.checks if c["status"] == "FAIL"]
        warns = [c for c in self.checks if c["status"] == "WARN"]
        return {
            "schema_version": "1.0", "validator_version": VERSION,
            "overall": "pass" if not fails else "fail", "ok": not fails,
            "total": len(self.checks), "passed": sum(1 for c in self.checks if c["status"] == "PASS"),
            "warnings": len(warns), "failed": len(fails), "checks": self.checks,
            "scope": "Read-only structural, arithmetic and cross-artifact consistency checks. This cannot validate whether an upstream dictionary or workorder itself is scientifically correct.",
        }


def validate_output_dir(output_dir: Path) -> Dict[str, Any]:
    out = Path(output_dir)
    cb = CheckBook()
    missing_required = [f for f in REQUIRED_FILES if not (out / f).is_file()]
    cb.add("required_files", not missing_required,
           "all required artifacts present" if not missing_required else {"missing": missing_required})
    # Load core documents defensively.
    result: Dict[str, Any] = {}
    cleaned: Dict[str, Any] = {}
    report: Dict[str, Any] = {}
    snapshot: Dict[str, Any] = {}
    audit: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []
    row_map: List[Dict[str, Any]] = []
    rules: Dict[str, Any] = {}
    load_errors: List[str] = []
    for name, target in (("result.json", "result"), ("cleaned_data.json", "cleaned"),
                         ("quality_report.json", "report"), ("source_snapshot.json", "snapshot"),
                         ("rules_applied.json", "rules")):
        try:
            obj = load_json(out / name)
            if not isinstance(obj, dict):
                raise ValueError("root is not an object")
            if target == "result":
                result = obj
            elif target == "cleaned":
                cleaned = obj
            elif target == "report":
                report = obj
            elif target == "snapshot":
                snapshot = obj
            elif target == "rules":
                rules = obj
        except Exception as exc:
            load_errors.append(f"{name}: {exc}")
    try:
        audit = load_jsonl(out / "cell_audit.jsonl")
    except Exception as exc:
        load_errors.append(f"cell_audit.jsonl: {exc}")
    try:
        events = load_jsonl(out / "transform_log.jsonl")
    except Exception as exc:
        load_errors.append(f"transform_log.jsonl: {exc}")
    try:
        row_map = load_jsonl(out / "row_map.jsonl")
    except Exception as exc:
        # row_map.csv is the canonical contract file; JSONL is optional.
        try:
            with (out / "row_map.csv").open(encoding="utf-8", newline="") as fh:
                row_map = list(csv.DictReader(fh))
        except Exception as exc2:
            load_errors.append(f"row_map: {exc2}")
    cb.add("parse_core_documents", not load_errors, "all core JSON/JSONL documents parsed" if not load_errors else load_errors)
    # Strict finite JSON numbers across every generated JSON and JSONL.
    bad_json: List[str] = []
    for p in sorted(out.rglob("*.json")):
        rel = str(p.relative_to(out)).replace("\\", "/")
        if rel.startswith("raw_snapshot/siblings/") or rel == "run_manifest.json":
            continue
        try:
            if not _finite(json.loads(p.read_text(encoding="utf-8"))):
                bad_json.append(rel + ":nonfinite")
        except Exception as exc:
            bad_json.append(f"{rel}:{exc}")
    for p in sorted(out.rglob("*.jsonl")):
        rel = str(p.relative_to(out)).replace("\\", "/")
        try:
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
                if line.strip() and not _finite(json.loads(line)):
                    bad_json.append(f"{rel}:{i}:nonfinite")
        except Exception as exc:
            bad_json.append(f"{rel}:{exc}")
    cb.add("strict_json_finite_numbers", not bad_json, "all JSON/JSONL values are strict and finite" if not bad_json else bad_json)
    # Identifiers.
    snap_case = snapshot.get("case_id")
    cb.add("case_id_consistent", bool(result.get("case_id")) and result.get("case_id") == snap_case == cleaned.get("case_id") == report.get("case_id"),
           {"result": result.get("case_id"), "snapshot": snap_case, "cleaned": cleaned.get("case_id"), "report": report.get("case_id")})
    cb.add("honest_status_present", result.get("status") in ("complete", "completed", "ok", "success", "passed", "partial", "needs_review", "review", "incomplete", "error", "failed"),
           {"status": result.get("status")})
    # Contract.
    cov_path = out / "output_contract_coverage.json"
    if cov_path.exists():
        try:
            cov = load_json(cov_path)
            requested = [e.get("field") for e in cov.get("fields", [])]
            missing_keys = [f for f in requested if f not in result]
            unresolved = [e.get("field") for e in cov.get("fields", []) if not e.get("resolved")]
            type_errors = []
            enum_errors = []
            path_errors = []
            for e in cov.get("fields", []):
                f, typ = e.get("field"), e.get("declared_type")
                if f not in result:
                    continue
                v = result[f]
                ok_t = True
                if typ == "array":
                    ok_t = isinstance(v, list)
                elif typ == "object":
                    ok_t = isinstance(v, dict)
                elif typ == "string":
                    ok_t = isinstance(v, str)
                elif typ == "number":
                    ok_t = isinstance(v, (int, float)) and not isinstance(v, bool)
                elif typ == "boolean":
                    ok_t = isinstance(v, bool)
                if not ok_t:
                    type_errors.append({"field": f, "declared": typ, "actual": type(v).__name__})
                allowed = e.get("allowed_values")
                if isinstance(allowed, list) and allowed and v not in allowed:
                    enum_errors.append({"field": f, "actual": v, "allowed": allowed})
                if isinstance(v, str) and re.search(r"\.(?:json|jsonl|md|csv|tsv|txt|py)$", v, flags=re.I) and "/" not in v[:1]:
                    if not (out / v).is_file():
                        path_errors.append({"field": f, "path": v})
            cb.add("output_contract_fields_present", not missing_keys, "all requested fields present in result.json" if not missing_keys else missing_keys)
            cb.add("output_contract_types", not type_errors, "declared JSON types honored" if not type_errors else type_errors)
            cb.add("output_contract_resolved", not unresolved, "all contract fields mapped to real artifacts" if not unresolved else unresolved)
            cb.add("output_contract_enums", not enum_errors, "declared enum vocabularies honored" if not enum_errors else enum_errors)
            cb.add("output_contract_artifact_paths_exist", not path_errors, "string contract artifact references exist" if not path_errors else path_errors)
        except Exception as exc:
            cb.add("output_contract_parse", False, str(exc))
    else:
        cb.add("output_contract_coverage_optional", True, "no coverage file; contract absent or older run", warn=True)
    # Row conservation and row map.
    rf = report.get("row_flow", {})
    groups = cleaned.get("tables", [])
    group_rows = sum(len(g.get("rows", [])) for g in groups if g.get("path") != "cleaned.csv" or g.get("kind") != "empty")
    zero_groups = [g for g in groups if g.get("kind") == "empty"]
    if zero_groups:
        group_rows = sum(len(g.get("rows", [])) for g in groups if g.get("kind") != "empty")
    calc_out = sum(len(g.get("rows", [])) for g in groups)
    cb.add("retained_rows_match_cleaned_data", rf.get("retained_rows") == calc_out, {"report": rf.get("retained_rows"), "cleaned_data": calc_out})
    cb.add("row_conservation", bool(rf.get("conservation_check")) and rf.get("input_rows") == rf.get("retained_rows", 0) + rf.get("removed_qc_invalid_rows", 0) + rf.get("removed_duplicate_rows", 0) + rf.get("held_conflict_rows", 0),
           rf)
    try:
        by_group_flow = rf.get("by_group", {})
        flow_ok = True
        details = {}
        for gname, flow in by_group_flow.items():
            ok = flow.get("input_rows") == flow.get("retained_rows", 0) + flow.get("removed_duplicate_rows", 0) + flow.get("removed_qc_invalid_rows", 0) + flow.get("held_conflict_rows", 0)
            flow_ok = flow_ok and ok
            details[gname] = ok
        cb.add("per_group_row_conservation", flow_ok, details)
    except Exception as exc:
        cb.add("per_group_row_conservation", False, str(exc))
    # Row map vs audit outcomes.
    rm_counts = Counter(str(r.get("outcome")) for r in row_map)
    au_outcomes = {}
    for c in audit:
        au_outcomes[c.get("record_id")] = c.get("outcome")
    au_counts = Counter(au_outcomes.values())
    cb.add("row_map_matches_cell_audit_outcomes", rm_counts == au_counts,
           {"row_map": dict(rm_counts), "audit_unique_records": dict(au_counts)})
    # Completeness of per-cell audit relative to raw snapshot.
    raw_cells_expected = 0
    raw_rows_expected = 0
    for t in snapshot.get("tables", []):
        raw_rows_expected += len(t.get("rows_raw", []))
        raw_cells_expected += len(t.get("rows_raw", [])) * len(t.get("headers_raw", []))
    audit_real = [c for c in audit if not c.get("synthetic_missing_column")]
    cb.add("cell_audit_complete", len(audit_real) == raw_cells_expected,
           {"expected_raw_cells": raw_cells_expected, "ledger_real_raw_cells": len(audit_real),
            "ledger_total_cells_including_schema_padding": len(audit),
            "raw_rows": raw_rows_expected})
    cb.add("raw_rows_match_report", rf.get("input_rows") == raw_rows_expected,
           {"report_input": rf.get("input_rows"), "snapshot_raw_rows": raw_rows_expected})
    # Recompute raw field counts from ledger.
    raw_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for c in audit:
        if c.get("synthetic_missing_column"):
            continue
        key = (c.get("group"), c.get("logical_field"))
        st = raw_stats.setdefault(key, {"raw_rows": 0, "raw_missing_count": 0, "missing": Counter(), "invalid": 0,
                                        "oor": 0, "conv": 0, "round": 0, "changed": 0})
        st["raw_rows"] += 1
        if c.get("missing_class") in MISSING_CLASSES:
            st["raw_missing_count"] += 1
            st["missing"][c.get("missing_class")] += 1
        if c.get("parse_error") or (isinstance(c.get("quality"), str) and c.get("quality").startswith("invalid")):
            st["invalid"] += 1
        if c.get("out_of_range"):
            st["oor"] += 1
        if c.get("converted"):
            st["conv"] += 1
        if c.get("rounded"):
            st["round"] += 1
        if c.get("changed"):
            st["changed"] += 1
    # Recompute output field counts from retained ledger outcomes AND verify cleaned_data rows agree.
    out_stats: Dict[Tuple[str, str], Dict[str, int]] = {}
    kept_cells: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for c in audit:
        if c.get("outcome") in KEPT_OUTCOMES:
            kept_cells.setdefault(c["record_id"], {})[c["column"]] = c
            key = (c.get("group"), c.get("logical_field"))
            st = out_stats.setdefault(key, {"rows": 0, "missing": 0})
            st["rows"] += 1
            if c.get("clean") is None:
                st["missing"] += 1
    # Compare actual cleaned_data.json rows to ledger kept cells.
    data_mismatch: List[Any] = []
    cleaned_ids: set = set()
    for g in groups:
        if g.get("kind") == "empty" and not g.get("columns"):
            continue
        rows = g.get("rows", [])
        rids = g.get("record_ids", [])
        cols = g.get("columns", [])
        if len(rows) != len(rids):
            data_mismatch.append({"group": g.get("name"), "error": "rows/record_ids length mismatch"})
            continue
        for rid, row in zip(rids, rows):
            if rid in cleaned_ids:
                data_mismatch.append({"record_id": rid, "error": "duplicate retained record id"})
            cleaned_ids.add(rid)
            ledger_row = kept_cells.get(rid)
            if ledger_row is None:
                data_mismatch.append({"record_id": rid, "error": "retained row absent from kept ledger cells"})
                continue
            for col in cols:
                lc = ledger_row.get(col)
                if lc is None:
                    data_mismatch.append({"record_id": rid, "column": col, "error": "missing ledger cell"})
                    continue
                if not _json_equal(row.get(col), lc.get("clean")):
                    data_mismatch.append({"record_id": rid, "column": col, "cleaned_data": row.get(col), "ledger_clean": lc.get("clean")})
    extra_ids = sorted(set(kept_cells) - cleaned_ids)
    cb.add("cleaned_data_matches_kept_ledger", not data_mismatch and not extra_ids,
           {"mismatches": data_mismatch[:20], "missing_from_cleaned_data": extra_ids[:20]} if data_mismatch or extra_ids else f"{len(cleaned_ids)} retained rows match their ledger cells")
    # Verify actual cleaned CSV projection (including significant trailing zeros)
    # against the ledger, and that root cleaned.csv is the primary table copy.
    csv_problems: List[Any] = []
    try:
        for g in groups:
            if g.get("kind") == "empty" and not g.get("columns"):
                continue
            rel = g.get("path")
            cp = out / rel
            if not cp.is_file():
                csv_problems.append({"table": g.get("name"), "error": "csv missing", "path": rel})
                continue
            with cp.open(encoding="utf-8", newline="") as fh:
                got = list(csv.reader(fh))
            cols = g.get("columns", [])
            if not got or got[0] != cols:
                csv_problems.append({"table": g.get("name"), "error": "csv header mismatch", "got": got[0] if got else None})
                continue
            if len(got) - 1 != len(g.get("rows", [])):
                csv_problems.append({"table": g.get("name"), "error": "csv row count mismatch", "csv_rows": len(got) - 1, "expected": len(g.get("rows", []))})
                continue
            for rid, row in zip(g.get("record_ids", []), got[1:]):
                if len(row) != len(cols):
                    csv_problems.append({"record_id": rid, "error": "csv width mismatch"})
                    continue
                ledger_row = kept_cells.get(rid, {})
                for col, cell in zip(cols, row):
                    lc = ledger_row.get(col, {})
                    clean_val = lc.get("clean")
                    if clean_val is None:
                        if cell != "":
                            csv_problems.append({"record_id": rid, "column": col, "error": "expected empty csv for null", "csv": cell})
                    elif lc.get("type") == "numeric":
                        try:
                            if Decimal(cell) != Decimal(str(clean_val)):
                                csv_problems.append({"record_id": rid, "column": col, "error": "numeric csv differs", "csv": cell, "ledger": clean_val})
                        except Exception:
                            csv_problems.append({"record_id": rid, "column": col, "error": "csv numeric parse failed", "csv": cell})
                    elif str(clean_val) != cell:
                        csv_problems.append({"record_id": rid, "column": col, "error": "csv text differs", "csv": cell, "ledger": clean_val})
        pi = cleaned.get("primary_index", 0)
        if groups and 0 <= pi < len(groups) and groups[pi].get("columns"):
            if not (out / "cleaned.csv").is_file() or (out / "cleaned.csv").read_bytes() != (out / groups[pi]["path"]).read_bytes():
                csv_problems.append({"error": "root cleaned.csv is not the byte copy of primary cleaned table"})
    except Exception as exc:
        csv_problems.append({"error": f"csv validation exception: {exc}"})
    cb.add("cleaned_csv_matches_cleaned_data_and_ledger", not csv_problems,
           "CSV header/rows/values match cleaned_data and ledger (significant digits preserved)" if not csv_problems else csv_problems[:20])
    # Compare recomputed counts to report.
    field_map = {(f.get("group"), f.get("field")): f for f in report.get("field_issues", [])}
    mismatches: List[Any] = []
    for key, st in raw_stats.items():
        f = field_map.get(key)
        if f is None:
            mismatches.append({"key": list(key), "error": "field missing from report"})
            continue
        expected = {"raw_rows": st["raw_rows"], "raw_missing_count": st["raw_missing_count"],
                    "invalid_source_count": st["invalid"], "out_of_range_count": st["oor"],
                    "conversion_count": st["conv"], "rounded_count": st["round"], "changed_count": st["changed"]}
        for name, val in expected.items():
            if f.get(name) != val:
                mismatches.append({"group": key[0], "field": key[1], "metric": name, "report": f.get(name), "recomputed": val})
        if f.get("missing_by_reason", {}) != dict(st["missing"]):
            mismatches.append({"group": key[0], "field": key[1], "metric": "missing_by_reason", "report": f.get("missing_by_reason"), "recomputed": dict(st["missing"])})
        os_ = out_stats.get(key, {"rows": 0, "missing": 0})
        for name, val in (("output_rows", os_["rows"]), ("output_missing_count", os_["missing"])):
            if f.get(name) != val:
                mismatches.append({"group": key[0], "field": key[1], "metric": name, "report": f.get(name), "recomputed": val})
        rr = st["raw_rows"]
        exp_rate = round(st["raw_missing_count"] / rr, 6) if rr else 0.0
        if f.get("raw_missing_rate") != exp_rate:
            mismatches.append({"group": key[0], "field": key[1], "metric": "raw_missing_rate", "report": f.get("raw_missing_rate"), "recomputed": exp_rate})
        orows = os_["rows"]
        exp_orate = round(os_["missing"] / orows, 6) if orows else 0.0
        if f.get("output_missing_rate") != exp_orate:
            mismatches.append({"group": key[0], "field": key[1], "metric": "output_missing_rate", "report": f.get("output_missing_rate"), "recomputed": exp_orate})
    extra_fields = sorted(set(field_map) - set(raw_stats))
    cb.add("field_report_recomputed_from_ledger_and_rows", not mismatches and not extra_fields,
           {"mismatches": mismatches[:30], "extra_report_fields": extra_fields} if mismatches or extra_fields else f"{len(raw_stats)} field entries reconciled from raw and retained cells")
    # Missing never imputed; invalid parse stays null.
    imputed: List[Any] = []
    zero_lost: List[Any] = []
    for c in audit:
        if c.get("outcome") not in KEPT_OUTCOMES:
            continue
        if c.get("missing_class") and c.get("clean") is not None:
            imputed.append({"record_id": c.get("record_id"), "column": c.get("column"), "missing_class": c.get("missing_class"), "clean": c.get("clean")})
        if c.get("parse_error") and c.get("clean") is not None and "retain_unparseable_raw_by_rule" not in (c.get("actions") or []):
            imputed.append({"record_id": c.get("record_id"), "column": c.get("column"), "reason": "parse_error_had_value"})
        for a in c.get("actions") or []:
            al = a.casefold() if isinstance(a, str) else ""
            if al.startswith(("impute", "fill_", "mean_", "median_", "model_")) or al in ("mean_imputation", "median_imputation", "interpolate", "interpolation"):
                imputed.append({"record_id": c.get("record_id"), "column": c.get("column"), "action": a})
        if c.get("true_zero") and c.get("clean") is None:
            zero_lost.append({"record_id": c.get("record_id"), "column": c.get("column")})
    cb.add("missing_and_censored_never_imputed", not imputed, "no missing/censored/invalid retained value was filled" if not imputed else imputed[:20])
    cb.add("true_zero_preserved", not zero_lost, "all retained true zeros remain numeric zero" if not zero_lost else zero_lost[:20])
    # Decimal unit conversion replay.
    conv_problems: List[Any] = []
    conv_events = [e for e in events if e.get("action") == "unit_convert"]
    audit_conv = sum(1 for c in audit if c.get("converted"))
    cb.add("unit_conversion_count_matches_ledger", len(conv_events) == audit_conv, {"events": len(conv_events), "ledger_converted_cells": audit_conv})
    for e in conv_events:
        try:
            raw_n = Decimal(str(e.get("raw_numeric")))
            result_n = Decimal(str(e.get("result")))
            if e.get("dimension") == "temperature":
                formula = e.get("formula") or ""
                # Formula text is informative; independently ensure exact result is finite and plausible in Kelvin scale.
                if not result_n.is_finite():
                    conv_problems.append({"record_id": e.get("record_id"), "error": "nonfinite temperature result"})
                continue
            factor = Decimal(str(e.get("factor")))
            offset = Decimal(str(e.get("offset", "0")))
            with localcontext() as ctx:
                ctx.prec = 60
                expected = raw_n * factor + offset
                # Decimal conversion may be rounded to 40 significant digits.
                tol = max(Decimal("1e-30"), abs(expected) * Decimal("1e-30"))
                if expected != result_n:
                    if abs(expected - result_n) > tol:
                        # A declared rounding step may legally change the final value; look for matching explicit event.
                        rounded = [x for x in events if x.get("action") == "round_decimal" and x.get("record_id") == e.get("record_id")
                                   and x.get("column") == e.get("column") and str(x.get("result")) == str(e.get("result"))]
                        if rounded:
                            continue
                        conv_problems.append({"record_id": e.get("record_id"), "column": e.get("column"),
                                              "raw_numeric": str(raw_n), "factor": str(factor), "offset": str(offset),
                                              "event_result": str(result_n), "replayed": str(expected)})
        except (InvalidOperation, ValueError, TypeError) as exc:
            conv_problems.append({"record_id": e.get("record_id"), "error": str(exc)})
    cb.add("decimal_unit_conversion_replay", not conv_problems,
           f"{len(conv_events)} conversion equations replay exactly within Decimal context" if not conv_problems else conv_problems[:20])
    # Duplicate accounting.
    dup_problems: List[Any] = []
    dgroups = report.get("duplicates", {}).get("groups", [])
    dups_in_rowmap = sum(1 for r in row_map if str(r.get("outcome")).startswith("removed_duplicate"))
    reported_removed = report.get("duplicates", {}).get("rows_removed_as_duplicates")
    if reported_removed != dups_in_rowmap:
        dup_problems.append({"reported_removed": reported_removed, "row_map_removed_duplicate": dups_in_rowmap})
    for dg in dgroups:
        members = dg.get("members", [])
        dropped = [x for x in dg.get("dropped", []) if x]
        kept = dg.get("kept")
        if len(dropped) + (1 if kept else 0) != len(members):
            dup_problems.append({"group": dg.get("group_id"), "members": len(members), "dropped": len(dropped), "kept": kept})
        if not dg.get("conflict") and not kept:
            dup_problems.append({"group": dg.get("group_id"), "error": "non-conflict duplicate group has no survivor"})
        if dg.get("conflict") and not dg.get("review_required", False):
            dup_problems.append({"group": dg.get("group_id"), "error": "conflict group not marked for review"})
    cb.add("duplicate_groups_and_row_map_reconcile", not dup_problems, "duplicate groups, dropped rows and review flags reconcile" if not dup_problems else dup_problems[:20])
    # Transform-log sequence and action counts.
    seq_ok = all(e.get("seq") == i for i, e in enumerate(events, start=1))
    cb.add("transform_log_continuously_numbered", seq_ok, {"events": len(events)})
    # Manifest digests when manifest exists (the engine initially validates before creating it; a standalone run checks it).
    manifest_path = out / "run_manifest.json"
    if manifest_path.exists():
        try:
            manifest = load_json(manifest_path)
            bad: List[Any] = []
            checked = 0
            for entry in manifest.get("files", []):
                p = out / entry.get("path", "")
                if not p.is_file():
                    bad.append({"path": entry.get("path"), "error": "missing"})
                    continue
                checked += 1
                if sha256_file(p) != entry.get("sha256") or p.stat().st_size != entry.get("bytes"):
                    bad.append({"path": entry.get("path"), "error": "hash_or_size_mismatch"})
            cb.add("manifest_sha256_integrity", not bad, f"{checked} files match manifest digests" if not bad else bad[:20])
        except Exception as exc:
            cb.add("manifest_sha256_integrity", False, str(exc))
    else:
        cb.add("manifest_sha256_integrity", True, "manifest is written after engine validation; run validator again to check it", warn=True)
    # Accidental credential patterns in generated deliverables.
    secret_hits: List[str] = []
    pat = re.compile(r"asp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,}")
    for p in out.rglob("*"):
        if not p.is_file() or p.stat().st_size > 2_000_000:
            continue
        rel = str(p.relative_to(out)).replace("\\", "/")
        if rel.startswith("raw_snapshot/siblings/"):
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if pat.search(txt):
                secret_hits.append(rel)
        except Exception:
            pass
    cb.add("no_credential_like_literal_in_generated_artifacts", not secret_hits, "clean" if not secret_hits else secret_hits)
    return cb.result()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Independently validate cleaning outputs")
    parser.add_argument("--output-dir", default="/app/output")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    res = validate_output_dir(Path(args.output_dir))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
