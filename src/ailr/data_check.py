"""Gaps and out-of-option values in reviewers' extractions, for the submit reminder and the Summary data check."""

import json
from dataclasses import dataclass
from typing import Any

from ailr.core.crosscheck import QUOTE_NOT_FOUND, VALUE_NOT_IN_QUOTE
from ailr.extraction import FieldSpec

REQUIRED_EMPTY = "required_empty"
AI_VALUE_LEFT_EMPTY = "ai_value_left_empty"
AI_VALUE_UNREADABLE = "ai_value_unreadable"
NOT_AN_OPTION = "not_an_option"

ISSUE_LABELS = {
    REQUIRED_EMPTY: "required, left empty",
    AI_VALUE_LEFT_EMPTY: "AI had a value, left empty",
    AI_VALUE_UNREADABLE: "AI value unreadable, left empty",
    NOT_AN_OPTION: "not one of the options",
    QUOTE_NOT_FOUND: "quote not found in the paper",
    VALUE_NOT_IN_QUOTE: "value not in its quote",
}
# Gaps a reviewer can confirm at submit time: the paper may simply not report the field.
CONFIRMABLE = (REQUIRED_EMPTY, AI_VALUE_LEFT_EMPTY, AI_VALUE_UNREADABLE)


@dataclass
class Gap:
    field: str  # dotted for an object's sub-field
    code: str
    value: Any = None  # the AI's value for a gap, the offending value otherwise


def unwrap(cell: Any) -> Any:
    return cell.get("value") if isinstance(cell, dict) and "value" in cell else cell


def is_empty(value: Any) -> bool:
    if isinstance(value, dict) and "value" in value:
        return is_empty(value["value"])
    if isinstance(value, dict):
        return all(is_empty(v) for v in value.values())
    if isinstance(value, list):
        return all(is_empty(v) for v in value)
    if isinstance(value, str):
        return not value.strip()
    return value is None


def ai_data_from_rows(rows: Any) -> dict[str, Any]:
    """Extraction rows -> the {field: cell} shape the form reads. Every value except an object is
    wrapped as {value, quote, confidence}, lists of objects included, so the form can show the
    row's source_quote; an object stays raw because its quotes sit at its leaves."""
    out: dict[str, Any] = {}
    for r in rows or []:
        if str(r.get("field_name") or "").startswith("_"):
            continue
        v = r["value"]
        out[r["field_name"]] = v if isinstance(v, dict) else {"value": v, "quote": r.get("source_quote"), "confidence": r.get("confidence")}
    return out


def fits_field(field: FieldSpec, value: Any) -> bool:
    if field.type == "object":
        return isinstance(value, dict)
    if not isinstance(value, list):
        return False
    return field.item_type != "object" or all(isinstance(item, dict) for item in value)


