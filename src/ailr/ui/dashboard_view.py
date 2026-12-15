"""Dashboard / Summary tab: project overview."""

from typing import Any

import dash_ag_grid as dag
import dash_bootstrap_components as dbc
from dash import Input, Output, State, dcc, html, no_update

from ailr.core.config import ai_votes_for, team_size_for
from ailr.data_check import project_issues
from ailr.extraction import compose_schema
from ailr.ui._project import get_project


def layout(reviewer: str = "") -> Any:
    # Rendered by the main tab router (app._render_tab), which passes the current
    # reviewer as State. No global-Input callback here — that would fire cross-tab
    # (dashboard-content is only mounted on this tab) and crash the renderer.
    return html.Div(_build_content(reviewer), id="dashboard-content")


def register_callbacks(app: Any) -> None:
    # All inputs live inside the Summary page, so these never fire while another tab is mounted.
    @app.callback(Output("dc-collapse", "is_open"), Input("dc-toggle", "n_clicks"), State("dc-collapse", "is_open"),
                  prevent_initial_call=True)
    def _toggle_details(n, is_open):
        return not is_open if n else no_update

    @app.callback(Output("dc-grid", "rowData"), Input("dc-include-confirmed", "value"), State("dc-all", "data"),
                  prevent_initial_call=True)
    def _show_confirmed(include, rows):
        return _visible_rows(rows or [], bool(include))

    @app.callback(Output("dc-grid", "exportDataAsCsv"), Input("dc-export", "n_clicks"), prevent_initial_call=True)
    def _export(n):
        return bool(n)


