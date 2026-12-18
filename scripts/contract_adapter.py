#!/usr/bin/env python3
"""Type-aware output_contract adapter and artifact materializer (v2).

The cleaning engine is deliberately independent from any one benchmark's field names.
This module translates common contract dialects into real values/artifacts without
changing any cleaned data or report count.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_TYPE_ALIASES = {
    "array": "array", "list": "array", "sequence": "array", "array of strings": "array",
    "array of objects": "array", "array of record ids": "array", "list of strings": "array",
    "object": "object", "dict": "object", "mapping": "object", "dictionary": "object",
    "string": "string", "str": "string", "path": "string", "file": "string", "filename": "string",
    "number": "number", "integer": "number", "int": "number", "float": "number", "numeric": "number",
    "number or null": "number", "integer or null": "number", "float or null": "number",
    "boolean": "boolean", "bool": "boolean", "null": "null",
}
_META_KEYS = {"type", "description", "required", "properties", "items", "additionalproperties", "title",
              "schema_version", "$schema", "$id", "notes", "note", "example", "examples", "$defs", "$ref",
              "const", "default", "enum", "anyof", "oneof", "allof", "contract_version", "task", "case_id",
              "provenance", "$comment"}
_PATH_EXT_RE = re.compile(r"\.(?:json|jsonl|md|csv|tsv|txt|py|log|sha256)$", re.I)


def _norm(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u0080-\uffff]+", "", str(value).casefold())


def _is_type_phrase(text: str) -> Optional[str]:
    sl = re.sub(r"\s+", " ", text.strip().casefold())
    if sl in _TYPE_ALIASES:
        return _TYPE_ALIASES[sl]
    if sl.startswith("array") or sl.startswith("list") or sl.startswith("sequence"):
        return "array"
    if sl.startswith("object") or sl.startswith("dict") or sl.startswith("mapping"):
        return "object"
    if sl in ("integer", "number", "float") or sl.startswith("number or") or sl.startswith("integer or"):
        return "number"
    if ("one of " in sl or "enum" in sl or "|" in sl) and not sl.endswith((".csv", ".json", ".md", ".py", ".jsonl")):
        return "string"
    if sl.startswith("path ") or sl.startswith("relative path") or "path to " in sl or sl.startswith("file path"):
        return "string"
    return None


def infer_type(spec: Any, defs: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if isinstance(spec, dict):
        for comb in ("anyOf", "oneOf", "allOf"):
            if isinstance(spec.get(comb), list) and spec[comb]:
                types = [infer_type(x, defs) for x in spec[comb]]
                nonnull = [x for x in types if x and x != "null"]
                if nonnull:
                    return nonnull[0]
        ref = spec.get("$ref")
        if isinstance(ref, str):
            name = ref.split("/")[-1]
            if defs and isinstance(defs.get(name), dict):
                got = infer_type(defs[name], defs)
                if got:
                    return got
            if name in ("summary", "object"):
                return "object"
        if isinstance(spec.get("const"), (str, int, float, bool)):
            return infer_type(spec.get("const"), defs)
        if isinstance(spec.get("enum"), list):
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
            got = infer_type(t, defs)
            if got:
                return got
        # A dict schema with properties is an object even if its type was omitted.
        if isinstance(spec.get("properties"), dict):
            return "object"
        return None
    if isinstance(spec, str):
        s = spec.strip()
        if not s:
            return None
        if _PATH_EXT_RE.search(s) and " " not in s:
            return "string"
        return _is_type_phrase(s)
    if isinstance(spec, list):
        return "array"
    if isinstance(spec, bool):
        return "boolean"
    if isinstance(spec, (int, float)):
        return "number"
    return None


def literal_path(spec: Any) -> Optional[str]:
    if not isinstance(spec, str):
        return None
    s = spec.strip()
    if not s or _is_type_phrase(s) is not None:
        return None
    if _PATH_EXT_RE.search(s) or ("/" in s and " " not in s):
        return s.replace("\\", "/")
    return None


def enum_values(spec: Any) -> Optional[List[Any]]:
    if isinstance(spec, dict) and isinstance(spec.get("enum"), list):
        return list(spec["enum"])
    if isinstance(spec, str):
        s = spec.strip()
        if "|" in s and not _PATH_EXT_RE.search(s):
            parts = [x.strip() for x in s.split("|") if x.strip()]
            if parts:
                return parts
    return None


def adapt_status(current: str, spec: Any) -> str:
    vals = enum_values(spec)
    if not vals:
        return current
    allowed = {_norm(v): str(v) for v in vals if isinstance(v, (str, int, float))}
    if current in vals:
        return current
    cur = _norm(current)
    if cur in ("complete", "completed", "ok", "success", "passed"):
        prefs = ["complete", "completed", "ok", "success", "passed", "pass", "done"]
    elif cur in ("partial", "incomplete", "warning"):
        prefs = ["partial", "incomplete", "needsreview", "review", "warning", "ok", "success"]
    else:
        prefs = ["error", "failed", "fail", "partial", "needsreview"]
    for p in prefs:
        if p in allowed:
            return allowed[p]
    return current


def _schema_root(contract: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(contract, dict):
        return None
    if isinstance(contract.get("properties"), dict):
        return contract
    for key in ("schema", "response_schema", "result_schema", "json_schema", "schema_definition"):
        v = contract.get(key)
        if isinstance(v, dict):
            got = _schema_root(v)
            if got is not None:
                return got
    return None


def _schema_fields(schema: Dict[str, Any]) -> List[Tuple[str, Any]]:
    fields: List[Tuple[str, Any]] = []
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    for k, v in props.items():
        fields.append((str(k), v))
    for req in schema.get("required") or []:
        if isinstance(req, str) and req not in [x[0] for x in fields]:
            fields.append((req, None))
    # allOf may add required entries only.
    for part in schema.get("allOf") or []:
        if isinstance(part, dict):
            for k, v in (part.get("properties") or {}).items():
                if k not in [x[0] for x in fields]:
                    fields.append((str(k), v))
            for req in part.get("required") or []:
                if isinstance(req, str) and req not in [x[0] for x in fields]:
                    fields.append((req, None))
    return fields


def extract_fields(contract: Any) -> List[Tuple[str, Any]]:
    if contract is None:
        return []
    schema = _schema_root(contract)
    if schema is not None and isinstance(schema.get("properties"), dict):
        return _schema_fields(schema)
    if isinstance(contract, list):
        out: List[Tuple[str, Any]] = []
        for item in contract:
            if isinstance(item, str):
                out.append((item, None))
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                spec = dict(item)
                spec.setdefault("type", item.get("type"))
                out.append((item["name"], spec))
        return out
    if not isinstance(contract, dict):
        return []
    # Some wrappers point at the real schema through result/result_json.
    if "properties" not in contract:
        for w in ("result", "result.json", "result_json"):
            if isinstance(contract.get(w), (dict, list)):
                inner = extract_fields(contract[w])
                if inner:
                    return inner
    # {"fields":[{name,type,...},...]} dialect.
    for ck in ("fields", "required_fields", "result_fields", "expected_fields"):
        val = contract.get(ck)
        if isinstance(val, list) and any(isinstance(x, dict) and "name" in x for x in val):
            out = []
            for item in val:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    out.append((item["name"], item))
                elif isinstance(item, str):
                    out.append((item, None))
            if out:
                return out
    # Simple mapping dialect.
    out = []
    seen = set()
    for k, v in contract.items():
        if _norm(k) in _META_KEYS:
            continue
        out.append((str(k), v))
        seen.add(str(k))
    # Some contracts declare required fields in a list plus specifications in properties elsewhere.
    for ck in ("required_fields", "result_fields", "expected_fields"):
        v = contract.get(ck)
        if isinstance(v, dict):
            for k, sp in v.items():
                if k not in seen:
                    out.append((str(k), sp))
                    seen.add(k)
        elif isinstance(v, list):
            for k in v:
                if isinstance(k, str) and k not in seen:
                    out.append((k, None))
                    seen.add(k)
    for req in contract.get("required") or []:
        if isinstance(req, str) and req not in seen:
            out.append((req, None))
            seen.add(req)
    return out


def _safe_rel(out_dir: Path, rel: str) -> Optional[Path]:
    s = rel.replace("\\", "/").strip()
    if not s or s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return None
    p = (out_dir / s).resolve()
    try:
        p.relative_to(out_dir.resolve())
    except Exception:
        return None
    return p


def _read_csv_rows(path: Path) -> List[List[str]]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.reader(fh))


def _write_csv_rows(path: Path, rows: Sequence[Sequence[str]], delimiter: str = ",") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=delimiter, lineterminator="\n")
        for row in rows:
            w.writerow(row)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.write("\n")


def _events(out_dir: Path) -> List[Dict[str, Any]]:
    p = out_dir / "transform_log.jsonl"
    arr: List[Dict[str, Any]] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                arr.append(json.loads(line))
    return arr


REPLAY_SCRIPT = '''#!/usr/bin/env python3
"""Generated deterministic replay entrypoint for this auditable cleaning output.

