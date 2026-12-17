"""Shared engine for the abstract and full-text conflict/reconciliation tabs.

Both tabs are the same screen (adjudicate human-vs-human or AI-vs-human disagreements,
record a final decision) differing only in stage, component-id prefixes, and a few
abstract-only extras (DOI link, abstract collapse, history button). A ConflictConfig
captures those differences; conflicts_view / ft_conflicts_view are thin wrappers.
"""

from dataclasses import dataclass
from typing import Any

import dash_bootstrap_components as dbc
from dash import ALL, Input, Output, State, ctx, dcc, html, no_update

from ailr.core.source import Source
from ailr.ui._actions import _apply_resolve, _apply_undo_resolve
from ailr.ui._cards import DECISION_COLORS as _DECISION_COLORS
from ailr.ui._cards import doi_link, header_line, meta_line, tag_chips
from ailr.ui._common import flag_check_block, triggered_click_id, value_for_source
from ailr.ui._project import get_project

_STALE_BADGE = {
    "abstract": (
        "AI screening outdated",
        "Criteria or the screening prompt changed since this paper was AI-screened. Consider re-running it before adjudicating.",
    ),
    "full_text": (
        "AI extraction outdated",
        "Criteria or the extraction prompt changed since this paper was AI-extracted, so the flag_check verdict below predates the change.",
    ),
}


@dataclass(frozen=True)
class ConflictConfig:
    prefix: str               # pattern-id 'type' prefix, e.g. "conflict" / "ft-conflict"
    store_prefix: str         # static component-id prefix, e.g. "conflicts" / "ft-conflicts"
    stage: str                # query stage: "abstract" / "full_text"
    reconcile_list_stage: str # reconciliations.stage: "abstract_screening" / "full_text_screening"
    title: str
    assisted_desc: str
    independent_desc: str
    no_conflicts_msg: str
    votes_label: str
    blank_reasonings: tuple[str, ...]
    show_flag_check: bool       # full-text: show AI flag_check verdicts
    show_abstract_extras: bool  # DOI link + collapsible abstract (both stages)
    show_read_fulltext: bool = False  # full-text: "Read full text" button (opens the global reader modal)
    show_history: bool = False  # History button; the modal shows the all-reviewer timeline for both prefixes
    show_stale_badge: bool = False   # abstract: warn when the AI verdict predates the current criteria/prompt
    show_companions: bool = False    # full-text: the 'Same study as #n' grouping badge
    exclude_needs_reason: bool = False  # full-text: Exclude routes through the PRISMA reason dialog


def ai_detail_block(ai: dict, flag_check: Any = None) -> Any:
    """Full AI screening rationale: decision + confidence + matched criteria + reasoning + evidence quotes.
    For full-text decisions, pass flag_check to show the per-criterion verdicts (the real rationale)."""
    color = _DECISION_COLORS.get(ai.get("decision", ""), "secondary")
    rows: list[Any] = [
        html.Div(
            [
                dbc.Badge(ai.get("decision", "").upper(), color=color, className="me-2"),
                html.Strong("AI", className="me-2"),
                html.Small(f"confidence {ai['confidence']}" if ai.get("confidence") is not None else "", className="text-muted"),
            ]
        )
    ]
    reasoning = (ai.get("reasoning") or "").strip()
    if reasoning and reasoning != "(derived from extraction flag_check)":
        rows.append(html.Div(reasoning, className="small text-muted"))
    if flag_check:
        rows.append(flag_check_block(flag_check, header=False))
    if ai.get("matched_criteria"):
        rows.append(html.Div("Criteria: " + ", ".join(str(c) for c in ai["matched_criteria"]), className="small text-muted"))
    if ai.get("evidence_quotes"):
        rows.append(
            html.Details(
                [html.Summary("AI evidence quotes", className="small"), html.Ul([html.Li(str(q), className="small") for q in ai["evidence_quotes"]])]
            )
        )
    return html.Div(rows, className="mb-1")