def _build_content(reviewer: str | None) -> Any:
    project = get_project()
    db = project.db
    cfg = project.config
    pid = project.project_id
    rid = (reviewer or "").strip()

    total_sources = db.count_sources(pid, exclude_duplicates=True)
    ai_counts = db.screening_summary(pid, "ai")
    human_counts = db.screening_summary(pid, "human")
    # Count conflicts with the same rule the Conflicts tab uses for this mode: AI-vs-human in
    # assisted, human-vs-human in independent.
    def _count_conflicts(stage: str) -> int:
        counter = (
            db.count_unresolved_assisted_conflicts
            if cfg.screening_workflow(stage) == "assisted"
            else db.count_unresolved_screening_conflicts
        )
        return counter(pid, stage=stage)

    abstract_conflicts = _count_conflicts("abstract")
    ft_conflicts = _count_conflicts("full_text")
    total_conflicts = abstract_conflicts + ft_conflicts
    api_summary = db.api_call_summary(pid)
    # Mock runs fabricate token counts; exclude them so this reflects real, billable API usage.
    billed = [row for row in api_summary if (row.get("provider") or "").lower() != "mock"]
    total_calls = sum((row.get("calls") or 0) for row in billed)
    total_in = sum((row.get("input_tokens") or 0) for row in billed)
    total_out = sum((row.get("output_tokens") or 0) for row in billed)

    abstract_sources_screened = db.count_sources_screened(pid, "human", stage="abstract")
    ft_human = db.screening_summary(pid, "human", stage="full_text")
    ft_sources_screened = db.count_sources_screened(pid, "human", stage="full_text")

    with_md = db.count_sources_with_markdown(pid)
    ft_workflow = cfg.screening_workflow("full_text")
    # Count extraction only among papers still confirmed for it (full-text includes with markdown),
    # so a paper moved back to full-text review stops counting as extracted until it's re-included.
    _ft_conflict_ids = db.unresolved_conflict_ids(pid, ft_workflow, stage="full_text")
    _ft_team_size = team_size_for(ft_workflow)
    eligible_ext_ids = [
        s.id for s in db.list_full_text_final_includes_with_markdown(
            pid, team_size=_ft_team_size, ai_votes=ai_votes_for(ft_workflow))
        if s.id not in _ft_conflict_ids
    ]
    # A human has voted but the AI has not, so the paper is not settled yet (assisted only).
    abstract_awaiting_ai = len(db.awaiting_ai_ids(pid, cfg.screening_workflow("abstract"), stage="abstract"))
    ft_awaiting_ai = len(db.awaiting_ai_ids(pid, ft_workflow, stage="full_text"))
    ft_awaiting_hint = "Run AI extraction: its flag_check gives the AI's full-text verdict."
    if not cfg.extraction.flag_check:
        ft_awaiting_hint = "extraction.flag_check is off, so AI extraction gives no full-text verdict."
    ai_extracted = len(db.sources_with_extraction(eligible_ext_ids, "ai"))
    human_extracted = len(db.sources_with_submission(eligible_ext_ids))
    # Only independent extraction produces papers waiting on an adjudicated consensus.
    awaiting_consensus = (
        len(db.sources_needing_consensus(eligible_ext_ids))
        if cfg.extraction.workflow == "independent" else 0
    )
    crosscheck_flagged = len(db.cross_check_counts(eligible_ext_ids))
    abstract_crosscheck_flagged = len(
        db.cross_check_counts(
            db.source_ids_with_decisions(pid, "abstract", ["ai"]), stage="abstract", target_type="ai"
        )
    )

    my_done = db.count_reviewer_decisions(pid, rid) if rid else 0

    data_check = _data_check_card(project)

    cards = [
        _stage_card(
            title="Import references",
            main_metric=f"{total_sources}",
            main_label="sources in database",
            sub_metrics=[],
        ),
        _stage_card(
            title="Title & abstract screening",
            main_metric=f"{sum(human_counts.values())}",
            main_label="human decisions",
            sub_metrics=[
                ("include", human_counts["include"], "success"),
                ("exclude", human_counts["exclude"], "danger"),
                ("uncertain", human_counts["uncertain"], "warning"),
            ]
            + ([("cross-check flagged", abstract_crosscheck_flagged, "warning")] if abstract_crosscheck_flagged else [])
            + ([("awaiting AI", abstract_awaiting_ai, "warning", "Run AI screening to settle these.")]
               if abstract_awaiting_ai else []),
            extra=html.Small(
                f"across {abstract_sources_screened} unique source(s)  •  "
                f"AI: {sum(ai_counts.values())} decisions  •  "
                f"You: {my_done} / {total_sources} reviewed",
                className="text-muted",
            ),
        ),
        _stage_card(
            title="Conflicts to resolve",
            main_metric=f"{total_conflicts}",
            main_label="unresolved",
            sub_metrics=[],
            extra=html.Small(
                f"abstract: {abstract_conflicts}  •  full-text: {ft_conflicts}",
                className="text-muted",
            ),
            # Colour only the border + the number (amber = needs attention), not the whole card,
            # so it draws the eye without the glaring full-red block.
            bg="warning" if total_conflicts > 0 else "success",
            outline=True,
        ),
        _stage_card(
            title="Full-text screening",
            main_metric=f"{sum(ft_human.values())}",
            main_label="full-text decisions",
            sub_metrics=[
                ("include", ft_human["include"], "success"),
                ("exclude", ft_human["exclude"], "danger"),
                ("uncertain", ft_human["uncertain"], "warning"),
            ]
            + ([("awaiting AI", ft_awaiting_ai, "warning", ft_awaiting_hint)] if ft_awaiting_ai else []),
            extra=html.Small(
                f"across {ft_sources_screened} unique source(s)  •  "
                f"{with_md} source(s) have markdown ready",
                className="text-muted",
            ),
        ),
        _stage_card(
            title="Full-text extraction",
            main_metric=f"{ai_extracted}",
            main_label="AI-extracted sources",
            sub_metrics=[
                ("with markdown", with_md, "info"),
                ("verified by human", human_extracted, "primary"),
            ]
            + ([("awaiting reconciliation", awaiting_consensus, "warning")] if awaiting_consensus else [])
            + ([("cross-check flagged", crosscheck_flagged, "warning")] if crosscheck_flagged else []),
        ),
        data_check,
        _stage_card(
            title="API usage",
            main_metric=f"{total_in + total_out:,}",
            main_label="tokens (in + out)",
            sub_metrics=[],
            extra=html.Small(f"{total_calls} LLM calls • {total_in:,} in / {total_out:,} out", className="text-muted"),
        ),
    ]

    rows: list[Any] = [dbc.Row(dbc.Col(c, width=12)) for c in cards]

    return dbc.Container(
        [
            *rows,
            html.Hr(),
            html.P("The PRISMA flow, methods text and data exports are on the Reports page.", className="text-muted small"),
        ],
        fluid=True,
    )