def structure_from_text(field: FieldSpec, value: Any) -> Any:
    """JSON text back to the structure the field holds, or None when it is not that structure."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    # A bare string for a list of strings is one item, as an in-app run reads it.
    if field.type == "list" and field.item_type != "object" and not text.startswith("["):
        return [text]
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if fits_field(field, parsed) else None


def readable_ai_data(fields: list[FieldSpec], ai_data: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """AI values of object and list fields in the shape the form reads. Ones stored as JSON text (old
    runs, imports) are parsed back; ones that cannot be read are blanked and returned as raw text, so
    the form can say so rather than show an empty table."""
    if not ai_data:
        return ai_data, {}
    out = dict(ai_data)
    unreadable: dict[str, str] = {}
    for f in fields:
        if f.type not in ("object", "list") or f.name not in out:
            continue
        cell = out[f.name]
        value = unwrap(cell)
        if value is None or (isinstance(value, str) and not value.strip()):
            parsed = None
        elif fits_field(f, value):
            parsed = value
        else:
            parsed = structure_from_text(f, value)
            if parsed is None:
                unreadable[f.name] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        # An object's quotes sit at its leaves, so it is held raw; the other shapes keep their wrapper.
        if f.type == "object":
            out[f.name] = parsed
        elif isinstance(cell, dict) and "value" in cell:
            out[f.name] = {**cell, "value": parsed}
        else:
            out[f.name] = parsed
    return out, unreadable


def _leaf_gap(name: str, required: bool, human: Any, ai: Any, compare_ai: bool) -> list[Gap]:
    if not is_empty(human):
        return []
    ai = unwrap(ai)
    if required:
        return [Gap(name, REQUIRED_EMPTY, None if is_empty(ai) else ai)]
    if compare_ai and not is_empty(ai):
        return [Gap(name, AI_VALUE_LEFT_EMPTY, ai)]
    return []


def field_gaps(fields: list[FieldSpec], record: dict[str, Any], ai_data: dict[str, Any] | None = None,
               unreadable: dict[str, str] | None = None, *, compare_ai: bool = True) -> list[Gap]:
    """Fields a reviewer's record leaves empty although they are required or the AI had a value.
    `record` is {field: value} in the stored shape; fields the reviewer does not verify are skipped."""
    ai_data = ai_data or {}
    unreadable = unreadable or {}
    out: list[Gap] = []
    for f in fields:
        if not f.verify:
            continue
        human = record.get(f.name)
        if compare_ai and f.name in unreadable and is_empty(human):
            out.append(Gap(f.name, AI_VALUE_UNREADABLE, unreadable[f.name]))
            continue
        if f.type == "object":
            if f.required and is_empty(human):
                out.append(Gap(f.name, REQUIRED_EMPTY))
                continue
            subs = human if isinstance(human, dict) else {}
            ai_obj = unwrap(ai_data.get(f.name))
            ai_obj = ai_obj if isinstance(ai_obj, dict) else {}
            for sub in f.fields or []:
                out += _leaf_gap(f"{f.name}.{sub.name}", sub.required, subs.get(sub.name), ai_obj.get(sub.name), compare_ai)
            continue
        out += _leaf_gap(f.name, f.required, human, ai_data.get(f.name), compare_ai)
    return out


def _bad_options(field: FieldSpec, value: Any) -> list[str]:
    if not field.enum or is_empty(value):
        return []
    allowed = {str(o).strip().lower() for o in field.enum}
    given = value if isinstance(value, list) else [value]
    return [str(v) for v in given if not is_empty(v) and str(v).strip().lower() not in allowed]


def option_issues(fields: list[FieldSpec], record: dict[str, Any]) -> list[Gap]:
    """Values outside a field's options, an object's sub-fields included."""
    out: list[Gap] = []
    for f in fields:
        value = record.get(f.name)
        if f.type == "object":
            subs = value if isinstance(value, dict) else {}
            for sub in f.fields or []:
                bad = _bad_options(sub, unwrap(subs.get(sub.name)))
                if bad:
                    out.append(Gap(f"{f.name}.{sub.name}", NOT_AN_OPTION, ", ".join(bad)))
            continue
        bad = _bad_options(f, unwrap(value))
        if bad:
            out.append(Gap(f.name, NOT_AN_OPTION, ", ".join(bad)))
    return out


def confirmed_from_marker(value: Any) -> set[str]:
    """Fields a reviewer confirmed empty when submitting, as stored on their '_submitted' marker."""
    if isinstance(value, dict):
        return {str(x) for x in value.get("confirmed_empty") or []}
    return set()


def project_issues(db: Any, project_id: int, fields: list[FieldSpec]) -> list[dict]:
    """Every issue in the submitted extractions of a project, one dict per (paper, reviewer, field)."""
    sources = {s.id: s for s in db.list_sources(project_id=project_id)}
    human = db.list_project_extractions(project_id, "human")
    ai = db.list_project_extractions(project_id, "ai")
    live_row: dict[tuple[int, str, str], int] = {}
    out: list[dict] = []
    for sid, rows in human.items():
        if sid not in sources:
            continue
        by_reviewer: dict[str, list[dict]] = {}
        for r in rows:
            by_reviewer.setdefault(r.get("extractor_id") or "", []).append(r)
        ai_data, unreadable = readable_ai_data(fields, ai_data_from_rows(ai.get(sid)))
        for rid, rrows in by_reviewer.items():
            markers = [r for r in rrows if r["field_name"] == "_submitted"]
            if not markers:
                continue  # a draft is not data yet
            confirmed = confirmed_from_marker(markers[-1]["value"])
            record: dict[str, Any] = {}
            for r in rrows:  # ordered by id, so the latest row per field wins
                if not r["field_name"].startswith("_"):
                    record[r["field_name"]] = r["value"]
                    live_row[(sid, rid, r["field_name"])] = r["id"]
            gaps = field_gaps(fields, record, ai_data, unreadable) + option_issues(fields, record)
            for g in gaps:
                out.append(_issue_row(sources[sid], rid, g.field, g.code, g.value,
                                      confirmed=g.code in CONFIRMABLE and g.field in confirmed))
    for f in db.human_quote_findings(project_id):
        sid, rid = f["source_id"], f["target_id"]
        if sid in sources and live_row.get((sid, rid, f["field_name"])) == f["target_row_id"]:
            out.append(_issue_row(sources[sid], rid, f["field_name"], f["issue_code"], f.get("reason")))
    return out


def show_value(value: Any) -> str:
    """A value as a reviewer reads it: list items joined, a group by its row count."""
    if value is None:
        return ""
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        return f"{len(value)} row(s)"
    if isinstance(value, list):
        return "; ".join(str(unwrap(v)) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _issue_row(src: Any, reviewer: str, field: str, code: str, value: Any, *, confirmed: bool = False) -> dict:
    shown = show_value(value)
    return {
        "source_id": src.id,
        "paper": f"#{src.id} {(src.title or '')[:80]}",
        "reviewer": reviewer,
        "field": field,
        "issue": ISSUE_LABELS.get(code, code),
        "code": code,
        "detail": shown[:300],
        "confirmed": confirmed,
    }