def initial_payload(cfg: ConflictConfig) -> tuple[Any, str, Any]:
    project = get_project()
    db = project.db
    if project.config.screening_workflow(cfg.stage) == "assisted":
        conflicts = db.list_assisted_conflicts(project.project_id, stage=cfg.stage)
    else:
        conflicts = db.list_screening_conflicts(project.project_id, stage=cfg.stage)
    if conflicts:
        # Fetch all per-card data in a few batch queries instead of 2-3 queries per card (the N+1
        # that made resolving a conflict slow on a shared DB).
        sids = [s.id for s in conflicts if s.id is not None]
        human = db.get_human_decisions_for_sources(sids, stage=cfg.stage)
        ai_rows = db.get_latest_ai_decision_rows(sids, stage=cfg.stage)
        if not cfg.show_flag_check:
            flags = {}
        elif cfg.stage == "abstract":
            flags = db.get_screening_flag_checks(sids, stage=cfg.stage)  # abstract: parsed from screening raw_output
        else:
            flags = db.get_flag_checks(sids)  # full-text: from extraction _flag_check field
        tags_per_source = db.get_tags_for_sources(sids)
        note_counts = db.count_notes(sids)
        companions = db.list_study_companions(sids) if cfg.show_companions else {}
        # Scoped to the cards on screen: the project-wide scan the queues run is wasted here.
        if not cfg.show_stale_badge:
            stale_ids = set()
        elif cfg.stage == "abstract":
            from ailr.ui.ai_runner import current_screening_composed
            stale_ids = db.stale_ai_screening_source_ids(
                project.project_id, current_screening_composed(project), stage=cfg.stage, source_ids=sids
            )
        else:
            from ailr.ui.ai_runner import current_extraction_composed
            stale_ids = db.stale_ai_extraction_source_ids(
                project.project_id, current_extraction_composed(project), source_ids=sids
            )
        cards = [
            _conflict_card(
                cfg, s, human.get(s.id, []), ai_rows.get(s.id), flags.get(s.id),
                tags=tags_per_source.get(s.id, []),
                note_count=note_counts.get(s.id, 0),
                stale=s.id in stale_ids,
                companions=companions.get(s.id, []),
            )
            for s in conflicts
        ]
        count_text = f"{len(conflicts)} unresolved conflict(s)"
    else:
        cards = [dbc.Alert(cfg.no_conflicts_msg, color="success")]
        count_text = "0 unresolved"
    resolved = db.list_reconciliations(project.project_id, stage=cfg.reconcile_list_stage, limit=10)
    resolved_ui = _resolved_list(cfg, resolved) if resolved else html.P("(none yet)", className="small text-muted")
    return cards, count_text, resolved_ui


def build_layout(cfg: ConflictConfig) -> Any:
    cards, count_text, resolved_ui = initial_payload(cfg)
    assisted = get_project().config.screening_workflow(cfg.stage) == "assisted"
    return html.Div(
        [
            html.H6(cfg.title, className="fw-bold mb-1"),
            html.P(
                cfg.assisted_desc if assisted else cfg.independent_desc,
                className="small text-muted mb-1",
            ),
            html.Div(count_text, id=f"{cfg.store_prefix}-counts", className="small text-muted"),
            # Whether the cards currently show data (True) or the "enter your reviewer ID"
            # prompt (False); None until the refresh callback has run once.
            dcc.Store(id=f"{cfg.store_prefix}-rendered", data=None),
            html.Hr(className="mt-2 mb-3"),
            html.Div(cards, id=f"{cfg.store_prefix}-cards"),
            html.Hr(className="mt-4"),
            html.H6("Recently resolved", className="fw-bold"),
            html.Div(resolved_ui, id=f"{cfg.store_prefix}-resolved"),
        ]
    )


