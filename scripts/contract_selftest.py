#!/usr/bin/env python3
"""Offline regression for output-contract dialects and materialized aliases."""
from __future__ import annotations
import copy
import json
import sys
import tempfile
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from clean_case import run_case  # noqa: E402

BASE = json.loads((ROOT / "examples" / "minimal_case.json").read_text(encoding="utf-8"))
RAW = BASE["materials"]["tables"][0]["content"]


def one(name: str, contract, extra_table: Optional[str] = None, *, parent: Path) -> dict:
    case = {
        "case_id": "SYNTHETIC-CONTRACT-" + name, "notice": "Synthetic offline contract regression; not official data.",
        "data_dictionary": copy.deepcopy(BASE["data_dictionary"]), "rules": copy.deepcopy(BASE["rules"]),
        "materials": {"tables": [{"filename": "dirty.csv", "content": extra_table or RAW}]},
        "output_contract": contract,
    }
    root = parent / name
    inp = root / "input" / "case.json"
    inp.parent.mkdir(parents=True)
    inp.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8", newline="\n")
    out, work = root / "output", root / "work"
    summary = run_case(inp, out, work)
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    assert summary["status"] in ("complete", "partial"), summary
    assert result["status"] not in ("error", "failed"), result
    check = json.loads((out / "self_check.json").read_text(encoding="utf-8"))
    assert check["ok"] and check["overall"] == "pass", check
    cov = json.loads((out / "output_contract_coverage.json").read_text(encoding="utf-8"))
    assert not cov["unresolved_fields"], cov
    return {"out": out, "result": result, "check": check}


def main() -> int:
    passed = []

    # 1. Simple mapping, string enum vocabulary and literal aliases.
    with tempfile.TemporaryDirectory(prefix="contract-check-alias-") as td:
        r = one("alias", {
            "case_id": "string", "status": "ok|partial|error", "main": "cells.csv", "evidence": "audit.jsonl",
            "quality": "qc.json", "uncertainty": "array of strings", "replay": "replay.py",
        }, parent=Path(td))
        assert r["result"]["status"] == "ok" and r["result"]["main"] == "cells.csv" and r["result"]["evidence"] == "audit.jsonl"
        assert r["result"]["quality"] == "qc.json" and isinstance(r["result"]["uncertainty"], list) and r["result"]["uncertainty"]
        assert (r["out"] / "cells.csv").read_bytes() == (r["out"] / "cleaned.csv").read_bytes()
        assert sum(1 for _ in (r["out"] / "audit.jsonl").open(encoding="utf-8")) == 7 * 5
        assert json.loads((r["out"] / "qc.json").read_text(encoding="utf-8"))["row_flow"]["retained_rows"] == 6
        assert "def main" in (r["out"] / "replay.py").read_text(encoding="utf-8")
        assert r["result"]["validation"]["ok"]
        passed.append("simple_mapping_literal_aliases_replay")

    # 2. Nested artifact map + counts + unresolved + typed sources.
    with tempfile.TemporaryDirectory(prefix="contract-check-nested-") as td:
        r = one("nested", {
            "case_id": "string", "status": "ok|partial|error",
            "artifacts": {"accepted": "selected.tsv", "lineage": "lineage.csv", "groups": "groups.json", "report": "report.md"},
            "counts": {"input": "integer", "selected": "integer", "by_decision": "object"},
            "sources": "array of objects with path and sha256", "unresolved": "array of record IDs", "replay": "replay.py",
        }, parent=Path(td))
        assert r["result"]["artifacts"] == {"accepted": "selected.tsv", "lineage": "lineage.csv", "groups": "groups.json", "report": "report.md"}
        assert r["result"]["counts"]["input"] == 7 and r["result"]["counts"]["selected"] == 6 and isinstance(r["result"]["counts"]["by_decision"], dict)
        assert r["result"]["unresolved"] == ["dirty:6"] and isinstance(r["result"]["sources"], list)
        assert "\t" in (r["out"] / "selected.tsv").read_text(encoding="utf-8").splitlines()[0]
        assert (r["out"] / "lineage.csv").is_file() and json.loads((r["out"] / "groups.json").read_text(encoding="utf-8"))["total_groups"] >= 0
        assert "quality" in (r["out"] / "report.md").read_text(encoding="utf-8").casefold() or "quality" in (r["out"] / "report.md").read_text(encoding="utf-8").casefold() or (r["out"] / "report.md").stat().st_size > 100
        passed.append("nested_artifacts_counts_sources")

    # 3. JSON Schema with alternative status vocabulary and description-routed paths.
    with tempfile.TemporaryDirectory(prefix="contract-check-schema-") as td:
        r = one("schema", {
            "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
            "required": ["case_id", "status", "cleaned_records", "quality_summary", "audit_trail", "limits"],
            "additionalProperties": False,
            "properties": {
                "case_id": {"type": "string"}, "status": {"type": "string", "enum": ["success", "partial", "needs_review"]},
                "cleaned_records": {"type": "string", "description": "Path to cleaned CSV/JSON table"},
                "quality_summary": {"type": "string", "description": "Path to structured quality report JSON"},
                "audit_trail": {"type": "string", "description": "Path to change log JSON"},
                "limits": {"type": "array", "items": {"type": "string"}},
                "uncertainty": {"type": "array", "items": {"type": "string"}},
            }, "allOf": [{"required": ["uncertainty"]}],
        }, parent=Path(td))
        assert r["result"]["status"] == "success" and r["result"]["cleaned_records"] == "cleaned.csv"
        assert r["result"]["quality_summary"] == "quality_report.json" and r["result"]["audit_trail"] == "cell_audit.jsonl"
        assert isinstance(r["result"]["limits"], list) and isinstance(r["result"]["uncertainty"], list)
        passed.append("json_schema_enum_description_paths")

    # 4. fields:[{name,type,...}] dialect.
    with tempfile.TemporaryDirectory(prefix="contract-check-fields-") as td:
        r = one("fields", {"fields": [
            {"name": "case_id", "type": "string", "required": True}, {"name": "status", "type": "string", "enum": ["ok", "partial", "failed"]},
            {"name": "outputs", "type": "object"}, {"name": "rows", "type": "object"},
            {"name": "columns", "type": "array"}, {"name": "findings", "type": "array"},
        ]}, parent=Path(td))
        assert r["result"]["status"] == "ok" and isinstance(r["result"]["outputs"], dict)
        assert r["result"]["rows"]["input_rows"] == 7 and r["result"]["rows"]["output_rows"] == 6
        assert r["result"]["rows"]["dropped_rows"] == 1 and isinstance(r["result"]["columns"], list) and isinstance(r["result"]["findings"], list)
        passed.append("fields_list_and_rows_outputs")

    # 5. List-of-names dialect, including previously unknown change/manifest aliases.
    with tempfile.TemporaryDirectory(prefix="contract-check-list-") as td:
        r = one("list", ["case_id", "status", "cleaned_table", "quality_report", "change_log", "rules_manifest"], parent=Path(td))
        assert r["result"]["cleaned_table"] == "cleaned.csv" and (r["out"] / r["result"]["quality_report"]).is_file()
        assert r["result"]["change_log"] == "transform_log.jsonl" and (r["out"] / r["result"]["rules_manifest"]).is_file()
        passed.append("list_of_names_aliases")

    print(json.dumps({"contract_selftest": "pass", "cases": len(passed), "passed": passed, "note": "synthetic local checks; not official scores"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
