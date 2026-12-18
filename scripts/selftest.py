#!/usr/bin/env python3
"""Small, offline regression suite shipped with the Skill.

Run from anywhere: python3 -B scripts/selftest.py
All data used here are synthetic and are not official hidden-case answers.
"""
from __future__ import annotations

import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from cleaning_core import (  # noqa: E402
    UnitConverter, canonical_date, parse_numeric_cell, parse_range_value, parse_yaml_like,
    repair_mojibake,
)
from clean_case import run_case  # noqa: E402
from validate_output import validate_output_dir  # noqa: E402


def main() -> int:
    units = json.loads((ROOT / "resources" / "unit_rules.json").read_text(encoding="utf-8"))
    u = UnitConverter(units)
    checks = [
        ("1", "mg/L", "µg/mL", "1"),
        ("1", "mg/L", "µg/L", "1000"),
        ("0.0025", "mg/L", "µg/L", "2.5"),
        ("25", "°C", "K", "298.15"),
        ("32", "°F", "°C", "0"),
        ("1", "kPa", "Pa", "1000"),
        ("1", "µg/L", "mg/L", "0.001"),
        ("0.5", "mg/L", "µg/mL", "0.5"),
    ]
    for val, src, dst, want in checks:
        c = u.convert(Decimal(val), src, dst)
        assert c["ok"] and c["value"] == Decimal(want), (val, src, dst, c)
    assert not u.convert(Decimal("1"), "ppm", "mg/L")["ok"]
    assert not u.convert(Decimal("1"), "mg/L", "mmol/L")["ok"]
    assert parse_numeric_cell("1,234.5", "dot")["value"] == Decimal("1234.5")
    assert parse_numeric_cell("7,2", "dot")["value"] == Decimal("7.2")
    assert parse_numeric_cell("0,050", "comma")["value"] == Decimal("0.050")
    assert parse_numeric_cell("１３.５", "dot")["value"] == Decimal("13.5")
    assert parse_numeric_cell("1.2×10⁻³", "dot")["value"] == Decimal("0.0012")
    assert parse_numeric_cell("12.5 mg/L", "dot")["embedded_unit"] == "mg/L"
    assert not parse_numeric_cell("abc", "dot")["ok"]
    assert repair_mojibake("Âµg/mL") == "µg/mL"
    assert repair_mojibake("Ã©") == "é"
    assert repair_mojibake("\u672a\u68c0\u51fa".encode("utf-8").decode("latin1")) == "\u672a\u68c0\u51fa"
    assert canonical_date("2024-03-04")["value"] == "2024-03-04"
    assert canonical_date("03/04/2024", locale_hint="MDY")["value"] == "2024-03-04"
    assert not canonical_date("03/04/2024")["ok"] and not canonical_date("2024-02-30")["ok"]
    assert parse_range_value("0..45")["max"] == Decimal("45")
    y = parse_yaml_like("metrics:\n  NO3:\n    type: number\n    target_unit: mg/L\n    min: 0\n    max: 10\nfields:\n  - name: id\n    primary_key: true\n")
    assert y["metrics"]["NO3"]["target_unit"] == "mg/L" and y["fields"][0]["primary_key"] is True
    case = {
        "case_id": "SKILL-SELFTEST-EXAMPLES",
        "notice": "Synthetic smoke fixture; not an official case.",
        "data_dictionary": {
            "fields": [
                {"name": "sample_id", "type": "string", "role": "identifier", "aliases": ["Sample ID"]},
                {"name": "batch", "type": "string", "role": "identifier"},
                {"name": "metric", "type": "string", "role": "metric"},
                {"name": "value", "type": "number", "role": "value"},
                {"name": "unit", "type": "string", "role": "unit"},
            ],
            "metrics": {"Lead": {"type": "number", "target_unit": "µg/L", "min": 0, "max": 1000, "outlier_action": "flag"}},
            "primary_key": ["sample_id", "batch", "metric"],
        },
        "rules": {"keep_policy": "first", "conflict_policy": "provisional_best_flagged"},
        "materials": {"tables": [{"filename": "dirty.csv", "content": "\n".join([
            "Sample ID;batch;metric;value;unit",
            " S-01 ;B1;Lead;0.50;mg/L",
            "s-01;b1;lead;500;Âµg/L",
            "S-02;B1;Lead;<0.05;mg/L",
            "S-03;B1;Lead;-999;mg/L",
            "S-04;B1;Lead;0;mg/L",
            "S-05;B1;Lead;abc;mg/L",
            "S-06;B1;Lead;1.2E+3;Âµg/L",
        ]) + "\n"}]},
        "output_contract": {
            "cleaned_tables": {"type": "array"}, "quality_report": {"type": "string"},
            "rules": {"type": "string"}, "code_paths": {"type": "array"},
            "evidence_paths": {"type": "array"}, "status": {"type": "string"},
            "uncertainty": {"type": "array"}, "row_flow": {"type": "object"},
        },
    }
    with tempfile.TemporaryDirectory(prefix="research-clean-selftest-") as td:
        td = Path(td)
        inp = td / "case.json"
        inp.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")
        out = td / "output"
        work = td / "work"
        res = run_case(inp, out, work, debug=True)
        assert res["status"] == "complete", res
        data = json.loads((out / "cleaned_data.json").read_text(encoding="utf-8"))
        rows = data["tables"][0]["rows"]
        assert len(rows) == 6
        by = {r["sample_id"]: r for r in rows}
        assert by["S-01"]["value"] == 500 and by["S-01"]["unit"] == "µg/L"
        assert by["S-02"]["value"] is None and by["S-03"]["value"] is None and by["S-04"]["value"] == 0
        assert by["S-05"]["value"] is None and by["S-06"]["value"] == 1200
        rep = json.loads((out / "quality_report.json").read_text(encoding="utf-8"))
        assert rep["row_flow"]["input_rows"] == 7 and rep["row_flow"]["removed_duplicate_rows"] == 1
        assert rep["row_flow"]["retained_rows"] == 6 and rep["duplicates"]["total_groups"] == 1
        assert rep["duplicates"]["conflict_groups"] == 0
        chk = validate_output_dir(out)
        assert chk["ok"] and chk["overall"] == "pass", chk
        manifest_check = [c for c in chk["checks"] if c["id"] == "manifest_sha256_integrity"]
        assert manifest_check and manifest_check[0]["status"] == "PASS"
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        assert result["case_id"] == "SKILL-SELFTEST-EXAMPLES"
        assert not result["output_contract_status"]["unresolved_fields"]
    print(f"selftest passed: {len(checks)} unit conversions, parser cases, and synthetic end-to-end with {chk['total']} validator checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
