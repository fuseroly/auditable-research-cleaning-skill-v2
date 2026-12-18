#!/usr/bin/env python3
"""Transparent table-only baseline for the bundled synthetic gain benchmark.

This is NOT an official base-agent run and NOT a strawman hidden-test oracle.
It represents a common first-pass tabular cleaning approach: strip/casefold
identifiers, repair a visible micro-sign mojibake, coerce numeric cells,
mean-impute non-numeric cells, and drop
duplicate normalized record keys. It has no unit conversion, metric bounds,
typed missing semantics, cell ledger, or independent report verifier.
The full code ships so reviewers can inspect or replace the baseline.
"""
from __future__ import annotations
import csv
import io
import math
import re
from typing import Any, Dict, List


def _col(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().casefold()).strip("_")


def naive_clean_semicolon_text(text: str) -> Dict[str, Any]:
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    rows: List[Dict[str, Any]] = []
    numeric: List[float] = []
    for raw in reader:
        row = {_col(k): (v.strip() if isinstance(v, str) else v) for k, v in raw.items()}
        try:
            v = float(row.get("value", ""))
            if not math.isfinite(v):
                raise ValueError
        except (TypeError, ValueError):
            v = None
        if v is not None:
            numeric.append(v)
        rows.append({
            "sample_id": str(row.get("sample_id", "")).upper(),
            "batch": str(row.get("batch", "")).upper(),
            "metric": str(row.get("metric", "")).title(),
            # A competent table-only pass commonly repairs the visible micro-sign
            # mojibake. It still does not map/convert units or check QC bounds.
            "value": v, "unit": str(row.get("unit", "")).replace("Âµ", "µ").replace("μ", "µ"),
        })
    mean = sum(numeric) / len(numeric) if numeric else None
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        if row["value"] is None and mean is not None:
            row = dict(row)
            row["value"] = mean
            row["imputed_mean"] = True
        key = (row["sample_id"], row["batch"], row["metric"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return {
        "rows": out, "input_rows": len(rows), "dropped_duplicate_rows": len(rows) - len(out),
        "imputed_rows": sum(1 for r in out if r.get("imputed_mean")),
        "outlier_flags": [], "report_consistency": "not_available",
    }
