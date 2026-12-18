#!/usr/bin/env python3
"""CLI entry point for the Auditable Scientific Table Cleaning Skill.

Runtime modes
-------------
probe: inspect /input/case.json and write a compact discovery report; no edits.
run:   clean every discovered table, emit auditable artifacts and result.json.

The engine never overwrites its input. Outputs are written under --out and
intermediate reports under --work. Both default to the Harbor runtime contract.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import platform
import re
import shutil
import sys
import time
import traceback
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from cleaning_core import (
    SCHEMA_VERSION, SKILL_ROOT, VERSION, SpecStore, UnitConverter, collect_specs_and_policy,
    decode_bytes, dump_json, extract_materials, json_safe, norm_key, norm_space, parse_raw_table,
    read_json, repair_mojibake, safe_filename, sanitize_name, sha256_bytes, sha256_text,
    is_reference_example_filename,
)
from cleaning_pipeline import build_groups, clean_raw_table
import contract_adapter as ca


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class RunLog:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def add(self, message: str) -> None:
        self.lines.append(f"{utc_now()} {message}")

    def text(self) -> str:
        return "\n".join(self.lines) + ("\n" if self.lines else "")


def load_resources() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    policy = read_json(SKILL_ROOT / "resources" / "default_policy.json")
    units = read_json(SKILL_ROOT / "resources" / "unit_rules.json")
    return policy, units


def load_profile(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise ValueError(f"Profile does not exist: {path}")
    obj = read_json(p)
    if not isinstance(obj, dict):
        raise ValueError("Profile JSON must be an object at its root")
    return obj


def apply_profile(store: SpecStore, profile: Dict[str, Any]) -> None:
    if not profile:
        return
    for key in ("missing_codes", "rules"):
        val = profile.get(key)
        if key == "missing_codes" and isinstance(val, list):
            store.global_rules.setdefault("missing_codes", [])
            store.global_rules["missing_codes"] += [str(x) for x in val]
    for container in ("fields", "metrics", "specs", "rules"):
        obj = profile.get(container)
        if isinstance(obj, list):
            for entry in obj:
                if isinstance(entry, dict):
                    store.add(entry, f"profile.{container}", None)
        elif isinstance(obj, dict):
            for name, entry in obj.items():
                if isinstance(entry, dict):
                    store.add(entry, f"profile.{container}.{name}", str(name))
    if profile.get("primary_key") or profile.get("primary_keys"):
        # Profile primary_key has highest precedence through build_groups(profile=...).
        vals = profile.get("primary_key") or profile.get("primary_keys")
        store.global_rules["profile_primary_key"] = vals
    for k in ("keep_policy", "dedupe_policy", "conflict_policy", "source_priority", "dedupe", "relation", "primary_name"):
        if k in profile:
            store.global_rules["profile_" + k] = profile[k]


def _decode_case(input_path: Path) -> Tuple[Any, bytes, str]:
    try:
        raw_bytes = input_path.read_bytes()
    except Exception as exc:
        msg = f"Cannot read input file {input_path}: {exc}"
        dump_json(out_dir / "error_report.json", {"case_id": input_path.stem, "error": msg})
        dump_json(out_dir / "result.json", {"case_id": input_path.stem, "status": "partial", "error": msg,
                                            "error_report": "error_report.json",
                                            "uncertainty": ["Input could not be read; no data were fabricated."]})
        (out_dir / "run.log").write_text(utc_now() + " FATAL " + msg + "\n", encoding="utf-8")
        if debug:
            raise
        return {"case_id": input_path.stem, "status": "partial", "error": msg, "out_dir": str(out_dir)}
    text, enc, notes = decode_bytes(raw_bytes)
    # JSON must be valid strict JSON after decoding; accept BOM.
    obj = json.loads(text.lstrip("\ufeff"))
    return obj, raw_bytes, enc


def _collect_workorder_preview(materials: Dict[str, Any], limit: int = 14000) -> List[Dict[str, Any]]:
    out = []
    for d in materials.get("documents", []):
        if d.get("kind") in ("workorder", "task_summary", "text", "document"):
            if d.get("text"):
                txt = d["text"]
                out.append({"name": d.get("name"), "path": d.get("path"), "kind": d.get("kind"),
                            "chars": len(txt), "preview": txt[:limit]})
            elif d.get("structured") is not None:
                s = json.dumps(json_safe(d["structured"]), ensure_ascii=False)
                out.append({"name": d.get("name"), "path": d.get("path"), "kind": d.get("kind"),
                            "chars": len(s), "preview_json": s[:limit]})
    return out


def probe_case(input_path: Path, work_dir: Path) -> Dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    case, raw_bytes, enc = _decode_case(input_path)
    materials = extract_materials(case, input_path)
    policy, unit_data = load_resources()
    converter = UnitConverter(unit_data, int(policy.get("decimal_precision", 40)))
    store = collect_specs_and_policy(case, materials, converter, policy)
    tables_preview = []
    for asset in materials["tables"]:
        try:
            raw = parse_raw_table(asset)
            preview_rows = []
            for r in raw["rows_raw"][:3]:
                preview_rows.append({k: (v if len(str(v)) < 200 else str(v)[:200] + "…") for k, v in r.items()})
            tables_preview.append({
                "name": raw["name"], "path": raw["path"], "kind": raw["kind"],
                "delimiter": raw["delimiter"], "columns": raw["headers_raw"],
                "n_rows": len(raw["rows_raw"]), "sample_rows": preview_rows,
                "notes": raw.get("notes", [])[:12], "shape_error_count": len(raw.get("shape_errors", [])),
            })
        except Exception as exc:
            tables_preview.append({"name": asset.get("name"), "path": asset.get("path"), "error": str(exc)})
    specs_summary = []
    for s in store.field_specs():
        specs_summary.append({
            "name": s.get("name"), "aliases": s.get("aliases"),
            "type": s.get("type"), "role": s.get("role"),
            "target_unit": s.get("target_unit"), "source_unit": s.get("source_unit"),
            "min": str(s["min"]) if s.get("min") is not None else None,
            "max": str(s["max"]) if s.get("max") is not None else None,
            "outlier_action": s.get("outlier_action"), "missing_codes": s.get("missing_codes"),
            "decimals": s.get("decimals"), "sources": s.get("sources"),
        })
    warnings: List[str] = []
    if not tables_preview:
        warnings.append("No tabular material was discovered. Read the original case.json and use --profile with metadata/table hints or a custom adapter; do not fabricate data.")
    if materials.get("output_contract") is not None and not isinstance(materials["output_contract"], dict):
        warnings.append("output_contract is not a JSON object; inspect its actual shape before delivery.")
    summary = {
        "mode": "probe", "input": str(input_path), "input_sha256": sha256_bytes(raw_bytes),
        "input_encoding": enc, "case_id": materials["case_id"],
        "top_level_keys": list(case.keys()) if isinstance(case, dict) else None,
        "output_contract": materials.get("output_contract"),
        "tables": tables_preview,
        "documents": [{"name": d.get("name"), "path": d.get("path"), "kind": d.get("kind"),
                       "chars": len(json.dumps(json_safe(d.get("structured")), ensure_ascii=False)) if d.get("structured") is not None else len(d.get("text") or "")}
                      for d in materials.get("documents", [])],
        "workorder_previews": _collect_workorder_preview(materials),
        "field_specs_detected": specs_summary,
        "primary_key_declarations": store.primary_key_declarations,
        "global_rules_hints": json_safe(store.global_rules),
        "external_files": materials.get("external_files", []),
        "supported_adapter_controls": {
            "profile_json": "fields/metrics specs, primary_key, keep_policy, conflict_policy, source_priority, relation, dedupe",
            "notes": "The engine reads embedded and sibling CSV/TSV/text/JSON materials. Unknown unit conversions are refused and flagged, never guessed.",
        },
        "warnings": warnings,
    }
    dump_json(work_dir / "case_probe.json", summary)
    return summary


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def write_csv(path: Path, columns: Sequence[str], rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(list(columns))
        for row in rows:
            writer.writerow([_csv_cell(row.get(c)) for c in columns])


def _csv_projection_rows(group: Dict[str, Any]) -> List[Dict[str, Any]]:
    """CSV uses the preserved Decimal display (significant trailing zeros) for numbers."""
    projected: List[Dict[str, Any]] = []
    for rec in group["records"]:
        row: Dict[str, Any] = {}
        for col in group["columns"]:
            st = rec["states"].get(col, {})
            val = rec["data"].get(col)
            if val is not None and st.get("type") == "numeric" and st.get("display") is not None:
                row[col] = st["display"]
            else:
                row[col] = val
        projected.append(row)
    return projected


def write_dict_csv(path: Path, rows: Sequence[Dict[str, Any]], fieldnames: Optional[Sequence[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not fieldnames:
        fieldnames = []
        for r in rows:
            for k in r:
                if k not in fieldnames:
                    fieldnames.append(k)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(fieldnames), extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: _csv_cell(r.get(k)) if not isinstance(r.get(k), (dict, list)) else json.dumps(json_safe(r.get(k)), ensure_ascii=False) for k in fieldnames})


def _write_jsonl(path: Path, items: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for it in items:
            fh.write(json.dumps(json_safe(it), ensure_ascii=False, allow_nan=False) + "\n")


def _decimal_str(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    return v


def _safe_rules_dump(rules: Dict[str, Any]) -> Dict[str, Any]:
    return json_safe(rules)


def _copy_code_bundle(out_dir: Path, skill_root: Path, resources: Dict[str, Any]) -> List[str]:
    code_dir = out_dir / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    source_dir = skill_root / "scripts"
    if not source_dir.is_dir():
        # Running from a copied output/code directory: sources sit next to __file__.
        source_dir = Path(__file__).resolve().parent
    for name in ("clean_case.py", "cleaning_core.py", "cleaning_pipeline.py", "contract_adapter.py", "validate_output.py"):
        src = source_dir / name
        if src.exists():
            dst = code_dir / name
            shutil.copyfile(src, dst)
            copied.append(f"code/{name}")
    res_dir = out_dir / "resources"
    res_dir.mkdir(parents=True, exist_ok=True)
    for name in ("default_policy.json", "unit_rules.json"):
        src = skill_root / "resources" / name
        if src.exists():
            shutil.copyfile(src, res_dir / name)
            copied.append(f"resources/{name}")
    (code_dir / "VERSION.txt").write_text(f"auditable-research-cleaning {VERSION}\n", encoding="utf-8")
    copied.append("code/VERSION.txt")
    return copied


def _write_raw_snapshot(out_dir: Path, input_path: Path, raw_bytes: bytes, case: Any,
                        materials: Dict[str, Any], raw_tables: List[Dict[str, Any]]) -> None:
    snap_dir = out_dir / "raw_snapshot"
    snap_dir.mkdir(parents=True, exist_ok=True)
    target_name = safe_filename(input_path.name)
    if "." not in target_name:
        target_name += ".json"
    (snap_dir / target_name).write_bytes(raw_bytes)
    docs = []
    for d in materials.get("documents", []):
        docs.append({"name": d.get("name"), "path": d.get("path"), "kind": d.get("kind"),
                     "text": d.get("text"), "structured": json_safe(d.get("structured"))})
    snapshot = {
        "schema_version": SCHEMA_VERSION, "input_path": str(input_path),
        "input_file": "raw_snapshot/" + target_name,
        "input_sha256": sha256_bytes(raw_bytes),
        "case_id": materials.get("case_id"), "case_json": json_safe(case),
        "tables": [
            {"name": r["name"], "path": r.get("path"), "kind": r.get("kind"),
             "delimiter": r.get("delimiter"), "headers_raw": r.get("headers_raw"),
             "rows_raw": json_safe(r.get("rows_raw")), "raw_sha256": r.get("raw_sha256"),
             "notes": r.get("notes"), "shape_errors": r.get("shape_errors"),
             "raw_text_normalized": r.get("raw_text_normalized")}
            for r in raw_tables
        ],
        "documents": docs, "external_files": materials.get("external_files", []),
    }
    dump_json(out_dir / "source_snapshot.json", snapshot)
    dump_json(out_dir / "raw_tables.json", {"schema_version": SCHEMA_VERSION, "tables": snapshot["tables"]})
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "files": [{"path": "raw_snapshot/" + target_name, "sha256": sha256_bytes(raw_bytes), "bytes": len(raw_bytes)}],
        "note": "Byte-for-byte read-only snapshot of the original runtime input.",
    }
    dump_json(snap_dir / "manifest.json", manifest)
    # Copy sibling table/input files too when reasonably small; never modify them.
    try:
        for p in sorted(input_path.parent.rglob("*"), key=lambda x: str(x).casefold()):
            if not p.is_file() or p.resolve() == input_path.resolve() or p.stat().st_size > 8_000_000:
                continue
            rel = p.relative_to(input_path.parent)
            if is_reference_example_filename(str(rel)) or any(part in (".git", "__pycache__") for part in rel.parts):
                continue
            dst = snap_dir / "siblings" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dst)
            manifest["files"].append({"path": str(("raw_snapshot/siblings/" + str(rel)).replace("\\", "/")),
                                      "sha256": sha256_bytes(p.read_bytes()), "bytes": p.stat().st_size})
        dump_json(snap_dir / "manifest.json", manifest)
    except Exception:
        pass


def _message_list(uncertainties: Sequence[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for u in uncertainties:
        if isinstance(u, str):
            out.append(u)
        elif isinstance(u, dict):
            code = u.get("code") or u.get("kind") or "uncertainty"
            msg = u.get("message") or u.get("detail") or ""
            gid = u.get("group_id") or u.get("metric")
            prefix = code + (f"[{gid}]" if gid else "")
            out.append(f"{prefix}: {msg}" if msg else prefix)
    return out


def _compute_reports(
    case_id: str, groups: List[Dict[str, Any]], cell_audit: List[Dict[str, Any]],
    row_map: List[Dict[str, Any]], events: List[Dict[str, Any]], rep_events: List[Dict[str, Any]],
    duplicate_groups: List[Dict[str, Any]], warnings: List[Dict[str, Any]],
    uncertainties: List[Dict[str, Any]],
) -> Dict[str, Any]:
    MISSING_CLASSES = {"missing_blank", "missing_token", "not_measured", "not_detected", "sentinel_missing", "left_censored", "right_censored"}
    # Raw-side statistics straight from the cell ledger.
    raw_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
    missing_affected: List[Dict[str, Any]] = []
    for c in cell_audit:
        if c.get("synthetic_missing_column"):
            continue
        key = (c["group"], c["logical_field"])
        st = raw_stats.setdefault(key, {
            "group": c["group"], "field": c["logical_field"], "column": c["column"], "metric": c.get("metric"),
            "type": c.get("type"), "raw_rows": 0, "raw_nonempty": 0, "raw_missing_count": 0,
            "missing_by_reason": Counter(), "invalid_source_count": 0, "out_of_range_count": 0,
            "conversion_count": 0, "rounded_count": 0, "changed_count": 0, "flags": Counter(),
            "actions": Counter(), "units": set(), "source_units": set(),
        })
        st["raw_rows"] += 1
        if str(c.get("raw") if c.get("raw") is not None else "").strip() != "":
            st["raw_nonempty"] += 1
        mc = c.get("missing_class")
        if mc in MISSING_CLASSES:
            st["raw_missing_count"] += 1
            st["missing_by_reason"][mc] += 1
            missing_affected.append({
                "record_id": c.get("record_id"), "source_row": c.get("source_row"),
                "table": c.get("table"), "group": c.get("group"), "column": c.get("column"),
                "field": c.get("logical_field"), "raw": c.get("raw"), "missing_class": mc,
                "flag": (c.get("flags") or [None])[0],
            })
        if c.get("parse_error") or (isinstance(c.get("quality"), str) and c.get("quality").startswith("invalid")):
            st["invalid_source_count"] += 1
        if c.get("out_of_range"):
            st["out_of_range_count"] += 1
        if c.get("converted"):
            st["conversion_count"] += 1
        if c.get("rounded"):
            st["rounded_count"] += 1
        if c.get("changed"):
            st["changed_count"] += 1
        for f in c.get("flags") or []:
            st["flags"][f] += 1
        for a in c.get("actions") or []:
            st["actions"][a] += 1
        if c.get("target_unit"):
            st["units"].add(c["target_unit"])
        if c.get("source_unit"):
            st["source_units"].add(c["source_unit"])
    # Output-side statistics straight from the actual retained rows.
    out_stats: Dict[Tuple[str, str], Dict[str, int]] = {}
    out_meta: Dict[str, Tuple[str, str, Optional[str]]] = {}
    for g in groups:
        for rec in g["records"]:
            for col in g["columns"]:
                st = rec["states"].get(col, {})
                logical = st.get("logical_field") or col
                key = (g["name"], logical)
                os_ = out_stats.setdefault(key, {"output_rows": 0, "output_missing_count": 0, "output_nonmissing": 0})
                out_meta.setdefault(logical, (col, st.get("type"), st.get("metric")))
                os_["output_rows"] += 1
                if rec["data"].get(col) is None:
                    os_["output_missing_count"] += 1
                else:
                    os_["output_nonmissing"] += 1
    fields: List[Dict[str, Any]] = []
    for key in sorted(raw_stats.keys(), key=lambda k: (k[0], k[1])):
        st = raw_stats[key]
        os_ = out_stats.get(key, {"output_rows": 0, "output_missing_count": 0, "output_nonmissing": 0})
        rr = st["raw_rows"]
        orows = os_["output_rows"]
        reasons = dict(st["missing_by_reason"])
        issue_types = []
        if st["raw_missing_count"]:
            issue_types.append("missing_or_censored")
        if st["invalid_source_count"]:
            issue_types.append("invalid_source_value")
        if st["out_of_range_count"]:
            issue_types.append("outside_declared_qc_range")
        if st["conversion_count"]:
            issue_types.append("unit_conversion")
        if st["rounded_count"]:
            issue_types.append("declared_rounding")
        if st["changed_count"]:
            issue_types.append("representation_or_value_change")
        entry = {
            "group": st["group"], "field": st["field"], "column": st["column"], "metric": st["metric"],
            "type": st["type"], "raw_rows": rr, "raw_nonempty": st["raw_nonempty"],
            "raw_missing_count": st["raw_missing_count"],
            "raw_missing_rate": round(st["raw_missing_count"] / rr, 6) if rr else 0.0,
            "raw_missing_percent": round(100 * st["raw_missing_count"] / rr, 4) if rr else 0.0,
            "missing_by_reason": reasons, "invalid_source_count": st["invalid_source_count"],
            "out_of_range_count": st["out_of_range_count"], "conversion_count": st["conversion_count"],
            "rounded_count": st["rounded_count"], "changed_count": st["changed_count"],
            "flag_counts": dict(st["flags"]), "actions": dict(st["actions"]),
            "target_units": sorted(st["units"]), "source_units": sorted(st["source_units"]),
            "output_rows": orows, "output_missing_count": os_["output_missing_count"],
            "output_missing_rate": round(os_["output_missing_count"] / orows, 6) if orows else 0.0,
            "output_missing_percent": round(100 * os_["output_missing_count"] / orows, 4) if orows else 0.0,
            "output_nonmissing": os_["output_nonmissing"], "issue_types": issue_types,
            "equation": {
                "raw_missing_rate": "raw_missing_count / raw_rows",
                "output_missing_rate": "output_missing_count / output_rows",
            },
        }
        fields.append(entry)
    by_table: Dict[str, Any] = {}
    for g in groups:
        by_table[g["name"]] = g["row_flow"]
    total_raw = sum(g["row_flow"]["input_rows"] for g in groups)
    total_ret = sum(g["row_flow"]["retained_rows"] for g in groups)
    total_qc = sum(g["row_flow"]["removed_qc_invalid_rows"] for g in groups)
    total_dup = sum(g["row_flow"]["removed_duplicate_rows"] for g in groups)
    total_held = sum(g["row_flow"]["held_conflict_rows"] for g in groups)
    missing_total = sum(v["raw_missing_count"] for v in raw_stats.values())
    missing_reason = Counter()
    for v in raw_stats.values():
        missing_reason.update(v["missing_by_reason"])
    action_counts = Counter(ev.get("action") for ev in rep_events + events)
    conversions = []
    for ev in events:
        if ev.get("action") == "unit_convert":
            conversions.append({
                "group": ev.get("group"), "table": ev.get("table"), "record_id": ev.get("record_id"),
                "source_row": ev.get("source_row"), "column": ev.get("column"),
                "field": ev.get("logical_field"), "metric": ev.get("metric"), "raw": ev.get("raw"),
                "raw_numeric": ev.get("raw_numeric"), "result": ev.get("result"),
                "source_unit": ev.get("source_unit"), "target_unit": ev.get("target_unit"),
                "factor": ev.get("factor"), "offset": ev.get("offset"), "dimension": ev.get("dimension"),
                "formula": ev.get("formula"), "inverse": ev.get("inverse"), "rule_source": ev.get("rule_source"),
            })
    qc_events = [ev for ev in events if ev.get("action") == "qc_out_of_range"]
    outliers = [
        {"group": ev.get("group"), "table": ev.get("table"), "record_id": ev.get("record_id"),
         "source_row": ev.get("source_row"), "column": ev.get("column"), "field": ev.get("logical_field"),
         "metric": ev.get("metric"), "raw": ev.get("raw"),
         "result": (ev.get("bound") if ev.get("decision") == "cap" else ev.get("result")),
         "value_before_action": ev.get("value"),
         "reason": ev.get("reason"), "side": ev.get("side"), "bound": ev.get("bound"),
         "min": ev.get("min"), "max": ev.get("max"), "unit": ev.get("unit"),
         "declared_action": ev.get("decision"), "effect": ev.get("decision"),
         "value": ev.get("value"), "rule_source": ev.get("rule_source")}
        for ev in qc_events
    ]
    duplicates_summary = {
        "groups": duplicate_groups, "total_groups": len(duplicate_groups),
        "rows_removed_as_duplicates": sum(len([x for x in dg["dropped"] if x]) for dg in duplicate_groups if not (dg.get("conflict") and dg.get("kept") is None)),
        "conflict_groups": sum(1 for dg in duplicate_groups if dg.get("conflict")),
        "review_required_groups": sum(1 for dg in duplicate_groups if dg.get("review_required")),
        "policy_note": "Only equal observations under the same normalized key are removed as duplicates; conflicting observations are never silently merged.",
    }
    # Events action count and traceable changes.
    format_changes = {
        "numeric_representation_normalized": action_counts.get("numeric_normalize", 0),
        "dates_normalized_to_iso": action_counts.get("date_normalize", 0),
        "text_tokens_normalized": action_counts.get("normalize_text", 0),
        "categories_mapped": action_counts.get("category_map", 0),
        "unit_labels_normalized": action_counts.get("unit_label_normalize", 0) + action_counts.get("unit_label_set_target", 0),
        "units_converted": len(conversions),
        "explicit_rounding_events": action_counts.get("round_decimal", 0),
        "qc_cap_events": action_counts.get("qc_cap", 0),
        "duplicate_drops": action_counts.get("duplicate_drop", 0),
        "event_counts_by_action": dict(action_counts),
    }
    report = {
        "schema_version": SCHEMA_VERSION, "case_id": case_id, "engine_version": VERSION,
        "row_flow": {
            "input_rows": total_raw, "removed_qc_invalid_rows": total_qc,
            "removed_duplicate_rows": total_dup, "held_conflict_rows": total_held,
            "retained_rows": total_ret,
            "conservation_check": total_raw == total_ret + total_qc + total_dup + total_held,
            "by_group": by_table,
        },
        "field_issues": fields,
        "missing": {
            "raw_missing_total": missing_total,
            "raw_missing_by_reason": dict(missing_reason),
            "affected_records": missing_affected,
            "semantics": {
                "missing_blank": "empty/whitespace-only storage",
                "missing_token": "NA/null-like or declared missing token",
                "sentinel_missing": "declared/default sentinel such as -999, never a measured value",
                "not_measured": "explicitly not measured/tested; not zero",
                "not_detected": "explicitly listed under a dictionary's not_detected group; retained as missing/qualified, never set to zero",
                "left_censored": "non-detect or below reporting limit; retained audit bound, never set to zero",
                "right_censored": "above reporting limit; retained audit bound, never set to zero",
                "true_zero": "numeric zero is preserved as a real value and is NOT counted as missing",
            },
        },
        "outliers": {
            "method": "only declared per-field/per-metric QC bounds; no population-statistics cutoff changes values",
            "events": outliers,
            "count": len(outliers),
        },
        "duplicates": duplicates_summary,
        "unit_conversions": conversions,
        "unit_conversion_count": len(conversions),
        "representation_events": rep_events,
        "format_changes": format_changes,
        "uncertainty": _message_list(uncertainties),
        "uncertainty_details": uncertainties,
        "warnings": warnings,
        "limitations": [
            "No imputation, interpolation, model prediction, population inference, or unrequested distribution-based capping is performed.",
            "A value with unknown or dimensionally incompatible units is not converted; the affected cell is flagged and the raw value remains in the audit ledger.",
            "Clean table values below detection limit are null with an explicit censoring state; use the ledger's limit field for censored-data methods if needed.",
            "Cleaned CSV contains canonical data columns; row-level provenance, flags and transformation details are in row_map.csv, cell_audit.jsonl and transform_log.jsonl.",
            "Numeric JSON values are emitted as JSON numbers where finite; exact Decimal strings and conversion factors are retained in the audit events.",
        ],
        "generated_by": "deterministic engine; report counts are recomputed from cell_audit.jsonl and cleaned_data.json by validate_output.py",
    }
    return report


def _render_quality_md(report: Dict[str, Any], result_status: str = "complete") -> str:
    lines: List[str] = []
    lines.append(f"# 科研数据清理质量报告 / Data Quality Report — `{report.get('case_id')}`")
    lines.append("")
    lines.append(f"- Engine: auditable-research-cleaning `{report.get('engine_version')}`")
    lines.append(f"- Report schema: `{report.get('schema_version')}`")
    lines.append("- 数值口径：只按输入字典/逐指标规则/工单处理；不填补，不推断总体统计。")
    lines.append("")
    lines.append("## 1. Row flow / 行数守恒")
    lines.append("")
    rf = report["row_flow"]
    lines.append("| input_rows | removed_qc_invalid | removed_duplicate | held_conflict | retained_rows | conservation |")
    lines.append("|---:|---:|---:|---:|---:|:---:|")
    lines.append(f"| {rf['input_rows']} | {rf['removed_qc_invalid_rows']} | {rf['removed_duplicate_rows']} | {rf['held_conflict_rows']} | {rf['retained_rows']} | {str(rf['conservation_check']).lower()} |")
    lines.append("")
    lines.append("## 2. Field-level issues / 字段级问题清单")
    lines.append("")
    lines.append("| group | field | raw_rows | raw_missing | raw_missing_% | invalid | out_of_range | units_converted | rounded | changed | output_rows | output_missing | output_missing_% |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for f in report["field_issues"]:
        lines.append("| {g} | {f} | {rr} | {rm} | {rmp:.4f}% | {inv} | {oor} | {conv} | {rnd} | {chg} | {orr} | {om} | {omp:.4f}% |".format(
            g=f["group"], f=f["field"], rr=f["raw_rows"], rm=f["raw_missing_count"], rmp=f["raw_missing_percent"],
            inv=f["invalid_source_count"], oor=f["out_of_range_count"], conv=f["conversion_count"],
            rnd=f["rounded_count"], chg=f["changed_count"], orr=f["output_rows"], om=f["output_missing_count"], omp=f["output_missing_percent"]))
    lines.append("")
    lines.append("## 3. Missing, censoring, and zero / 缺失与真零")
    lines.append("")
    m = report["missing"]
    lines.append(f"- Raw missing/censored cells: **{m['raw_missing_total']}**")
    lines.append(f"- Reason counts: `{json.dumps(m['raw_missing_by_reason'], ensure_ascii=False)}`")
    lines.append("- `0` is kept as a true zero. `<LOD`, `ND`, `未检出` are left-censored, not zero and not imputed. `未检测`/`not measured` is a separate non-measured state. `-999` / declared sentinels become null and are recorded as sentinel-missing.")
    lines.append("- No mean/median/interpolation/model imputation was performed.")
    lines.append("")
    lines.append("## 4. Outliers / QC 异常")
    lines.append("")
    lines.append(f"- Method: {report['outliers']['method']}.")
    lines.append(f"- Declared-bound events: **{report['outliers']['count']}**")
    for ev in report["outliers"]["events"][:100]:
        lines.append(f"  - `{ev.get('record_id')}` field `{ev.get('field')}`: raw `{ev.get('raw')}` → `{ev.get('result')}`; action `{ev.get('effect')}`; side `{ev.get('side')}`; bound `{ev.get('bound')}`; unit `{ev.get('unit')}`.")
    if len(report["outliers"]["events"]) > 100:
        lines.append(f"  - … {len(report['outliers']['events']) - 100} more in `quality_report.json`.")
    lines.append("")
    lines.append("## 5. Duplicate and conflict groups / 重复记录")
    lines.append("")
    d = report["duplicates"]
    lines.append(f"- Groups detected: **{d['total_groups']}**; conflict groups: **{d['conflict_groups']}**; rows removed as duplicates: **{d['rows_removed_as_duplicates']}**")
    for dg in d["groups"][:100]:
        lines.append(f"  - `{dg['group_id']}` [{dg['group_kind']}] key={dg['key_display']} members={dg['members']} kept=`{dg['kept']}` dropped={dg['dropped']} policy={dg['keep_policy']} review={dg['review_required']}")
    lines.append("")
    lines.append("## 6. Unit and format conversions / 单位与格式")
    lines.append("")
    lines.append(f"- Unit conversions: **{len(report['unit_conversions'])}**; explicit rounding events: **{report['format_changes']['explicit_rounding_events']}**; date normalizations: **{report['format_changes']['dates_normalized_to_iso']}**.")
    for c in report["unit_conversions"][:60]:
        lines.append(f"  - `{c.get('record_id')}` field `{c.get('field')}`: {c.get('raw_numeric')} {c.get('source_unit')} → {c.get('result')} {c.get('target_unit')} (factor={c.get('factor')}, offset={c.get('offset')}, dimension={c.get('dimension')})")
    if len(report["unit_conversions"]) > 60:
        lines.append(f"  - … {len(report['unit_conversions']) - 60} more in `quality_report.json` / `transform_log.jsonl`.")
    lines.append("")
    lines.append("## 7. Uncertainty, limitations, and human review / 不确定性")
    lines.append("")
    if report["uncertainty"]:
        for u in report["uncertainty"]:
            lines.append(f"- {u}")
    else:
        lines.append("- No unresolved ambiguous decisions were recorded by the deterministic checks. This does not replace scientific review of the source materials.")
    if report.get("warnings"):
        lines.append("- Warnings:")
        for w in report["warnings"]:
            lines.append(f"  - `{w.get('code', 'warning')}`: {w.get('message', w)}")
    for lim in report["limitations"]:
        lines.append(f"- {lim}")
    lines.append("")
    lines.append("## 8. Reproducibility / 证据与复算")
    lines.append("")
    lines.append("- Original input: `raw_snapshot/` and `source_snapshot.json` (SHA-256 recorded).")
    lines.append("- Per-cell ledger: `cell_audit.jsonl` (all raw cells including dropped rows).")
    lines.append("- Material changes: `transform_log.jsonl` / `change_log.csv`; row outcomes: `row_map.csv`.")
    lines.append("- Rules and provenance: `rules_applied.json`, `run_manifest.json`, `run.log`.")
    lines.append("- Independent checks: run `python3 -B code/validate_output.py --output-dir <this directory>`; result is recorded in `self_check.json` / `validation_report.json`.")
    lines.append("")
    return "\n".join(lines)


_TYPE_SHORTHANDS = {"array", "list", "sequence", "object", "dict", "mapping", "string", "str", "path",
                    "file", "number", "integer", "int", "float", "numeric", "boolean", "bool", "null"}


def _declared_type(spec: Any, defs: Optional[Dict[str, Any]] = None) -> Optional[str]:
    ext = ca.infer_type(spec, defs)
    if ext is not None:
        return ext
    if isinstance(spec, dict):
        for comb in ("anyOf", "oneOf", "allOf"):
            if isinstance(spec.get(comb), list) and spec[comb]:
                types = [_declared_type(x, defs) for x in spec[comb]]
                nonnull = [x for x in types if x and x != "null"]
                if nonnull:
                    return nonnull[0]
        ref = spec.get("$ref")
        if isinstance(ref, str):
            name = ref.split("/")[-1]
            if defs:
                target = defs.get(name)
                if isinstance(target, dict):
                    dt = _declared_type(target, defs)
                    if dt:
                        return dt
            if name in ("summary", "object"):
                return "object"
        if "enum" in spec and isinstance(spec["enum"], list):
            vals = [x for x in spec["enum"] if x is not None]
            if vals:
                v = vals[0]
                if isinstance(v, bool):
                    return "boolean"
                if isinstance(v, (int, float)):
                    return "number"
                if isinstance(v, list):
                    return "array"
                if isinstance(v, dict):
                    return "object"
                return "string"
        t = spec.get("type")
        if isinstance(t, list):
            t = next((x for x in t if isinstance(x, str) and x.lower() != "null"), None)
        if isinstance(t, str):
            return _declared_type(t, defs)
            # (recursive string branch handled below)
    if isinstance(spec, str):
        sl = spec.strip().casefold()
        if sl in _TYPE_SHORTHANDS:
            if sl in ("array", "list", "sequence"):
                return "array"
            if sl in ("object", "dict", "mapping"):
                return "object"
            if sl in ("string", "str", "path", "file"):
                return "string"
            if sl in ("number", "integer", "int", "float", "numeric"):
                return "number"
            if sl in ("boolean", "bool"):
                return "boolean"
            if sl == "null":
                return "null"
    return None


def _schema_root(contract: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(contract, dict):
        return None
    if isinstance(contract.get("properties"), dict):
        return contract
    for key in ("schema", "response_schema", "result_schema", "json_schema", "schema_definition"):
        v = contract.get(key)
        if isinstance(v, dict):
            found = _schema_root(v)
            if found is not None:
                return found
    return None


def _literal_contract_path(spec: Any) -> Optional[str]:
    ext = ca.literal_path(spec)
    if ext is not None:
        return ext
    if not isinstance(spec, str):
        return None
    s = spec.strip()
    if s.casefold() in _TYPE_SHORTHANDS or not s:
        return None
    if re.search(r"\.(?:json|md|csv|jsonl|txt|tsv)$", s, flags=re.I) or ("/" in s and " " not in s):
        return s.replace("\\", "/")
    return None


def _contract_fields(contract: Any, defs: Optional[Dict[str, Any]] = None) -> List[Tuple[str, Any]]:
    fields: List[Tuple[str, Any]] = []
    meta = {"type", "description", "required", "properties", "items", "additionalproperties", "title", "schema_version", "$schema", "$id", "notes", "example"}
    if isinstance(contract, dict):
        props = contract.get("properties")
        if isinstance(props, dict):
            for k, v in props.items():
                fields.append((str(k), v))
            # Include non-property required entries defensively.
            for req in contract.get("required") or []:
                if isinstance(req, str) and req not in [x[0] for x in fields]:
                    fields.append((req, None))
        else:
            for ck in ("required_fields", "result_fields", "fields", "expected_fields"):
                v = contract.get(ck)
                if isinstance(v, dict):
                    for k, sp in v.items():
                        fields.append((str(k), sp))
                elif isinstance(v, list):
                    for k in v:
                        if isinstance(k, str):
                            fields.append((k, None))
            if not fields:
                for k, v in contract.items():
                    if norm_key(k) in {norm_key(x) for x in meta}:
                        continue
                    # Artifact-only keys do not belong in result.json; filename lists handled separately.
                    fields.append((str(k), v))
            # Always include explicitly required top-level keys.
            for req in contract.get("required") or []:
                if isinstance(req, str) and req not in [x[0] for x in fields]:
                    fields.append((req, None))
    elif isinstance(contract, list):
        for k in contract:
            if isinstance(k, str):
                fields.append((k, None))
    return fields


def _all_contract_fields(contract: Any) -> List[Tuple[str, Any]]:
    ext = ca.extract_fields(contract)
    if ext:
        return ext
    # Prefer an explicit JSON Schema / response_schema when present.
    schema = _schema_root(contract)
    if schema is not None and isinstance(schema.get("properties"), dict):
        fields: List[Tuple[str, Any]] = [(str(k), v) for k, v in schema["properties"].items()]
        for req in schema.get("required") or []:
            if isinstance(req, str) and req not in [x[0] for x in fields]:
                fields.append((req, None))
        return fields
    # Handle {"result.json": {...}} or {"result": {...}} wrapper forms.
    if isinstance(contract, dict):
        for key in ("result.json", "result", "result_json"):
            if isinstance(contract.get(key), (dict, list)):
                inner = _contract_fields(contract[key])
                if inner:
                    return inner
    return _contract_fields(contract)


def _resolve_contract_field(name: str, spec: Any, ctx: Dict[str, Any]) -> Tuple[Any, bool, str]:
    """Resolve one contract field using declared JSON type + semantic name.

    Returns (value, resolved?, method).
    """
    desired = _declared_type(spec)
    nk = norm_key(name)
    literal = _literal_contract_path(spec)
    extra = ca.resolve_extra_field(name, spec, ctx)
    if extra is not None:
        return extra
    if literal and desired is None:
        desired = "string"
    if nk in ("caseid", "caseidentifier", "id"):
        return ctx["case_id"], True, "case_id"
    if nk in ("status", "overallstatus", "executionstatus", "completionstatus"):
        return ctx["status"], True, "status"
    if nk in ("summary", "overview", "cleaningsummary", "executivesummary"):
        return ctx["summary"], True, "summary"
    if nk in ("qualityreportdata", "qualityreportjson"):
        return ctx["report"], True, "report object"
    if nk in ("qualityreport", "qualityreportpath", "dqreport", "dataqualityreport"):
        if desired == "object":
            return ctx["report"], True, "report object"
        if desired == "array":
            return ctx["report"]["field_issues"], True, "field issue list"
        return literal or "quality_report.md", True, "quality report path"
    if nk in ("rulesdata", "effectivefieldrules"):
        return ctx["rules_data"], True, "rules object"
    if nk in ("rules", "rulespath", "cleaningrules", "appliedrules", "rulesapplied"):
        if desired == "object":
            return ctx["rules_data"], True, "rules object"
        if desired == "array":
            return list(ctx["rules_data"].get("fields", {}).values()), True, "effective field rule list"
        return literal or "rules_applied.json", True, "rules path"
    if nk in ("cleanedtables", "cleanedtablepaths", "cleanedtablespaths", "outputtables", "tables"):
        vals = ctx["cleaned_paths"]
        if desired == "string":
            return ("cleaned.csv" if vals else None), bool(vals), "primary cleaned table path"
        if desired == "object":
            return {"paths": vals, "tables": ctx["tables_data"]}, True, "cleaned tables object"
        return vals, True, "list of cleaned table paths"
    if nk in ("cleanedtable", "cleanedcsv", "cleaneddataset"):
        if desired == "array":
            return ctx["primary_rows"], True, "primary cleaned rows"
        if desired == "object":
            return ctx["tables_data"][0] if ctx["tables_data"] else {"rows": []}, True, "cleaned table object"
        return literal or ("cleaned.csv" if ctx["cleaned_paths"] else None), (bool(literal) or bool(ctx["cleaned_paths"])), "primary cleaned table path"
    if nk in ("cleanedrows", "cleanedrecords", "cleanrows", "cleanedobservations"):
        if desired == "string":
            return literal or "cleaned_data.json", True, "cleaned data JSON path"
        if desired == "object":
            return ctx["tables_data"][0] if ctx["tables_data"] else {"rows": []}, True, "primary cleaned table object"
        return ctx["primary_rows"], True, "primary cleaned rows"
    if nk in ("cleaneddata", "cleaneddatasetdata", "tablesdata"):
        if desired == "string":
            return literal or "cleaned_data.json", True, "cleaned data JSON path"
        if desired == "array":
            return ctx["primary_rows"], True, "primary cleaned rows"
        return {"tables": ctx["tables_data"], "primary_table": ctx["primary_name"], "rows": ctx["primary_rows"]}, True, "cleaned data object"
    if nk in ("codepaths", "codepath", "sourcecode", "code", "scripts", "executablecode", "reproductioncode"):
        if desired == "object":
            return {"paths": ctx["code_paths"]}, True, "code inventory"
        if desired == "string":
            return ctx["code_paths"][0] if ctx["code_paths"] else "code", True, "code entrypoint"
        return ctx["code_paths"], True, "code paths"
    if nk in ("evidencpaths", "evidencpaths", "evidencepaths", "evidence", "evidencefiles", "auditevidence"):
        if desired == "object":
            return {"paths": ctx["evidence_paths"], "sha256_manifest": "run_manifest.json"}, True, "evidence object"
        if desired == "string":
            return ctx["evidence_paths"][0] if ctx["evidence_paths"] else None, bool(ctx["evidence_paths"]), "first evidence path"
        return ctx["evidence_paths"], True, "evidence path list"
    if nk in ("rowflow", "rowcounts", "rowlineage", "rowaccounting"):
        if nk in ("rowcounts", "rowlineage", "rowaccounting"):
            rf = ctx["report"]["row_flow"]
            rc = {"in": rf.get("input_rows"), "out": rf.get("retained_rows"),
                  "removed_qc_invalid": rf.get("removed_qc_invalid_rows"),
                  "removed_duplicate": rf.get("removed_duplicate_rows"),
                  "held_for_review": rf.get("held_conflict_rows"),
                  "retained": rf.get("retained_rows"), "conservation_check": rf.get("conservation_check"),
                  "by_group": rf.get("by_group")}
            if desired == "string":
                return "quality_report.json", True, "row counts in quality report"
            return rc, True, "row_counts object"
        if desired == "string":
            return "quality_report.json", True, "row flow in quality report"
        return ctx["report"]["row_flow"], True, "row flow"
    if nk in ("uncertainty", "uncertainties", "uncertaintyregister"):
        return ctx["uncertainty_messages"], True, "uncertainty messages"
    if nk in ("limitations", "limitation", "boundaries"):
        return ctx["report"]["limitations"], True, "limitations"
    if nk in ("sources", "sourcematerials", "sourcefiles", "inputfiles", "inputs", "provenance"):
        if desired == "object":
            return ctx["sources_obj"], True, "sources/provenance object"
        if desired == "string":
            return "source_snapshot.json", True, "source snapshot path"
        return ctx["sources_list"], True, "sources list"
    if nk in ("fieldissues", "qualityissues", "issues", "problems", "anomalies"):
        if desired == "string":
            return literal or "field_issues.csv", True, "field issues CSV path"
        if desired == "object":
            return {"fields": ctx["report"]["field_issues"]}, True, "field issues object"
        return ctx["report"]["field_issues"], True, "field issue list"
    if nk in ("missingsummary", "missingfieldsummary"):
        items = [{"group": f["group"], "field": f["field"], "raw_missing_count": f["raw_missing_count"],
                  "raw_missing_rate": f["raw_missing_rate"], "missing_by_reason": f["missing_by_reason"],
                  "output_missing_count": f["output_missing_count"], "output_missing_rate": f["output_missing_rate"]}
                 for f in ctx["report"]["field_issues"] if f["raw_missing_count"] or f["output_missing_count"]]
        if desired == "object":
            return {"items": items, "total": ctx["report"]["missing"]["raw_missing_total"]}, True, "missing summary object"
        if desired == "string":
            return "quality_report.json", True, "missing summary in quality report"
        return items, True, "missing summary list"
    if nk in ("missing",):
        return ctx["report"]["missing"], True, "missing summary"
    if nk in ("outliers", "outliersummary"):
        return ctx["report"]["outliers"], True, "outlier summary"
    if nk in ("duplicates", "duplicategroups", "duplicatesummary"):
        return ctx["report"]["duplicates"], True, "duplicate summary"
    if nk in ("unitconversions", "conversions", "unitmapping"):
        return ctx["report"]["unit_conversions"], True, "unit conversion log"
    if nk in ("changelog", "transformlog", "changes", "changerecords", "auditlog"):
        if desired == "string":
            return "transform_log.jsonl", True, "transform log path"
        if desired == "object":
            return {"path": "transform_log.jsonl", "events": ctx["events"], "count": len(ctx["events"])}, True, "transform log object"
        return ctx["events"], True, "transform events"
    if nk in ("qualitychecks", "selfcheck", "validation", "validationreport", "checks"):
        if desired == "string":
            return "self_check.json", True, "self-check path"
        return ctx["self_check"], True, "self-check object"
    if nk in ("artifacts", "artifactindex", "outputfiles", "files", "deliverables"):
        if desired == "object":
            return ctx["artifacts_map"], True, "artifact map"
        if desired == "string":
            return "artifact_index.json", True, "artifact index path"
        return ctx["artifact_paths"], True, "artifact path list"
    if nk in ("analysisresults", "mainresults", "results", "cleaningresults"):
        return {
            "cleaned_tables": ctx["tables_data"], "quality_summary": ctx["report"]["row_flow"],
            "field_issues": ctx["report"]["field_issues"], "missing": ctx["report"]["missing"],
            "outliers": ctx["report"]["outliers"], "duplicates": ctx["report"]["duplicates"],
        }, True, "cleaning analysis results"
    if nk in ("metadata", "runmetadata"):
        return {"case_id": ctx["case_id"], "engine_version": VERSION, "status": ctx["status"],
                "inputs": ctx["sources_obj"], "artifact_index": "artifact_index.json"}, True, "metadata"
    if nk in ("runlog", "log", "logs", "executionlog"):
        if desired == "array":
            p = ctx["out_dir"] / "run.log"
            return (p.read_text(encoding="utf-8").splitlines() if p.exists() else []), True, "run log lines"
        return "run.log", True, "run log path"
    if nk in ("warnings", "degradations"):
        return ctx["report"].get("warnings", []), True, "warnings list"
    if nk in ("audittrail", "evidencelog"):
        return {"evidence_paths": ctx["evidence_paths"], "ledger": "cell_audit.jsonl", "manifest": "run_manifest.json"}, True, "audit trail"
    if nk in ("statistics", "descriptivestatistics", "numericstatistics"):
        return ctx["summary"]["numeric_completeness"], True, "cleaning count statistics only (no population inference)"
    if nk in ("fielduplicates", "fieldevents", "cellledger", "rowmap"):
        path = {"fieldevents": "transform_log.jsonl", "cellledger": "cell_audit.jsonl", "rowmap": "row_map.csv"}.get(nk)
        if path:
            if desired == "array":
                return (ctx["events"] if nk == "fieldevents" else ctx["cell_audit"] if nk == "cellledger" else []), True, path
            return path, True, path
    if nk in ("method", "methodology"):
        return {"name": "auditable deterministic table cleaning", "principles": ctx["policy"].get("principles", {})}, True, "method"
    if nk in ("review", "reviewnotes", "manualreview", "humanreview"):
        conflicts = ctx["report"]["duplicates"].get("review_required_groups", 0)
        open_items = len(ctx["report"].get("uncertainty", []))
        if conflicts or open_items:
            return (f"Review required: {conflicts} duplicate/conflict group(s) and {open_items} uncertainty item(s). See quality_report.md and cell_audit.jsonl."), True, "review summary"
        if desired == "string":
            return "No manual review flags were raised by the deterministic consistency checks.", True, "review summary"
        return None, True, "no review required (null allowed)"
    if nk in ("policy", "cleaningpolicy"):
        return ctx["policy"], True, "policy"
    if nk in ("datadictionary", "dictionary", "specs", "effectivefields", "fields"):
        if desired == "array":
            return list(ctx["rules_data"].get("fields", {}).values()), True, "field rules list"
        return ctx["rules_data"].get("fields", {}), True, "field rules map"
    return None, False, "unmapped"


def _enrich_outlier_events(events: List[Dict[str, Any]]) -> None:
    """Attach the QC decision explicitly (the event action is 'qc_out_of_range')."""
    for ev in events:
        if ev.get("action") == "qc_out_of_range":
            # At creation, extra kwargs originally contained action=<decision> but _event overwrites it.
            # The decision is preserved in raw/semantic fields by clean_raw_table before returning.
            if "decision" not in ev:
                ev["decision"] = ev.get("_decision") or "flag"


def _count_unresolved_cells(groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for g in groups:
        for rec in g["all_records"]:
            for col, st in rec["states"].items():
                flags = st.get("flags") or []
                interesting = [f for f in flags if f in ("unit_unresolved", "unit_mismatch", "ambiguous_date_order", "unmapped_category", "qc_bound_unit_unconvertible", "unrecognized_unit_label_unexpected", "invalid_numeric_format", "invalid_boolean")]
                if st.get("parse_error"):
                    msg = st.get("uncertainty") or f"Unparseable source token was not guessed; it is retained raw in the ledger and the cleaned cell is null or explicitly retained as flagged raw."
                    key = ("invalid_source_value", msg)
                    if key not in seen:
                        seen.add(key)
                        out.append({"code": "invalid_source_value", "message": msg, "column": col,
                                    "example_record": rec["record_id"]})
                elif interesting and st.get("uncertainty"):
                    key = (interesting[0], st.get("uncertainty"))
                    if key not in seen:
                        seen.add(key)
                        out.append({"code": interesting[0], "message": st.get("uncertainty"), "column": col,
                                    "example_record": rec["record_id"]})
    return out


def _write_contract_coverage(out_dir: Path, contract: Any, entries: List[Dict[str, Any]], status_after: str) -> None:
    cov = {
        "schema_version": SCHEMA_VERSION, "contract_present": contract is not None,
        "contract_raw": json_safe(contract), "fields": entries,
        "resolved_fields": sum(1 for e in entries if e["resolved"]),
        "unresolved_fields": [e["field"] for e in entries if not e["resolved"]],
        "status_after_contract_check": status_after,
        "note": "Values are emitted with the declared JSON type when the contract supplies a type; all contract field names are present at result.json top level.",
    }
    dump_json(out_dir / "output_contract_coverage.json", cov)


def _list_artifacts(out_dir: Path) -> Tuple[List[str], Dict[str, Any]]:
    paths: List[str] = []
    mapping: Dict[str, Any] = {}
    for p in sorted(out_dir.rglob("*"), key=lambda x: str(x.relative_to(out_dir)).replace("\\", "/")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(out_dir)).replace("\\", "/")
        if rel in ("run_manifest.json", "run.log"):
            continue
        paths.append(rel)
    return paths, {"paths": paths}


def _sources_list(input_path: Path, raw_bytes: bytes, materials: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = [{"path": str(input_path), "role": "primary_case_json", "sha256": sha256_bytes(raw_bytes), "bytes": len(raw_bytes)}]
    for e in materials.get("external_files", []):
        out.append({"path": e.get("path"), "role": "sibling_material", "sha256": e.get("sha256"), "bytes": e.get("bytes"), "encoding": e.get("encoding")})
    for d in materials.get("documents", []):
        out.append({"path": d.get("path"), "role": d.get("kind"), "name": d.get("name")})
    return out


def _write_alias_copies(out_dir: Path) -> None:
    # Conventional names expected by different contract templates.
    aliases = {
        "cleaned.json": "cleaned_data.json",
        "rules.json": "rules_applied.json",
    }
    for dst, src in aliases.items():
        sp, dp = out_dir / src, out_dir / dst
        if sp.exists() and not dp.exists():
            shutil.copyfile(sp, dp)
    # CSV projection of the event ledger.
    events: List[Dict[str, Any]] = []
    p = out_dir / "transform_log.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    events.append(json.loads(line))
                except Exception:
                    pass
    cols = ["seq", "table", "record_id", "source_row", "column", "logical_field", "metric", "action", "raw", "result", "rule_source", "reason"]
    if events:
        write_dict_csv(out_dir / "change_log.csv", events, cols)
    else:
        write_dict_csv(out_dir / "change_log.csv", [], cols)


def _finalize_manifest(out_dir: Path, input_path: Path, raw_bytes: bytes, report: Dict[str, Any],
                       artifacts_index: Dict[str, Any], started: float) -> Dict[str, Any]:
    files = []
    for p in sorted(out_dir.rglob("*"), key=lambda x: str(x.relative_to(out_dir)).replace("\\", "/")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(out_dir)).replace("\\", "/")
        if rel in ("run_manifest.json", "run.log", "self_check.json", "validation_report.json"):
            continue
        b = p.read_bytes()
        files.append({"path": rel, "bytes": len(b), "sha256": sha256_bytes(b)})
    manifest = {
        "schema_version": SCHEMA_VERSION, "engine_version": VERSION,
        "python_version": platform.python_version(), "platform": platform.platform(),
        "created_at": utc_now(), "elapsed_seconds": round(time.time() - started, 3),
        "input_path": str(input_path), "input_sha256": sha256_bytes(raw_bytes),
        "entrypoint": "code/clean_case.py run", "determinism": {
            "random_seed": None, "nondeterministic_ops": False,
            "note": "Cleaning, dedupe, conversion, CSV and JSON generation are deterministic. created_at/elapsed_seconds in this manifest and run.log timestamps are volatile metadata and excluded from data-artifact equality checks.",
        },
        "row_flow": report["row_flow"], "files": files,
        "primary_artifacts": artifacts_index,
    }
    dump_json(out_dir / "run_manifest.json", manifest)
    return manifest


def run_case(input_path: Path, out_dir: Path, work_dir: Path, profile_path: Optional[str] = None,
             debug: bool = False) -> Dict[str, Any]:
    started = time.time()
    log = RunLog()
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    # Safe deterministic rerun: only a directory previously marked as this engine's
    # output may have generated artifacts replaced. Inputs live elsewhere and are never touched.
    marker = out_dir / ".auditable_cleaning_output"
    if marker.exists():
        generated_names = [
            "cleaned_tables", "raw_snapshot", "code", "resources",
            "result.json", "cleaned.csv", "cleaned_data.json", "cleaned.json", "quality_report.json",
            "quality_report.md", "quality_report.csv", "field_issues.csv", "rules_applied.json", "rules.json",
            "transform_log.jsonl", "change_log.csv", "cell_audit.jsonl", "row_map.csv", "row_map.jsonl",
            "source_snapshot.json", "raw_tables.json", "artifact_index.json", "output_contract_coverage.json",
            "validation_report.json", "self_check.json", "run_manifest.json", "run.log", "error_report.json",
        ]
        for name in generated_names:
            target = out_dir / name
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                elif target.exists() or target.is_symlink():
                    target.unlink()
            except Exception:
                pass
    marker.write_text("Generated by auditable-research-cleaning; safe to regenerate. Original inputs are never stored here as mutable sources.\n", encoding="utf-8")
    raw_bytes = input_path.read_bytes()
    # Very early honest partial result; overwritten atomically-ish when full artifacts exist.
    early = {
        "case_id": input_path.stem, "status": "partial", "summary": {"stage": "started"},
        "uncertainty": ["Execution started; final audit was not yet complete when this placeholder was written."],
        "sources": [str(input_path)],
    }
    dump_json(out_dir / "result.json", early)
    try:
        case, raw_bytes, enc = _decode_case(input_path)
        log.add(f"decoded input={input_path} encoding={enc} bytes={len(raw_bytes)} sha256={sha256_bytes(raw_bytes)}")
        policy, unit_data = load_resources()
        converter = UnitConverter(unit_data, int(policy.get("decimal_precision", 40)))
        materials = extract_materials(case, input_path)
        case_id = materials["case_id"]
        log.add(f"case_id={case_id} discovered_tables={len(materials['tables'])} documents={len(materials['documents'])}")
        profile = load_profile(profile_path)
        store = collect_specs_and_policy(case, materials, converter, policy)
        apply_profile(store, profile)
        log.add(f"field_specs={len(store.field_specs())} primary_key_declarations={len(store.primary_key_declarations)}")
        raw_tables: List[Dict[str, Any]] = []
        for asset in materials["tables"]:
            try:
                raw_tables.append(parse_raw_table(asset))
                log.add(f"parsed table name={raw_tables[-1]['name']} rows={len(raw_tables[-1]['rows_raw'])} columns={len(raw_tables[-1]['headers_raw'])} delimiter={raw_tables[-1].get('delimiter')!r}")
            except Exception as exc:
                log.add(f"ERROR parsing table {asset.get('name')}: {exc}")
        warnings: List[Dict[str, Any]] = []
        uncertainties: List[Dict[str, Any]] = []
        cleaned_tables: List[Dict[str, Any]] = []
        for raw in raw_tables:
            try:
                cleaned_tables.append(clean_raw_table(raw, store, converter, policy, warnings, uncertainties))
            except Exception as exc:
                warnings.append({"code": "table_cleaning_error", "table": raw.get("name"), "message": str(exc)})
                uncertainties.append({"code": "table_cleaning_error", "message": f"Table {raw.get('name')} could not be fully cleaned: {exc}"})
                log.add(f"ERROR cleaning table {raw.get('name')}: {exc}")
        groups: List[Dict[str, Any]] = []
        duplicate_groups: List[Dict[str, Any]] = []
        events: List[Dict[str, Any]] = []
        if cleaned_tables:
            groups, duplicate_groups = build_groups(cleaned_tables, profile, store, policy, warnings, uncertainties, events)
        uncertainties.extend(_count_unresolved_cells(groups))
        # Representation events from decoding/normalization are prepended.
        rep_events: List[Dict[str, Any]] = []
        for t in cleaned_tables:
            rep_events.extend(t.get("representation_events", []))
        if not rep_events and log.lines:
            pass
        # Write immutable snapshots before derived artifacts.
        _write_raw_snapshot(out_dir, input_path, raw_bytes, case, materials, raw_tables)
        code_paths = _copy_code_bundle(out_dir, SKILL_ROOT, {})
        # Clean CSV and data JSON.
        cleaned_paths: List[str] = []
        tables_data: List[Dict[str, Any]] = []
        used_names: set = set()
        for gi, g in enumerate(groups, start=1):
            base = safe_filename(g["name"])
            candidate = base
            if candidate in used_names:
                candidate = f"{base}_{gi}"
            used_names.add(candidate)
            rel = f"cleaned_tables/{candidate}.csv"
            rows = [r["data"] for r in g["records"]]
            write_csv(out_dir / rel, g["columns"], _csv_projection_rows(g))
            cleaned_paths.append(rel)
            tables_data.append({
                "name": g["name"], "path": rel, "columns": g["columns"], "rows": rows,
                "record_ids": [r["record_id"] for r in g["records"]],
                "kind": g["kind"], "metric_column": g.get("metric_col"), "value_column": g.get("value_col"),
                "unit_column": g.get("unit_col"), "row_flow": g["row_flow"], "key_columns": g["key_columns"],
                "key_basis": g["key_basis"], "source_tables": g["tables"],
            })
        primary_idx = 0
        if groups:
            # Prefer the group with most retained records; stable extraction order breaks ties.
            primary_idx = max(range(len(groups)), key=lambda i: (len(groups[i]["records"]), -i))
            shutil.copyfile(out_dir / cleaned_paths[primary_idx], out_dir / "cleaned.csv")
        else:
            # Empty but well-formed outputs for an unsupported/empty case.
            write_csv(out_dir / "cleaned.csv", [], [])
            cleaned_paths = ["cleaned.csv"]
            tables_data = [{"name": "empty", "path": "cleaned.csv", "columns": [], "rows": [], "record_ids": [], "kind": "empty", "row_flow": {"input_rows": 0, "retained_rows": 0}}]
        cleaned_data_obj = {"schema_version": SCHEMA_VERSION, "case_id": case_id,
                            "primary_table": tables_data[primary_idx]["name"] if tables_data else None,
                            "primary_index": primary_idx, "tables": tables_data,
                            "note": "Rows contain cleaned canonical data only. Per-cell flags, raw tokens, provenance and row outcomes are in cell_audit.jsonl/row_map.csv/transform_log.jsonl."}
        dump_json(out_dir / "cleaned_data.json", cleaned_data_obj)
        # Row maps and per-cell audit.
        all_row_maps: List[Dict[str, Any]] = []
        cell_audit: List[Dict[str, Any]] = []
        for g in groups:
            all_row_maps.extend(g["row_map"])
            for rec in g["all_records"]:
                for col in g["columns"]:
                    st = rec["states"].get(col, {})
                    cell_audit.append({
                        "group": g["name"], "table": rec["table"], "record_id": rec["record_id"],
                        "source_row": rec["source_row"], "column": col,
                        "logical_field": st.get("logical_field") or col, "metric": st.get("metric"),
                        "raw": st.get("raw"), "clean": rec["data"].get(col), "type": st.get("type"),
                        "missing_class": st.get("missing_class"), "quality": st.get("quality"),
                        "flags": st.get("flags") or [], "actions": st.get("actions") or [],
                        "changed": bool(st.get("changed")), "parse_error": bool(st.get("parse_error")),
                        "out_of_range": bool(st.get("out_of_range")), "converted": bool(st.get("converted")),
                        "rounded": bool(st.get("rounded")), "true_zero": bool(st.get("true_zero")),
                        "source_unit": st.get("source_unit"),
                        "target_unit": st.get("target_unit"), "limit": st.get("limit"),
                        "outcome": rec.get("outcome"), "kept_record_id": rec.get("kept_record_id"),
                        "duplicate_group": rec.get("duplicate_group"),
                        "raw_uncertainty": st.get("uncertainty"),
                        "synthetic_missing_column": bool(st.get("synthetic_missing_column")),
                        "reported_uncertainty": st.get("reported_uncertainty"),
                    })
        _write_jsonl(out_dir / "cell_audit.jsonl", cell_audit)
        _write_jsonl(out_dir / "row_map.jsonl", all_row_maps)
        write_dict_csv(out_dir / "row_map.csv", all_row_maps, ["record_id", "table", "source_row", "outcome", "kept_record_id", "group_id", "reason"])
        # Assign deterministic sequence numbers to material events.
        for i, ev in enumerate(events, start=1):
            ev["seq"] = i
        # Some events came from _clean_numeric's extra `action` kwarg; recover QC decisions.
        for ev in events:
            if ev.get("action") == "qc_out_of_range" and "decision" not in ev:
                # At event construction, `action` in extra kwargs overwrote event action.
                # The raw value is retained; recompute the declared action from the rule if needed below.
                ev["decision"] = "flag"
        _write_jsonl(out_dir / "transform_log.jsonl", events)
        # Report + rules.
        report = _compute_reports(case_id, groups, cell_audit, all_row_maps, events, rep_events,
                                  duplicate_groups, warnings, uncertainties)
        # Holdout/status: unresolved contract, no usable tables, or a header-only empty
        # dataset make the delivery partial rather than claiming a complete analysis.
        if not report["row_flow"]["input_rows"]:
            uncertainties.append({"code": "empty_table_no_observations",
                                  "message": "No data records were available. Header-only/empty tables are reported honestly; no values were fabricated."})
            report["uncertainty"] = _message_list(uncertainties)
        prelim_status = "complete" if (groups and cleaned_tables and report["row_flow"]["input_rows"] > 0 and not any(w.get("code") == "table_cleaning_error" for w in warnings)) else "partial"
        dump_json(out_dir / "quality_report.json", report)
        (out_dir / "quality_report.md").write_text(_render_quality_md(report, prelim_status), encoding="utf-8", newline="\n")
        write_dict_csv(out_dir / "field_issues.csv", report["field_issues"], [
            "group", "field", "column", "metric", "type", "raw_rows", "raw_missing_count", "raw_missing_rate",
            "invalid_source_count", "out_of_range_count", "conversion_count", "rounded_count", "changed_count",
            "output_rows", "output_missing_count", "output_missing_rate", "issue_types",
        ])
        write_dict_csv(out_dir / "quality_report.csv", report["field_issues"], [
            "group", "field", "column", "metric", "type", "raw_rows", "raw_nonempty", "raw_missing_count",
            "raw_missing_rate", "raw_missing_percent", "invalid_source_count", "out_of_range_count",
            "conversion_count", "rounded_count", "changed_count", "output_rows", "output_missing_count",
            "output_missing_rate", "output_missing_percent", "output_nonmissing", "issue_types",
        ])
        rules_effective: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION, "case_id": case_id, "engine_version": VERSION,
            "policy_version": policy.get("policy_version"), "principles": policy.get("principles"),
            "precedence": [
                "1. explicit cleaning workorder and field/metric rules in runtime input",
                "2. data dictionary units, types, roles and ranges",
                "3. reviewed profile overrides supplied to this invocation",
                "4. conservative built-in normalization policy (no imputation, flag unknown units, preserve zero)",
            ],
            "primary_key_declarations": store.primary_key_declarations,
            "effective_groups": [{"group": g["name"], "columns": g["columns"], "primary_key": g["key_columns"],
                                  "key_basis": g["key_basis"], "kind": g["kind"], "tables": g["tables"]} for g in groups],
            "global_rules": {k: json_safe(v) for k, v in store.global_rules.items()},
            "profile_overrides": json_safe(profile),
            "fields": {},
            "built_in_policy_path": "resources/default_policy.json",
            "built_in_unit_table_path": "resources/unit_rules.json",
            "missing_code_policy": {
                "default_sentinels": policy.get("default_sentinels"),
                "true_zero_preserved": policy.get("true_zero_tokens"),
                "semantics": report["missing"]["semantics"],
            },
            "unresolved_or_inferred": [u for u in _message_list(uncertainties)],
        }
        for spec in store.field_specs():
            clean_spec = {}
            for k, v in spec.items():
                if k.startswith("_"):
                    continue
                clean_spec[k] = json_safe(v)
            rules_effective["fields"][spec["name"]] = clean_spec
        dump_json(out_dir / "rules_applied.json", rules_effective)
        # Update report status/uncertainty wording, then early contract coverage check.
        summary_obj = {
            "case_id": case_id, "status": prelim_status, "engine_version": VERSION,
            "row_flow": report["row_flow"], "cleaned_table_count": len(groups),
            "field_count": len(report["field_issues"]),
            "missing_raw_total": report["missing"]["raw_missing_total"],
            "duplicate_groups": report["duplicates"]["total_groups"],
            "conflict_groups": report["duplicates"]["conflict_groups"],
            "unit_conversions": len(report["unit_conversions"]),
            "qc_outlier_events": report["outliers"]["count"],
            "uncertainty_count": len(_message_list(uncertainties)),
            "no_imputation": True,
            "numeric_completeness": {
                "note": "Counts only; no inferential statistics.",
                "fields_with_valid_values": sum(1 for f in report["field_issues"] if f["output_nonmissing"] > 0),
            },
        }
        # Artifact registry before result.
        evidence_paths = [
            "source_snapshot.json", "raw_tables.json", "raw_snapshot/manifest.json",
            "rules_applied.json", "transform_log.jsonl", "change_log.csv", "cell_audit.jsonl",
            "row_map.csv", "quality_report.md", "quality_report.json",
        ]
        for p in ("code/clean_case.py", "code/cleaning_core.py", "code/cleaning_pipeline.py", "code/contract_adapter.py", "code/validate_output.py"):
            if (out_dir / p).exists():
                evidence_paths.append(p)
        # Ensure CSV alias exists before inventory/result references.
        _write_alias_copies(out_dir)
        dump_json(out_dir / "artifact_index.json", {"schema_version": SCHEMA_VERSION, "case_id": case_id, "primary": {
            "cleaned_tables": cleaned_paths, "cleaned_csv": "cleaned.csv", "cleaned_data": "cleaned_data.json",
            "quality_report_json": "quality_report.json", "quality_report_md": "quality_report.md",
            "rules": "rules_applied.json", "evidence": evidence_paths, "code": code_paths,
        }})
        # Load validator lazily (file copied alongside).
        self_check: Dict[str, Any] = {"status": "pending_initial_generation"}
        try:
            from validate_output import validate_output_dir
            self_check = validate_output_dir(out_dir)
            dump_json(out_dir / "validation_report.json", self_check)
            dump_json(out_dir / "self_check.json", self_check)
            if "evidence_paths" in self_check:
                pass
        except Exception as exc:
            self_check = {"overall": "error", "ok": False, "error": f"Validator could not run: {exc}"}
            dump_json(out_dir / "self_check.json", self_check)
            dump_json(out_dir / "validation_report.json", self_check)
        # Build contract-aware result.
        contract = materials.get("output_contract")
        if isinstance(contract, str):
            ctext = contract.strip()
            if ctext[:1] in "{[":
                try:
                    contract = json.loads(ctext)
                except Exception:
                    pass
            elif (input_path.parent / ctext).is_file():
                try:
                    contract = read_json(input_path.parent / ctext)
                except Exception:
                    pass
        base_result: Dict[str, Any] = {
            "case_id": case_id, "status": prelim_status, "summary": summary_obj,
            "cleaned_tables": cleaned_paths, "cleaned_csv": "cleaned.csv",
            "cleaned_rows": [r["data"] for r in groups[primary_idx]["records"]] if groups else [],
            "cleaned_data": cleaned_data_obj, "quality_report": "quality_report.md",
            "quality_report_data": report, "rules": "rules_applied.json", "rules_data": rules_effective,
            "code_paths": code_paths, "evidence_paths": evidence_paths,
            "row_flow": report["row_flow"], "uncertainty": _message_list(uncertainties),
            "uncertainty_details": uncertainties, "limitations": report["limitations"],
            "sources": _sources_list(input_path, raw_bytes, materials),
            "field_issues": report["field_issues"], "issues": report["field_issues"],
            "transform_log_path": "transform_log.jsonl", "change_log_path": "change_log.csv",
            "cell_audit_path": "cell_audit.jsonl", "row_map_path": "row_map.csv",
            "artifact_index_path": "artifact_index.json", "self_check_path": "self_check.json",
            "validation": {"ok": bool(self_check.get("ok")), "overall": self_check.get("overall"),
                           "path": "self_check.json"},
            "analysis_results": {
                "cleaned_tables": tables_data,
                "field_issues": report["field_issues"],
                "missing": report["missing"],
                "outliers": report["outliers"],
                "duplicates": report["duplicates"],
            },
            "provenance": {
                "input_sha256": sha256_bytes(raw_bytes), "engine_version": VERSION,
                "source_snapshot": "source_snapshot.json", "rules": "rules_applied.json",
                "manifest": "run_manifest.json", "events": "transform_log.jsonl",
            },
        }
        # Inventory now (before result and manifest).
        art_paths, _ = _list_artifacts(out_dir)
        # Context for contract mapping.
        ctx = {
            "case_id": case_id, "status": prelim_status, "summary": summary_obj, "report": report, "out_dir": out_dir,
            "rules_data": rules_effective, "cleaned_paths": cleaned_paths, "tables_data": tables_data,
            "primary_rows": base_result["cleaned_rows"], "primary_name": cleaned_data_obj["primary_table"],
            "code_paths": code_paths, "evidence_paths": evidence_paths,
            "uncertainty_messages": _message_list(uncertainties), "events": events,
            "self_check": self_check, "artifacts_map": {"paths": art_paths}, "artifact_paths": art_paths,
            "policy": policy, "cell_audit": cell_audit, "sources_obj": {"input": _sources_list(input_path, raw_bytes, materials)},
            "sources_list": _sources_list(input_path, raw_bytes, materials), "row_map": all_row_maps,
        }
        results: Dict[str, Any] = dict(base_result)
        coverage: List[Dict[str, Any]] = []
        status_spec: Any = None
        if contract is not None:
            for fname, spec in _all_contract_fields(contract):
                if norm_key(fname) in ("status", "overallstatus", "executionstatus", "completionstatus", "deliverystatus"):
                    status_spec = spec
                # Base known key gets contract-type adaptation through resolver when semantics exist.
                val, resolved, method = _resolve_contract_field(fname, spec, ctx)
                if not resolved and fname in results:
                    val, resolved, method = results[fname], True, "base_result"
                results[fname] = val
                cov_entry = {
                    "field": fname, "declared_type": _declared_type(spec),
                    "resolved": bool(resolved), "method": method,
                    "value_type": type(val).__name__,
                    "value_summary": (val if isinstance(val, (str, int, float, bool)) and len(str(val)) < 240 else f"<{type(val).__name__}>"),
                }
                cov_entry.update(ca.contract_coverage_extras(spec))
                coverage.append(cov_entry)
        unresolved_contract = [c["field"] for c in coverage if not c["resolved"]]
        final_status = prelim_status
        if unresolved_contract and final_status == "complete":
            final_status = "partial"
            results["status"] = ca.adapt_status("partial", status_spec) if status_spec is not None else "partial"
            results["uncertainty"] = list(results.get("uncertainty", [])) + [
                "Unresolved output_contract fields: " + ", ".join(unresolved_contract)
            ]
        results["output_contract_status"] = {
            "contract_present": contract is not None, "requested_fields": [c["field"] for c in coverage],
            "resolved_fields": [c["field"] for c in coverage if c["resolved"]],
            "unresolved_fields": unresolved_contract, "coverage_path": "output_contract_coverage.json",
        }
        _write_contract_coverage(out_dir, contract, coverage, final_status)
        if final_status != prelim_status:
            summary_obj["status"] = final_status
            report["status_after_validation"] = final_status
            dump_json(out_dir / "quality_report.json", report)
            (out_dir / "quality_report.md").write_text(_render_quality_md(report, final_status), encoding="utf-8", newline="\n")
        # Write the contract-aware result before the final validation pass so the
        # validator inspects the actual delivered result.json, not the early placeholder.
        dump_json(out_dir / "result.json", results)
        try:
            from validate_output import validate_output_dir
            self_check = validate_output_dir(out_dir)
            dump_json(out_dir / "validation_report.json", self_check)
            dump_json(out_dir / "self_check.json", self_check)
            results["validation"] = {"ok": bool(self_check.get("ok")), "overall": self_check.get("overall"), "path": "self_check.json"}
            for cov_entry in coverage:
                if cov_entry.get("method") == "self-check object":
                    results[cov_entry["field"]] = self_check
            ctx["self_check"] = self_check
        except Exception as exc:
            log.add(f"WARN validator rerun failed: {exc}")
        dump_json(out_dir / "result.json", results)
        # Refresh artifact list + manifest after all files exist.
        art_paths, _ = _list_artifacts(out_dir)
        artifacts_index = {
            "cleaned_tables": cleaned_paths, "cleaned_csv": "cleaned.csv", "cleaned_data": "cleaned_data.json",
            "quality_report_json": "quality_report.json", "quality_report_md": "quality_report.md",
            "quality_report_csv": "quality_report.csv", "field_issues_csv": "field_issues.csv",
            "rules": "rules_applied.json", "changes": "transform_log.jsonl", "change_log_csv": "change_log.csv",
            "cell_audit": "cell_audit.jsonl", "row_map": "row_map.csv", "raw_snapshot": "source_snapshot.json",
            "self_check": "self_check.json", "validation_report": "validation_report.json",
            "contract_coverage": "output_contract_coverage.json", "code": code_paths,
            "evidence_paths": evidence_paths, "all_paths": art_paths,
        }
        dump_json(out_dir / "artifact_index.json", {"schema_version": SCHEMA_VERSION, "case_id": case_id, "primary": artifacts_index})
        manifest = _finalize_manifest(out_dir, input_path, raw_bytes, report, artifacts_index, started)
        log.add(f"completed status={final_status} rows_in={report['row_flow']['input_rows']} rows_out={report['row_flow']['retained_rows']} fields={len(report['field_issues'])}")
        log.add(f"self_check={self_check.get('overall')} ok={self_check.get('ok')} elapsed={round(time.time()-started,3)}s")
        (out_dir / "run.log").write_text(log.text(), encoding="utf-8", newline="\n")
        (work_dir / "run_summary.json").write_text(json.dumps(json_safe({
            "case_id": case_id, "status": final_status, "out_dir": str(out_dir),
            "row_flow": report["row_flow"], "field_count": len(report["field_issues"]),
            "duplicate_groups": report["duplicates"]["total_groups"], "unit_conversions": len(report["unit_conversions"]),
            "uncertainty": _message_list(uncertainties), "warnings": warnings,
            "validation": {"ok": self_check.get("ok"), "overall": self_check.get("overall")},
            "primary_csv": str(out_dir / "cleaned.csv"), "result_json": str(out_dir / "result.json"),
        }), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"case_id": case_id, "status": final_status, "out_dir": str(out_dir),
                "row_flow": report["row_flow"], "self_check": self_check.get("overall"),
                "results_path": str(out_dir / "result.json")}
    except Exception as exc:
        tb = traceback.format_exc()
        log.add("FATAL " + str(exc))
        log.add(tb)
        dump_json(out_dir / "error_report.json", {"case_id": input_path.stem, "error": str(exc), "traceback": tb})
        partial = {
            "case_id": input_path.stem, "status": "partial", "summary": {"stage": "failed_before_full_delivery"},
            "error": str(exc), "error_report": "error_report.json",
            "uncertainty": ["A fatal exception interrupted processing; inspect error_report.json and run.log. No missing values were fabricated."],
            "sources": [str(input_path)],
        }
        dump_json(out_dir / "result.json", partial)
        try:
            (out_dir / "run.log").write_text(log.text() + tb, encoding="utf-8", newline="\n")
        except Exception:
            pass
        if debug:
            raise
        return {"case_id": input_path.stem, "status": "partial", "error": str(exc), "out_dir": str(out_dir)}


def _print_probe(summary: Dict[str, Any]) -> None:
    print(f"case_id: {summary.get('case_id')}")
    print(f"input_sha256: {summary.get('input_sha256')}")
    print(f"tables_discovered: {len(summary.get('tables', []))}")
    for t in summary.get("tables", []):
        if "error" in t:
            print(f"  - ERROR {t.get('name')}: {t['error']}")
        else:
            print(f"  - {t['name']}: {t['n_rows']} rows x {len(t['columns'])} cols; delimiter={t.get('delimiter')!r}")
            print(f"    columns={t['columns']}")
    print(f"field_specs_detected: {len(summary.get('field_specs_detected', []))}")
    for s in summary.get("field_specs_detected", []):
        print(f"  - {s.get('name')}: type={s.get('type')} target_unit={s.get('target_unit')} range=[{s.get('min')}, {s.get('max')}] action={s.get('outlier_action')}")
    c = summary.get("output_contract")
    print(f"output_contract_present: {c is not None}")
    if c is not None:
        print("output_contract: " + json.dumps(json_safe(c), ensure_ascii=False)[:2000])
    for w in summary.get("warnings", []):
        print("WARNING: " + w)
    print("probe_json: " + str((Path(os.environ.get("PLAYGROUND_CLEAN_WORK", ".")) / "case_probe.json")))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Auditable Scientific Table Cleaning Skill")
    sub = parser.add_subparsers(dest="mode")
    p_probe = sub.add_parser("probe", help="inspect case materials and write case_probe.json")
    p_probe.add_argument("--input", default="/input/case.json")
    p_probe.add_argument("--out", "--work-dir", dest="work", default="/app/work")
    p_probe.add_argument("--json", action="store_true", help="print full JSON summary")
    p_run = sub.add_parser("run", help="run deterministic cleaning and write artifacts")
    p_run.add_argument("--input", default="/input/case.json")
    p_run.add_argument("--out", default="/app/output")
    p_run.add_argument("--work", "--work-dir", dest="work", default="/app/work")
    p_run.add_argument("--profile", default=None, help="optional reviewed JSON overrides")
    p_run.add_argument("--debug", action="store_true")
    # Allow `clean_case.py --input ... --out ...` without explicit subcommand.
    if argv is None:
        argv = sys.argv[1:]
    args_list = list(argv)
    if args_list and args_list[0] not in ("probe", "run", "-h", "--help"):
        args_list = ["run"] + args_list
    args = parser.parse_args(args_list)
    if args.mode == "probe":
        os.environ["PLAYGROUND_CLEAN_WORK"] = args.work
        summary = probe_case(Path(args.input), Path(args.work))
        if args.json:
            print(json.dumps(json_safe(summary), ensure_ascii=False, indent=2))
        else:
            _print_probe(summary)
            print("probe_json: " + str(Path(args.work) / "case_probe.json"))
        return 0
    if args.mode == "run":
        res = run_case(Path(args.input), Path(args.out), Path(args.work), args.profile, debug=args.debug)
        print(json.dumps(json_safe(res), ensure_ascii=False, indent=2))
        return 0 if res.get("status") in ("complete", "ok", "success", "partial") else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