def register_callbacks(app: Any, cfg: ConflictConfig) -> None:
    decide_type = f"{cfg.prefix}-decide"
    rationale_type = f"{cfg.prefix}-rationale"
    undo_type = f"{cfg.prefix}-undo"
    refresh_id = f"{cfg.store_prefix}-refresh"

    @app.callback(
        Output(refresh_id, "data"),
        Input({"type": decide_type, "source": ALL, "decision": ALL}, "n_clicks"),
        State("shared-reviewer", "value"),
        State({"type": rationale_type, "source": ALL}, "value"),
        State({"type": rationale_type, "source": ALL}, "id"),
        prevent_initial_call=True,
    )
    def _on_resolve(_clicks, reviewer, rationales, rationale_ids):
        rid = (reviewer or "").strip()
        triggered = triggered_click_id()  # the actually-clicked button (not the first re-rendered one)
        if triggered is None or not rid or triggered.get("type") != decide_type:
            return no_update

        source_id = int(triggered["source"])
        decision = triggered["decision"]
        rationale = value_for_source(rationales, rationale_ids, source_id)
        project = get_project()
        return _apply_resolve(project.db, source_id, decision, rid, rationale, cfg.stage,
                              workflow=project.config.screening_workflow(cfg.stage))

    if cfg.show_abstract_extras:
        @app.callback(
            Output({"type": f"{cfg.prefix}-abstract-body", "source": ALL}, "is_open"),
            Input({"type": f"{cfg.prefix}-abstract-btn", "source": ALL}, "n_clicks"),
            State({"type": f"{cfg.prefix}-abstract-body", "source": ALL}, "is_open"),
            prevent_initial_call=True,
        )
        def _toggle_abstract(clicks, is_open_list):
            triggered = triggered_click_id()
            if triggered is None:
                return no_update
            target_sid = triggered.get("source")
            ids = [t["id"] for t in ctx.inputs_list[0]]
            out = []
            for i, comp_id in enumerate(ids):
                if comp_id.get("source") == target_sid:
                    out.append(not is_open_list[i])
                else:
                    out.append(is_open_list[i])
            return out

    @app.callback(
        Output(refresh_id, "data", allow_duplicate=True),
        Input({"type": undo_type, "rec_id": ALL}, "n_clicks"),
        State("shared-reviewer", "value"),
        prevent_initial_call=True,
    )
    def _on_undo(_clicks, reviewer):
        rid = (reviewer or "").strip()
        triggered = triggered_click_id()
        if triggered is None or not rid:
            return no_update
        return _apply_undo_resolve(get_project().db, int(triggered["rec_id"]), rid)

    @app.callback(
        Output(f"{cfg.store_prefix}-cards", "children"),
        Output(f"{cfg.store_prefix}-counts", "children"),
        Output(f"{cfg.store_prefix}-resolved", "children"),
        Output(f"{cfg.store_prefix}-rendered", "data"),
        Input(refresh_id, "data"),
        Input("shared-reviewer", "value"),
        Input("tags-refresh", "data"),
        Input("notes-refresh", "data"),
        State(f"{cfg.store_prefix}-rendered", "data"),
        prevent_initial_call=True,
    )
    def _render(_refresh, reviewer, _tr, _nr, rendered):
        has_rid = bool((reviewer or "").strip())
        # The reviewer field fires this on every keystroke, and rebuilding the cards is ~8
        # queries. Only the empty <-> non-empty flip changes what is shown, so ignore the rest.
        if ctx.triggered_id == "shared-reviewer" and rendered is not None and rendered == has_rid:
            return no_update, no_update, no_update, no_update
        if not has_rid:
            return (
                [dbc.Alert("Enter your reviewer ID above to act as adjudicator.", color="info")],
                "",
                "",
                False,
            )
        cards, count_text, resolved_ui = initial_payload(cfg)
        return cards, count_text, resolved_ui, True


def _conflict_card(
    cfg: ConflictConfig,
    src: Source,
    decisions: list[dict],
    ai: Any,
    flag_check: Any,
    tags: list[dict] | None = None,
    note_count: int = 0,
    stale: bool = False,
    companions: list[dict] | None = None,
) -> Any:
    sid = src.id

    vote_rows: list[Any] = []
    if ai is not None:
        vote_rows.append(ai_detail_block(ai, flag_check=flag_check if cfg.show_flag_check else None))
    for d in decisions:
        color = _DECISION_COLORS.get(d["decision"], "secondary")
        reasoning = (d.get("reasoning") or "").strip()
        if reasoning in cfg.blank_reasonings:
            reasoning = ""
        vote_rows.append(
            html.Div(
                [
                    dbc.Badge(d["decision"].upper(), color=color, className="me-2"),
                    html.Strong(d["reviewer_id"], className="me-2"),
                    html.Small(d.get("timestamp", ""), className="text-muted me-2"),
                    html.Span(reasoning, className="text-muted small"),
                ],
                className="mb-1",
            )
        )

    # PRISMA wants a reason for every full-text exclusion, so there Exclude opens the same reason
    # dialog the full-text queue uses instead of resolving straight away.
    exclude_btn = (
        dbc.Button("Exclude", id={"type": "ft-conflict-exclude-open", "source": sid}, color="danger", size="sm")
        if cfg.exclude_needs_reason
        else dbc.Button("Exclude", id={"type": f"{cfg.prefix}-decide", "source": sid, "decision": "exclude"}, color="danger", size="sm")
    )
    final_btns = dbc.ButtonGroup(
        [
            dbc.Button("Include", id={"type": f"{cfg.prefix}-decide", "source": sid, "decision": "include"}, color="success", size="sm"),
            exclude_btn,
        ]
    )

    stale_label, stale_title = _STALE_BADGE[cfg.stage]
    stale_badge = dbc.Badge(stale_label, color="warning", className="ms-1", title=stale_title) if stale else None
    study_badge = dbc.Badge(
        f"Same study as {', '.join('#' + str(c['id']) for c in companions)}",
        color="info", className="ms-1",
    ) if companions else None

    body: list[Any] = [
        header_line(src, badges=[stale_badge, study_badge]),
        html.H6(src.title, className="mb-1"),
        meta_line(src),
        tag_chips(tags),
    ]
    if cfg.show_abstract_extras:
        body.extend(_abstract_extras(cfg, src, sid))
    if cfg.show_read_fulltext:
        body.append(
            html.Div(
                dbc.Button(
                    "Read full text",
                    id={"type": "ft-read-btn", "source": sid},
                    size="sm",
                    color="link",
                    className="p-0",
                ),
                className="mt-1",
            )
        )
    body.append(_actions_row(cfg, sid, note_count))
    body.extend(
        [
            html.Hr(),
            html.Div(cfg.votes_label, className="small fw-bold mb-1"),
            html.Div(vote_rows, className="mb-2"),
            html.Hr(),
            html.Div("Final decision (you as adjudicator)", className="small fw-bold mb-1"),
            dbc.Input(
                id={"type": f"{cfg.prefix}-rationale", "source": sid},
                placeholder=(
                    "Adjudicator rationale (optional). Exclude also asks for PRISMA reasons."
                    if cfg.exclude_needs_reason
                    else "Adjudicator rationale (optional)"
                ),
                size="sm",
                className="mb-2",
            ),
            final_btns,
        ]
    )
    return dbc.Card(dbc.CardBody(body), className="mb-3")


