#!/usr/bin/env python3
"""Core parsing and normalization helpers for the research-table cleaning Skill.

Design goals:
* Python standard library only; deterministic and safe for untrusted input.
* Never impute, infer population statistics, or overwrite source files.
* Preserve exact Decimal arithmetic and report every material transformation.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import re
import unicodedata
from collections import Counter, OrderedDict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "2.0.0"
SCHEMA_VERSION = "1.0"
SKILL_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Basic JSON/text helpers
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8", errors="surrogatepass"))


def json_safe(value: Any) -> Any:
    """Convert arbitrary loaded JSON values to strict-JSON-safe values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return decimal_to_text(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return str(value)


def dump_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(json_safe(obj), fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.write("\n")


def read_json(path: Path) -> Any:
    raw = path.read_bytes()
    last_err: Optional[Exception] = None
    for enc in ("utf-8-sig", "utf-16", "utf-8"):
        try:
            return json.loads(raw.decode(enc))
        except Exception as exc:  # try next encoding
            last_err = exc
    raise ValueError(f"Cannot parse JSON {path}: {last_err}")


def _yaml_scalar(text: str) -> Any:
    s = text.strip()
    if s == "":
        return None
    low = s.casefold()
    if low in ("null", "~", "none"):
        return None
    if low in ("true", "yes", "y", "on"):
        return True
    if low in ("false", "no", "n", "off"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except Exception:
                pass
        return s[1:-1].replace("''", "'")
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
        try:
            return json.loads(s)
        except Exception:
            inner = s[1:-1]
            if s.startswith("["):
                return [_yaml_scalar(x) for x in inner.split(",") if x.strip()]
            out = {}
            for part in inner.split(","):
                if ":" in part:
                    k, v = part.split(":", 1)
                    out[str(_yaml_scalar(k))] = _yaml_scalar(v)
            return out
    try:
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s)
        if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
            return float(s)
    except Exception:
        pass
    return s


def parse_yaml_like(text: str) -> Any:
    """Parse the conservative YAML subset used by data dictionaries and QC rule files.

    If PyYAML is installed it is used as an optional accelerator; otherwise this
    indentation parser handles nested ordered maps, lists of maps and scalars.
    """
    try:
        import yaml  # type: ignore
        obj = yaml.safe_load(text)
        if obj is not None:
            return obj
    except Exception:
        pass
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: List[Tuple[int, str]] = []
    for ln in raw_lines:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        # Strip comments only when preceded by whitespace (avoids URLs/units).
        content = re.split(r"\s+#", ln, maxsplit=1)[0].rstrip()
        if not content.strip() or content.strip() in ("---", "..."):
            continue
        indent = len(content) - len(content.lstrip(" "))
        lines.append((indent, content.strip()))

    def parse_block(idx: int, indent: int) -> Tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        is_list = lines[idx][1].startswith("- ") or lines[idx][1] == "-"
        container: Any = [] if is_list else {}
        while idx < len(lines):
            ind, content = lines[idx]
            if ind < indent:
                break
            if ind > indent:
                # Unexpected deeper content without parent; skip safely.
                idx += 1
                continue
            if is_list:
                if not content.startswith("-"):
                    break
                rest = content[1:].strip()
                if rest == "":
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > indent:
                        child, idx = parse_block(idx, lines[idx][0])
                    else:
                        child = None
                    container.append(child)
                elif ":" in rest and not rest.startswith(("http://", "https://")):
                    k, v = rest.split(":", 1)
                    item: Dict[str, Any] = {str(_yaml_scalar(k)): _yaml_scalar(v) if v.strip() else None}
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > indent:
                        child_indent = lines[idx][0]
                        if lines[idx][1].startswith("-"):
                            # A list item whose remaining fields are mappings at deeper indent.
                            while idx < len(lines) and lines[idx][0] == child_indent and ":" in lines[idx][1]:
                                ck, cv = lines[idx][1].split(":", 1)
                                item[str(_yaml_scalar(ck))] = _yaml_scalar(cv) if cv.strip() else None
                                idx += 1
                        else:
                            child, idx = parse_block(idx, child_indent)
                            if isinstance(child, dict):
                                item.update(child)
                    container.append(item)
                else:
                    container.append(_yaml_scalar(rest))
                    idx += 1
            else:
                if content.startswith("-") or ":" not in content:
                    break
                k, v = content.split(":", 1)
                key = str(_yaml_scalar(k))
                if v.strip():
                    container[key] = _yaml_scalar(v)
                    idx += 1
                else:
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > indent:
                        child, idx = parse_block(idx, lines[idx][0])
                        container[key] = child
                    else:
                        container[key] = None
        return container, idx

    if not lines:
        return {}
    parsed, _ = parse_block(0, lines[0][0])
    return parsed


def norm_key(value: Any) -> str:
    """Aggressive key/normalized-name form used only for matching."""
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", repair_mojibake(str(value))).casefold()
    return re.sub(r"[^0-9a-z\u0080-\uffff]+", "", s)


def norm_space(value: Any) -> str:
    if value is None:
        return ""
    s = repair_mojibake(str(value))
    s = s.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    s = re.sub(r"[\r\n\t]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        parts = re.split(r"[,;|\n]+", value)
        return [p.strip() for p in parts if p.strip()]
    return [value]


def pick_key(d: Dict[str, Any], names: Sequence[str]) -> Tuple[Optional[str], Any]:
    """Return the first matching key's original key and value (normalized match)."""
    if not isinstance(d, dict):
        return None, None
    wanted = {norm_key(n) for n in names}
    for k, v in d.items():
        if norm_key(k) in wanted:
            return k, v
    return None, None


def sanitize_name(name: str, fallback: str = "table") -> str:
    s = repair_mojibake(name or "")
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", s) if re.search(r"\.[A-Za-z0-9]{1,8}$", s) else s
    s = re.sub(r"[^0-9A-Za-z._-]+", "_", s).strip("._-")
    return (s or fallback)[:80]


# ---------------------------------------------------------------------------
# Mojibake and byte decoding
# ---------------------------------------------------------------------------

_MOJIBAKE_MARKERS = ("Ã", "Â", "â€", "â‰", "âˆ", "Î", "Ð", "Ñ", "ï»¿", "�", "æ", "ç", "è", "é")
_SAFE_MARKERS_RE = re.compile(r"(?:Ã.|Â.|â€|â‰|âˆ.|Î.|Ð.|ï»¿|\ufffd)")


def mojibake_score(s: str) -> int:
    if not isinstance(s, str):
        return 0
    # Besides the classic Ã/Â/â€ sequences, UTF-8 Chinese decoded as CP1252/Latin-1
    # contains C1 controls or rare æ/œ/€/‡/ª/£... fragments. Do not count common
    # legitimate accents (é, ç, è) or scientific signs (µ, ±, °) here, otherwise a
    # correctly repaired short French word or "µg/mL ± 0.1" would look suspicious.
    rare = "æœ€‡‹›ª£¥¦§¨©¬®¯¸¹º»¼½¾¿"
    extra = sum(1 for ch in s if ch in rare or 0x80 <= ord(ch) <= 0x9F)
    return len(_SAFE_MARKERS_RE.findall(s)) + extra + s.count("\ufffd") * 3


def repair_mojibake(value: Any) -> str:
    """Undo common UTF-8/CP1252/Latin-1 double-decoding without touching valid text."""
    if value is None:
        return ""
    s = str(value)
    if all(ord(c) < 128 for c in s):
        return s
    for _ in range(3):
        current = mojibake_score(s)
        if current == 0:
            break
        best: Optional[str] = None
        best_score = current
        for enc in ("cp1252", "latin1"):
            try:
                candidate = s.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            score = mojibake_score(candidate)
            if score < best_score and candidate != s:
                best, best_score = candidate, score
        if best is None:
            break
        s = best
    return s


def _decode_with(data: bytes, enc: str) -> Optional[str]:
    try:
        return data.decode(enc)
    except (UnicodeDecodeError, LookupError):
        return None


def decode_bytes(data: bytes, declared: Optional[str] = None) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Strict-first decoding with transparent fallback and recorded evidence."""
    notes: List[Dict[str, Any]] = []
    if data.startswith(b"\xef\xbb\xbf"):
        declared_candidates = ["utf-8-sig"]
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        declared_candidates = ["utf-16"]
    elif len(data) >= 4 and len(data) % 2 == 0 and data.count(0) >= max(2, len(data) // 8):
        odd_zero = data[1::2].count(0) / max(len(data[1::2]), 1)
        even_zero = data[::2].count(0) / max(len(data[::2]), 1)
        if odd_zero > 0.4 and even_zero < 0.1:
            declared_candidates = ["utf-16-le"]
        elif even_zero > 0.4 and odd_zero < 0.1:
            declared_candidates = ["utf-16-be"]
        else:
            declared_candidates = []
    else:
        declared_candidates = []
    if declared:
        declared_candidates.append(declared)
    declared_candidates += ["utf-8-sig", "utf-8", "gb18030", "cp1252", "latin1"]
    seen = set()
    for enc in declared_candidates:
        if not enc or enc.lower() in seen:
            continue
        seen.add(enc.lower())
        text = _decode_with(data, enc)
        if text is not None:
            if len(declared_candidates) and declared and enc.lower() != declared.lower():
                notes.append({"action": "encoding_fallback", "declared": declared, "used": enc})
            elif enc.lower() not in ("utf-8", "utf-8-sig", "utf-16"):
                notes.append({"action": "encoding_detected", "used": enc})
            return text, enc, notes
    # Last resort: never crash; record replacement count.
    text = data.decode("utf-8", errors="replace")
    notes.append({"action": "encoding_replacement", "used": "utf-8", "replacement_chars": text.count("\ufffd")})
    return text, "utf-8(replace)", notes


def normalize_table_text(text: Any, declared: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]]]:
    notes: List[Dict[str, Any]] = []
    if isinstance(text, bytes):
        text, enc, dec_notes = decode_bytes(text, declared)
        notes.extend(dec_notes)
        notes.append({"action": "decoded_bytes", "encoding": enc})
    s = str(text)
    if s.startswith("\ufeff"):
        s = s[1:]
        notes.append({"action": "bom_removed"})
    original = s
    repaired = repair_mojibake(s)
    if repaired != original:
        notes.append({"action": "mojibake_repaired", "before_markers": mojibake_score(original), "after_markers": mojibake_score(repaired)})
        s = repaired
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if any(ord(c) < 32 and c not in "\n\t" for c in s):
        removed = sum(1 for c in s if ord(c) < 32 and c not in "\n\t")
        s = "".join(c for c in s if ord(c) >= 32 or c in "\n\t")
        notes.append({"action": "control_chars_removed", "count": removed})
    if s != original:
        notes.append({"action": "text_normalized"})
    return s, notes


# ---------------------------------------------------------------------------
# Decimal helpers and unit conversion
# ---------------------------------------------------------------------------

def decimal_to_text(d: Decimal) -> str:
    if not d.is_finite():
        raise ValueError("non-finite decimal")
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("-0", "+0", ""):
        return "0"
    return s


def number_for_json(d: Optional[Decimal]) -> Any:
    if d is None:
        return None
    if not d.is_finite():
        return None
    if d == d.to_integral_value():
        try:
            return int(d)
        except Exception:
            pass
    try:
        f = float(d)
        if math.isfinite(f):
            return f
    except Exception:
        pass
    return decimal_to_text(d)


class UnitConverter:
    def __init__(self, data: Dict[str, Any], precision: int = 40):
        self.data = data
        self.precision = precision
        self.units: Dict[str, Dict[str, str]] = dict(data.get("units", {}))
        self.aliases: Dict[str, str] = dict(data.get("aliases", {}))
        self.aliases_lower: Dict[str, str] = {}
        for k, v in self.aliases.items():
            self.aliases_lower.setdefault(k.casefold(), v)
        self.temps: Dict[str, str] = {self._micro(k): v for k, v in data.get("temperature_units", {}).items()}

    @staticmethod
    def _micro(s: str) -> str:
        s = unicodedata.normalize("NFKC", s)
        return s.replace("μ", "µ").replace("℃", "°C").replace("℉", "°F")

    def normalize_text(self, raw: Any) -> str:
        s = repair_mojibake(raw)
        s = unicodedata.normalize("NFKC", s)
        s = s.replace("\u00a0", " ").strip()
        s = s.replace("−", "-").replace("–", "-").replace("−", "-")
        s = s.replace("μ", "µ").replace("℃", "°C").replace("℉", "°F")
        s = re.sub(r"\s*/\s*", "/", s)
        s = re.sub(r"\s*·\s*", "·", s)
        s = re.sub(r"\s+", " ", s).strip(" \t.,;")
        s = s.strip("()[]{}")
        # mg L-1 / mg.L-1 / mg·L^-1 -> mg/L
        m = re.match(r"^(.+?)\s*(?:·|\*|\s)\s*([A-Za-zµ]+)\s*(?:\^|\*\*)?\s*-\s*1$", s)
        if m:
            s = f"{m.group(1).strip()}/{m.group(2).strip()}"
        # micro abbreviations
        s = re.sub(r"(?i)\bmcg\b", "µg", s)
        s = re.sub(r"(?<![A-Za-z])ug(?=/|$)", "µg", s)
        s = s.replace("uM", "µM").replace("umol", "µmol").replace("uCi", "µCi").replace("uL", "µL")
        return s

    def identify(self, raw: Any) -> Tuple[str, Optional[Dict[str, str]]]:
        """Return (display/clean label, unit info or None)."""
        s = self.normalize_text(raw)
        if not s:
            return "", None
        if s in self.temps:
            return self.temps[s], {"dimension": "temperature", "base": "K", "factor": "1", "offset": "0", "symbol": self.temps[s]}
        candidates = [s, s.strip(), s.replace(" ", "")]
        for c in candidates:
            if c in self.units:
                return c, self.units[c]
            if c in self.aliases:
                target = self.aliases[c]
                if target in self.units:
                    return target, self.units[target]
        for c in candidates:
            lk = c.casefold()
            if lk in self.aliases_lower:
                target = self.aliases_lower[lk]
                if target in self.units:
                    return target, self.units[target]
            for key, info in self.units.items():
                if key.casefold() == lk:
                    return key, info
        # Common dynamic notation such as m/s, J/mol, W/m2: only identity is safe.
        return s, None

    def convert(self, value: Decimal, source_raw: Any, target_raw: Any) -> Dict[str, Any]:
        src_label, src = self.identify(source_raw)
        dst_label, dst = self.identify(target_raw)
        if not src_label or not dst_label:
            return {"ok": False, "reason": "empty_unit", "source": src_label, "target": dst_label}
        with localcontext() as ctx:
            ctx.prec = max(self.precision, 40)
            ctx.rounding = ROUND_HALF_EVEN
            # Exact symbolic identity (including custom units such as NTU).
            if src_label == dst_label or src_label.casefold() == dst_label.casefold():
                return {
                    "ok": True, "value": +value, "factor": "1", "offset": "0",
                    "dimension": (src or dst or {}).get("dimension", "custom"),
                    "source_label": src_label, "target_label": dst_label, "identity": True,
                }
            if (src and src.get("dimension") == "temperature") or (dst and dst.get("dimension") == "temperature"):
                if not (src and dst and src.get("dimension") == dst.get("dimension") == "temperature"):
                    return {"ok": False, "reason": "dimension_mismatch", "source": src_label, "target": dst_label}
                sym_s = src.get("symbol", src_label)
                sym_d = dst.get("symbol", dst_label)
                # Convert via kelvin.
                if sym_s == "C":
                    kelvin = value + Decimal("273.15")
                elif sym_s == "F":
                    kelvin = (value - Decimal("32")) * Decimal(5) / Decimal(9) + Decimal("273.15")
                else:
                    kelvin = value
                if sym_d == "C":
                    out = kelvin - Decimal("273.15")
                    formula = "C = K - 273.15"
                elif sym_d == "F":
                    out = (kelvin - Decimal("273.15")) * Decimal(9) / Decimal(5) + Decimal("32")
                    formula = "F = (K - 273.15) * 9/5 + 32"
                else:
                    out = kelvin
                    formula = "K = value"
                return {
                    "ok": True, "value": out, "factor": "affine", "offset": "affine",
                    "dimension": "temperature", "source_label": src_label, "target_label": dst_label,
                    "identity": False, "formula": formula,
                }
            if not src or not dst:
                return {"ok": False, "reason": "unknown_unit", "source": src_label, "target": dst_label}
            if src.get("dimension") != dst.get("dimension") or src.get("base") != dst.get("base"):
                return {"ok": False, "reason": "dimension_mismatch", "source": src_label, "target": dst_label,
                        "source_dimension": src.get("dimension"), "target_dimension": dst.get("dimension")}
            f_s = Decimal(str(src.get("factor", "1")))
            f_d = Decimal(str(dst.get("factor", "1")))
            off_s = Decimal(str(src.get("offset", "0")))
            off_d = Decimal(str(dst.get("offset", "0")))
            base = value * f_s + off_s
            out = (base - off_d) / f_d
            factor = f_s / f_d
            offset = (off_s - off_d) / f_d
            inexact = False
            try:
                # Detect a division that cannot be represented exactly in our context.
                if out * f_d != value * f_s + off_s - off_d:
                    inexact = True
            except Exception:
                inexact = True
            return {
                "ok": True, "value": out, "factor": decimal_to_text(factor), "offset": decimal_to_text(offset),
                "dimension": src.get("dimension"), "source_label": src_label, "target_label": dst_label,
                "identity": False, "inexact_division": inexact,
            }


# ---------------------------------------------------------------------------
# Numbers, ranges and dates
# ---------------------------------------------------------------------------

_SUPERSCRIPTS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")


def _normalize_number_text(raw: Any) -> str:
    s = repair_mojibake(raw).strip()
    s = s.translate(_SUPERSCRIPTS)
    s = s.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("−", "-").replace("–", "-").replace("—", "-")
    s = s.replace("×", "x").replace("✕", "x").replace("·", "")
    s = re.sub(r"\s+", " ", s).strip()
    # 1.23 x 10^-4, 1.23*10**-4, 1.23×10(-4)
    s = re.sub(r"(?i)([+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+))\s*[x*]\s*10\s*(?:\^|\*\*)?\s*\(?\s*([+-]?\d+)\s*\)?", r"\1e\2", s)
    s = s.replace("*", "x") if s.startswith("*") else s
    # Strip harmless approximation prefixes.
    s = re.sub(r"^(?:about|approx(?:imately)?|约|≈|~|=)\s*", "", s, flags=re.I)
    return s.strip()


def infer_numeric_locale(values: Iterable[Any], delimiter: Optional[str] = None) -> str:
    # Strong evidence is a comma that can only be a decimal separator:
    # 1-2 trailing digits, a leading zero group (0,050), or European decimal style.
    # Ambiguous 1,250 is treated as decimal comma whenever the same column has
    # unambiguous comma-decimal evidence (common in injected transcription faults).
    comma_evidence = 0
    for raw in values:
        if raw is None:
            continue
        s = _normalize_number_text(raw)
        if not s:
            continue
        # Look only at the numeric token; ignore trailing units.
        m = re.match(r"^[~=]?\s*([+-]?[\d.,\s]+(?:\s*[eE]\s*[+-]?\s*\d+)?)", s)
        if not m:
            continue
        core = m.group(1).strip()
        if "," in core and "." in core:
            if core.rfind(",") > core.rfind("."):
                comma_evidence += 2
        elif "," in core:
            cnt = core.count(",")
            after = re.sub(r"[^0-9].*$", "", core[core.rfind(",") + 1:])
            before = re.sub(r"[^0-9].*$", "", core[:core.rfind(",")].lstrip("+-"))
            if cnt == 1 and len(after) in (1, 2):
                comma_evidence += 2
            elif cnt == 1 and len(after) == 3 and before.strip("0") == "":
                # A leading zero followed by a three-digit group cannot be a valid thousands group.
                comma_evidence += 2
            elif cnt > 1 and len(after) != 3:
                comma_evidence += 2
        elif "." in core:
            cnt = core.count(".")
            if cnt > 1:
                groups = core.split(".")
                if not all(len(g) == 3 for g in groups[1:]):
                    comma_evidence += 1
    if comma_evidence > 0 and (delimiter in (";", "\t") or comma_evidence >= 2):
        return "comma"
    return "dot"


def parse_numeric_cell(raw: Any, locale: str = "dot") -> Dict[str, Any]:
    """Parse one numeric token without accepting arbitrary text.

    Returns {ok, value, embedded_unit, uncertainty, canonical, reason}.
    """
    s = _normalize_number_text(raw)
    if s == "":
        return {"ok": False, "reason": "empty"}
    uncertainty: Optional[Decimal] = None
    # Split a reported ± uncertainty while retaining the primary value.
    if "±" in s or "+/-" in s or "+-" in s:
        parts = re.split(r"±|\+/-|\+-", s, maxsplit=1)
        s, unc_text = parts[0].strip(), parts[1].strip()
        unc_res = parse_numeric_cell(unc_text, locale)
        if unc_res.get("ok"):
            uncertainty = unc_res["value"]
    # Leading comparisons are treated as censoring by classify_token, but keep
    # parsing robust if called directly.
    s = re.sub(r"^(?:<=|>=|<|>|≤|≥)\s*", "", s).strip()
    m = re.match(r"^([+-]?[\d.,\s]+(?:\s*[eE]\s*[+-]?\s*\d+)?)(.*)$", s)
    if not m:
        return {"ok": False, "reason": "no_numeric_token"}
    core = re.sub(r"\s+", "", m.group(1))
    rest = repair_mojibake(m.group(2)).strip()
    # Sign may have spaces such as "- 1.2"; reject rather than guess.
    if not core or not re.search(r"\d", core):
        return {"ok": False, "reason": "no_digits"}
    # Normalize exponent spacing/case.
    core = re.sub(r"(?i)e\+?", "e+", core) if "e" in core.lower() and "+" in core else core
    core = re.sub(r"(?i)(?<![eE])([+-]?\d[\d.,]*)[eE]([+-]?\d+)$", r"\1e\2", core)
    if not re.match(r"^[+-]?(?:\d[\d.,]*|[.,]\d+)(?:e[+-]?\d+)?$", core, flags=re.I):
        return {"ok": False, "reason": "malformed_numeric_token"}
    # Separate exponent before separator normalization.
    exp = ""
    mexp = re.search(r"(?i)e([+-]?\d+)$", core)
    if mexp:
        exp = "e" + mexp.group(1)
        core = core[:mexp.start()]
    sign = ""
    if core[:1] in "+-":
        sign, core = core[0], core[1:]
    # Remove spaces used as grouping after validating there is no space around punctuation.
    if " " in core:
        if re.search(r"\s[.,]|[.,]\s", core):
            return {"ok": False, "reason": "spacing_around_decimal_separator"}
        core = core.replace(" ", "")
    if not core or not re.search(r"\d", core):
        return {"ok": False, "reason": "no_digits"}
    if "," in core and "." in core:
        if core.rfind(",") > core.rfind("."):
            if core.count(",") > 1:
                return {"ok": False, "reason": "multiple_decimal_commas"}
            core = core.replace(".", "").replace(",", ".")
        else:
            if core.count(".") > 1:
                return {"ok": False, "reason": "multiple_decimal_points"}
            core = core.replace(",", "")
    elif "," in core:
        cnt = core.count(",")
        if cnt == 1:
            before, after = core.split(",")
            if not before or not after:
                return {"ok": False, "reason": "dangling_comma"}
            if locale == "comma" or len(after) != 3 or before.lstrip("+-").strip("0") == "":
                if len(after) == 3 and (locale == "comma" or before.lstrip("+-").strip("0") == ""):
                    core = before + "." + after
                elif len(after) != 3:
                    core = before + "." + after
                else:
                    core = before + after  # dot-locale thousands
            else:
                core = before + after  # thousands grouping in dot locale
        else:
            parts = core.split(",")
            if all(len(p) == 3 for p in parts[1:]) and locale != "comma":
                core = "".join(parts)
            elif all(len(p) == 3 for p in parts[1:]):
                core = "".join(parts)
            elif len(parts[-1]) != 3 and all(len(p) == 3 for p in parts[1:-1]):
                core = "".join(parts[:-1]) + "." + parts[-1]
            else:
                return {"ok": False, "reason": "malformed_comma_grouping"}
    elif "." in core:
        cnt = core.count(".")
        if cnt > 1:
            parts = core.split(".")
            if all(len(p) == 3 for p in parts[1:]) and locale == "comma":
                core = "".join(parts)
            else:
                return {"ok": False, "reason": "multiple_decimal_points"}
        # A single dot in a comma-evidence column is normally a retained dot decimal
        # (e.g. 101.325 or 7.4), not a thousands separator. Do not reinterpret it.
    try:
        val = Decimal(sign + core + exp)
    except (InvalidOperation, ValueError):
        return {"ok": False, "reason": "decimal_parse_failed"}
    if not val.is_finite():
        return {"ok": False, "reason": "non_finite"}
    embedded_unit: Optional[str] = None
    if rest:
        rest = rest.strip()
        # Parenthetical sample sizes or notes are not silently discarded.
        if rest.startswith("(") or rest.startswith("["):
            return {"ok": False, "reason": "trailing_annotation"}
        # Accept a unit-looking suffix only; arbitrary footnote letters are not guessed.
        if len(rest) > 40 or not re.match(r"^[A-Za-zµμ°℃℉%‰/·.^0-9* \-]+$", rest):
            return {"ok": False, "reason": "unexpected_text_after_number"}
        embedded_unit = rest.strip()
    return {
        "ok": True, "value": val, "embedded_unit": embedded_unit,
        "uncertainty": uncertainty, "canonical": decimal_to_text(val),
    }


def parse_range_value(value: Any) -> Optional[Dict[str, Any]]:
    """Parse a declared lower/upper range into {min,max,inclusive...} if possible."""
    if value is None:
        return None
    if isinstance(value, dict):
        min_key, min_v = pick_key(value, ["min", "minimum", "low", "lower", "from", ">=", "gte"])
        max_key, max_v = pick_key(value, ["max", "maximum", "high", "upper", "to", "<=", "lte"])
        res: Dict[str, Any] = {}
        for label, v in (("min", min_v), ("max", max_v)):
            if v is None:
                continue
            p = parse_numeric_cell(v)
            if p.get("ok"):
                res[label] = p["value"]
        if not res:
            return None
        _, u = pick_key(value, ["unit", "units"])
        if isinstance(u, str) and u.strip():
            res["unit"] = u.strip()
        return res
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        a = parse_numeric_cell(value[0])
        b = parse_numeric_cell(value[1])
        if a.get("ok") and b.get("ok"):
            lo, hi = sorted((a["value"], b["value"]))
            res = {"min": lo, "max": hi}
            if len(value) >= 3 and isinstance(value[2], str) and value[2].strip():
                res["unit"] = value[2].strip()
            return res
        return None
    if isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, str):
        s = _normalize_number_text(value)
        # Comparator notation.
        m = re.search(r"(>=|>|≥|at least)\s*([+-]?\d+(?:\.\d+)?)", s, flags=re.I)
        if m:
            p = parse_numeric_cell(m.group(2))
            if p.get("ok"):
                return {"min": p["value"], "min_inclusive": ">" not in m.group(1) and "≥" not in m.group(1)}
        m = re.search(r"(<=|<|≤|at most)\s*([+-]?\d+(?:\.\d+)?)", s, flags=re.I)
        if m:
            p = parse_numeric_cell(m.group(2))
            if p.get("ok"):
                return {"max": p["value"], "max_inclusive": "<" not in m.group(1) and "≤" not in m.group(1)}
        # Two-number range, excluding years in labels by requiring a separator.
        m = re.search(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(?:\.\.|–|—|to|~|至|-)\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))", s, flags=re.I)
        if m:
            try:
                a, b = Decimal(m.group(1)), Decimal(m.group(2))
                return {"min": min(a, b), "max": max(a, b)}
            except InvalidOperation:
                return None
    return None


def canonical_date(raw: Any, formats: Optional[Sequence[str]] = None, kind: str = "date",
                   locale_hint: Optional[str] = None) -> Dict[str, Any]:
    s = norm_space(raw)
    if not s:
        return {"ok": False, "reason": "empty"}
    original = s
    s = s.replace("Z", "+00:00") if s.endswith("Z") else s
    fmts = list(formats or [])
    parsed_dt: Optional[datetime] = None
    used_fmt: Optional[str] = None
    if fmts:
        for fmt in fmts:
            try:
                dt = datetime.strptime(original, fmt)
                parsed_dt, used_fmt = dt, fmt
                break
            except Exception:
                continue
        if parsed_dt is None:
            return {"ok": False, "reason": "date_does_not_match_declared_formats"}
    else:
        # ISO and unambiguous numeric forms only.
        try:
            if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
                d = date.fromisoformat(s)
                return {"ok": True, "value": d.isoformat(), "kind": "date", "format": "ISO date"}
            dt = datetime.fromisoformat(s)
            parsed_dt, used_fmt = dt, "ISO 8601"
        except Exception:
            for fmt in ("%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
                try:
                    dt = datetime.strptime(s, fmt)
                    parsed_dt, used_fmt = dt, fmt
                    break
                except Exception:
                    continue
        if parsed_dt is None:
            m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})(.*)$", s)
            if m:
                a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if a > 12 and b <= 12:
                    month, day = b, a
                elif b > 12 and a <= 12:
                    month, day = a, b
                elif locale_hint == "DMY":
                    day, month = a, b
                elif locale_hint == "MDY":
                    month, day = a, b
                else:
                    return {"ok": False, "reason": "ambiguous_date_order", "value": s}
                try:
                    parsed_dt = datetime(y, month, day)
                    used_fmt = "DMY" if a > 12 or locale_hint == "DMY" else "MDY"
                except Exception:
                    return {"ok": False, "reason": "invalid_calendar_date", "value": s}
            else:
                return {"ok": False, "reason": "unparsed_date", "value": s}
    assert parsed_dt is not None
    if kind == "datetime":
        # Preserve an explicit offset; never fabricate a timezone for naive input.
        out = parsed_dt.isoformat(timespec="seconds") if not parsed_dt.microsecond else parsed_dt.isoformat()
        return {"ok": True, "value": out, "kind": "datetime", "format": used_fmt, "has_timezone": parsed_dt.tzinfo is not None}
    return {"ok": True, "value": parsed_dt.date().isoformat(), "kind": "date", "format": used_fmt}


# ---------------------------------------------------------------------------
# Case-material discovery
# ---------------------------------------------------------------------------

DOC_HINTS = {
    "workorder", "work_order", "cleaningworkorder", "taskinstruction", "task_instruction",
    "instructions", "instruction", "prompt", "task", "brief", "request", "requirements",
    "datadictionary", "dictionary", "fielddictionary", "variabledictionary", "codebook",
    "qcrules", "qualityrules", "qualitycontrol", "rules", "metricrules", "fieldrules",
    "unitrules", "cleaningrules", "thresholds",
}
EXCLUDED_TABLE_SEGMENTS = {
    "outputcontract", "contract", "requiredoutputs", "datadictionary", "dictionary",
    "fielddictionary", "variabledictionary", "codebook", "fields", "fieldspecs",
    "variables", "metrics", "rules", "qcrules", "qualityrules", "cleaningrules",
    "tools", "environment", "metadata", "requiredfields", "outputschema",
    "规则", "质控规则", "质量规则", "指标规则", "单位规则", "数据字典", "字段说明",
    "变量说明", "变量定义", "工单", "清洗工单", "任务说明", "清洗说明",
}
TABLE_PATH_HINTS = {
    "table", "tables", "data", "raw", "rawdata", "rawtable", "rawtables", "tabletext",
    "table_text", "csv", "tsv", "content", "text", "dataset", "datasets", "rows",
    "records", "observations", "measurements", "samples", "experimentaldata",
    "inputdata", "tabledata",
}
TABLE_KEYS = {
    "table", "tables", "data", "raw", "rawdata", "rawtable", "rawtables", "csv", "tsv",
    "rows", "records", "observations", "measurements", "samples", "dataset", "inputtable",
    "tablesdata", "table_data", "input_data",
}
TEXT_TABLE_KEYS = {
    "csv", "tsv", "table", "tabletext", "table_text", "rawtable", "raw_table", "rawcsv",
    "raw_csv", "rawtsv", "raw_tsv", "content", "text", "data", "raw", "content_text",
}


def _path_has(path: str, tokens: Iterable[str]) -> bool:
    low = path.casefold()
    return any(t.casefold() in low for t in tokens)


def _excluded_path(path: str) -> bool:
    for seg in re.split(r"[.\[\]/]+", path.casefold()):
        if norm_key(seg) in EXCLUDED_TABLE_SEGMENTS:
            return True
    return False


def _find_case_id(case: Any, input_path: Path) -> str:
    if isinstance(case, dict):
        for key in ("case_id", "caseId", "caseID", "id"):
            val = case.get(key)
            if isinstance(val, (str, int)) and str(val).strip():
                return str(val).strip()
        for meta_key in ("metadata", "meta", "case", "input"):
            sub = case.get(meta_key)
            if isinstance(sub, dict):
                for key in ("case_id", "caseId", "id"):
                    val = sub.get(key)
                    if isinstance(val, (str, int)) and str(val).strip():
                        return str(val).strip()
    return input_path.stem


def _find_output_contract(case: Any) -> Any:
    best: Tuple[int, Any] | None = None
    stack: List[Tuple[Any, str]] = [(case, "$")]
    while stack:
        obj, path = stack.pop()
        if isinstance(obj, dict):
            for k, v in obj.items():
                nk = norm_key(k)
                if nk in ("outputcontract", "requiredoutputcontract", "resultcontract"):
                    if best is None or len(path) < best[0]:
                        best = (len(path), v)
                if isinstance(v, (dict, list)):
                    stack.append((v, f"{path}.{k}"))
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                if isinstance(v, (dict, list)):
                    stack.append((v, f"{path}[{i}]"))
    return best[1] if best else None


def _looks_like_delimited(text: str, path_hint: bool = False) -> bool:
    if not isinstance(text, str) or ("\n" not in text and "\r" not in text):
        return False
    if "\x00" in text and len(text) > 0:
        # UTF-16 text decoded incorrectly is handled by decode_bytes before this.
        pass
    lines = [ln for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]
    if len(lines) < 2:
        return False
    # Avoid obvious prose/code dumps unless a strong delimiter pattern is present.
    best_consistent = 0.0
    best_width = 0
    for delim in ["\t", ";", ",", "|"]:
        try:
            rows = list(csv.reader(io.StringIO("\n".join(lines[:300])), delimiter=delim))
        except Exception:
            continue
        widths = [len(r) for r in rows if any(str(c).strip() for c in r)]
        if len(widths) < 2:
            continue
        mode, freq = Counter(widths).most_common(1)[0]
        if mode >= 2:
            consistency = freq / len(widths)
            if consistency > best_consistent or (consistency == best_consistent and mode > best_width):
                best_consistent, best_width = consistency, mode
    if best_width >= 2 and best_consistent >= 0.8:
        return True
    # Markdown pipe tables with separator row.
    if len(lines) >= 3 and lines[0].count("|") >= 1 and re.match(r"^\s*\|?\s*:?-{2,}", lines[1]):
        return True
    if path_hint and best_width >= 2 and best_consistent >= 0.5:
        return True
    return False


def _rows_are_tabular(rows: Any, path_hint: bool = False) -> bool:
    if not isinstance(rows, list) or not rows:
        return False
    if all(isinstance(r, dict) for r in rows[:20]):
        keys = set()
        for r in rows[:20]:
            keys.update(r.keys())
        if not keys:
            return False
        # Resource/tool inventories are metadata, not observations.
        if keys.issubset({"kind", "name", "type", "url", "description", "id", "role", "tool"}) and not any(
            k in r for r in rows[:20] for k in ("content", "text", "data", "csv", "tsv", "rows")
        ):
            return False
        # A list of field specs generally contains these descriptive keys.
        spec_meta_keys = {"dtype", "datatype", "description", "meaning", "minimum", "maximum", "range",
                          "missingcodes", "targetunit", "canonicalunit", "primarykey", "defaultvalue"}
        if len(rows) <= 2 and any(norm_key(k) in spec_meta_keys for k in keys) and len(keys) >= 4:
            return path_hint
        scalar = 0
        total = 0
        for r in rows[:30]:
            for v in r.values():
                total += 1
                if v is None or isinstance(v, (str, int, float, bool)):
                    scalar += 1
        return scalar / max(total, 1) >= 0.8
    if all(isinstance(r, (list, tuple)) for r in rows[:20]):
        widths = [len(r) for r in rows[:20]]
        return max(widths) >= 2 and (len(rows) >= 2 or path_hint)
    return False


def _table_from_records(name: str, path: str, rows: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cols: List[str] = []
    for r in rows:
        for k in r.keys():
            if k not in cols:
                cols.append(k)
    raw_rows = []
    for r in rows:
        raw_rows.append({str(c): r.get(c) for c in cols})
    return {
        "name": name, "path": path, "kind": "rows", "raw_text": None,
        "headers_raw": [str(c) for c in cols], "rows_raw": raw_rows, "meta": meta or {},
    }


def _table_from_matrix(name: str, path: str, rows: List[List[Any]], meta: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    width = max(len(r) for r in rows)
    rows = [list(r) + [None] * (width - len(r)) for r in rows]
    headers = [str(x).strip() if x is not None else f"column_{i+1}" for i, x in enumerate(rows[0])]
    seen: Dict[str, int] = {}
    fixed = []
    for h in headers:
        h = h or "column"
        if h in seen:
            seen[h] += 1
            h = f"{h}__{seen[h]}"
        else:
            seen[h] = 1
        fixed.append(h)
    data_rows = []
    for r in rows[1:]:
        data_rows.append({fixed[i]: r[i] for i in range(width)})
    return {
        "name": name, "path": path, "kind": "matrix", "raw_text": None,
        "headers_raw": fixed, "rows_raw": data_rows, "meta": meta or {},
    }


def _extract_table_name(meta: Dict[str, Any], path: str, index: int) -> Tuple[str, Optional[str], Optional[str]]:
    name = None
    for key in ("filename", "file_name", "name", "path", "title", "id", "table_name"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            name = Path(repair_mojibake(v)).name
            break
    declared_enc = None
    for key in ("encoding", "charset", "character_encoding"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            declared_enc = v.strip()
            break
    declared_delim = None
    for key in ("delimiter", "sep", "separator"):
        v = meta.get(key)
        if isinstance(v, str) and v in (",", ";", "\t", "|"):
            declared_delim = v
            break
    return sanitize_name(name or f"table_{index}", f"table_{index}"), declared_enc, declared_delim


def is_reference_example_filename(name: str) -> bool:
    """Names that conventionally denote an illustrative expected output, not input."""
    s = str(name).casefold().replace("\\", "/").split("/")[-1]
    markers = ("example", "sample_output", "expected_output", "expected-result", "expected_result",
               "golden_output", "gold_output", "reference_output", "reference_result", "ground_truth",
               "answer_key", "demo_output", "illustrative")
    return any(m in s for m in markers) and any(x in s for x in ("output", "result", "answer", "gold", "expected", "reference", "demo", "illustrative"))


def is_output_like_document(obj: Any) -> bool:
    """Detect a serialized cleaning output (not raw measurements) by artifact keys."""
    if not isinstance(obj, dict):
        return False
    keys = {norm_key(k) for k in obj}
    strong_output = {"cleanedrows", "cleaneddata", "cellaudit", "rowmap", "rowflow", "fieldissues", "transformlog", "rulesapplied", "runmanifest"}
    evidence = {"qualityreport", "qualityreportdata", "outliers", "fieldevents", "duplicates", "unitconversions"}
    return bool(keys & strong_output) and bool(keys & evidence)


def extract_materials(case: Any, input_path: Path) -> Dict[str, Any]:
    tables: List[Dict[str, Any]] = []
    documents: List[Dict[str, Any]] = []
    index_counter = {"n": 0}
    external_file_index: List[Dict[str, Any]] = []

    def add_table(t: Optional[Dict[str, Any]]) -> None:
        if not t:
            return
        t.setdefault("name", f"table_{index_counter['n'] + 1}")
        # preserve unique names
        existing = {x["name"] for x in tables}
        base = t["name"]
        k = 2
        while t["name"] in existing:
            t["name"] = f"{base}_{k}"
            k += 1
        index_counter["n"] += 1
        tables.append(t)

    def add_doc(name: str, path: str, text: Optional[str] = None, structured: Any = None, kind: str = "document") -> None:
        if text is not None and len(text) > 2_000_000:
            text = text[:2_000_000]
        documents.append({"name": name, "path": path, "text": text, "structured": structured, "kind": kind})

    def doc_kind_for(path: str, key: Optional[str] = None) -> Optional[str]:
        low = (path + " " + (key or "")).casefold()
        for token, kind in (
            ("workorder", "workorder"), ("work_order", "workorder"), ("cleaningworkorder", "workorder"),
            ("taskinstruction", "workorder"), ("task_instruction", "workorder"), ("instructions", "workorder"),
            ("工单", "workorder"), ("清洗要求", "workorder"), ("任务说明", "workorder"), ("清洗说明", "workorder"),
            ("dictionary", "dictionary"), ("codebook", "dictionary"),
            ("数据字典", "dictionary"), ("字段说明", "dictionary"), ("变量说明", "dictionary"), ("变量定义", "dictionary"),
            ("qcrules", "rules"), ("qc_rules", "rules"), ("qualityrules", "rules"),
            ("metricrules", "rules"), ("cleaningrules", "rules"), ("rules", "rules"),
            ("规则", "rules"), ("质控", "rules"), ("质量控制", "rules"),
        ):
            if token in low:
                return kind
        return None

    def visit(obj: Any, path: str, key: Optional[str] = None, depth: int = 0) -> None:
        if depth > 30:
            return
        if _excluded_path(path):
            # Keep workorder/rules text for analysis, but never treat contract as a table.
            if isinstance(obj, (dict, list)):
                kind = doc_kind_for(path, key)
                if kind:
                    add_doc(f"{kind}_{len(documents)+1}", path, structured=obj, kind=kind)
            elif isinstance(obj, str) and doc_kind_for(path, key):
                add_doc(f"{key or 'document'}_{len(documents)+1}", path, text=obj, kind=doc_kind_for(path, key) or "document")
            return
        if isinstance(obj, dict):
            # Wrapper with explicit columns/header and rows.
            cols_k = None
            cols_v = None
            for ck in ("columns", "headers", "header", "fields"):
                if ck in obj and isinstance(obj[ck], list) and all(isinstance(c, (str, int)) for c in obj[ck]):
                    cols_k, cols_v = ck, obj[ck]
                    break
            rows_v = None
            rows_k = None
            for rk in ("rows", "records", "data"):
                v = obj.get(rk)
                if isinstance(v, list) and v and all(isinstance(x, (dict, list)) for x in v[:20]):
                    rows_v, rows_k = v, rk
                    break
            if cols_v is not None and rows_v is not None:
                if all(isinstance(r, dict) for r in rows_v[:20]):
                    recs = [{str(c): r.get(str(c), r.get(c)) for c in cols_v} for r in rows_v]
                    name, enc, delim = _extract_table_name(obj, path, index_counter["n"] + 1)
                    add_table({"name": name, "path": path, "kind": "rows+named", "raw_text": None,
                               "headers_raw": [str(c) for c in cols_v], "rows_raw": recs, "meta": obj})
                    return
                elif all(isinstance(r, (list, tuple)) for r in rows_v[:20]):
                    name, enc, delim = _extract_table_name(obj, path, index_counter["n"] + 1)
                    matrix = [[str(c) for c in cols_v]] + [list(r) for r in rows_v]
                    t = _table_from_matrix(name, path, matrix, obj)
                    if t:
                        add_table(t)
                    return
            # Wrapper with text/csv payload.
            meta_name = next((obj[k] for k in ("filename", "file_name", "name", "path", "table_name") if isinstance(obj.get(k), str)), None)
            text_val = None
            text_key = None
            for tk in ("content", "text", "csv", "tsv", "table_text", "raw_table", "raw_csv", "raw_tsv", "raw", "data", "raw_content"):
                v = obj.get(tk)
                if isinstance(v, str) and (len(v) > 20 or "\n" in v or meta_name):
                    text_val, text_key = v, tk
                    break
            if text_val is None:
                # Base64 content
                for bk in ("content_base64", "content_b64", "data_base64", "base64", "bytes_b64"):
                    v = obj.get(bk)
                    if isinstance(v, str) and v:
                        try:
                            raw_b = base64.b64decode(re.sub(r"\s+", "", v), validate=False)
                            enc_guess = next((obj[k] for k in ("encoding", "charset") if isinstance(obj.get(k), str)), None)
                            decoded, used_enc, notes = decode_bytes(raw_b, enc_guess)
                            text_val, text_key = decoded, bk
                            # stash original bytes metadata
                            obj = dict(obj)
                            obj["_decoded_encoding"] = used_enc
                            obj["_original_sha256"] = sha256_bytes(raw_b)
                        except Exception:
                            pass
                        break
            if text_val is not None:
                if text_val.strip()[:1] in "{[":
                    try:
                        nested_json = json.loads(text_val)
                        if isinstance(nested_json, (dict, list)):
                            visit(nested_json, path + "(json)", key, depth + 1)
                            return
                    except Exception:
                        pass
                hint = _path_has(path, TABLE_PATH_HINTS) or _path_has(str(meta_name or ""), list(TABLE_PATH_HINTS) + [".csv", ".tsv", ".txt", ".dat"])
                suffix = Path(str(meta_name or "")).suffix.casefold()
                media_type = ""
                for mk in ("media_type", "mime_type", "content_type", "mimetype", "type"):
                    mv = obj.get(mk)
                    if isinstance(mv, str) and mv.strip():
                        media_type += " " + mv.strip().casefold()
                format_hint = (text_key in ("csv", "tsv", "raw_csv", "raw_tsv")
                               or suffix in (".csv", ".tsv", ".txt", ".dat")
                               or any(tok in media_type for tok in ("csv", "tsv", "tab-separated", "comma-separated", "plain", "text/")) )
                if (hint or format_hint) and (_looks_like_delimited(text_val, hint) or format_hint):
                    name, enc, delim = _extract_table_name(obj, path, index_counter["n"] + 1)
                    if str(meta_name or "").casefold().endswith((".csv", ".tsv", ".txt", ".dat")) and "." not in name:
                        name = sanitize_name(str(meta_name))
                    add_table({"name": name, "path": path, "kind": "text", "raw_text": text_val,
                               "meta": obj, "declared_encoding": enc or obj.get("_decoded_encoding"), "declared_delimiter": delim})
                    return
                dk = doc_kind_for(path, key)
                if dk or len(text_val) > 30:
                    add_doc(f"{key or 'text'}_{len(documents)+1}", path, text=text_val, kind=dk or "text")
                return
            # Columnar dict: {"col": [..], "col2": [..]}.
            col_lists = {k: v for k, v in obj.items() if isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v[:20])}
            if len(col_lists) >= 2:
                lens = {len(v) for v in col_lists.values()}
                hint = _path_has(path, TABLE_KEYS)
                if len(lens) == 1 and next(iter(lens)) >= 1 and hint:
                    cols = list(col_lists.keys())
                    nrows = next(iter(lens))
                    rows = [{c: col_lists[c][i] for c in cols} for i in range(nrows)]
                    name, enc, delim = _extract_table_name(obj, path, index_counter["n"] + 1)
                    add_table(_table_from_records(name, path, rows, obj))
                    return
            # Wrapper metadata for structured rows may point to a table.
            for rk in ("rows", "records", "observations", "measurements"):
                if rk in obj and _rows_are_tabular(obj[rk], _path_has(path, TABLE_KEYS)):
                    name, enc, delim = _extract_table_name(obj, path, index_counter["n"] + 1)
                    if all(isinstance(r, dict) for r in obj[rk][:20]):
                        add_table(_table_from_records(name, path, obj[rk], obj))
                    else:
                        t = _table_from_matrix(name, path, obj[rk], obj)
                        if t:
                            add_table(t)
                    return
            dk = doc_kind_for(path, key)
            if dk:
                add_doc(f"{key or dk}_{len(documents)+1}", path, structured=obj, kind=dk)
            for k, v in obj.items():
                if k.startswith("_"):
                    continue
                visit(v, f"{path}.{k}", k, depth + 1)
        elif isinstance(obj, list):
            wrapper_like = bool(obj) and all(isinstance(r, dict) for r in obj[:20]) and any(
                any(k in r for k in ("content", "content_base64", "content_b64", "csv", "tsv", "table_text", "raw_table", "filename", "encoding"))
                for r in obj[:20]
            )
            if (not wrapper_like) and _rows_are_tabular(obj[:200], _path_has(path, TABLE_KEYS)):
                name, enc, delim = _extract_table_name({"name": key or "table"}, path, index_counter["n"] + 1)
                if all(isinstance(r, dict) for r in obj[:20]):
                    add_table(_table_from_records(name, path, obj, {"delimited": enc}))
                else:
                    t = _table_from_matrix(name, path, obj)
                    if t:
                        add_table(t)
                return
            for i, v in enumerate(obj):
                visit(v, f"{path}[{i}]", key, depth + 1)
        elif isinstance(obj, str):
            hint = _path_has(path, TABLE_PATH_HINTS) or (key is not None and norm_key(key) in {norm_key(x) for x in TEXT_TABLE_KEYS})
            suffix_like = bool(re.search(r"\.(?:csv|tsv|txt|dat)(?:[\s\"']|$)", path, flags=re.I))
            looks_strong = _looks_like_delimited(obj, False)
            doc_like_path = _path_has(path, ["workorder", "instruction", "prompt", "description", "notes", "rule", "工单", "说明", "规则"])
            if ((hint or suffix_like) and _looks_like_delimited(obj, hint)) or (looks_strong and not doc_like_path):
                name, enc, delim = _extract_table_name({"name": key or "table"}, path, index_counter["n"] + 1)
                add_table({"name": name, "path": path, "kind": "text", "raw_text": obj, "meta": {"source_key": key}})
                return
            dk = doc_kind_for(path, key)
            if dk:
                add_doc(f"{key or dk}_{len(documents)+1}", path, text=obj, kind=dk)

    # Output/answer-looking keys at the case root are never source observations.
    # They can legitimately appear in interface examples or illustrative wrappers.
    _OUTPUT_ONLY_ROOT_KEYS = {
        "cleanedrows", "cleanrows", "cleaneddata", "cleanedtables", "cleanedresult", "outliers",
        "fieldevents", "rowmap", "rowmaps", "cellaudit", "qualityreport", "qualityreportdata",
        "rulesapplied", "runmanifest", "transformlog", "changelog", "fieldissues", "analysisresults",
        "expectedoutput", "expectedoutputs", "golden", "referenceoutput", "exampleoutput", "examples",
    }
    if isinstance(case, dict):
        # A wrapper that already declares itself an illustrative/reference output is not input.
        root_norm = {norm_key(k) for k in case}
        if any(k in root_norm for k in ("cleanedrows", "cleaneddata", "fieldevents", "cellaudit")) and any(
                k in root_norm for k in ("qualityreport", "outliers", "fieldissues", "transformlog", "rowmap")):
            case = {k: v for k, v in case.items() if norm_key(k) not in _OUTPUT_ONLY_ROOT_KEYS}
            case.setdefault("case_id", _find_case_id(case, input_path))
    visit(case, "$", None)

    # Discover sibling materials in the input directory. They are actual runtime inputs.
    input_dir = input_path.parent
    try:
        sibling_paths = sorted([p for p in input_dir.rglob("*") if p.is_file()], key=lambda p: str(p).casefold())
    except Exception:
        sibling_paths = []
    resolved_input = input_path.resolve()
    for p in sibling_paths:
        try:
            if p.resolve() == resolved_input or p.stat().st_size > 8_000_000:
                continue
            rel = str(p.relative_to(input_dir)).replace("\\", "/")
            suffix = p.suffix.casefold()
            lname = p.name.casefold()
            if is_reference_example_filename(lname) or any(tok in lname for tok in ("profile.example", "profile_example", "example_profile", "rules_override_example", "qc_rules_example", "interface-example", "interface_example", "data_dictionary_template")):
                external_file_index.append({"path": rel, "bytes": p.stat().st_size, "supported": False, "reason": "reference_example_not_case_input"})
                continue
            if suffix in (".md", ".txt", ".rst") and "task" in p.name.casefold():
                try:
                    txt = p.read_text(encoding="utf-8-sig", errors="replace")
                    add_doc(p.name, f"$file:{rel}", text=txt, kind="workorder" if p.name.casefold() != "task.md" else "task_summary")
                except Exception:
                    pass
                continue
            if suffix not in (".csv", ".tsv", ".txt", ".dat", ".json", ".jsonl", ".yaml", ".yml", ".md"):
                external_file_index.append({"path": rel, "bytes": p.stat().st_size, "supported": False})
                continue
            raw = p.read_bytes()
            text, enc, notes = decode_bytes(raw)
            external_file_index.append({"path": rel, "bytes": len(raw), "sha256": sha256_bytes(raw), "encoding": enc, "supported": True})
            if suffix in (".csv", ".tsv") and any(tok in lname for tok in ("dictionary", "codebook", "schema", "field_metadata", "field_meta", "数据字典", "字段说明", "变量说明", "变量定义")):
                try:
                    delim = "\t" if suffix == ".tsv" else ","
                    rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))
                    add_doc(p.name, f"$file:{rel}", structured={"fields": rows}, kind="dictionary")
                except Exception:
                    add_doc(p.name, f"$file:{rel}", text=text, kind="dictionary")
                continue
            if suffix in (".csv", ".tsv", ".txt", ".dat") and not any(tok in lname for tok in ("dictionary", "readme", "workorder", "manifest", "license", "数据字典", "字段说明", "工单", "规则", "质控")):
                if _looks_like_delimited(text, True) or suffix in (".csv", ".tsv"):
                    add_table({"name": sanitize_name(p.stem), "path": f"$file:{rel}", "kind": "text",
                               "raw_text": text, "meta": {"filename": p.name, "encoding": enc}, "declared_delimiter": "\t" if suffix == ".tsv" else None})
                    continue
            if suffix == ".json":
                try:
                    parsed = json.loads(text)
                    if is_output_like_document(parsed):
                        external_file_index[-1]["reason"] = "illustrative_or_expected_output_not_case_input"
                        continue
                    dk = doc_kind_for(lname) or "document"
                    add_doc(p.name, f"$file:{rel}", structured=parsed, kind=dk)
                    # JSON files may themselves contain table payloads.
                    before = len(tables)
                    visit(parsed, f"$file:{rel}", p.stem)
                    # If visit added generic names and file has a single obvious table, prefer file stem.
                    if len(tables) == before + 1 and tables[-1]["path"].startswith(f"$file:{rel}"):
                        tables[-1]["name"] = sanitize_name(p.stem)
                except Exception as exc:
                    add_doc(p.name, f"$file:{rel}", text=text, kind="damaged_material")
            elif suffix in (".yaml", ".yml"):
                parsed = parse_yaml_like(text)
                dk = doc_kind_for(lname) or "document"
                if isinstance(parsed, (dict, list)):
                    add_doc(p.name, f"$file:{rel}", structured=parsed, kind=dk)
                else:
                    add_doc(p.name, f"$file:{rel}", text=text, kind=dk)
            elif suffix in (".md", ".txt", ".jsonl", ".rst") and not any(tok in lname for tok in ("readme", "license", "manifest")):
                add_doc(p.name, f"$file:{rel}", text=text, kind=doc_kind_for(lname) or "document")
        except Exception as exc:
            external_file_index.append({"path": getattr(p, "name", "unknown"), "error": str(exc), "supported": False})
    # De-duplicate identical embedded/external table payloads.
    deduped: List[Dict[str, Any]] = []
    seen_sigs = set()
    for t in tables:
        sig_src = t.get("raw_text") if t.get("raw_text") is not None else json.dumps(t.get("rows_raw"), ensure_ascii=False, sort_keys=True, default=str)
        sig = sha256_text(str(sig_src)) + ":" + str(t.get("headers_raw"))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        deduped.append(t)
    def _is_interface_example(t: Dict[str, Any]) -> bool:
        label = (str(t.get("name", "")) + " " + str(t.get("path", ""))).casefold()
        return any(tok in label for tok in ("interface-example", "interface_example", "interfaceexample", "示例数据", "样例数据"))
    real_tables = [t for t in deduped if not _is_interface_example(t)]
    if real_tables:
        deduped = real_tables
    return {
        "tables": deduped, "documents": documents, "external_files": external_file_index,
        "case_id": _find_case_id(case, input_path), "output_contract": _find_output_contract(case),
    }


# ---------------------------------------------------------------------------
# Data dictionary / per-metric rule extraction
# ---------------------------------------------------------------------------

SPEC_HINT_KEYS = {
    "unit", "units", "targetunit", "canonicalunit", "standardunit", "outputunit", "reportunit",
    "sourceunit", "inputunit", "type", "dtype", "datatype", "valuetype", "description",
    "meaning", "definition", "range", "validrange", "allowedrange", "plausiblerange",
    "physicalrange", "qc", "qcrange", "min", "max", "minimum", "maximum", "validmin",
    "validmax", "qcmax", "name", "field", "column", "metric", "role", "missingcodes", "missingvalues", "missing",
    "sentinelvalues", "decimals", "decimalplaces", "precision", "dateformats", "lod", "loq",
    "aliases", "synonyms", "mapping", "valuemap", "nullable", "required", "format", "action",
    "onoutlier", "outlieraction", "outofrangeaction",
}
IDENT_KEYS = ["name", "field", "column", "metric", "variable", "analyte", "parameter", "symbol", "key", "component"]
ROLE_KEYWORDS = {
    "primarykey": "primary_key", "primary": "primary_key", "key": "primary_key", "identifier": "identifier",
    "id": "identifier", "metric": "metric", "measurand": "metric", "analyte": "metric",
    "value": "value", "measurement": "value", "measure": "value", "reading": "value",
    "unit": "unit", "units": "unit", "uom": "unit", "time": "time", "datetime": "time",
    "timestamp": "time", "date": "time", "string": "string", "text": "string", "category": "string",
}


def _find_string(d: Dict[str, Any], names: Sequence[str]) -> Optional[str]:
    _, v = pick_key(d, names)
    if isinstance(v, str) and v.strip():
        return v.strip()
    return None


def _normalize_type(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    v = norm_key(value)
    if any(k in v for k in ("datetime", "timestamp")):
        return "datetime"
    if "time" in v and "date" not in v:
        return "datetime"
    if "date" in v:
        return "date"
    if any(k in v for k in ("int", "float", "double", "number", "numeric", "decimal", "scientific", "real", "continuous", "quantity", "浓度")):
        return "numeric"
    if any(k in v for k in ("bool", "boolean")):
        return "boolean"
    if any(k in v for k in ("string", "str", "text", "categor", "nominal", "id", "identifier", "object")):
        return "string"
    return None


def _normalize_role(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    v = norm_key(value)
    for token in sorted(ROLE_KEYWORDS, key=len, reverse=True):
        if token == v or token in v:
            return ROLE_KEYWORDS[token]
    return None


def _decimal_from_any(v: Any) -> Optional[Decimal]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() else None
    p = parse_numeric_cell(v)
    return p.get("value") if p.get("ok") else None


def _extract_range(spec: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    min_names = ["min", "minimum", "low", "lower", "lower_bound", "lower_limit", "min_value",
                 "valid_min", "qc_min", "qcmin", "physical_min", "plausible_min", "hard_min",
                 "min_allowed", "minimum_value", "least", "下限", "最小值"]
    max_names = ["max", "maximum", "high", "upper", "upper_bound", "upper_limit", "max_value",
                 "valid_max", "qc_max", "qcmax", "physical_max", "plausible_max", "hard_max",
                 "max_allowed", "maximum_value", "greatest", "上限", "最大值"]
    for label, names in (("min", min_names), ("max", max_names)):
        _, v = pick_key(spec, names)
        d = _decimal_from_any(v)
        if d is not None:
            out[label] = d
    container_names = ["range", "valid_range", "allowed_range", "plausible_range",
                       "physical_range", "qc_range", "limits", "quality_control", "qc",
                       "bounds", "validity_range", "permitted_range", "allowed_interval",
                       "acceptable_range", "参考范围", "有效范围"]
    for cname in container_names:
        _, cval = pick_key(spec, [cname])
        if isinstance(cval, dict):
            r = parse_range_value(cval)
            if r:
                for k in ("min", "max", "min_inclusive", "max_inclusive", "unit"):
                    if k in r and k not in out:
                        out[k] = r[k]
        elif isinstance(cval, (list, tuple, str)):
            r = parse_range_value(cval)
            if r:
                for k in ("min", "max", "min_inclusive", "max_inclusive"):
                    if k in r and k not in out:
                        out[k] = r[k]
    # Inclusive flags
    for key, target, default in (
        ("min_inclusive", "min_inclusive", True), ("lower_inclusive", "min_inclusive", True),
        ("include_min", "min_inclusive", True), ("include_lower", "min_inclusive", True),
        ("max_inclusive", "max_inclusive", True), ("upper_inclusive", "max_inclusive", True),
        ("include_max", "max_inclusive", True), ("include_upper", "max_inclusive", True),
    ):
        _, v = pick_key(spec, [key])
        if isinstance(v, bool):
            out[target] = v
    for key, target in (("exclusive_min", "min_inclusive"), ("exclusive_max", "max_inclusive"),
                        ("exclusive_lower", "min_inclusive"), ("exclusive_upper", "max_inclusive")):
        _, v = pick_key(spec, [key])
        if isinstance(v, bool) and v:
            out[target] = False
    _, v = pick_key(spec, ["invalid_action", "out_of_range_action", "on_outlier", "outlier_action", "qc_action", "action"])
    if isinstance(v, str) and v.strip():
        out["action"] = v.strip()
    _, v = pick_key(spec, ["qc_unit", "limit_unit", "range_unit"])
    if isinstance(v, str) and v.strip():
        out["qc_unit"] = v.strip()
    # A nested qc/range object may itself declare its unit.
    for cname in ("qc", "quality_control", "limits", "valid_range", "allowed_range", "plausible_range", "range"):
        _, cval = pick_key(spec, [cname])
        if isinstance(cval, dict):
            _, cu = pick_key(cval, ["unit", "units"])
            if isinstance(cu, str) and cu.strip() and "qc_unit" not in out:
                out["qc_unit"] = cu.strip()
            _, ca = pick_key(cval, ["action", "on_outlier", "outlier_action", "out_of_range_action", "invalid_action", "qc_action", "decision", "handling", "treatment"])
            if isinstance(ca, str) and ca.strip() and "action" not in out:
                out["action"] = ca.strip()
    return out


def _normalize_action(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    v = value.strip().casefold()
    mapping = {
        "flag": "flag", "retain": "flag", "keep": "flag", "retain_flag": "flag", "keep_flag": "flag",
        "flag_only": "flag", "report": "flag", "warn": "flag", "标记": "flag", "保留": "flag",
        "exclude": "exclude_value", "exclude_value": "exclude_value", "null": "exclude_value",
        "set_null": "exclude_value", "set_missing": "exclude_value", "mask": "exclude_value",
        "invalidate": "exclude_value", "treat_as_missing": "exclude_value", "置空": "exclude_value",
        "drop_row": "drop_row", "exclude_row": "drop_row", "remove_row": "drop_row",
        "delete_row": "drop_row", "drop": "drop_row", "quarantine": "drop_row", "剔除": "drop_row",
        "cap": "cap", "clamp": "cap", "clip": "cap", "winsorize": "cap", "盖帽": "cap",
        "impute": "unsupported_impute", "mean": "unsupported_impute", "median": "unsupported_impute",
    }
    if v in mapping:
        return mapping[v]
    for token, act in mapping.items():
        if token in v:
            return act
    return None


class SpecStore:
    def __init__(self, converter: UnitConverter, policy: Dict[str, Any]):
        self.converter = converter
        self.policy = policy
        self.specs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.alias_to_name: Dict[str, str] = {}
        self.primary_key_declarations: List[Dict[str, Any]] = []
        self.global_rules: Dict[str, Any] = {}
        self.conflicts: List[Dict[str, Any]] = []

    def _canonical_name(self, raw_spec: Dict[str, Any], entry_name: Optional[str]) -> Optional[str]:
        explicit = _find_string(raw_spec, ["canonical_name", "standard_name", "canonical", "normalized_name", "display_name", "canonical_col", "canonical_column", "canonical_field"])
        core = _find_string(raw_spec, IDENT_KEYS)
        if explicit:
            return norm_space(explicit)
        if core:
            return norm_space(core)
        if entry_name:
            return norm_space(entry_name)
        return None

    def add(self, raw_spec: Any, path: str, entry_name: Optional[str] = None) -> None:
        if not isinstance(raw_spec, dict):
            if entry_name and isinstance(raw_spec, str):
                raw_spec = {"name": entry_name, "description": raw_spec}
            else:
                return
        name = self._canonical_name(raw_spec, entry_name)
        if not name:
            return
        nk = norm_key(name)
        # aliases
        aliases: List[str] = []
        for candidate in [entry_name, name]:
            if candidate:
                aliases.append(candidate)
        for key in ("aliases", "synonyms", "raw_names", "source_names", "headers", "abbreviations", "abbreviation", "label", "raw_name"):
            _, v = pick_key(raw_spec, [key])
            for x in as_list(v):
                if isinstance(x, str) and x.strip():
                    aliases.append(x.strip())
        spec: Dict[str, Any] = {"name": name, "aliases": list(dict.fromkeys(aliases)), "sources": [path], "_rule_priority": int(any(t in path.casefold() for t in ("rule", "qc", "constraint")))}
        spec["description"] = _find_string(raw_spec, ["description", "meaning", "definition", "notes", "note"])
        raw_type_text = _find_string(raw_spec, ["type", "dtype", "data_type", "value_type", "kind"])
        t = _normalize_type(raw_type_text)
        if t:
            spec["type"] = t
        if raw_type_text and norm_key(raw_type_text) in ("id", "identifier", "key"):
            spec["role"] = "identifier"
        role = _normalize_role(_find_string(raw_spec, ["role", "semantic_role", "field_role"]))
        for pk in ("primary_key", "is_primary_key", "is_key", "identifier", "is_identifier"):
            _, pv = pick_key(raw_spec, [pk])
            if pv is True and pk in ("primary_key", "is_primary_key", "is_key"):
                role = "primary_key"
            elif pv is True and role is None:
                role = "identifier"
        if role:
            spec["role"] = role
        # Units.
        target_unit = _find_string(raw_spec, ["target_unit", "canonical_unit", "standard_unit", "output_unit", "report_unit", "normalized_unit", "desired_unit", "unit", "units"])
        # "unit"/"units" may also be a descriptive dict such as
        # {"target":"mg/L","factors":{"µg/L":0.001,...}} or a list of aliases.
        _, uv_main = pick_key(raw_spec, ["unit", "units"])
        if isinstance(uv_main, dict):
            target_unit = target_unit or _find_string(uv_main, ["target", "target_unit", "canonical", "canonical_unit", "standard", "symbol", "name", "label", "unit"])
        elif isinstance(uv_main, list):
            # A bare list is an enumeration of acceptable labels, not a target declaration.
            if not _find_string(raw_spec, ["target_unit", "canonical_unit", "standard_unit", "output_unit", "report_unit", "normalized_unit", "desired_unit"]):
                target_unit = None
        if target_unit:
            spec["target_unit"] = target_unit
        source_unit = _find_string(raw_spec, ["source_unit", "input_unit", "original_unit", "raw_unit"])
        if source_unit:
            spec["source_unit"] = source_unit
        allowed_units = []
        for key in ("accepted_units", "allowed_units", "source_units", "unit_aliases", "accepted_source_units"):
            _, v = pick_key(raw_spec, [key])
            if isinstance(v, dict):
                allowed_units.extend(list(v.keys()))
                allowed_units.extend([x for x in v.values() if isinstance(x, str)])
            else:
                for x in as_list(v):
                    if isinstance(x, str):
                        allowed_units.append(x)
        if allowed_units:
            spec["allowed_units"] = list(dict.fromkeys(allowed_units))
        # Explicit source→target factors/offsets declared by a field/metric rule.
        custom_maps: List[Dict[str, Any]] = []
        factor_containers: List[Any] = []
        for key in ("unit_factors", "unit_factor", "conversion_factors", "unit_conversions",
                    "unit_conversion_factors", "allowed_unit_factors", "scale_factors"):
            _, uv = pick_key(raw_spec, [key])
            if isinstance(uv, dict):
                factor_containers.append(uv)
        if isinstance(uv_main, dict):
            for nested_key in ("factors", "conversion_factors", "unit_factors", "conversions", "allowed_units", "scale_factors"):
                nested = uv_main.get(nested_key)
                if isinstance(nested, dict):
                    factor_containers.append(nested)
        for uv in factor_containers:
            for src_u, fac_info in uv.items():
                if isinstance(fac_info, dict):
                    dst_u = _find_string(fac_info, ["target", "to", "target_unit", "unit"]) or target_unit
                    fac_v = _find_string(fac_info, ["factor", "scale", "multiplier", "multiply"]) if not isinstance(fac_info.get("factor"), (int, float)) else str(fac_info.get("factor"))
                    if fac_v is None:
                        _, fv = pick_key(fac_info, ["factor", "scale", "multiplier", "multiply"])
                        fac_v = str(fv) if fv is not None else None
                    off_v = _find_string(fac_info, ["offset", "add"]) if not isinstance(fac_info.get("offset"), (int, float)) else str(fac_info.get("offset"))
                    if off_v is None:
                        _, ov = pick_key(fac_info, ["offset", "add"])
                        off_v = str(ov) if ov is not None else "0"
                else:
                    dst_u, fac_v, off_v = target_unit, str(fac_info) if fac_info is not None else None, "0"
                if dst_u and fac_v is not None:
                    try:
                        Decimal(str(fac_v))
                    except Exception:
                        continue
                    item = {"source": str(src_u), "target": str(dst_u), "factor": str(fac_v), "offset": str(off_v or "0")}
                    if not any(x["source"] == item["source"] and x["target"] == item["target"] and x["factor"] == item["factor"] for x in custom_maps):
                        custom_maps.append(item)
        if custom_maps:
            spec["custom_unit_maps"] = custom_maps
        # Missing/sentinel codes.
        missing_codes: List[str] = []
        for key in ("missing_codes", "missing_values", "missing_tokens", "null_codes", "missing_markers", "sentinel_values", "sentinels", "sentinel", "missing_code", "missing"):
            _, v = pick_key(raw_spec, [key])
            tokens_here = list(v.keys()) if isinstance(v, dict) else as_list(v)
            for x in tokens_here:
                if isinstance(x, (str, int, float)) and str(x).strip():
                    missing_codes.append(str(x).strip())
        if missing_codes:
            spec["missing_codes"] = list(dict.fromkeys(missing_codes))
        # Ranges / QC.
        qc = _extract_range(raw_spec)
        spec.update({k: v for k, v in qc.items() if k != "action"})
        if "action" in qc:
            spec["outlier_action"] = _normalize_action(qc["action"]) or qc["action"]
        action = _normalize_action(_find_string(raw_spec, ["outlier_action", "on_outlier", "out_of_range_action", "invalid_action", "qc_action"]))
        if action:
            spec["outlier_action"] = action
        # Formatting.
        for key, label in (("decimals", "decimals"), ("decimal_places", "decimals"), ("round_to", "decimals"), ("quantize_digits", "decimals"),
                           ("significant_digits", "significant_digits"), ("sigfigs", "significant_digits")):
            _, v = pick_key(raw_spec, [key])
            if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) >= 0:
                spec[label] = int(v)
        rounding = _find_string(raw_spec, ["rounding", "rounding_mode"])
        if rounding:
            spec["rounding"] = rounding
        # Date formats.
        fmts: List[str] = []
        for key in ("date_formats", "date_formats_allowed", "input_formats", "datetime_formats"):
            _, v = pick_key(raw_spec, [key])
            for x in as_list(v):
                if isinstance(x, str):
                    fmts.append(x)
        if fmts:
            spec["date_formats"] = fmts
        date_order = _find_string(raw_spec, ["date_policy", "date_order", "day_first_order", "date_locale", "ambiguous_date_policy"])
        if date_order:
            spec["date_order"] = date_order
        precision_policy = _find_string(raw_spec, ["precision_policy", "significant_digits_policy", "rounding_policy"])
        if precision_policy:
            spec["precision_policy"] = precision_policy
        target_tz = _find_string(raw_spec, ["output_timezone", "target_timezone", "timezone", "time_zone"])
        if target_tz:
            spec["target_timezone"] = target_tz
        for ex_key in ("excel_serial", "excel_date", "is_excel_serial"):
            _, ex_v = pick_key(raw_spec, [ex_key])
            if ex_v is True:
                spec["excel_serial"] = True
        if not spec.get("type") and fmts:
            spec["type"] = "date"
        # Limits of detection.
        for key in ("lod", "loq", "detection_limit", "lower_detection_limit", "limit_of_detection"):
            _, v = pick_key(raw_spec, [key])
            d = _decimal_from_any(v)
            if d is not None:
                spec["lod" if "loq" not in key else "loq"] = d
        # Explicit category mapping.
        for key in ("mapping", "value_map", "value_labels", "category_mapping", "categories"):
            _, v = pick_key(raw_spec, [key])
            if isinstance(v, dict) and all(isinstance(k, str) for k in v.keys()):
                vals = list(v.values())
                if all(isinstance(x, (str, int, float)) for x in vals):
                    spec["value_mapping"] = {norm_space(k).casefold(): x for k, x in v.items()}
                    break
        # Merge with existing spec.
        existing = self.specs.get(nk)
        if existing is None:
            self.specs[nk] = spec
        else:
            existing["sources"].extend([s for s in spec["sources"] if s not in existing["sources"]])
            existing["aliases"] = list(dict.fromkeys(existing.get("aliases", []) + spec.get("aliases", [])))
            incoming_priority = spec.get("_rule_priority", 0)
            existing_priority = existing.get("_rule_priority", 0)
            for k, v in spec.items():
                if k in ("name", "aliases", "sources", "_rule_priority", "description"):
                    if k == "description" and not existing.get(k):
                        existing[k] = v
                    continue
                if k not in existing or existing[k] is None or incoming_priority >= existing_priority:
                    # Do not let a generic field spec overwrite metric-specific rules with same normalized name unless richer.
                    if k in ("missing_codes", "allowed_units", "date_formats") and k in existing:
                        existing[k] = list(dict.fromkeys(existing[k] + v))
                    else:
                        existing[k] = v
            existing["_rule_priority"] = max(existing_priority, incoming_priority)
        # Index all aliases.
        stored_name = nk
        for alias in aliases:
            for an in (norm_key(alias), alias.strip().casefold(), alias.strip()):
                if an:
                    self.alias_to_name.setdefault(an, stored_name)
        self.alias_to_name.setdefault(nk, nk)
        self.alias_to_name.setdefault(name.casefold(), stored_name)

    def lookup(self, value: Any, header_base: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if value is None:
            return None
        for cand in [header_base, value]:
            if cand is None:
                continue
            s = norm_space(cand)
            for key in (norm_key(s), s.casefold(), s):
                nk = self.alias_to_name.get(key)
                if nk and nk in self.specs:
                    return self.specs[nk]
        return None

    def field_specs(self) -> List[Dict[str, Any]]:
        return list(self.specs.values())


def _iter_dicts(obj: Any, path: str = "$", depth: int = 0):
    if depth > 30:
        return
    if isinstance(obj, dict):
        yield obj, path
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v, f"{path}.{k}", depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v, f"{path}[{i}]", depth + 1)


def _looks_spec_dict(d: Dict[str, Any]) -> bool:
    if not isinstance(d, dict) or not d:
        return False
    if any(k.startswith("$") for k in d.keys()):
        return False
    keys = {norm_key(k) for k in d.keys()}
    if "properties" in keys or "outputcontract" in keys:
        return False
    hints = {norm_key(k) for k in SPEC_HINT_KEYS}
    return bool(keys & hints)


def _is_spec_container_dict(d: Dict[str, Any]) -> bool:
    keys = {norm_key(k) for k in d.keys()}
    container_keys = {"fields", "variables", "metrics", "columns", "parameters", "analytes", "items",
                      "fieldspecs", "fielddefinitions", "definitions", "primarykey", "primarykeys", "rules"}
    if not (keys & container_keys):
        return False
    # A real field spec rarely contains multiple child field containers at its root.
    return not bool(keys & {"name", "field", "column", "metric", "unit", "targetunit", "validmin", "validmax", "min", "max"})


def _split_md_row(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    # Respect simple backtick spans; pipes inside code spans are rare in dictionaries.
    return [re.sub(r"^`|`$", "", c.strip()) for c in s.split("|")]


def markdown_tables(text: str) -> List[List[Dict[str, str]]]:
    lines = text.replace("\r\n", "\n").split("\n")
    tables: List[List[Dict[str, str]]] = []
    i = 0
    while i + 1 < len(lines):
        if "|" in lines[i] and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            headers = _split_md_row(lines[i])
            sep_ok = re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]) is not None
            j = i + 2
            rows: List[Dict[str, str]] = []
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                cells = _split_md_row(lines[j])
                if len(cells) < len(headers):
                    cells += [""] * (len(headers) - len(cells))
                rows.append({headers[k]: cells[k] if k < len(cells) else "" for k in range(len(headers))})
                j += 1
            if sep_ok and headers:
                tables.append(rows)
            i = j
        else:
            i += 1
    return tables


def specs_from_markdown_dictionary(text: str) -> List[Dict[str, Any]]:
    """Convert conventional Markdown field tables into raw spec dictionaries."""
    specs: List[Dict[str, Any]] = []
    for rows in markdown_tables(text):
        if not rows:
            continue
        first_keys = {norm_key(k) for k in rows[0].keys()}
        name_keys = {"name", "field", "column", "variable", "metric", "字段", "变量", "列名", "指标", "参数", "指标名"}
        type_keys = {"type", "dtype", "datatype", "类型"}
        unit_keys = {"unit", "units", "单位"}
        range_keys = {"range", "validrange", "allowedrange", "范围", "有效范围", "质控范围"}
        missing_keys = {"missing", "missingcodes", "missingvalues", "缺失", "缺失码"}
        key_keys = {"key", "primarykey", "pk", "主键"}
        if not (first_keys & name_keys) or not (first_keys & (type_keys | unit_keys | range_keys | {"description", "meaning", "说明", "描述"})):
            continue
        def row_pick(row: Dict[str, str], names: set) -> Tuple[str, str]:
            for k, v in row.items():
                if norm_key(k) in names:
                    return k, v
            return None, ""
        for row in rows:
            _, name = row_pick(row, name_keys)
            name = name.strip().strip("`")
            if not name or set(name) <= {"-", "—", " "}:
                continue
            spec: Dict[str, Any] = {"name": name}
            _, tv = row_pick(row, type_keys)
            if tv and tv not in ("-", "—"):
                spec["type"] = tv
            _, uv = row_pick(row, unit_keys)
            if uv and uv not in ("-", "—", "NA", "n/a"):
                spec["unit"] = uv
            _, rv = row_pick(row, range_keys)
            if rv and rv not in ("-", "—"):
                spec["range"] = rv
            _, min_v = row_pick(row, {"min", "minimum", "validmin", "qcmin", "lower", "下限", "最小值"})
            _, max_v = row_pick(row, {"max", "maximum", "validmax", "qcmax", "upper", "上限", "最大值"})
            if min_v and min_v not in ("-", "—"):
                spec["min"] = min_v
            if max_v and max_v not in ("-", "—"):
                spec["max"] = max_v
            _, au = row_pick(row, {"outlier_action", "action", "on_outlier", "处理动作", "异常处理"})
            if au and au not in ("-", "—"):
                spec["outlier_action"] = au
            _, tgtu = row_pick(row, {"target_unit", "canonical_unit", "standard_unit", "目标单位", "规范单位"})
            if tgtu and tgtu not in ("-", "—"):
                spec["target_unit"] = tgtu
            _, desc = row_pick(row, {"description", "meaning", "说明", "描述", "definition"})
            if desc:
                spec["description"] = desc
            _, mv = row_pick(row, missing_keys)
            if mv and mv not in ("-", "—"):
                toks = []
                for tok in re.split(r"[/、,，;；|]+", mv):
                    tt = tok.strip()
                    if not tt or tt in ("空", "blank", "empty", "无", "none", "NA", "值"):
                        continue
                    # Generic semantic tokens are handled by policy; only explicit sentinel-like values are added here.
                    if tt.startswith("<") or tt.casefold() in ("nd", "n.d.", "bdl", "blq", "未检出", "未检测", "not detected", "not measured"):
                        continue
                    toks.append(tt)
                if toks:
                    spec["missing_codes"] = toks
            _, kv = row_pick(row, key_keys)
            if norm_key(kv) in ("yes", "true", "y", "1", "是", "primary", "pk"):
                spec["primary_key"] = True
            _, al = row_pick(row, {"aliases", "synonyms", "别名", "原始列名"})
            if al:
                vals = [x.strip() for x in re.split(r"[,，/;；]+", al) if x.strip()]
                if vals:
                    spec["aliases"] = vals
            specs.append(spec)
    return specs


def collect_specs_and_policy(case: Any, materials: Dict[str, Any], converter: UnitConverter, policy: Dict[str, Any]) -> SpecStore:
    store = SpecStore(converter, policy)
    declared_unit_rules: List[Dict[str, Any]] = []
    roots: List[Tuple[str, Any]] = [("$", case)]
    for i, doc in enumerate(materials.get("documents", [])):
        if doc.get("structured") is not None:
            roots.append((doc.get("path") or f"doc[{i}]", doc["structured"]))
        elif isinstance(doc.get("text"), str):
            raw_txt = doc["text"]
            txt = raw_txt.strip()
            low_meta = (str(doc.get("name") or "") + " " + str(doc.get("path") or "") + " " + str(doc.get("kind") or "")).casefold()
            if txt[:1] in "{[":
                try:
                    roots.append((doc.get("path") or f"doc[{i}]", json.loads(txt)))
                except Exception:
                    pass
            elif doc.get("kind") in ("dictionary", "rules") or any(tok in low_meta for tok in ("rules", "dictionary", "codebook", "qc_")):
                parsed_yaml = parse_yaml_like(raw_txt)
                if isinstance(parsed_yaml, (dict, list)) and parsed_yaml:
                    roots.append((doc.get("path") or f"doc[{i}]", parsed_yaml))
        # Markdown field/rule tables are common human-readable dictionaries.
        if isinstance(doc.get("text"), str) and doc.get("kind") in ("dictionary", "rules", "workorder", "document", "task_summary"):
            try:
                for idx, raw_spec in enumerate(specs_from_markdown_dictionary(doc["text"])):
                    store.add(raw_spec, (doc.get("path") or f"doc[{i}]") + f".md_table[{idx}]", raw_spec.get("name"))
            except Exception:
                pass

    list_container_names = {"fields", "variables", "metrics", "columns", "parameters", "analytes", "items", "field_specs", "measurements", "fielddefinitions", "field_definitions", "definitions"}
    for root_path, root in roots:
        for node, path in _iter_dicts(root, root_path):
            low_path = path.casefold()
            if "$.output_contract" in low_path or norm_key(path.split(".")[-1]) in ("outputcontract", "properties"):
                continue
            # Primary-key declarations and global policy.
            for key, val in node.items():
                nk = norm_key(key)
                if nk in ("primarykey", "primarykeys", "primarykeycolumns", "uniquekey", "uniqueby",
                          "deduplicationkey", "dedupekeys", "dedupekey", "keycolumns", "naturalkey",
                          "recordkey", "compositekey", "primarykeyfields", "compositekeyfields",
                          "keyfields", "groupby", "groupbyfields", "groupingkey", "groupkeyfields"):
                    vals: List[str] = []
                    if isinstance(val, str):
                        vals = [x.strip() for x in re.split(r"[,;+|/]+|\s+and\s+|和", val) if x.strip()]
                    elif isinstance(val, list):
                        vals = [str(x).strip() for x in val if isinstance(x, (str, int))]
                    elif isinstance(val, dict):
                        _, vv = pick_key(val, ["columns", "fields", "names", "key"])
                        vals = [str(x).strip() for x in as_list(vv)]
                    if vals:
                        store.primary_key_declarations.append({"value": vals, "path": path})
                if nk in ("keeppolicy", "dedupepolicy", "duplicatepolicy", "tiebreaker", "conflictpolicy", "onconflict", "keep", "retainpriority"):
                    if isinstance(val, (str, list, dict)):
                        store.global_rules[nk] = val
                if nk in ("outlierpolicy", "defaultoutlieraction", "outlieraction") and isinstance(val, str) and "outlier_action" not in store.global_rules:
                    store.global_rules["outlier_action"] = val
                if nk in ("unitconversions", "unitconversionrules", "conversionrules", "unitrules", "unitmapping", "unitconversiontable"):
                    raw_entries: List[Tuple[Optional[str], Dict[str, Any]]] = []
                    if isinstance(val, list):
                        for entry in val:
                            if isinstance(entry, dict):
                                raw_entries.append((None, entry))
                    elif isinstance(val, dict):
                        if any(norm_key(k) in ("from", "source", "sourceunit", "inputunit", "to", "target", "targetunit", "factor", "multiplier") for k in val.keys()):
                            raw_entries.append((None, val))
                        else:
                            for subk, subv in val.items():
                                if isinstance(subv, dict):
                                    raw_entries.append((str(subk), subv))
                    for entry_name, entry in raw_entries:
                        field_name = _find_string(entry, ["field", "metric", "analyte", "parameter", "name", "variable"]) or entry_name
                        src_u = _find_string(entry, ["from", "source", "source_unit", "input_unit", "original_unit", "unit"])
                        dst_u = _find_string(entry, ["to", "target", "target_unit", "output_unit", "canonical_unit"])
                        _, fv = pick_key(entry, ["factor", "scale", "multiplier", "multiply", "value"])
                        _, ov = pick_key(entry, ["offset", "add"])
                        if src_u and dst_u and fv is not None:
                            try:
                                Decimal(str(fv))
                                Decimal(str(ov if ov is not None else "0"))
                                declared_unit_rules.append({"field": field_name, "source": src_u, "target": dst_u,
                                                            "factor": str(fv), "offset": str(ov if ov is not None else "0"),
                                                            "path": path + "." + str(key)})
                            except Exception:
                                pass
                if nk in ("missingcodes", "sentinels", "sentinelvalues", "missingvalues"):
                    # Treat as global only when this dict is not itself a field spec.
                    parent_keys = {norm_key(k) for k in node.keys()}
                    field_keys = {"name", "field", "column", "metric", "type", "dtype", "unit", "units", "range", "min", "max", "qc", "targetunit", "canonicalunit", "validmin", "validmax", "description"}
                    if not (parent_keys & field_keys):
                        store.global_rules.setdefault("missing_codes", [])
                        store.global_rules["missing_codes"] += [str(x) for x in as_list(val)]
                if nk == "missing" and isinstance(val, dict):
                    group_class = {
                        "truezero": "true_zero", "truerzero": "true_zero", "zeros": "true_zero",
                        "notdetected": "not_detected", "nondetect": "not_detected", "detectionlimit": "not_detected",
                        "notmeasured": "not_measured", "notmeasuredtokens": "not_measured",
                        "belowlodorloq": "left_censored", "belowlod": "left_censored",
                        "belowloq": "left_censored", "belowdetection": "left_censored", "belowdetectionlimit": "left_censored",
                        "censored": "left_censored", "lessthan": "left_censored",
                        "entrymissing": "missing_token", "missingtoken": "missing_token",
                        "missingentry": "missing_token", "missingvalue": "missing_token",
                        "missing": "missing_token", "missingcodes": "missing_token", "blanks": "missing_token",
                        "invalidorunparseable": "invalid_token", "invalid": "invalid_token",
                        "unparseable": "invalid_token", "invalidtokens": "invalid_token",
                    }
                    for gk, tokens in val.items():
                        cls = group_class.get(norm_key(gk))
                        if not cls:
                            continue
                        store.global_rules.setdefault("explicit_missing_groups", {})
                        store.global_rules["explicit_missing_groups"][cls] = list(dict.fromkeys(
                            [str(x) for x in as_list(tokens)]))
                if nk in ("lod", "detectionlimit", "global_lod", "limitofdetection", "reportinglimit") and isinstance(val, (str, int, float)):
                    ms = re.match(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(.*)$", str(val))
                    if ms:
                        try:
                            store.global_rules["global_lod"] = {"value": ms.group(1), "unit": ms.group(2).strip()}
                        except Exception:
                            pass
            # Container lists/maps of specs.
            for key, val in list(node.items()):
                nk = norm_key(key)
                if nk in {norm_key(x) for x in list_container_names}:
                    if isinstance(val, list):
                        for entry in val:
                            if isinstance(entry, dict):
                                store.add(entry, path + "." + str(key), None)
                            elif isinstance(entry, str):
                                # A simple field-name list is useful but not a full spec.
                                store.add({"name": entry}, path + "." + str(key))
                    elif isinstance(val, dict):
                        for subk, subv in val.items():
                            if isinstance(subv, dict):
                                # Could be a nested container (e.g. fields -> groups).
                                if _looks_spec_dict(subv) or any(norm_key(k) in SPEC_HINT_KEYS for k in subv.keys()):
                                    store.add(subv, path + "." + str(key) + "." + str(subk), str(subk))
                                else:
                                    # Maybe nested fields inside group.
                                    for sub2, subv2 in subv.items():
                                        if isinstance(subv2, dict) and _looks_spec_dict(subv2):
                                            store.add(subv2, path + "." + str(key) + "." + str(subk) + "." + str(sub2), str(sub2))
                            elif isinstance(subv, str):
                                store.add({"name": subk}, path + "." + str(key) + "." + str(subk), None)
            # A dict directly mapping field names to spec dicts (not a single spec itself).
            if not _looks_spec_dict(node):
                subdict_items = [(k, v) for k, v in node.items() if isinstance(v, dict) and _looks_spec_dict(v) and not _is_spec_container_dict(v)]
                if subdict_items:
                    for subk, subv in subdict_items:
                        store.add(subv, path + "." + str(subk), str(subk))
            elif any(norm_key(k) in {"name", "field", "column", "metric"} for k in node.keys()) and not any(norm_key(k) in {"fields", "variables", "metrics", "columns"} for k in node.keys()):
                # A standalone field/metric spec: avoid treating the root case as one.
                if path != "$" and not any(norm_key(k) in {"outputcontract", "primarykey"} for k in node.keys() if isinstance(node.get(k), dict)):
                    store.add(node, path, None)
    # Build explicit missing-token classification map declared by a dictionary.
    for rule in declared_unit_rules:
        targets: List[Dict[str, Any]] = []
        fname = rule.get("field")
        if fname:
            sp = store.lookup(str(fname))
            if sp is not None:
                targets = [sp]
            else:
                nk = norm_key(str(fname))
                targets = [s for k, s in store.specs.items() if k == nk or any(norm_key(a) == nk for a in s.get("aliases", []))]
        else:
            target_norm = converter.identify(rule.get("target", ""))[0].casefold()
            targets = [s for s in store.specs.values() if s.get("target_unit") and converter.identify(s.get("target_unit"))[0].casefold() == target_norm]
        for sp in targets:
            if not sp.get("target_unit"):
                sp["target_unit"] = rule["target"]
            maps = sp.setdefault("custom_unit_maps", [])
            item = {"source": rule["source"], "target": rule["target"], "factor": rule["factor"], "offset": rule.get("offset", "0"),
                    "source_path": rule.get("path")}
            if not any(converter.identify(x.get("source", ""))[0].casefold() == converter.identify(item["source"])[0].casefold()
                       and x.get("factor") == item["factor"] for x in maps):
                maps.append(item)
        if not targets:
            store.global_rules.setdefault("declared_unit_rules", []).append(rule)
    explicit_map: Dict[str, str] = {}
    for cls, tokens in store.global_rules.get("explicit_missing_groups", {}).items():
        if cls == "true_zero":
            continue
        for tok in tokens:
            if norm_space(tok) == "":
                continue
            explicit_map[norm_space(tok).casefold()] = cls
            explicit_map["raw:" + str(tok)] = cls
            nk = norm_key(tok)
            if nk:
                explicit_map[nk] = cls
    policy["_explicit_missing_map"] = explicit_map
    # Apply a dictionary-level LOD to numeric fields when those fields do not declare their own.
    gl = store.global_rules.get("global_lod")
    if isinstance(gl, dict):
        try:
            lod_val = Decimal(str(gl.get("value")))
            lod_unit = str(gl.get("unit") or "").strip()
            for sp in store.specs.values():
                if (sp.get("type") == "numeric" or sp.get("target_unit")) and "lod" not in sp:
                    tu = sp.get("target_unit")
                    if not lod_unit or not tu or converter.identify(lod_unit)[0] == converter.identify(tu)[0]:
                        sp["lod"] = lod_val
        except Exception:
            pass
    # Natural-language workorder fallbacks. Structured rules always retain precedence;
    # these patterns only fill gaps that no explicit dictionary/rule key provided.
    texts: List[str] = []
    for doc in materials.get("documents", []):
        if isinstance(doc.get("text"), str) and doc.get("kind") in ("workorder", "rules", "task_summary", "document", "text"):
            texts.append(doc["text"])
    combined_text = "\n".join(texts)
    if re.search(r"无法解析[^。\n]{0,16}(?:保留原值|保留原始|保留)", combined_text) or re.search(r"(?i)(?:unparseable|unparsed|unable to parse)[^\n.]{0,50}(?:retain|keep)\s+(?:the\s+)?(?:original|raw)", combined_text):
        policy["_retain_unparseable_raw"] = True
    if not store.primary_key_declarations:
        patterns = [
            r"(?i)(?:primary\s+key|unique\s+key|deduplicat(?:e|ion)\s+(?:on|by)|group(?:ed)?\s+by|composite\s+key)\s*(?:is|are|:|=)?\s*[\(\[]?([A-Za-z0-9_\- ,/]+)",
            r"(?:主键|去重键|复合键|分组字段|分组依据)(?:为|是|：|:)?\s*[\(（]?([A-Za-z0-9_\-,，、 /]+)",
        ]
        for pat in patterns:
            for m in re.finditer(pat, combined_text):
                cand = m.group(1)
                names = [x for x in re.findall(r"[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]*", cand) if norm_key(x) not in ("and", "by", "with", "the")]
                if names:
                    # Trim at first sentence/instruction keyword.
                    cleaned_names = []
                    for n in names:
                        if n.casefold() in ("compare", "keep", "retain"):
                            break
                        cleaned_names.append(n)
                    if cleaned_names and not any(set(map(norm_key, d.get("value", []))) == set(map(norm_key, cleaned_names[:8])) for d in store.primary_key_declarations):
                        store.primary_key_declarations.append({"value": cleaned_names[:8], "path": "workorder:text"})
    explicit_keep = any(k in store.global_rules for k in ("keeppolicy", "dedupepolicy", "duplicatepolicy", "tiebreaker", "retainpriority"))
    if not explicit_keep:
        low = combined_text.casefold()
        if re.search(r"keep\s+(?:the\s+)?first|first\s+(?:variant|row|record)|earliest", low) or "保留首条" in low or "保留第一条" in low:
            store.global_rules["keep_policy"] = "first"
        elif re.search(r"keep\s+(?:the\s+)?last|last\s+(?:variant|row|record)|latest", low) or "保留末条" in low or "保留最后一条" in low:
            store.global_rules["keep_policy"] = "last"
    if not any(k in store.global_rules for k in ("conflictpolicy", "onconflict")):
        low = combined_text.casefold()
        if re.search(r"quarantine\s+conflict|hold\s+conflict|isolate\s+conflict", low) or "隔离冲突" in low:
            store.global_rules["conflict_policy"] = "quarantine"
    if store.global_rules.get("outlier_action"):
        policy["default_outlier_action"] = store.global_rules["outlier_action"]
    else:
        low = combined_text.casefold()
        # Only unambiguous positive instructions change the conservative default (flag).
        if re.search(r"(?:remove|drop|delete)\s+(?:the\s+)?(?:out-of-range|outlier)\s+rows?|剔除越界行", low):
            policy["default_outlier_action"] = "drop_row"
        elif re.search(r"(?:cap|clamp|winsorize)\s+(?:outliers?|out-of-range values?)", low) and not re.search(r"(?:do\s+not|never|no)\s+(?:cap|clamp|winsorize)", low):
            policy["default_outlier_action"] = "cap"
        elif re.search(r"(?:set|mask)\s+(?:outliers?|out-of-range values?)\s+(?:to\s+)?(?:null|missing)|异常值置空", low):
            policy["default_outlier_action"] = "exclude_value"
    # Explicit prose unit-scaling rules (only when a numeric factor and target unit are stated).
    text_factors: List[Dict[str, Any]] = []
    unit_atom = r"(?:[µμu]?g\s*/\s*[Ll]|ppb|ppm|ppt|mg\s*/\s*[Ll]|[µμu]?g\s*/\s*mL|mg\s*/\s*dL)"
    m_target = re.search(r"(?i)\buse\s+(" + unit_atom + r")\s+for\b", combined_text)
    default_target = m_target.group(1).replace(" ", "") if m_target else None
    for m in re.finditer(r"(?i)(" + unit_atom + r"(?:\s*(?:and|、|和)\s*" + unit_atom + r")*)\s+(?:scale|convert)[^\n.;]{0,30}?\bby\s+([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?\d+)?)(?:\s+(?:in|to|toward)\s+(" + unit_atom + r"))?", combined_text):
        srcs = re.findall(unit_atom, m.group(1), flags=re.I)
        fac = m.group(2)
        tgt = (m.group(3) or default_target or "").replace(" ", "")
        for su in srcs:
            text_factors.append({"source": su.replace(" ", ""), "target": tgt, "factor": fac, "offset": "0", "source_path": "workorder:text"})
    for m in re.finditer(r"(?i)(?:convert|multiply|scale)?\s*(" + unit_atom + r")\s+(?:to|into|→)\s+(" + unit_atom + r")\s*(?:by|with|using|factor)?\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?\d+)?)", combined_text):
        text_factors.append({"source": m.group(1).replace(" ", ""), "target": m.group(2).replace(" ", ""), "factor": m.group(3), "offset": "0", "source_path": "workorder:text"})
    if text_factors:
        store.global_rules["text_unit_factors"] = text_factors
        for sp in store.specs.values():
            if not (sp.get("type") == "numeric" or sp.get("target_unit")):
                continue
            tu = sp.get("target_unit")
            if not tu:
                continue
            dst_key = converter.identify(tu)[0].casefold()
            for tf in text_factors:
                if tf.get("target") and converter.identify(tf["target"])[0].casefold() == dst_key:
                    if converter.identify(tf["source"])[0].casefold() == dst_key:
                        continue
                    maps = sp.setdefault("custom_unit_maps", [])
                    item = {"source": tf["source"], "target": tu, "factor": tf["factor"], "offset": tf.get("offset", "0"),
                            "source_path": tf.get("source_path")}
                    if not any(converter.identify(x.get("source", ""))[0].casefold() == converter.identify(item["source"])[0].casefold() and x.get("factor") == item["factor"] for x in maps):
                        maps.append(item)
    return store


# ---------------------------------------------------------------------------
# Delimited/matrix parsing
# ---------------------------------------------------------------------------

def _detect_delimiter(text: str, declared: Optional[str] = None, suffix: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    if declared in (",", ";", "\t", "|"):
        return declared, {"declared": True}
    if suffix == ".tsv":
        return "\t", {"suffix": ".tsv"}
    # Markdown pipe table.
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if len(lines) >= 2 and lines[0].count("|") >= 1 and re.match(r"^\s*\|?\s*:?-{2,}", lines[1]):
        return "|", {"markdown": True}
    best = (None, -1.0, 0, 0)
    for delim in ("\t", ";", ",", "|"):
        try:
            rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        except Exception:
            continue
        rows = [r for r in rows if any(str(c).strip() for c in r)]
        if not rows:
            continue
        widths = [len(r) for r in rows]
        mode, freq = Counter(widths).most_common(1)[0]
        if mode < 2:
            continue
        consistency = freq / len(widths)
        coverage = sum(widths) / max(len(widths) * mode, 1)
        score = consistency * 0.7 + min(coverage, 1.0) * 0.25 + (0.02 if delim == "\t" else 0)
        if score > best[1] or (score == best[1] and mode > best[2]):
            best = (delim, score, mode, freq)
    if best[0] is None:
        return ",", {"fallback": True, "score": 0}
    return best[0], {"score": round(best[1], 6), "mode_width": best[2], "mode_frequency": best[3]}


def parse_raw_table(asset: Dict[str, Any]) -> Dict[str, Any]:
    """Parse one table asset into a normalized raw-table object (no value edits)."""
    name = asset["name"]
    notes: List[Dict[str, Any]] = []
    meta = asset.get("meta") or {}
    if asset.get("raw_text") is not None:
        text, notes = normalize_table_text(asset["raw_text"], asset.get("declared_encoding"))
        suffix = Path(str(meta.get("filename") or meta.get("name") or "")).suffix.casefold()
        delim, det = _detect_delimiter(text, asset.get("declared_delimiter"), suffix)
        lines = text.split("\n")
        cleaned_lines: List[str] = []
        skipped_blank = 0
        skipped_comments = 0
        for ln in lines:
            if not ln.strip():
                skipped_blank += 1
                continue
            if delim != "|" and ln.lstrip().startswith("#"):
                skipped_comments += 1
                continue
            cleaned_lines.append(ln)
        if delim == "|" and len(cleaned_lines) >= 2 and re.match(r"^\s*\|?\s*:?-{2,}", cleaned_lines[1]):
            cleaned_lines.pop(1)
        reader = csv.reader(io.StringIO("\n".join(cleaned_lines)), delimiter=delim)
        parsed_all = [list(r) for r in reader]
        parsed_all = [r for r in parsed_all if any(str(c).strip() for c in r)]
        if parsed_all and delim == "|":
            # Strip markdown outer pipes.
            parsed_all = [[c.strip() for c in (r[1:] if r and not str(r[0]).strip() else r)] for r in parsed_all]
            parsed_all = [r[:-1] if r and not str(r[-1]).strip() else r for r in parsed_all]
        if parsed_all:
            preamble_rows: List[List[str]] = []
            widths = [len(r) for r in parsed_all]
            mode_width, mode_frequency = Counter(widths).most_common(1)[0]
            if len(parsed_all) >= 3 and len(parsed_all[0]) < mode_width and mode_width >= 2:
                header_idx = next((i for i, rr in enumerate(parsed_all) if len(rr) == mode_width), 0)
                if header_idx > 0:
                    preamble_rows = parsed_all[:header_idx]
                    parsed_all = parsed_all[header_idx:]
            headers = [repair_mojibake(c).strip() for c in parsed_all[0]]
            width = len(headers)
            while width > 0 and headers[width - 1] == "" and all(len(r) < width or not str(r[width - 1]).strip() for r in parsed_all[1:]):
                width -= 1
            headers = headers[:width]
            headers = [h if h else f"column_{i+1}" for i, h in enumerate(headers)]
            # Deduplicate headers deterministically.
            seen: Dict[str, int] = {}
            fixed_headers: List[str] = []
            for h in headers:
                if h in seen:
                    seen[h] += 1
                    fixed_headers.append(f"{h}__{seen[h]}")
                else:
                    seen[h] = 1
                    fixed_headers.append(h)
            headers = fixed_headers
            raw_rows: List[Dict[str, Any]] = []
            shape_errors = []
            grouping_repairs: List[Dict[str, Any]] = []
            footer_lines: List[Dict[str, Any]] = []
            repeated_headers = 0
            header_norm = [norm_space(h).casefold() for h in headers]
            for i, r in enumerate(parsed_all[1:], start=1):
                if width >= 2 and len(r) <= 1 and str(r[0]).strip():
                    single_text = str(r[0]).strip()
                    looks_footer = bool(re.match(r"(?i)^(?:note|notes|source|sources|footnote|注|备注|说明|数据来源|来源|[*†‡])", single_text)) or (not re.search(r"\d", single_text) and len(single_text) >= 18)
                    if looks_footer:
                        footer_lines.append({"body_record": i, "text": single_text[:240]})
                        continue
                if len(r) == width and [norm_space(c).casefold() for c in r] == header_norm:
                    repeated_headers += 1
                    continue
                # Storage fault: thousands separators emitted unquoted split one numeric
                # cell into several CSV fields. Rejoin only the unambiguous pattern
                # integer(1-3 digits) + "," + group starting with exactly three digits.
                while len(r) > width and width >= 1:
                    joined_at = None
                    for j in range(len(r) - 1):
                        left = str(r[j])
                        right = str(r[j + 1])
                        if re.fullmatch(r"[+-]?\d{1,3}", left) and re.match(r"^\d{3}(?:\.\d+)?(?:[eE][+-]?\d+)?$", right):
                            grouping_repairs.append({"source_row": i, "joined_fields": [j, j + 1], "raw_fragments": [left, right]})
                            r = r[:j] + [left + "," + right] + r[j + 2:]
                            joined_at = j
                            break
                    if joined_at is None:
                        break
                if len(r) != width:
                    if len(r) < width:
                        r = r + [""] * (width - len(r))
                    elif len(r) > width:
                        # Keep excess as an explicit audit note; do not silently discard non-empty values.
                        extra = r[width:]
                        shape_errors.append({"source_row": i, "issue": "extra_fields", "count": len(extra), "values": extra})
                        r = r[:width]
                    else:
                        shape_errors.append({"source_row": i, "issue": "ragged_row"})
                raw_rows.append({headers[j]: r[j] for j in range(width)})
            for k, v in det.items():
                notes.append({"action": "delimiter_detected", "delimiter": delim, k: v})
            if skipped_blank:
                notes.append({"action": "blank_lines_skipped", "count": skipped_blank})
            if skipped_comments:
                notes.append({"action": "comment_lines_skipped", "count": skipped_comments})
            if preamble_rows:
                notes.append({"action": "preamble_rows_skipped", "count": len(preamble_rows), "rows": preamble_rows[:10]})
            if footer_lines:
                notes.append({"action": "footnote_lines_skipped", "count": len(footer_lines), "examples": footer_lines[:10]})
            if repeated_headers:
                notes.append({"action": "repeated_header_rows_skipped", "count": repeated_headers})
            if shape_errors:
                notes.append({"action": "ragged_rows_preserved_as_issues", "count": len(shape_errors), "examples": shape_errors[:20]})
            if grouping_repairs:
                notes.append({"action": "unquoted_thousands_grouping_repaired", "count": len(grouping_repairs), "examples": grouping_repairs[:20]})
            return {
                "name": name, "path": asset.get("path"), "raw_text": asset.get("raw_text"),
                "raw_text_normalized": text, "raw_sha256": sha256_text(text),
                "delimiter": delim, "headers_raw": headers, "rows_raw": raw_rows,
                "notes": notes, "shape_errors": shape_errors, "kind": "delimited",
            }
        return {"name": name, "path": asset.get("path"), "raw_text": asset.get("raw_text"),
                "raw_text_normalized": text, "raw_sha256": sha256_text(text), "delimiter": delim,
                "headers_raw": [], "rows_raw": [], "notes": notes + [{"action": "empty_or_header_only"}],
                "shape_errors": [], "kind": "delimited"}
    # Structured rows/matrix already normalized by discovery.
    headers = [repair_mojibake(h).strip() for h in asset.get("headers_raw", [])]
    rows = asset.get("rows_raw", [])
    if rows and not headers and isinstance(rows[0], dict):
        headers = list(rows[0].keys())
    # Make headers unique and consistent.
    seen_h: Dict[str, int] = {}
    fh: List[str] = []
    for h in headers:
        h = h or "column"
        if h in seen_h:
            seen_h[h] += 1
            fh.append(f"{h}__{seen_h[h]}")
        else:
            seen_h[h] = 1
            fh.append(h)
    headers = fh
    out_rows: List[Dict[str, Any]] = []
    for r in rows:
        if isinstance(r, dict):
            # Match structural keys, tolerating repaired header differences.
            remap = {str(k): repair_mojibake(k).strip() for k in r.keys()}
            rev = {v: k for k, v in remap.items()}
            out_rows.append({h: r.get(rev.get(h, h)) for h in headers})
        else:
            rr = list(r) + [None] * max(0, len(headers) - len(r))
            out_rows.append({headers[i]: rr[i] for i in range(len(headers))})
    return {
        "name": name, "path": asset.get("path"), "raw_text": asset.get("raw_text"),
        "raw_text_normalized": None, "raw_sha256": sha256_text(json.dumps(out_rows, ensure_ascii=False, sort_keys=True, default=str)),
        "delimiter": None, "headers_raw": headers, "rows_raw": out_rows, "notes": notes,
        "shape_errors": [], "kind": "structured",
    }


def split_header_unit(header: str, converter: UnitConverter) -> Tuple[str, Optional[str]]:
    """Return base header and an embedded unit when explicitly parenthesized/bracketed."""
    h = repair_mojibake(header).strip()
    m = re.match(r"^(.*?)\s*(?:\(([^()]{1,40})\)|\[([^\[\]]{1,40})\])$", h)
    if m:
        base = m.group(1).strip()
        unit_txt = (m.group(2) or m.group(3) or "").strip()
        # Only accept if it looks like a unit, not a footnote such as "(n=3)".
        if unit_txt and "=" not in unit_txt and not re.match(r"^\d+$", unit_txt):
            label, info = converter.identify(unit_txt)
            # Only recognized unit symbols/aliases qualify. Arbitrary parentheticals
            # such as "(lab)", "(mean)" or "(daily)" are header descriptors, not units.
            if info is not None:
                return base, unit_txt
    # Trailing slash forms such as "Concentration, mg/L" or "Lead / µg/mL".
    m = re.match(r"^(.*?)[,:]\s*([A-Za-zµμ°℃℉%‰][A-Za-zµμ°℃℉%‰/·.^0-9* -]{0,24})$", h)
    if m:
        label, info = converter.identify(m.group(2))
        if info is not None:
            return m.group(1).strip(), m.group(2).strip()
    return h, None


def safe_filename(name: str) -> str:
    return sanitize_name(name, "table")


def stable_relpath(*parts: str) -> str:
    return "/".join(p.replace("\\", "/") for p in parts)