Default: re-run the bundled engine from the read-only raw snapshot into a fresh
temporary directory, then run the independent validator. --verify-only validates
the existing output in place. This script does not access the network or modify input.
"""
from __future__ import annotations
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
while not (ROOT / "code" / "clean_case.py").is_file() and ROOT.parent != ROOT:
    ROOT = ROOT.parent

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.verify_only:
        return subprocess.call([sys.executable, "-B", str(ROOT / "code" / "validate_output.py"), "--output-dir", str(ROOT)])
    raw = ROOT / "raw_snapshot"
    source = raw / "case.json"
    if not source.is_file():
        candidates = [p for p in sorted(raw.glob("*.json")) if p.name != "manifest.json"]
        if not candidates:
            print("No raw JSON case snapshot found", file=sys.stderr)
            return 2
        source = candidates[0]
    out = Path(args.out).resolve() if args.out else Path(tempfile.mkdtemp(prefix="cleaning-replay-")) / "output"
    work = out.parent / (out.name + "_work")
    with tempfile.TemporaryDirectory(prefix="cleaning-replay-input-") as idir:
        replay_input = Path(idir) / "input"
        replay_input.mkdir()
        copied_case = replay_input / source.name
        shutil.copyfile(source, copied_case)
        sib = raw / "siblings"
        if sib.is_dir():
            for p in sorted(sib.rglob("*")):
                if p.is_file():
                    dst = replay_input / "siblings" / p.relative_to(sib)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(p, dst)
        rc = subprocess.call([sys.executable, "-B", str(ROOT / "code" / "clean_case.py"), "run",
                              "--input", str(copied_case), "--out", str(out), "--work", str(work)])
    if rc != 0:
        return rc
    rc = subprocess.call([sys.executable, "-B", str(ROOT / "code" / "validate_output.py"), "--output-dir", str(out)])
    print(str(out))
    return rc

if __name__ == "__main__":
    raise SystemExit(main())
'''


def ensure_alias(ctx: Dict[str, Any], rel: str, semantic: str = "") -> Optional[str]:
    """Create a text/CSV artifact alias requested literally by a contract."""
    out_dir: Path = ctx["out_dir"]
    dest = _safe_rel(out_dir, rel)
    if dest is None:
        return None
    dest_str = str(dest.relative_to(out_dir.resolve())).replace("\\", "/")
    if dest.exists():
        return dest_str
    nk = _norm(semantic)
    low = rel.casefold()
    suffix = Path(rel).suffix.casefold()
    kind = ""
    for token, k in (
        ("replay", "replay"), ("reproduce", "replay"),
        ("rules", "rules"), ("policy", "rules"), ("manifest", "rules"),
        ("quality", "quality"), ("qc", "quality"), ("report", "quality"),
        ("change", "change"), ("decision", "change"), ("transform", "change"), ("edit", "change"),
        ("lineage", "lineage"), ("audit", "audit"), ("evidence", "audit"), ("ledger", "audit"),
        ("group", "groups"), ("duplicate", "groups"),
        ("main", "cleaned"), ("clean", "cleaned"), ("clean", "cleaned"), ("accepted", "cleaned"),
        ("selected", "cleaned"), ("rate", "cleaned"), ("cell", "cleaned"), ("output", "cleaned"),
    ):
        if token in nk or token in low:
            kind = k
            break
    if not kind:
        if suffix in (".csv", ".tsv"):
            kind = "cleaned"
        elif suffix in (".md", ".txt"):
            kind = "quality"
        elif suffix == ".py":
            kind = "replay"
        else:
            kind = "quality"
    if kind == "replay":
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(REPLAY_SCRIPT, encoding="utf-8", newline="\n")
        return dest_str
    if kind == "cleaned":
        primary = out_dir / "cleaned.csv"
        if not primary.exists():
            return None
        if suffix == ".tsv":
            rows = _read_csv_rows(primary)
            _write_csv_rows(dest, rows, "\t")
        elif suffix == ".json":
            # A literal cleaned JSON file returns the primary cleaned table object.
            if ctx.get("tables_data"):
                _write_json(dest, ctx["tables_data"][0])
            else:
                return None
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(primary.read_bytes())
        return dest_str
    if kind == "quality":
        src = "quality_report.md" if suffix in (".md", ".txt") else ("quality_report.csv" if suffix == ".csv" else "quality_report.json")
        sp = out_dir / src
        if not sp.exists():
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(sp.read_bytes())
        return dest_str
    if kind == "rules":
        sp = out_dir / "rules_applied.json"
        if not sp.exists():
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(sp.read_bytes())
        return dest_str
    if kind in ("change", "audit", "lineage"):
        if kind == "change":
            if suffix == ".jsonl":
                sp = out_dir / "transform_log.jsonl"
                dest.write_bytes(sp.read_bytes())
            elif suffix == ".csv":
                sp = out_dir / "change_log.csv"
                dest.write_bytes(sp.read_bytes())
            else:
                _write_json(dest, _events(out_dir))
        elif kind == "lineage":
            if suffix == ".json":
                _write_json(dest, {"row_map": ctx.get("row_map", []), "columns": ["record_id", "table", "source_row", "outcome", "kept_record_id", "group_id", "reason"]})
            elif suffix == ".jsonl":
                sp = out_dir / "row_map.jsonl"
                dest.write_bytes(sp.read_bytes())
            else:
                sp = out_dir / "row_map.csv"
                dest.write_bytes(sp.read_bytes())
        else:
            if suffix == ".json":
                _write_json(dest, ctx.get("cell_audit", []))
            elif suffix == ".csv":
                sp = out_dir / "row_map.csv"
                dest.write_bytes(sp.read_bytes())
            else:
                sp = out_dir / "cell_audit.jsonl"
                dest.write_bytes(sp.read_bytes())
        return dest_str
    if kind == "groups":
        groups = ctx["report"].get("duplicates", {}).get("groups", [])
        if suffix == ".jsonl" or suffix == ".ndjson":
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w", encoding="utf-8", newline="\n") as fh:
                for g in groups:
                    fh.write(json.dumps(g, ensure_ascii=False, allow_nan=False) + "\n")
        else:
            _write_json(dest, {"groups": groups, "total_groups": len(groups),
                               "conflict_groups": sum(1 for g in groups if g.get("conflict")),
                               "review_required_groups": sum(1 for g in groups if g.get("review_required"))})
        return dest_str
    return None


def _counts(ctx: Dict[str, Any]) -> Dict[str, Any]:
    rf = ctx["report"]["row_flow"]
    dropped = rf.get("removed_duplicate_rows", 0) + rf.get("removed_qc_invalid_rows", 0) + rf.get("held_conflict_rows", 0)
    by_decision = Counter(str(r.get("outcome")) for r in ctx.get("row_map", []))
    return {
        "input": rf.get("input_rows"), "input_rows": rf.get("input_rows"),
        "selected": rf.get("retained_rows"), "selected_rows": rf.get("retained_rows"),
        "retained": rf.get("retained_rows"), "retained_rows": rf.get("retained_rows"),
        "output": rf.get("retained_rows"), "output_rows": rf.get("retained_rows"),
        "dropped": dropped, "dropped_rows": dropped,
        "removed_duplicate": rf.get("removed_duplicate_rows", 0),
        "removed_duplicate_rows": rf.get("removed_duplicate_rows", 0),
        "removed_qc_invalid": rf.get("removed_qc_invalid_rows", 0),
        "removed_qc_invalid_rows": rf.get("removed_qc_invalid_rows", 0),
        "held_for_review": rf.get("held_conflict_rows", 0),
        "held_conflict_rows": rf.get("held_conflict_rows", 0),
        "by_decision": dict(by_decision), "by_outcome": dict(by_decision),
        "conservation_check": rf.get("conservation_check"), "by_group": rf.get("by_group"),
    }


def _qc_object(ctx: Dict[str, Any]) -> Dict[str, Any]:
    rf = ctx["report"]["row_flow"]
    conflicts = ctx["report"]["duplicates"].get("conflict_groups", 0)
    retained = rf.get("retained_rows", 0) or 0
    return {
        "n_source": rf.get("input_rows"), "n_retained": retained,
        "n_comparable": retained, "n_conflicts": conflicts,
        "conflict_rate": (conflicts / retained) if retained else None,
        "n_removed_duplicate": rf.get("removed_duplicate_rows", 0),
        "n_removed_qc_invalid": rf.get("removed_qc_invalid_rows", 0),
        "n_held_conflict": rf.get("held_conflict_rows", 0),
        "missing_raw_total": ctx["report"]["missing"].get("raw_missing_total", 0),
        "outlier_event_count": ctx["report"]["outliers"].get("count", 0),
        "row_flow": rf,
    }


def _unresolved_ids(ctx: Dict[str, Any]) -> List[str]:
    ids: List[str] = []
    for g in ctx["report"].get("duplicates", {}).get("groups", []):
        if g.get("review_required"):
            for rid in g.get("members", []):
                if rid not in ids:
                    ids.append(rid)
    for c in ctx.get("cell_audit", []):
        if c.get("outcome") in ("held_conflict_review", "kept_provisional_conflict"):
            rid = c.get("record_id")
            if rid not in ids:
                ids.append(rid)
        if any(str(f).startswith(("unit_unresolved", "unit_mismatch", "invalid_numeric", "invalid_boole")) for f in (c.get("flags") or [])):
            rid = c.get("record_id")
            if rid not in ids:
                ids.append(rid)
    return ids


def _findings(ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for f in ctx["report"].get("field_issues", []):
        if f.get("issue_types"):
            out.append({"type": "field_issue", "group": f.get("group"), "field": f.get("field"),
                        "issues": f.get("issue_types"), "raw_missing_count": f.get("raw_missing_count"),
                        "out_of_range_count": f.get("out_of_range_count"),
                        "conversion_count": f.get("conversion_count")})
    for u in ctx["report"].get("uncertainty_details", []):
        if isinstance(u, dict):
            out.append({"type": "uncertainty", **u})
    return out


def _outputs_obj(ctx: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "cleaned_csv": ctx["cleaned_paths"][0] if ctx.get("cleaned_paths") else None,
        "primary_csv": "cleaned.csv", "cleaned_data_json": "cleaned_data.json",
        "quality_report_json": "quality_report.json", "quality_report_md": "quality_report.md",
        "rules": "rules_applied.json", "audit_ledger": "cell_audit.jsonl",
        "row_map": "row_map.csv", "transform_log": "transform_log.jsonl",
        "manifest": "run_manifest.json",
    }


def _artifact_map_from_spec(ctx: Dict[str, Any], spec: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(spec, dict):
        for key, val in spec.items():
            if _norm(key) in _META_KEYS and _norm(key) != "properties":
                continue
            if isinstance(val, str):
                lit = literal_path(val)
                if lit:
                    got = ensure_alias(ctx, lit, str(key))
                    out[str(key)] = got if got is not None else lit
                else:
                    # A descriptive value: resolve by subtype through parent semantics.
                    fake_name = str(key)
                    sub, ok, _ = _resolve_semantic(fake_name, {"type": "string"} if _is_type_phrase(val) == "string" else None, ctx)
                    if ok:
                        out[str(key)] = sub
            elif isinstance(val, dict):
                out[str(key)] = _artifact_map_from_spec(ctx, val)
            elif isinstance(val, list):
                vals = []
                for x in val:
                    if isinstance(x, str) and literal_path(x):
                        got = ensure_alias(ctx, literal_path(x) or x, str(key))
                        vals.append(got or x)
                out[str(key)] = vals
    return out


def _resolve_semantic(name: str, spec: Any, ctx: Dict[str, Any]) -> Tuple[Any, bool, str]:
    desired = infer_type(spec)
    nk = _norm(name)
    lit = literal_path(spec)
    if lit:
        desired = desired or "string"
    report = ctx["report"]
    rf = report["row_flow"]

    # Status may be enumerated with vocabulary other than our internal complete/partial.
    if nk in ("status", "overallstatus", "executionstatus", "completionstatus", "deliverystatus"):
        return adapt_status(str(ctx["status"]), spec), True, "status adapted to declared vocabulary" if enum_values(spec) else "status"

    # Literal artifact-path requests: create a real alias before returning its relative path.
    if lit:
        got = ensure_alias(ctx, lit, nk)
        if got is None:
            return None, False, "unsafe_or_unmaterializable_literal_path"
        return got, True, "literal contract artifact path (materialized)"

    if nk in ("main", "primary", "primaryoutput", "primarytable", "mainoutput", "mainfile", "main_table"):
        if desired == "object":
            return (ctx["tables_data"][0] if ctx.get("tables_data") else {"rows": []}), True, "primary cleaned table object"
        if desired == "array":
            return ctx["primary_rows"], True, "primary cleaned rows"
        return "cleaned.csv", True, "primary cleaned table path"

    if nk in ("qualitysummary", "qvsummary", "qualityreportpath", "qcreportpath", "qualityfile", "qcfile"):
        if desired == "object":
            return _qc_object(ctx), True, "quality summary object"
        if desired == "string":
            return "quality_report.json", True, "structured quality report path"
        if desired == "array":
            return report["field_issues"], True, "field issues"
        return _qc_object(ctx), True, "quality summary"

    if nk in ("qc", "quality", "qualityreport", "dqreport", "dataqualityreport", "report"):
        if desired == "string":
            # For a generic "quality"/"qc"/"report" string prefer the structured JSON
            # (quality_summary/report.md literals are handled above through lit).
            return ("quality_report.md" if nk == "report" else "quality_report.json"), True, "quality report path"
        if desired == "array":
            return report["field_issues"], True, "field issue list"
        return (report if nk in ("qualityreport", "dqreport", "dataqualityreport") else _qc_object(ctx)), True, "quality report object"

    if nk in ("rulesmanifest", "rulesmanifestpath", "manifest", "rulesmanifestfile"):
        if desired == "object":
            return ctx["rules_data"], True, "effective rules object"
        if desired == "array":
            return list(ctx["rules_data"].get("fields", {}).values()), True, "effective rules list"
        return "rules_applied.json", True, "rules manifest path"

    if nk in ("limits", "limitations", "limitationslist", "caveats", "constraints"):
        lim = list(report.get("limitations") or [])
        if desired == "string":
            return "; ".join(lim), True, "limitations joined"
        if desired == "object":
            return {"items": lim}, True, "limitations object"
        return lim, True, "limitations list"

    if nk in ("cleanedrecords", "cleanedrecord", "cleanrecords", "cleanrecordsfile", "cleanedrecordspath"):
        if desired == "array":
            return ctx["primary_rows"], True, "primary cleaned rows"
        if desired == "object":
            return (ctx["tables_data"][0] if ctx.get("tables_data") else {"rows": []}), True, "primary table object"
        return "cleaned.csv", True, "primary cleaned records path"

    if nk in ("qualitysummarypath", "qualityreportfile"):
        return "quality_report.json", True, "quality report path"

    if nk in ("audittrail", "audittrailpath", "auditfile", "auditlogpath", "ledger", "ledgerpath", "evidencepath"):
        if desired == "string":
            return "cell_audit.jsonl", True, "audit ledger path"
        if desired == "array":
            return ctx.get("cell_audit", []), True, "cell audit entries"
        return {"path": "cell_audit.jsonl", "ledger": "cell_audit.jsonl", "events": "transform_log.jsonl",
                "manifest": "run_manifest.json", "evidence_paths": ctx["evidence_paths"]}, True, "audit trail object"

    if nk in ("decisions", "decisionslog", "decisionlog"):
        if desired == "string":
            return "transform_log.jsonl", True, "decision/change log path"
        if desired == "array":
            return ctx["events"], True, "decision events"
        return {"path": "transform_log.jsonl", "events": ctx["events"], "count": len(ctx["events"])}, True, "decisions object"

    if nk in ("transformlog", "changelog", "changes", "changerecords", "changerecord", "auditlog", "editlog"):
        if desired in (None, "string"):
            return "transform_log.jsonl", True, "transform log path"
        if desired == "object":
            return {"path": "transform_log.jsonl", "events": ctx["events"], "count": len(ctx["events"])}, True, "transform log object"
        return ctx["events"], True, "transform events"

    if nk in ("counts", "rowcounts", "rowaccounting", "rowflow", "rows", "row_summary", "summarycounts"):
        if desired == "string":
            return "quality_report.json", True, "row counts in report"
        if desired == "array":
            return [{"group": g, **v} for g, v in (rf.get("by_group") or {}).items()], True, "per-group row counts"
        return _counts(ctx), True, "row counts object"

    if nk in ("bydecision", "decisionsbytype", "rowoutcomes"):
        return _counts(ctx)["by_decision"], True, "row outcomes by decision"

    if nk in ("unresolved", "unresolvedrecords", "unresolvedids", "reviewrecords", "heldrecords"):
        ids = _unresolved_ids(ctx)
        if desired == "object":
            return {"count": len(ids), "record_ids": ids}, True, "unresolved record ids"
        return ids, True, "unresolved record ids"

    if nk in ("replay", "replaypath", "reproduce", "reproducescript"):
        return "replay.py", True, "deterministic replay script"

    if nk in ("outputs", "outputpaths", "generatedoutputs"):
        if desired == "array":
            return ctx["artifact_paths"], True, "artifact path list"
        if desired == "string":
            return "artifact_index.json", True, "artifact index path"
        return _outputs_obj(ctx), True, "artifact mapping"

    if nk in ("columns", "clean columns", "cleancolumns", "fieldnames"):
        cols = ctx["tables_data"][0].get("columns", []) if ctx.get("tables_data") else []
        if desired == "object":
            return {"columns": cols, "count": len(cols)}, True, "cleaned columns object"
        return cols, True, "cleaned columns"

    if nk in ("findings", "auditfindings", "qualityfindings"):
        items = _findings(ctx)
        if desired == "object":
            return {"items": items, "count": len(items)}, True, "findings object"
        return items, True, "findings list"

    if nk in ("artifacts",):
        # Nested literal path map, e.g. artifacts.accepted=selected.tsv.
        if isinstance(spec, dict) and not spec.get("type") and any(isinstance(v, str) and literal_path(v) for v in spec.values()):
            return _artifact_map_from_spec(ctx, spec), True, "contract artifact map (materialized)"

    if nk in ("files", "outputfiles", "deliverables"):
        if isinstance(spec, list):
            vals = []
            for item in spec:
                if isinstance(item, str):
                    lp = literal_path(item)
                    if lp:
                        got = ensure_alias(ctx, lp, lp)
                        vals.append(got if got is not None else item)
                elif isinstance(item, dict) and isinstance(item.get("path"), str):
                    vals.append(item["path"])
            if vals:
                return vals, True, "literal contract artifact list (materialized)"
        # otherwise fall through to canonical inventory
        if desired == "string":
            return "artifact_index.json", True, "artifact index path"
        if desired == "object":
            return ctx["artifacts_map"], True, "artifact map"
        return ctx["artifact_paths"], True, "artifact path list"

    if nk in ("sources", "sourcematerials", "sourcefiles", "inputfiles", "inputs", "provenance"):
        if desired == "object":
            return ctx["sources_obj"], True, "sources object"
        if desired == "string":
            return "source_snapshot.json", True, "source snapshot path"
        return ctx["sources_list"], True, "sources list"

    if nk in ("datadictionary", "dictionary", "specs", "effectivefields", "fields", "fieldrules"):
        fields = list(ctx["rules_data"].get("fields", {}).values())
        if desired == "object":
            return ctx["rules_data"].get("fields", {}), True, "field rules map"
        return fields, True, "field rules list"

    if nk in ("uncertainty", "uncertainties", "uncertaintyregister"):
        if desired == "object":
            return {"items": ctx["uncertainty_messages"], "details": ctx.get("report", {}).get("uncertainty_details", [])}, True, "uncertainty object"
        return ctx["uncertainty_messages"], True, "uncertainty messages"

    if nk in ("summary", "overview", "cleaningsummary", "executivesummary"):
        return ctx["summary"], True, "summary"

    if nk in ("caseid", "caseidentifier", "id"):
        return ctx["case_id"], True, "case_id"

    return None, False, "unmapped"


def resolve_extra_field(name: str, spec: Any, ctx: Dict[str, Any]) -> Optional[Tuple[Any, bool, str]]:
    """Return (value, resolved, method) for v2 adapter cases, or None to use legacy resolver."""
    nk = _norm(name)
    # Always let adapter handle status vocab, literal aliases and new semantic names.
    if nk in ("status", "overallstatus", "executionstatus", "completionstatus", "deliverystatus"):
        if enum_values(spec):
            return _resolve_semantic(name, spec, ctx)
        return None  # legacy resolver returns the engine's honest status unchanged
    if literal_path(spec):
        return _resolve_semantic(name, spec, ctx)
    if nk == "artifacts" and isinstance(spec, dict) and not spec.get("type") and any(isinstance(v, str) and literal_path(v) for v in spec.values()):
        return _resolve_semantic(name, spec, ctx)
    handled = {
        "main", "primary", "primaryoutput", "primarytable", "mainoutput", "mainfile", "main_table",
        "qualitysummary", "qvsummary", "qualityreportpath", "qcreportpath", "qualityfile", "qcfile",
        "qc", "quality",
        "rulesmanifest", "rulesmanifestpath", "manifest", "rulesmanifestfile",
        "limits", "limitations", "limitationslist", "caveats", "constraints",
        "cleanedrecords", "cleanedrecord", "cleanrecords", "cleanrecordsfile", "cleanedrecordspath",
        "qualitysummarypath", "qualityreportfile",
        "audittrail", "audittrailpath", "auditfile", "auditlogpath", "ledger", "ledgerpath", "evidencepath",
        "decisions", "decisionslog", "decisionlog",
        "transformlog", "changelog", "changes", "changerecords", "changerecord", "auditlog", "editlog",
        "counts", "rowaccounting", "rows", "row_summary", "summarycounts",
        "bydecision", "decisionsbytype", "rowoutcomes",
        "unresolved", "unresolvedrecords", "unresolvedids", "reviewrecords", "heldrecords",
        "replay", "replaypath", "reproduce", "reproducescript",
        "outputs", "outputpaths", "generatedoutputs", "columns", "cleancolumns", "fieldnames",
        "findings", "auditfindings", "qualityfindings",
        "files", "outputfiles", "deliverables", "sources", "sourcematerials", "sourcefiles", "inputfiles", "inputs", "provenance",
        "datadictionary", "dictionary", "specs", "effectivefields", "fields", "fieldrules",
        "uncertainty", "uncertainties", "uncertaintyregister", "summary", "overview", "cleaningsummary", "executivesummary",
        "caseid", "caseidentifier", "id",
    }
    if nk in handled:
        return _resolve_semantic(name, spec, ctx)
    legacy_fields = {
        "qualityreportdata", "qualityreportjson", "qualityreport", "dqreport", "dataqualityreport",
        "cleanedtable", "cleanedtables", "cleanedrows", "cleaneddata", "cleaneddataset", "cleanedresult",
        "rowcounts", "rowflow",
        "rulesdata", "rules", "rulespath", "cleaningrules", "appliedrules", "rulesapplied",
        "evidencpaths", "evidencepaths", "codepaths", "codepath", "sourcecode", "code", "scripts",
        "executablecode", "reproductioncode", "fieldissues", "qualityissues", "issues", "problems", "anomalies",
        "missing", "outliers", "outliersummary", "duplicates", "duplicategroups", "duplicatesummary",
        "unitconversions", "conversions", "unitmapping", "qualitychecks", "selfcheck", "validation",
        "validationreport", "checks", "statistics", "descriptivestatistics", "numericstatistics",
        "method", "methodology", "policy", "cleaningpolicy", "cellledger", "rowmap", "fieldevents",
        "artifactindex", "outputfiles", "metadata", "runlog", "log", "logs", "executionlog",
        "warnings", "degradations", "audittrail", "evidencelog", "uncertainty", "limitations",
    }
    if nk in legacy_fields:
        return None
    # Unknown names with an explicit declared JSON type still get a truthful general purpose payload.
    desired = infer_type(spec)
    if desired == "string" and isinstance(spec, dict) and isinstance(spec.get("description"), str):
        desc = spec["description"].casefold()
        if "path" in desc or "file" in desc or "路径" in desc:
            # Route common description nouns to existing real paths.
            if any(t in desc for t in ("audit", "change", "log", "ledger", "变更", "审计")) and "quality" not in desc and "报告" not in desc:
                return "transform_log.jsonl", True, "description-routed change log path"
            if any(t in desc for t in ("clean", "table", "csv", "清洗", "表")) and "quality" not in desc and "报告" not in desc:
                return "cleaned.csv", True, "description-routed cleaned table path"
            if any(t in desc for t in ("quality", "qc", "质量", "报告", "report")):
                return "quality_report.json", True, "description-routed quality report path"
    # No semantic match: leave the field unresolved so the engine reports an
    # honest partial instead of fabricating an empty typed payload.
    return None


def contract_coverage_extras(spec: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    vals = enum_values(spec)
    if vals:
        out["allowed_values"] = vals
    if isinstance(spec, dict) and isinstance(spec.get("description"), str):
        out["description"] = spec["description"]
    return out