def _abstract_extras(cfg: ConflictConfig, src: Source, sid: Any) -> list[Any]:
    doi_el = doi_link(src)
    abstract_btn = html.Div(
        dbc.Button("Abstract ▼", id={"type": f"{cfg.prefix}-abstract-btn", "source": sid}, size="sm", color="link", className="p-0"),
        className="mt-1",
    )
    abstract_body = dbc.Collapse(
        html.P(src.abstract or "(no abstract)", className="mt-2 small", style={"whiteSpace": "pre-wrap"}),
        id={"type": f"{cfg.prefix}-abstract-body", "source": sid},
        is_open=False,
    )
    return [doi_el, abstract_btn, abstract_body]


def _actions_row(cfg: ConflictConfig, sid: Any, note_count: int) -> Any:
    btns: list[Any] = []
    if cfg.show_history:
        btns.append(
            dbc.Button("History", id={"type": f"{cfg.prefix}-history-btn", "source": sid}, size="sm", color="link", className="p-0 me-3")
        )
    btns.append(
        dbc.Button("Tags", id={"type": f"{cfg.prefix}-tag-btn", "source": sid}, size="sm", color="link", className="p-0 me-3")
    )
    btns.append(
        dbc.Button(
            f"Note ({note_count})" if note_count else "Note",
            id={"type": f"{cfg.prefix}-note-btn", "source": sid},
            size="sm",
            color="link",
            className="p-0",
        )
    )
    return html.Div(btns, className="mt-1")


def _resolved_list(cfg: ConflictConfig, reconciliations: list[dict]) -> Any:
    rows: list[Any] = []
    for r in reconciliations:
        color = _DECISION_COLORS.get(r.get("final_value", ""), "secondary")
        rationale = (r.get("rationale") or "").strip()
        rows.append(
            dbc.Card(
                dbc.CardBody(
                    [
                        dbc.Row(
                            [
                                dbc.Col(
                                    [
                                        html.Span(f"#{r['source_id']} ", className="text-muted me-2"),
                                        dbc.Badge(
                                            (r.get("final_value") or "").upper(),
                                            color=color,
                                            className="me-2",
                                        ),
                                        html.Span(r.get("title") or "", className="small"),
                                        html.Br(),
                                        html.Small(
                                            f"by {r.get('adjudicator', '?')} • {r.get('timestamp', '')}"
                                            + (f" • {rationale}" if rationale else ""),
                                            className="text-muted",
                                        ),
                                    ],
                                    width=10,
                                ),
                                dbc.Col(
                                    dbc.Button(
                                        "Undo",
                                        id={"type": f"{cfg.prefix}-undo", "rec_id": r["id"]},
                                        color="link",
                                        size="sm",
                                    ),
                                    width=2,
                                    className="text-end",
                                ),
                            ]
                        ),
                    ],
                    className="py-2",
                ),
                className="mb-2",
            )
        )
    return rows
