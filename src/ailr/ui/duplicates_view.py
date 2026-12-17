"""Duplicates tab: ingest-dropped duplicates (audit trail) + manually-flagged sources, both as tables."""

import json
from typing import Any

import dash_ag_grid as dag
import dash_bootstrap_components as dbc
from dash import Input, Output, State, html, no_update

from ailr.core.source import source_from_record
from ailr.exceptions import DuplicateError
from ailr.ui._common import format_authors
from ailr.ui._project import get_project

_INGEST_COLS = [
    {"field": "id", "headerName": "ID", "width": 80},
    {"field": "title", "headerName": "Title", "flex": 3, "tooltipField": "title"},
    {"field": "authors", "headerName": "Authors", "flex": 2, "tooltipField": "authors"},
    {"field": "doi", "headerName": "DOI", "flex": 1, "cellRenderer": "markdown"},
    {"field": "reason", "headerName": "Detected by", "width": 160},
    {"field": "matched_source_id", "headerName": "Matched source", "width": 140},
    {"field": "detected_at", "headerName": "Detected at", "width": 180},
]

_MANUAL_COLS = [
    {"field": "id", "headerName": "ID", "width": 90},
    {"field": "title", "headerName": "Title", "flex": 3, "tooltipField": "title"},
    {"field": "authors", "headerName": "Authors", "flex": 2, "tooltipField": "authors"},
    {"field": "doi", "headerName": "DOI", "flex": 1, "cellRenderer": "markdown"},
    {"field": "year", "headerName": "Year", "width": 100},
]


def _doi_link(doi: object) -> str:
    return f"[{doi}](https://doi.org/{doi})" if doi else ""


def _manual_rows() -> list[dict]:
    project = get_project()
    rows = project.db.list_manual_duplicates(project.project_id)
    for r in rows:
        r["authors"] = format_authors(r.get("authors"))
        r["doi"] = _doi_link(r.get("doi"))
    return rows


def _ingest_rows() -> list[dict]:
    project = get_project()
    rows = project.db.list_duplicates(project.project_id)
    for r in rows:
        r["authors"] = format_authors(r.get("authors"))
        r["doi"] = _doi_link(r.get("doi"))
    return rows


def layout() -> Any:
    ingest_rows = _ingest_rows()

    return html.Div(
        [
            html.H4("Duplicates"),
            html.H6("Manually flagged", className="mt-2"),
            html.P(
                "Flagged via the 'Duplicate' button on a screening/full-text card. "
                "Select rows and Restore to bring them back.",
                className="text-muted small",
            ),
            dbc.Button("Restore selected", id="dup-restore", color="secondary", outline=True, size="sm", className="mb-2"),
            html.Div(id="dup-restore-feedback", className="small mb-2"),
            dag.AgGrid(
                id="dup-manual-grid",
                rowData=_manual_rows(),
                columnDefs=_MANUAL_COLS,
                defaultColDef={"sortable": True, "filter": True, "resizable": True},
                dashGridOptions={"rowSelection": {"mode": "multiRow", "checkboxes": True, "headerCheckbox": True, "enableClickSelection": False}, "domLayout": "autoHeight", "enableCellTextSelection": True},
                columnSize="sizeToFit",
            ),
            html.Hr(className="my-3"),
            html.H6("Removed at import"),
            html.P(
                f"{len(ingest_rows)} record(s) dropped during ingest (same DOI or identical title; never imported as sources). "
                "Select rows and Restore to bring a wrongly-dropped record back as a source.",
                className="text-muted small",
            ),
            dbc.Button("Restore selected", id="dup-ingest-restore", color="secondary", outline=True, size="sm", className="mb-2"),
            html.Div(id="dup-ingest-feedback", className="small mb-2"),
            dag.AgGrid(
                id="dup-ingest-grid",
                rowData=ingest_rows,
                columnDefs=_INGEST_COLS,
                defaultColDef={"sortable": True, "filter": True, "resizable": True},
                dashGridOptions={"rowSelection": {"mode": "multiRow", "checkboxes": True, "headerCheckbox": True, "enableClickSelection": False}, "pagination": True, "paginationPageSize": 25, "paginationPageSizeSelector": [25, 50, 100], "enableCellTextSelection": True},
                style={"height": "45vh"},
            ),
        ]
    )


def register_callbacks(app: Any) -> None:
    @app.callback(
        Output("dup-manual-grid", "rowData"),
        Output("dup-restore-feedback", "children"),
        Input("dup-restore", "n_clicks"),
        State("dup-manual-grid", "selectedRows"),
        prevent_initial_call=True,
    )
    def _restore(_clicks, selected):
        if not selected:
            return no_update, dbc.Alert("Select one or more rows first.", color="warning", className="mb-0 py-1")
        db = get_project().db
        n = 0
        for row in selected:
            sid = row.get("id")
            if sid is not None:
                db.mark_source_duplicate(int(sid), False)
                n += 1
        return _manual_rows(), dbc.Alert(f"Restored {n} source(s).", color="success", className="mb-0 py-1")

    @app.callback(
        Output("dup-ingest-grid", "rowData"),
        Output("dup-ingest-feedback", "children"),
        Input("dup-ingest-restore", "n_clicks"),
        State("dup-ingest-grid", "selectedRows"),
        prevent_initial_call=True,
    )
    def _restore_ingest(_clicks, selected):
        if not selected:
            return no_update, dbc.Alert("Select one or more rows first.", color="warning", className="mb-0 py-1")
        project = get_project()
        db = project.db
        restored = already = skipped = errors = 0
        for row in selected:
            rec = db.get_duplicate_record(row["id"]) if row.get("id") is not None else None
            if not rec:
                skipped += 1  # older row dropped before full-record storage existed
                continue
            try:
                src = source_from_record(json.loads(rec))
                src.project_id = project.project_id
                # Half a restore would count the paper twice in PRISMA: as a record and a duplicate.
                with db._conn.transaction():
                    db.insert_source(src)
                    db.delete_duplicate(int(row["id"]))
                restored += 1
            except DuplicateError:
                already += 1  # a source with this DOI already exists (a true duplicate)
            except Exception:
                errors += 1
        parts = [f"Restored {restored}."]
        if already:
            parts.append(f"{already} already in the library (same DOI), so they were left as duplicates.")
        if skipped:
            parts.append(f"{skipped} have no stored full record (re-import to enable restore).")
        if errors:
            parts.append(f"{errors} failed.")
        color = "success" if restored else "warning"
        return _ingest_rows(), dbc.Alert(" ".join(parts), color=color, className="mb-0 py-1")