def _stage_card(
    title: str,
    main_metric: str,
    main_label: str,
    sub_metrics: list[tuple],  # (label, value, color) plus an optional hover hint
    extra: Any = None,
    bg: str | None = None,
    text: str | None = None,
    outline: bool = False,
) -> Any:
    body_children: list[Any] = [
        dbc.Row(
            [
                dbc.Col(
                    [
                        html.H6(title, className="fw-bold mb-3"),
                        html.Div(
                            [
                                html.Span(main_metric, className=(f"text-{bg}" if outline and bg else None),
                                          style={"fontSize": "2rem", "fontWeight": "bold"}),
                                html.Span(f"  {main_label}", className="ms-2"),
                            ]
                        ),
                    ],
                    width=6,
                ),
                dbc.Col(
                    [
                        html.Div(
                            [
                                dbc.Badge(
                                    f"{label}: {value}",
                                    color=color,
                                    className="me-2",
                                    title=hint[0] if hint else None,
                                )
                                for (label, value, color, *hint) in sub_metrics
                            ]
                        ),
                    ],
                    width=6,
                    className="d-flex align-items-end",
                ),
            ]
        ),
    ]
    if extra is not None:
        body_children.append(html.Div(extra, className="mt-2"))
    card_kwargs: dict = {"className": "mb-3"}
    if bg:
        card_kwargs["color"] = bg
        if outline:
            card_kwargs["outline"] = True  # colour the border only, not the whole card
    if text and not outline:
        card_kwargs["inverse"] = text == "white"
    return dbc.Card(dbc.CardBody(body_children), **card_kwargs)


def _visible_rows(rows: list[dict], include_confirmed: bool) -> list[dict]:
    return rows if include_confirmed else [r for r in rows if not r.get("confirmed")]


def _data_check_card(project: Any) -> Any:
    """Issues in reviewers' submitted extractions: gaps they left, values outside the options, quote findings."""
    try:
        fields = compose_schema(project.root / project.config.extraction.schema_path)
    except Exception:
        return None
    rows = project_issues(project.db, project.project_id, fields)
    open_rows = _visible_rows(rows, False)
    confirmed = len(rows) - len(open_rows)
    counts: dict[str, int] = {}
    for r in open_rows:
        counts[r["issue"]] = counts.get(r["issue"], 0) + 1
    note = [
        f"{confirmed} empty field(s) the reviewer confirmed at submit are hidden. " if confirmed else "",
        "Quote problems come from the last cross-check of reviewers' records "
        "(Settings → Cross-check → Check human records, then run it on Full text → Workflow → AI extraction).",
    ]
    details = html.Div(
        [
            dbc.Button("Show details", id="dc-toggle", size="sm", color="link", className="p-0 me-3"),
            dbc.Collapse(
                [
                    html.Div(
                        [
                            dbc.Checkbox(id="dc-include-confirmed", label="Include fields confirmed empty", value=False,
                                         className="me-3 d-inline-block"),
                            dbc.Button("Download CSV", id="dc-export", size="sm", color="secondary", outline=True),
                        ],
                        className="my-2",
                    ),
                    dcc.Store(id="dc-all", data=rows),
                    dag.AgGrid(
                        id="dc-grid",
                        rowData=open_rows,
                        columnDefs=[
                            {"field": "paper", "minWidth": 260},
                            {"field": "reviewer"},
                            {"field": "field"},
                            {"field": "issue", "minWidth": 200},
                            {"field": "detail", "headerName": "Value / AI value", "minWidth": 220},
                            {"field": "confirmed", "headerName": "Confirmed empty"},
                        ],
                        defaultColDef={"filter": True, "floatingFilter": True, "sortable": True, "resizable": True,
                                       "wrapText": True, "autoHeight": True},
                        dashGridOptions={"domLayout": "autoHeight", "pagination": True, "paginationPageSize": 20},
                        csvExportParams={"fileName": "data_check.csv"},
                        columnSize="sizeToFit",
                        style={"height": None},
                    ),
                ],
                id="dc-collapse",
                is_open=False,
            ),
        ]
    ) if rows else None
    return _stage_card(
        title="Data check",
        main_metric=str(len(open_rows)),
        main_label="issue(s) in submitted extractions",
        sub_metrics=[(label, n, "warning") for label, n in sorted(counts.items())],
        extra=html.Div([html.Small("".join(note), className="text-muted d-block mb-1"), details]),
    )
