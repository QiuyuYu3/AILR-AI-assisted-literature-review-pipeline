"""Extraction review tab: schema-driven form, ag-grid for list-of-objects."""

import json
import time
import uuid
from pathlib import Path
from typing import Any

import dash_ag_grid as dag
import dash_bootstrap_components as dbc
from dash import ALL, MATCH, Input, Output, State, ctx, dcc, html, no_update

from ailr.core.config import ai_votes_for, save_stage_workflow
from ailr.core.pdf_paths import resolve_markdown_path
from ailr.core.source import Source
from ailr.data_check import ISSUE_LABELS, Gap, field_gaps, show_value
from ailr.data_check import ai_data_from_rows as _ai_data_from_rows
from ailr.data_check import readable_ai_data as _readable_ai_data
from ailr.extraction import FieldSpec, compose_schema
from ailr.reviewers import QUOTE_SEPARATOR, ExtractionResult
from ailr.ui import ai_runner
from ailr.ui._common import format_authors, import_llm_params, import_record_notes
from ailr.ui._project import get_project, reload_project

_DECISION_COLOR = {"include": "success", "exclude": "danger", "uncertain": "warning"}

_WORKFLOW_OPTIONS = [
    {"label": "verify (AI extracts, you verify)", "value": "verify"},
    {"label": "independent (you extract blind)", "value": "independent"},
]

_REQUIRED_EXTRACTORS = 2  # independent extraction: how many humans must extract each paper

_APP_CHROME_PX = 115  # height of the app header + tab bar above this view; the panes flex-fill the rest

_DIFF_STYLE = {"borderLeft": "3px solid #f0ad4e", "paddingLeft": "8px"}

# Per-row key carried in ag-grid rowData so "delete selected" can tell rows apart even when their
# visible cells are identical (or all empty). Stripped before the rows are saved.
_ROW_KEY = "_rid"


def extraction_workflow_block() -> list[Any]:
    """Extraction workflow setting. Rendered on Protocol -> Workflow, beside the two screening stages."""
    project = get_project()
    return [
        dbc.Label("Extraction workflow", className="fw-bold"),
        dbc.Select(id="extract-workflow", options=_WORKFLOW_OPTIONS, value=project.config.extraction.workflow, size="sm"),
        html.Ul(
            [
                html.Li([html.Strong("verify: "), "AI extracts, human verifies/edits."], className="small"),
                html.Li([html.Strong("independent: "), "human extracts blind, AI hidden until submit."], className="small"),
            ],
            className="mt-1",
        ),
        html.Div(id="extract-workflow-saved", className="text-success small"),
    ]


def ai_extraction_panel() -> list[Any]:
    """Run AI extraction + import externally-run results. Rendered on the AI extraction tab."""
    from ailr.ui.template_view import _extraction_run_prompt

    return [
        dbc.Label("AI extraction", className="fw-bold"),
        dbc.Switch(id="extract-ai-mock", label="Mock (no API calls)", value=True, className="small"),
        dbc.Switch(id="extract-ai-force", label="Force re-extract (overwrite existing AI data)", value=False, className="small"),
        html.P("Runs on papers that passed abstract screening (include) and have full-text markdown. Already-extracted papers are skipped unless 'Force re-extract' is on.", className="text-muted small mb-1"),
        dbc.Button("Run AI extraction", id="extract-ai-run", color="primary", outline=True, size="sm"),
        dcc.ConfirmDialog(
            id="extract-ai-force-confirm",
            message="Re-extract every paper, including ones already extracted?\n\n"
                    "Each paper is one full-text API call, so this is the expensive one. "
                    "The previous AI rows are archived, not deleted.",
        ),
        html.Div(id="extract-ai-status", className="small mt-2"),
        dcc.Interval(id="extract-ai-poll", interval=1200, disabled=True),
        html.Hr(className="my-2"),
        dbc.Label("Cross-check", className="fw-bold"),
        html.P("Checks extractions already in the project against the paper text: quotes matched verbatim, "
               "enum values, required fields left empty. No API calls. Findings show as badges in the AI panel "
               "when you open a paper; they are advisory and never block a submission.",
               className="text-muted small mb-1"),
        dbc.Button("Cross-check all extractions", id="extract-crosscheck-all", color="secondary", outline=True, size="sm"),
        html.Div(id="extract-crosscheck-all-status", className="small mt-2"),
        dcc.Interval(id="extract-crosscheck-all-poll", interval=1200, disabled=True),
        html.P("A second model can also judge each value against its quote and the paper. This one costs tokens, "
               "needs a different model from the one that extracted (Settings -> Cross-check), and is slower: "
               "one call per paper.", className="text-muted small mb-1 mt-3"),
        dbc.Switch(id="extract-crosscheck-llm-mock", label="Mock (no API calls)", value=True, className="small"),
        dbc.Button("LLM cross-check all extractions", id="extract-crosscheck-llm", color="secondary", outline=True, size="sm"),
        html.Div(id="extract-crosscheck-llm-status", className="small mt-2"),
        dcc.Interval(id="extract-crosscheck-llm-poll", interval=1500, disabled=True),
        dcc.ConfirmDialogProvider(
            dbc.Button("Clear mock AI results", color="link", size="sm", className="text-danger p-0 mt-2"),
            id="extract-clear-mock",
            message="Delete all MOCK AI extractions in this project (including the derived full-text verdicts)? Real AI and human extractions are kept.",
        ),
        html.Div(id="extract-clear-mock-status", className="small mt-1"),
        html.Details(
            [
                html.Summary("Import AI extraction results (ran it yourself)", className="small"),
                html.P("Path to a results .json (list / one record) or a FOLDER of per-paper .json. Keys are fixed reserved names. Use 'Run externally' below to copy the prompt and download a matching template.", className="text-muted small mb-1"),
                html.Ul(
                    [
                        html.Li([html.Code("source_id"), " or ", html.Code("doi"), ": which paper (else the filename is used)."], className="small"),
                        html.Li([html.Code("extraction"), ": required object, ", html.Strong("each key = a field name"), " (match your variables), and its value is the value or ", html.Code('{"value":…, "quote":…}'), "."], className="small"),
                        html.Li([html.Code("_flag_check"), " (per-criterion verdicts, as the prompt below asks for) or ", html.Code("flag_check.decision"), " (", html.Code("include / exclude / uncertain"), "): the AI's full-text verdict. Under assisted full-text screening a paper without one waits for it."], className="small"),
                    ],
                    className="mb-1",
                ),
                html.Details(
                    [
                        html.Summary("Run externally: copy prompt / download template", className="small"),
                        html.Div(
                            [
                                dcc.Clipboard(target_id="extract-runprompt", title="Copy prompt", style={"display": "inline-block", "marginRight": "6px", "cursor": "pointer"}),
                                html.Span("Copy → paste into ChatGPT/Claude with the paper text → paste the JSON it returns into the box below.", className="text-muted small"),
                            ],
                            className="mb-1",
                        ),
                        dbc.Textarea(id="extract-runprompt", value=_extraction_run_prompt(), style={"height": "150px", "fontFamily": "monospace", "fontSize": "0.68rem"}),
                        dbc.Button("Download JSON template (per paper)", id="extract-template-dl-btn", color="link", size="sm", className="p-0 mt-1"),
                        dcc.Download(id="extract-template-dl"),
                    ],
                    className="mt-1",
                ),
                dbc.Input(id="extract-importai-model", placeholder="Model that produced the file (required)", size="sm",
                          className="mt-2 mb-1", persistence=True, persistence_type="session"),
                dbc.InputGroup(
                    [
                        dbc.Input(id="extract-importai-path", placeholder="C:/path/to/results.json or folder", size="sm"),
                        dbc.Button("Import", id="extract-importai-run", color="secondary", outline=True, size="sm"),
                    ],
                ),
                html.Div(id="extract-importai-status", className="small mt-1"),
            ],
            className="small mt-2",
        ),
    ]


def layout() -> Any:
    # Full-height two-pane (Covidence-style): flexbox makes the panes grow to fill the window, so the
    # reader and form each scroll independently and resize with the window — no per-element vh guesses.
    # The only fixed bit is the app chrome ABOVE this view (header + tabs ≈ 115px); tweak _APP_CHROME_PX
    # below if the bottom shows a gap or an extra page scrollbar.
    scroll_pane = {"flex": "1 1 0", "minWidth": 0, "minHeight": 0, "overflowY": "auto", "paddingRight": "6px"}
    return html.Div(
        [
            # ── Top bar: Back · current paper title · Save/Submit. One paper at a time, opened from
            #    the full-text list — no positional Prev/Next, so re-mounts can never mis-navigate. ──
            dbc.Row(
                [
                    dbc.Col(dbc.Button("← Back to full-text review", id="extract-back", color="link", size="sm", className="p-0"), width="auto"),
                    dbc.Col(
                        dbc.RadioItems(
                            id="extract-reader-mode",
                            options=[{"label": "PDF", "value": "pdf"}, {"label": "Markdown", "value": "md"}],
                            value="pdf", inline=True,
                        ),
                        width="auto",
                    ),
                    dbc.Col(
                        [
                            # disabled until _render has drawn the paper's form, which enables them
                            dbc.Button("Save draft", id="extract-save", color="secondary", outline=True, size="sm",
                                       className="me-2", disabled=True),
                            dbc.Button("Submit extraction", id="extract-submit", color="primary", size="sm", disabled=True),
                        ],
                        width="auto",
                        className="ms-auto",
                    ),
                ],
                className="align-items-center g-2 mb-1",
            ),
            html.Div(id="extract-feedback", className="small text-success mb-1"),
            # AI's value per field, for the clientside "changed from AI" highlight and the
            # "Use" buttons. Grids are kept separately: their widget takes rowData, not a value.
            dcc.Store(id="extract-ai-values", data={}),
            dcc.Store(id="extract-ai-grids", data={}),
            # The same two shapes per AI run (current + each one a re-run retired), for the
            # "fill all" picker only. The per-field buttons stay on the current run, which is
            # what the "AI proposed" line beside them shows.
            dcc.Store(id="extract-ai-versions", data={}),
            # Submit runs a check first; this store is what actually submits, with the gaps the reviewer confirmed.
            dcc.Store(id="extract-submit-go"),
            dcc.Store(id="extract-confirm-pending", data=[]),
            dbc.Modal(
                [
                    dbc.ModalHeader(dbc.ModalTitle("Submit with these fields empty?")),
                    dbc.ModalBody(id="extract-confirm-body"),
                    dbc.ModalFooter([
                        dbc.Button("Go back and fill them", id="extract-confirm-back", color="secondary", outline=True),
                        dbc.Button("Submit anyway", id="extract-confirm-submit", color="primary"),
                    ]),
                ],
                id="extract-confirm-modal",
                is_open=False,
                size="lg",
            ),
            html.Hr(className="my-1"),

            # ── Two independently-scrolling panes that flex-fill the remaining height ──
            html.Div(
                [
                    # Left: reader (PDF/Markdown) fills its column
                    html.Div(
                        html.Div(id="extract-reader", style={"flex": "1 1 0", "minHeight": 0, "display": "flex", "flexDirection": "column"}),
                        style={"flex": "1 1 0", "minWidth": 0, "display": "flex", "flexDirection": "column", "paddingRight": "8px"},
                    ),
                    # Right: source card + AI panel + the editable form, scrolling on its own
                    html.Div(
                        [
                            html.Div(id="extract-source-card"),
                            # Source-level actions live in the static layout (not inside the
                            # dynamically-rendered card) so their callback Inputs always resolve
                            # — otherwise dash-renderer hard-errors (white screen) when no source.
                            html.Div(
                                [
                                    dbc.Button("Duplicate", id="extract-duplicate", size="sm", color="link", className="p-0 me-3 text-danger"),
                                    dbc.Button("↺ Move to screening", id="extract-move-screen", size="sm", color="link", className="p-0 me-3 text-secondary"),
                                    dbc.Button("↺ Move back to full-text", id="extract-move-ft", size="sm", color="link", className="p-0 me-3 text-secondary"),
                                    # Same inline-block wrapper as Release: ConfirmDialogProvider
                                    # renders a block-level div that would otherwise break the row.
                                    html.Div(
                                        dcc.ConfirmDialogProvider(
                                            dbc.Button("↻ Re-run AI extraction", size="sm", color="link", className="p-0 text-secondary"),
                                            id="extract-rerun",
                                            message="Re-run the AI extraction for this paper with the current prompt and schema? "
                                                    "This calls the API and costs tokens. The previous AI extraction is kept as an "
                                                    "earlier version, and your saved values are not touched, but the form reloads "
                                                    "when the run finishes, so save any unsaved edits first.",
                                        ),
                                        style={"display": "inline-block"},
                                    ),
                                    dbc.Button(
                                        "Cross-check AI extraction",
                                        id="extract-crosscheck",
                                        size="sm",
                                        color="link",
                                        className="p-0 ms-3 text-secondary",
                                    ),
                                    # Only shown when you hold an unsubmitted claim on this paper.
                                    html.Div(
                                        dcc.ConfirmDialogProvider(
                                            dbc.Button("Release this paper", size="sm", color="link", className="p-0 ms-3 text-secondary"),
                                            id="extract-release",
                                            message="Discard your draft for this paper and release it so another reviewer can extract it? Your saved values are deleted.",
                                        ),
                                        id="extract-release-wrap",
                                        # inline-block, not the d-inline class: ConfirmDialogProvider
                                        # renders its own block-level div, which would break the row.
                                        style={"display": "none"},
                                    ),
                                ],
                                className="mt-1 mb-1",
                            ),
                            html.Div(id="extract-rerun-status", className="small mb-1"),
                            html.Div(id="extract-crosscheck-status", className="small mb-1"),
                            dcc.Interval(id="extract-rerun-poll", interval=1500, disabled=True),
                            html.Div(id="extract-ai-panel"),
                            html.Hr(),
                            html.H6("Your extraction", className="d-inline me-2"),
                            html.Small("(edit AI's values; AI original shown under each field)", className="text-muted"),
                            html.Div(id="extract-form-container", className="mt-2"),
                            # Bottom of the form, and only in verify: takes the whole form back to
                            # AI's values at once. Shown here rather than at the top so it is not
                            # the first thing you reach for.
                            html.Div(
                                [
                                    dbc.Select(
                                        id="extract-useall-version",
                                        options=[],
                                        size="sm",
                                        style={"width": "auto"},
                                        className="me-2",
                                    ),
                                    dcc.ConfirmDialogProvider(
                                        dbc.Button("Fill all fields from AI", size="sm", color="secondary", outline=True),
                                        id="extract-useall",
                                        message="",
                                    ),
                                ],
                                id="extract-useall-wrap",
                                className="mt-2",
                                style={"display": "none"},
                            ),
                            html.Small("Save draft keeps your edits without finalizing. Click it before leaving, or your edits are not kept. Submit marks the paper done and returns you to the list.", className="text-muted d-block mt-3"),
                        ],
                        style=scroll_pane,
                    ),
                ],
                style={"display": "flex", "flex": "1 1 auto", "minHeight": 0, "gap": "8px"},
            ),
        ],
        style={"display": "flex", "flexDirection": "column", "height": f"calc(100vh - {_APP_CHROME_PX}px)"},
    )


def register_callbacks(app: Any) -> None:
    @app.callback(
        Output("tabs", "data", allow_duplicate=True),
        Input("extract-back", "n_clicks"),
        prevent_initial_call=True,
    )
    def _back_to_ft(n):
        return "full_text" if n else no_update

    @app.callback(
        Output("extract-workflow-saved", "children"),
        Input("extract-workflow", "value"),
        prevent_initial_call=True,
    )
    def _save_workflow(value):
        if not value:
            return no_update
        project = get_project()
        if value == project.config.extraction.workflow:
            return no_update
        save_stage_workflow(project.root, "extraction", value)
        reload_project()
        return f"saved: extraction.workflow = {value}"

    @app.callback(
        Output("extract-template-dl", "data"),
        Input("extract-template-dl-btn", "n_clicks"),
        prevent_initial_call=True,
    )
    def _download_extract_template(n):
        if not n:
            return no_update
        project = get_project()
        fields = compose_schema(project.root / project.config.extraction.schema_path)
        skeleton = {f.name: {"value": None, "quote": None} for f in fields}
        # The papers an in-app run would take: under assisted, full text waits for their verdicts.
        candidates = project.db.list_full_text_candidates(
            project.project_id, workflow=project.config.screening_workflow("abstract"))
        recs = [
            {"source_id": s.id, "_title": s.title, "extraction": dict(skeleton), "flag_check": {"decision": ""}}
            for s in candidates if s.markdown_path
        ]
        return dict(content=json.dumps(recs, indent=2, ensure_ascii=False), filename="extraction_import_template.json")

    @app.callback(
        Output("extract-importai-status", "children"),
        Output("extract-refresh", "data", allow_duplicate=True),
        Input("extract-importai-run", "n_clicks"),
        State("extract-importai-path", "value"),
        State("extract-importai-model", "value"),
        prevent_initial_call=True,
    )
    def _import_ai_results(n, path, model):
        if not n:
            return no_update, no_update
        llm_params = import_llm_params(model)
        if llm_params is None:
            return dbc.Alert("Enter the model that produced these results, so the methods text can name it.",
                             color="warning", className="py-1 mb-0"), no_update
        p = Path((path or "").strip())
        if not path or not p.exists():
            return dbc.Alert("Enter a valid file or folder path.", color="warning", className="py-1 mb-0"), no_update
        files = [p] if p.is_file() else sorted(p.glob("*.json"))
        if not files:
            return dbc.Alert("No .json file(s) found.", color="warning", className="py-1 mb-0"), no_update

        records: list = []
        errors: list[str] = []
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception as e:
                errors.append(f"{f.name}: {e}")
                continue
            recs = data if isinstance(data, list) else [data]
            for rec in recs:
                if isinstance(rec, dict) and rec.get("source_id") is None and not rec.get("doi"):
                    if f.stem.isdigit():
                        rec["source_id"] = int(f.stem)
                    else:
                        rec["doi"] = f.stem.replace("_", "/")
                records.append(rec)

        from ailr.ingest.results_import import import_ai_results

        project = get_project()
        s = import_ai_results(project, records, llm_params=llm_params)
        msg = f"Imported {s.imported}/{s.total_records} record(s); {s.fields_written} fields, {s.flags_written} flags; {len(s.unmatched)} unmatched."
        if errors:
            msg += f" {len(errors)} file error(s)."
        waiting = s.no_decision and ai_votes_for(project.config.screening_workflow("full_text"))
        if s.no_decision:
            msg += (f" {len(s.no_decision)} record(s) had no flag_check decision "
                    f"({', '.join(f'#{i}' for i in s.no_decision[:10])})")
            msg += ": under assisted full-text screening these papers wait for one." if waiting else "."
        msg += import_record_notes(s)
        color = "warning" if waiting or s.mismatched else "success"
        return dbc.Alert(msg, color=color, className="py-1 mb-0"), {"ts": time.time()}

    @app.callback(
        Output("extract-reader", "children"),
        Input("extract-store", "data"),
        Input("extract-reader-mode", "value"),
    )
    def _render_reader_pane(store, mode):
        sid = (store or {}).get("sid")
        if not sid:
            return html.Small("Open a paper from the Full-text review page.", className="text-muted")
        return reader_body(get_project(), int(sid), mode)

    # Re-extract the open paper with the current prompt/schema. Shares the runner's "extraction" job
    # key with the batch run, so it refuses to start while a full run is going.
    @app.callback(
        Output("extract-rerun-poll", "disabled"),
        Output("extract-rerun-status", "children"),
        Input("extract-rerun", "submit_n_clicks"),
        State("extract-store", "data"),
        prevent_initial_call=True,
    )
    def _rerun_one(n, store):
        sid = (store or {}).get("sid")
        if not n or not sid:
            return no_update, no_update
        started = ai_runner.start_single_extraction(get_project(), int(sid))
        if not started:
            return True, dbc.Alert("An AI extraction run is already in progress.", color="warning", className="py-1 mb-0")
        return False, dbc.Alert("Re-running AI extraction for this paper…", color="info", className="py-1 mb-0")

    @app.callback(
        Output("extract-rerun-status", "children", allow_duplicate=True),
        Output("extract-rerun-poll", "disabled", allow_duplicate=True),
        Output("extract-refresh", "data", allow_duplicate=True),
        Input("extract-rerun-poll", "n_intervals"),
        prevent_initial_call=True,
    )
    def _rerun_poll(_n):
        st = ai_runner.get_status("extraction")
        if st.get("running"):
            return html.Small("Re-running AI extraction…", className="text-muted"), False, no_update
        if st.get("error"):
            return dbc.Alert(f"Re-run failed: {st['error']}", color="danger", className="py-1 mb-0"), True, no_update
        if st.get("summary"):
            # Refresh so the form and the AI reference pick up the new extraction.
            return dbc.Alert(st["summary"], color="success", className="py-1 mb-0"), True, {"ts": time.time()}
        return no_update, True, no_update

    # Deterministic checks make no API calls and read one markdown file, so this runs inline
    # rather than going through ai_runner.
    @app.callback(
        Output("extract-crosscheck-status", "children"),
        Output("extract-refresh", "data", allow_duplicate=True),
        Input("extract-crosscheck", "n_clicks"),
        State("extract-store", "data"),
        prevent_initial_call=True,
    )
    def _crosscheck_one(n, store):
        sid = (store or {}).get("sid")
        if not n or not sid:
            return no_update, no_update
        from ailr.tasks.crosscheck import DeterministicCrossCheckTask

        try:
            summary = DeterministicCrossCheckTask(get_project()).run([int(sid)])
        except Exception as e:
            return dbc.Alert(f"Cross-check failed: {e}", color="danger", className="py-1 mb-0"), no_update
        if not summary.checked:
            return dbc.Alert(summary.text(), color="secondary", className="py-1 mb-0"), no_update
        color = "warning" if summary.findings else "success"
        return dbc.Alert(summary.text(), color=color, className="py-1 mb-0"), {"ts": time.time()}

    @app.callback(
        Output("extract-crosscheck-all-poll", "disabled"),
        Output("extract-crosscheck-all-status", "children"),
        Input("extract-crosscheck-all", "n_clicks"),
        prevent_initial_call=True,
    )
    def _crosscheck_all(n):
        if not n:
            return no_update, no_update
        if not ai_runner.start_crosscheck(get_project()):
            return True, dbc.Alert("A cross-check run is already in progress.", color="warning", className="py-1 mb-0")
        return False, dbc.Alert("Cross-checking every extraction…", color="info", className="py-1 mb-0")

    @app.callback(
        Output("extract-crosscheck-all-status", "children", allow_duplicate=True),
        Output("extract-crosscheck-all-poll", "disabled", allow_duplicate=True),
        Input("extract-crosscheck-all-poll", "n_intervals"),
        prevent_initial_call=True,
    )
    def _crosscheck_all_poll(_n):
        return _crosscheck_poll_result("crosscheck")

    @app.callback(
        Output("extract-crosscheck-llm-poll", "disabled"),
        Output("extract-crosscheck-llm-status", "children"),
        Input("extract-crosscheck-llm", "n_clicks"),
        State("extract-crosscheck-llm-mock", "value"),
        prevent_initial_call=True,
    )
    def _crosscheck_llm(n, mock):
        if not n:
            return no_update, no_update
        if not ai_runner.start_llm_crosscheck(get_project(), bool(mock)):
            return True, dbc.Alert("An LLM cross-check run is already in progress.", color="warning", className="py-1 mb-0")
        note = " (mock)" if mock else ""
        return False, dbc.Alert(f"LLM cross-check started{note}…", color="info", className="py-1 mb-0")

    @app.callback(
        Output("extract-crosscheck-llm-status", "children", allow_duplicate=True),
        Output("extract-crosscheck-llm-poll", "disabled", allow_duplicate=True),
        Input("extract-crosscheck-llm-poll", "n_intervals"),
        prevent_initial_call=True,
    )
    def _crosscheck_llm_poll(_n):
        return _crosscheck_poll_result("crosscheck-llm")

    def _crosscheck_poll_result(job_key: str):
        st = ai_runner.get_status(job_key)
        if st.get("running"):
            done, total = st.get("done", 0), st.get("total", 0)
            label = f"Cross-checking… {done}/{total}" if total else "Cross-checking…"
            return html.Small(label, className="text-muted"), False
        if st.get("error"):
            return dbc.Alert(f"Cross-check failed: {st['error']}", color="danger", className="py-1 mb-0"), True
        if st.get("summary"):
            return dbc.Alert(st["summary"], color="info", className="py-1 mb-0"), True
        return no_update, True

    def _extraction_started_alert(mock: Any, force: bool) -> Any:
        started = ai_runner.start_extraction(get_project(), bool(mock), force=force)
        msg = "AI extraction started…" if started else "Already running…"
        return dbc.Alert(msg, color="info", className="py-1 mb-0")

    @app.callback(
        Output("extract-ai-force-confirm", "displayed"),
        Output("extract-ai-poll", "disabled"),
        Output("extract-ai-status", "children"),
        Input("extract-ai-run", "n_clicks"),
        State("extract-ai-mock", "value"),
        State("extract-ai-force", "value"),
        prevent_initial_call=True,
    )
    def _ai_run(n, mock, force):
        if not n:
            return no_update, no_update, no_update
        if force:  # hand off to the confirm dialog; the run starts in _ai_run_forced
            return True, no_update, no_update
        return False, False, _extraction_started_alert(mock, False)

    @app.callback(
        Output("extract-ai-poll", "disabled", allow_duplicate=True),
        Output("extract-ai-status", "children", allow_duplicate=True),
        Input("extract-ai-force-confirm", "submit_n_clicks"),
        State("extract-ai-mock", "value"),
        prevent_initial_call=True,
    )
    def _ai_run_forced(n, mock):
        if not n:
            return no_update, no_update
        return False, _extraction_started_alert(mock, True)

    @app.callback(
        Output("extract-clear-mock-status", "children"),
        Output("extract-refresh", "data", allow_duplicate=True),
        Input("extract-clear-mock", "submit_n_clicks"),
        prevent_initial_call=True,
    )
    def _clear_mock(n):
        if not n:
            return no_update, no_update
        project = get_project()
        cleared = project.db.clear_mock_ai_extractions(project.project_id)
        return dbc.Alert(f"Cleared {cleared} mock AI extraction row(s).", color="success", className="py-1 mb-0"), {"ts": time.time()}

    @app.callback(
        Output("extract-ai-status", "children", allow_duplicate=True),
        Output("extract-ai-poll", "disabled", allow_duplicate=True),
        Output("extract-refresh", "data"),
        Output("tmpl-prompt-ver-select", "options", allow_duplicate=True),
        Output("tmpl-prompt-ver-b", "options", allow_duplicate=True),
        Input("extract-ai-poll", "n_intervals"),
        prevent_initial_call=True,
    )
    def _ai_poll(_n):
        st = ai_runner.get_status("extraction")
        if st.get("running"):
            done, total = st.get("done", 0), st.get("total", 0)
            pct = int(done / total * 100) if total else 0
            bar = dbc.Progress(value=pct, label=f"{done}/{total}", striped=True, animated=True, className="mt-1")
            return html.Div(["Running AI extraction…", bar]), False, no_update, no_update, no_update
        if st.get("error"):
            return dbc.Alert(f"AI extraction failed: {st['error']}", color="danger", className="py-1 mb-0"), True, no_update, no_update, no_update
        if st.get("started") and st.get("summary"):
            # A run may have just snapshotted a new prompt version — refresh both dropdowns.
            from ailr.ui.template_view import _extraction_prompt_version_options

            opts = _extraction_prompt_version_options()
            return dbc.Alert(st["summary"], color="success", className="py-1 mb-0"), True, {"ts": time.time()}, opts, opts
        return no_update, True, no_update, no_update, no_update

    # Render the currently-open paper. Driven purely by the stored source id (+ reviewer / AI-refresh)
    # — there is no positional index and no "which button fired" logic, so a page re-mount can't
    # mis-navigate. The action buttons live in a SEPARATE callback (_actions) below.
    @app.callback(
        Output("extract-source-card", "children"),
        Output("extract-form-container", "children"),
        Output("extract-ai-panel", "children"),
        Output("extract-submit", "disabled"),
        Output("extract-save", "disabled"),
        Output("extract-feedback", "children"),
        Output("extract-ai-values", "data"),
        Output("extract-release-wrap", "style"),
        Output("extract-ai-grids", "data"),
        Output("extract-useall-wrap", "style"),
        Output("extract-ai-versions", "data"),
        Output("extract-useall-version", "options"),
        Output("extract-useall-version", "value"),
        Input("extract-store", "data"),
        Input("shared-reviewer", "value"),
        Input("extract-refresh", "data"),
    )
    def _render(store, reviewer, _refresh):
        project = get_project()
        db = project.db
        rid = (reviewer or "").strip()
        sid = (store or {}).get("sid")

        hidden, shown = {"display": "none"}, {"display": "inline-block"}
        # The fill-all row holds a picker beside its button, so it lays out as a flex row.
        useall_shown = {"display": "flex", "alignItems": "center"}
        blank_useall = ({}, hidden, {}, [], None)  # ai_grids, wrap style, versions, options, value
        if not sid:
            hint = html.Div("Open a paper from the Full-text review page to extract it.", className="text-muted")
            return "", hint, "", True, True, "", {}, hidden, *blank_useall
        src = db.get_source(int(sid))
        if src is None:
            return "", html.Div("That paper is no longer available.", className="text-muted"), "", True, True, "", {}, hidden, *blank_useall

        if not rid:
            return (_source_card(project.root, src),
                    dbc.Alert("Enter your reviewer ID above to begin.", color="info"),
                    "", True, True, "", {}, hidden, *blank_useall)

        fields = compose_schema(project.root / project.config.extraction.schema_path)
        workflow = project.config.extraction.workflow

        # Fetched once and handed to the AI panel, which used to fetch its own copy.
        ai_rows = db.list_extractions(src.id, extractor_type="ai")

        # Read-only: another reviewer has claimed it (verify), or all required reviewers have
        # submitted (independent). Show each relevant reviewer's table; Save/Submit off.
        locked, display_ids = _compute_locked(db, src, rid, workflow)
        if locked:
            return (_source_card(project.root, src),
                    html.Div([_claim_notice(workflow, display_ids),
                              _readonly_tables(db, src, display_ids, [f for f in fields if f.verify])]),
                    _ai_panel(db, src, workflow, rid, ai_rows=ai_rows, fields=fields),
                    True, True, "", {}, hidden, *blank_useall)

        ai_data: dict[str, Any] | None = None
        unreadable: dict[str, str] = {}
        if workflow == "verify":
            ai_data, unreadable = _readable_ai_data(fields, _ai_data_from_rows(ai_rows))
        # Only the version picker needs the retired runs up front; elsewhere the AI panel fetches
        # them itself, and it may bail out before it gets that far.
        superseded = db.list_superseded_ai_runs(src.id) if ai_data else None
        # Editable fields prefill from THIS reviewer's saved values (overriding AI); the AI value
        # stays visible as the "AI proposed" reference. Latest row wins (ORDER BY id).
        human_data = {
            r["field_name"]: r["value"]
            for r in db.list_extractions(src.id, extractor_type="human")
            if r.get("extractor_id") == rid
        }
        ai_values = {k: (v["value"] if isinstance(v, dict) and "value" in v else v) for k, v in (ai_data or {}).items()}
        prefill_data = {**ai_values, **human_data}

        verify_fields = [f for f in fields if f.verify]
        # You hold this paper as soon as a draft exists (see other_human_extracted); offer a way out
        # of that claim until you submit, after which the extraction is final.
        can_release = workflow == "verify" and bool(human_data) and not db.has_submitted(src.id, rid)

        versions, version_options = _ai_versions(superseded or [], verify_fields, ai_data)
        current = versions.get("current", {})

        return (_source_card(project.root, src),
                _build_form(verify_fields, prefill_data=prefill_data, ai_data=ai_data, unreadable=unreadable),
                _ai_panel(db, src, workflow, rid, ai_rows=ai_rows, superseded=superseded, fields=fields),
                False, False, "",
                current.get("values", {}),
                shown if can_release else hidden,
                current.get("grids", {}),
                useall_shown if versions else hidden,
                versions,
                version_options,
                "current" if versions else None)

    # Submit first lists the verified fields left empty that need a look; the reviewer goes back or
    # confirms, and only the go store submits. In independent mode the AI stays hidden until submit.
    @app.callback(
        Output("extract-submit-go", "data"),
        Output("extract-confirm-modal", "is_open"),
        Output("extract-confirm-body", "children"),
        Output("extract-confirm-pending", "data"),
        Input("extract-submit", "n_clicks"),
        State("extract-store", "data"),
        State("shared-reviewer", "value"),
        State({"type": "ex-value", "field": ALL}, "value"),
        State({"type": "ex-value", "field": ALL}, "id"),
        State({"type": "ex-grid", "field": ALL}, "rowData"),
        State({"type": "ex-grid", "field": ALL}, "id"),
        prevent_initial_call=True,
    )
    def _check_before_submit(n, store, reviewer, val_values, val_ids, grid_rows, grid_ids):
        if not n:
            return no_update, no_update, no_update, no_update
        go = {"ts": time.time(), "confirmed": []}
        sid = (store or {}).get("sid")
        if not sid or not (reviewer or "").strip():
            return go, False, no_update, []
        project = get_project()
        src = project.db.get_source(int(sid))
        fields = compose_schema(project.root / project.config.extraction.schema_path)
        if src is None or _missing_form_fields(fields, val_ids, grid_ids):
            return go, False, no_update, []  # the action callback reports these
        gaps = _submit_gaps(project, src, fields, val_values, val_ids, grid_rows, grid_ids)
        if not gaps:
            return go, False, no_update, []
        return no_update, True, _gap_list(gaps), [g.field for g in gaps]

    @app.callback(
        Output("extract-submit-go", "data", allow_duplicate=True),
        Output("extract-confirm-modal", "is_open", allow_duplicate=True),
        Input("extract-confirm-submit", "n_clicks"),
        Input("extract-confirm-back", "n_clicks"),
        State("extract-confirm-pending", "data"),
        prevent_initial_call=True,
    )
    def _confirm_submit(go_on, back, pending):
        if ctx.triggered_id == "extract-confirm-submit" and go_on:
            return {"ts": time.time(), "confirmed": list(pending or [])}, False
        return no_update, False

    # Buttons that act on the open paper. Submit / move / duplicate finish the paper and return to the
    # full-text list; Save persists a draft and stays put. Each is gated on its own n_clicks so a
    # fresh-mount callback fire can't trigger an action.
    @app.callback(
        Output("extract-store", "data", allow_duplicate=True),
        Output("extract-feedback", "children", allow_duplicate=True),
        Output("tabs", "data", allow_duplicate=True),
        Input("extract-submit-go", "data"),
        Input("extract-save", "n_clicks"),
        Input("extract-move-ft", "n_clicks"),
        Input("extract-move-screen", "n_clicks"),
        Input("extract-duplicate", "n_clicks"),
        Input("extract-release", "submit_n_clicks"),
        State("extract-store", "data"),
        State("shared-reviewer", "value"),
        State({"type": "ex-value", "field": ALL}, "value"),
        State({"type": "ex-value", "field": ALL}, "id"),
        State({"type": "ex-quote", "field": ALL}, "value"),
        State({"type": "ex-quote", "field": ALL}, "id"),
        State({"type": "ex-grid", "field": ALL}, "rowData"),
        State({"type": "ex-grid", "field": ALL}, "id"),
        prevent_initial_call=True,
    )
    def _actions(submit, save, move_ft, move_screen, dup, release, store, reviewer,
                 val_values, val_ids, quote_values, quote_ids, grid_rows, grid_ids):
        trigger = ctx.triggered_id
        rid = (reviewer or "").strip()
        sid = (store or {}).get("sid")
        if not rid or not sid:
            return no_update, no_update, no_update
        project = get_project()
        db = project.db
        src = db.get_source(int(sid))
        if src is None:
            return no_update, no_update, no_update
        fields = compose_schema(project.root / project.config.extraction.schema_path)
        workflow = project.config.extraction.workflow

        if (trigger == "extract-save" and save) or (trigger == "extract-submit-go" and submit):
            locked, _ = _compute_locked(db, src, rid, workflow)
            if locked:
                return no_update, no_update, no_update
            # The form on screen was built from the schema as it stood when the page rendered. If the
            # variables were edited since (Protocol tab, another window), the new fields have no widget
            # and would be written as null — refuse rather than silently wipe them.
            missing = _missing_form_fields(fields, val_ids, grid_ids)
            if missing:
                return no_update, dbc.Alert(
                    f"The extraction variables changed since this paper was opened, and the form has no input for: "
                    f"{', '.join(missing)}. Go back to the full-text list and reopen it before saving.",
                    color="danger", className="py-1 mb-0",
                ), no_update

        if trigger == "extract-save" and save:
            _save_extraction(db, src, rid, fields, val_values, val_ids, quote_values, quote_ids, grid_rows, grid_ids, include_autoaccept=False)
            return no_update, "Draft saved.", no_update

        if trigger == "extract-submit-go" and submit:
            ai_rows = {r["field_name"]: r for r in db.list_extractions(src.id, extractor_type="ai")}
            confirmed = submit.get("confirmed") if isinstance(submit, dict) else None
            with db._conn.transaction():  # saved rows that never got marked submitted read as a draft
                _save_extraction(db, src, rid, fields, val_values, val_ids, quote_values, quote_ids, grid_rows, grid_ids, ai_rows=ai_rows, include_autoaccept=True)
                db.mark_extraction_submitted(src.id, rid, confirmed_empty=confirmed)
            return no_update, no_update, "full_text"

        if trigger == "extract-move-ft" and move_ft:
            # One commit: clearing the votes but keeping the reconciliation would leave a final
            # decision standing on no vote at all.
            with db._conn.transaction():
                db.delete_stage_decisions(src.id, "full_text", reviewer_type="human")
                db.delete_reconciliations_for_source(src.id, "full_text_screening")
                db.insert_screening_action(src.id, rid, action="move_to_full_text")
            return {"sid": None}, no_update, "full_text"

        if trigger == "extract-move-screen" and move_screen:
            with db._conn.transaction():
                db.delete_all_screening_decisions(src.id, reviewer_type="human")
                db.delete_reconciliations_for_source(src.id)
                db.insert_screening_action(src.id, rid or "?", action="move_to_screening")
            return {"sid": None}, no_update, "full_text"

        if trigger == "extract-duplicate" and dup:
            db.mark_source_duplicate(src.id, True)
            return {"sid": None}, no_update, "full_text"

        if trigger == "extract-release" and release:
            # Deleting this reviewer's rows drops the claim (other_human_extracted finds nothing),
            # so the paper goes back to being available to anyone.
            if not db.has_submitted(src.id, rid):
                db.delete_reviewer_extractions(src.id, rid)
            return {"sid": None}, no_update, "full_text"

        return no_update, no_update, no_update

    # "Changed from AI" highlight, recomputed in the browser on every keystroke. Kept clientside on
    # purpose: it must not re-render the form (that would replace what you are typing with a
    # database read-back). Matching is by field name, not by list position, so the two
    # pattern-matching groups do not have to line up.
    app.clientside_callback(
        """
        function(values, aiValues, valueIds, diffIds, badgeIds) {
            const ai = aiValues || {};
            const current = {};
            (valueIds || []).forEach(function (id, i) { current[id.field] = (values || [])[i]; });
            const norm = function (v) { return (v === null || v === undefined) ? "" : String(v).trim(); };
            const changed = function (field) {
                if (!Object.prototype.hasOwnProperty.call(ai, field)) return false;
                return norm(current[field]) !== norm(ai[field]);
            };
            return [
                (diffIds || []).map(function (id) {
                    return changed(id.field)
                        ? {borderLeft: "3px solid #f0ad4e", paddingLeft: "8px"}
                        : {};
                }),
                (badgeIds || []).map(function (id) {
                    return changed(id.field) ? {} : {display: "none"};
                }),
            ];
        }
        """,
        Output({"type": "ex-diff", "field": ALL}, "style"),
        Output({"type": "ex-diffbadge", "field": ALL}, "style"),
        Input({"type": "ex-value", "field": ALL}, "value"),
        # An Input, not a State: the form and this store are filled by the same render, and the
        # highlight has to recompute once the AI values land.
        Input("extract-ai-values", "data"),
        State({"type": "ex-value", "field": ALL}, "id"),
        State({"type": "ex-diff", "field": ALL}, "id"),
        State({"type": "ex-diffbadge", "field": ALL}, "id"),
    )

    # "Use AI rows" shares this callback rather than adding a duplicate output on the same grids.
    @app.callback(
        Output({"type": "ex-grid", "field": ALL}, "rowData"),
        Input({"type": "ex-addrow", "field": ALL}, "n_clicks"),
        Input({"type": "ex-delrow", "field": ALL}, "n_clicks"),
        Input({"type": "ex-usegrid", "field": ALL}, "n_clicks"),
        State({"type": "ex-grid", "field": ALL}, "rowData"),
        State({"type": "ex-grid", "field": ALL}, "selectedRows"),
        State({"type": "ex-grid", "field": ALL}, "id"),
        State("extract-ai-grids", "data"),
        prevent_initial_call=True,
    )
    def _edit_grid_rows(add_clicks, del_clicks, use_clicks, all_rows, all_selected, grid_ids, ai_grids):
        triggered = ctx.triggered_id
        # A freshly rendered form fires this callback with n_clicks=None; without the value check
        # that mount would add a phantom row.
        if not triggered or not ctx.triggered[0].get("value"):
            return [no_update] * len(grid_ids)
        out = []
        for rows, selected, gid in zip(all_rows, all_selected, grid_ids):
            rows = [_with_row_key(r) for r in (rows or [])]
            if gid["field"] != triggered["field"]:
                out.append(rows)
                continue
            if triggered["type"] == "ex-addrow":
                rows.append(_with_row_key({}))
            elif triggered["type"] == "ex-usegrid":
                rows = [_with_row_key(r) for r in (ai_grids or {}).get(gid["field"], [])]
            else:
                drop = {r.get(_ROW_KEY) for r in (selected or []) if r.get(_ROW_KEY)}
                rows = [r for r in rows if r.get(_ROW_KEY) not in drop]
            out.append(rows)
        return out

    # Per-field "Use": drop AI's value into the widget. Nothing is written until Save/Submit, so a
    # mis-click is undone by reopening the paper.
    @app.callback(
        Output({"type": "ex-value", "field": MATCH}, "value", allow_duplicate=True),
        Input({"type": "ex-use", "field": MATCH}, "n_clicks"),
        State({"type": "ex-use", "field": MATCH}, "id"),
        State("extract-ai-values", "data"),
        prevent_initial_call=True,
    )
    def _use_ai_field(n, btn_id, ai_values):
        if not n:
            return no_update
        value = (ai_values or {}).get(btn_id["field"])
        return no_update if value is None else value

    # Same idea for a cross-check suggestion. Read live rather than cached in a Store: suggestions
    # change whenever the check is re-run, and one click per field is not worth a page-wide payload.
    @app.callback(
        Output({"type": "ex-value", "field": MATCH}, "value", allow_duplicate=True),
        Input({"type": "cc-use", "field": MATCH}, "n_clicks"),
        State({"type": "cc-use", "field": MATCH}, "id"),
        State("extract-store", "data"),
        prevent_initial_call=True,
    )
    def _use_suggested_value(n, btn_id, store):
        sid = (store or {}).get("sid")
        if not n or not sid:
            return no_update
        findings = get_project().db.cross_checks_by_field(int(sid)).get(btn_id["field"]) or []
        for f in findings:
            if f.get("suggested_value"):
                return f["suggested_value"]
        return no_update

    @app.callback(
        Output("extract-useall", "message"),
        Input("extract-useall-version", "value"),
        Input("extract-ai-versions", "data"),
    )
    def _useall_message(version, versions):
        chosen = (versions or {}).get(version or "current") or {}
        n = len(chosen.get("values") or {}) + len(chosen.get("grids") or {})
        return (
            f"Replace {n} field(s) on this form with the values from {chosen.get('label', 'the AI run')}? "
            "Fields that run left empty are not touched, and nothing is written to the database "
            "until you click Save draft or Submit."
        )

    # Same thing for the whole form at once, behind a confirm dialog. Fields the chosen run left
    # empty keep whatever is in them: blanking those would be the one edit that is tedious to redo.
    @app.callback(
        Output({"type": "ex-value", "field": ALL}, "value", allow_duplicate=True),
        Output({"type": "ex-grid", "field": ALL}, "rowData", allow_duplicate=True),
        Input("extract-useall", "submit_n_clicks"),
        State("extract-useall-version", "value"),
        State("extract-ai-versions", "data"),
        State({"type": "ex-value", "field": ALL}, "id"),
        State({"type": "ex-grid", "field": ALL}, "id"),
        prevent_initial_call=True,
    )
    def _use_ai_all(submit, version, versions, value_ids, grid_ids):
        if not submit:
            return [no_update] * len(value_ids), [no_update] * len(grid_ids)
        chosen = (versions or {}).get(version or "current") or {}
        ai_values, ai_grids = chosen.get("values") or {}, chosen.get("grids") or {}
        values = [ai_values.get(i["field"], no_update) for i in value_ids]
        grids = [
            [_with_row_key(r) for r in ai_grids[i["field"]]] if i["field"] in ai_grids else no_update
            for i in grid_ids
        ]
        return values, grids


def reader_body(project: Any, sid: int, mode: str) -> Any:
    """The full-text reader pane (PDF iframe or rendered markdown). Shared with the consensus
    comparison view; height:100% fills the flex pane it sits in."""
    src = project.db.get_source(int(sid))
    if src is None:
        return ""
    if mode == "pdf" and src.pdf_path:
        return html.Iframe(src=f"/pdf/{sid}", style={"width": "100%", "height": "100%", "border": "none"})
    p = resolve_markdown_path(src.markdown_path, project.root, src.id)
    md_text = p.read_text(encoding="utf-8") if p else None
    if not md_text:
        if mode == "pdf":
            return dbc.Alert("No PDF linked for this source.", color="warning")
        return dbc.Alert("No markdown yet for this source.", color="info")
    body = dcc.Markdown(md_text, style={"height": "100%", "overflow": "auto"})
    if mode == "pdf":
        return html.Div([html.Small("No PDF linked for this source, so its markdown is shown.", className="text-muted d-block mb-1"), body],
                        style={"height": "100%", "display": "flex", "flexDirection": "column"})
    return body


def _source_card(root: Path, src: Source) -> Any:
    meta = []
    if src.year:
        meta.append(str(src.year))
    if src.journal:
        meta.append(src.journal)
    if src.doi:
        meta.append(f"DOI: {src.doi}")
    authors = format_authors(src.authors) if src.authors else ""
    return dbc.Card(
        dbc.CardBody(
            [
                html.H6(f"#{src.id}  {src.title}", className="mb-1"),
                html.P(" • ".join(meta), className="text-muted small mb-1"),
                html.P(authors, className="text-muted small mb-1") if authors else None,
                html.Small("Bibliographic fields above come from the imported record (not AI-extracted).", className="text-muted fst-italic"),
                html.Div(
                    [
                        dbc.Button("History", id={"type": "extract-history-btn", "source": src.id}, size="sm", color="link", className="p-0 me-3"),
                        dbc.Button("Tags", id={"type": "extract-tag-btn", "source": src.id}, size="sm", color="link", className="p-0 me-3"),
                        dbc.Button("Note", id={"type": "extract-note-btn", "source": src.id}, size="sm", color="link", className="p-0 me-3"),
                    ],
                    className="mt-1",
                ),
            ],
            className="py-2",
        )
    )


def _build_form(fields: list[FieldSpec], prefill_data: dict[str, Any] | None = None, ai_data: dict[str, Any] | None = None,
                unreadable: dict[str, str] | None = None) -> list[Any]:
    return [_field_block(f, prefill_data, ai_data, (unreadable or {}).get(f.name)) for f in fields]


def _unreadable_note(raw: str | None) -> Any:
    if raw is None:
        return None
    return dbc.Alert(
        [
            html.Div("The AI's value for this field could not be read, so nothing was filled in from it. "
                     "Enter it from the paper, or re-run AI extraction for this paper. What the AI returned:"),
            html.Pre(raw, className="mb-0 mt-1",
                     style={"whiteSpace": "pre-wrap", "maxHeight": "12rem", "overflowY": "auto", "fontSize": "0.75rem"}),
        ],
        color="warning",
        className="py-2 px-3 small",
    )


def _ai_compare_values(fields: list[FieldSpec], ai_data: dict[str, Any] | None) -> dict[str, Any]:
    """Flat {dotted field: AI value} in the same shape the widget holds, so the clientside
    diff callback can compare by string. List-of-object (ag-grid) is left out: its editor
    is not a plain input, so it has no clientside comparison."""
    out: dict[str, Any] = {}
    if not ai_data:
        return out
    for f in fields:
        cell = ai_data.get(f.name)
        if f.type == "object":
            sub = cell if isinstance(cell, dict) else {}
            for s in f.fields or []:
                v, _ = _unwrap_cell(sub.get(s.name))
                if v is not None:
                    out[f"{f.name}.{s.name}"] = v
            continue
        if f.type == "list" and f.item_type == "object":
            continue
        v, _ = _unwrap_cell(cell)
        if f.type == "list":
            text = "\n".join(_ai_list_items(v)) if isinstance(v, list) else ""
            if text:
                out[f.name] = text
        elif v is not None:
            out[f.name] = v
    return out


def _ai_grid_rows(fields: list[FieldSpec], ai_data: dict[str, Any] | None) -> dict[str, list[dict]]:
    """AI's rows per list-of-object field, already in ag-grid rowData shape, so the "Use AI rows"
    buttons can refill a grid without another database read."""
    out: dict[str, list[dict]] = {}
    if not ai_data:
        return out
    for f in fields:
        if not (f.type == "list" and f.item_type == "object"):
            continue
        v, _ = _unwrap_cell(ai_data.get(f.name))
        if isinstance(v, list) and v:
            out[f.name] = [_with_row_key(_flatten_list_item(it, f.item_fields or [])) for it in v]
    return out


def _ai_versions(superseded: list[dict], fields: list[FieldSpec], ai_data: dict[str, Any] | None) -> tuple[dict, list[dict]]:
    """Fillable values for the current AI run and every run a re-run retired, newest first.
    Old runs are matched to the CURRENT schema by field name, so fields added since simply have
    nothing to fill and fields dropped since are ignored."""
    if not ai_data:
        return {}, []
    versions = {"current": {
        "label": "the current AI run",
        "values": _ai_compare_values(fields, ai_data),
        "grids": _ai_grid_rows(fields, ai_data),
    }}
    options = [{"label": "Current AI run", "value": "current"}]
    for i, run in enumerate(superseded):
        data, _ = _readable_ai_data(fields, _ai_data_from_rows(run["rows"]))
        key = f"run{i}"
        versions[key] = {
            "label": f"the AI run of {run['timestamp']}",
            "values": _ai_compare_values(fields, data),
            "grids": _ai_grid_rows(fields, data),
        }
        options.append({"label": f"Earlier run: {run['timestamp']}", "value": key})
    return versions, options


def _use_ai_button(field: str, label: str = "Use", btn_type: str = "ex-use") -> Any:
    """Fills this field's widget from the AI store. Never writes: Save/Submit still decides."""
    return dbc.Button(
        label,
        id={"type": btn_type, "field": field},
        size="sm",
        color="link",
        className="p-0 ms-2 align-baseline",
        style={"fontSize": "0.75rem"},
    )


def _field_block(field: FieldSpec, prefill_data: dict[str, Any] | None, ai_data: dict[str, Any] | None,
                 unreadable: str | None = None) -> Any:
    if field.type == "object":
        pre_sub = prefill_data.get(field.name) if prefill_data else None
        if not isinstance(pre_sub, dict):
            pre_sub = None
        ai_sub = ai_data.get(field.name) if ai_data else None
        if not isinstance(ai_sub, dict):
            ai_sub = None
        inner = [
            _leaf_widget(
                sub,
                dotted=f"{field.name}.{sub.name}",
                prefill_cell=(pre_sub or {}).get(sub.name),
                ai_cell=(ai_sub or {}).get(sub.name),
            )
            for sub in field.fields or []
        ]
        return dbc.Card(
            dbc.CardBody([html.H6(field.name), _desc(field), _unreadable_note(unreadable)] + inner),
            className="mb-2",
        )

    if field.type == "list" and field.item_type == "object":
        ai_val, _ = _unwrap_cell(ai_data.get(field.name) if ai_data else None)
        item_fields = field.item_fields or []
        column_defs = [{"field": s.name, "editable": True, "tooltipField": s.name} for s in item_fields]
        prefill_rows: list[dict] = []
        src_list = prefill_data.get(field.name) if prefill_data else None
        if isinstance(src_list, list):
            prefill_rows = [_with_row_key(_flatten_list_item(item, item_fields)) for item in src_list]
        return dbc.Card(
            dbc.CardBody(
                [
                    html.H6(f"{field.name} (list of objects)"),
                    _desc(field),
                    _unreadable_note(unreadable),
                    dag.AgGrid(
                        id={"type": "ex-grid", "field": field.name},
                        columnDefs=column_defs,
                        rowData=prefill_rows,
                        # wrapText + autoHeight so long values show in full (rows grow); minWidth keeps
                        # each column readable, so many-column fields scroll sideways instead of cramming.
                        defaultColDef={"editable": True, "resizable": True, "sortable": True, "wrapText": True, "autoHeight": True, "minWidth": 150},
                        dashGridOptions={
                            "rowSelection": {"mode": "multiRow", "checkboxes": True, "headerCheckbox": True, "enableClickSelection": False},
                            "domLayout": "autoHeight",
                        },
                        columnSize="sizeToFit",
                        style={"height": None},
                    ),
                    html.Div(
                        [
                            dbc.Button(
                                "+ Add row",
                                id={"type": "ex-addrow", "field": field.name},
                                size="sm",
                                color="secondary",
                                outline=True,
                                className="me-2",
                            ),
                            dbc.Button(
                                "Delete selected",
                                id={"type": "ex-delrow", "field": field.name},
                                size="sm",
                                color="danger",
                                outline=True,
                            ),
                            # Replaces every row with AI's, so it only makes sense when AI has rows.
                            _use_ai_button(field.name, "Use AI rows", btn_type="ex-usegrid")
                            if isinstance(ai_val, list) and ai_val else None,
                        ],
                        className="mt-2",
                    ),
                    _ai_grid_reference(ai_val, item_fields),
                ]
            ),
            className="mb-2",
        )

    if field.type == "list":
        ai_val, ai_quote = _unwrap_cell(ai_data.get(field.name) if ai_data else None)
        prefill_text = ""
        src_list = prefill_data.get(field.name) if prefill_data else None
        if isinstance(src_list, list):
            prefill_text = "\n".join(str(v) for v in src_list)
        ai_text = "\n".join(_ai_list_items(ai_val))
        differs = bool(ai_text) and prefill_text.strip() != ai_text.strip()
        return dbc.Card(
            dbc.CardBody(
                html.Div(
                    [
                        html.H6(f"{field.name} (list of {field.item_type})"),
                        _desc(field),
                        _unreadable_note(unreadable),
                        dbc.Textarea(
                            id={"type": "ex-value", "field": field.name},
                            placeholder="one item per line",
                            style={"height": "80px"},
                            value=prefill_text,
                        ),
                        _ai_list_reference(field.name, ai_val, ai_quote, differs),
                    ],
                    id={"type": "ex-diff", "field": field.name},
                    style=_DIFF_STYLE if differs else {},
                )
            ),
            className="mb-2",
        )

    return dbc.Card(
        dbc.CardBody(
            _leaf_widget(
                field,
                dotted=field.name,
                prefill_cell=prefill_data.get(field.name) if prefill_data else None,
                ai_cell=ai_data.get(field.name) if ai_data else None,
            )
        ),
        className="mb-2",
    )


def _number_like(v: Any) -> bool:
    """Whether v can sit in a type='number' input (numbers, numeric strings, or empty)."""
    if v is None or v == "":
        return True
    if isinstance(v, bool):
        return False
    try:
        float(v)
        return True
    except (ValueError, TypeError):
        return False


def _unwrap_cell(cell: Any) -> tuple[Any, Any]:
    """Extract (value, quote) from an AI cell that may be wrapped as {value, quote} or raw."""
    if isinstance(cell, dict) and "value" in cell:
        return cell.get("value"), cell.get("quote")
    return cell, None


def _strip_nested_quotes(v: Any, quotes: list) -> Any:
    """Unwrap {value, quote} wrappers at any depth for a clean value display; the
    collected quotes go into one collapsible block instead of bloating the JSON."""
    if isinstance(v, dict) and "value" in v:
        if v.get("quote"):
            quotes.append(v["quote"])
        return _strip_nested_quotes(v.get("value"), quotes)
    if isinstance(v, dict):
        return {k: _strip_nested_quotes(x, quotes) for k, x in v.items()}
    if isinstance(v, list):
        return [_strip_nested_quotes(x, quotes) for x in v]
    return v


def _with_row_key(row: Any) -> dict:
    row = dict(row) if isinstance(row, dict) else {}
    row.setdefault(_ROW_KEY, uuid.uuid4().hex[:8])
    return row


def _clean_grid_rows(rows: Any) -> list[dict]:
    """Drop the internal row key and any row the reviewer left completely empty (an added row
    they never filled in), so blank objects never reach the database."""
    out: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        cleaned = {k: v for k, v in row.items() if k != _ROW_KEY}
        if any(str(v).strip() for v in cleaned.values() if v is not None):
            out.append(cleaned)
    return out


def _flatten_list_item(item: Any, item_fields: list[FieldSpec]) -> dict:
    """For ag-grid prefill: AI may return [{name: {value:..,quote:..}, ...}]; flatten to {name: value}."""
    if not isinstance(item, dict):
        return {}
    out: dict = {}
    for f in item_fields:
        cell = item.get(f.name)
        v, _q = _unwrap_cell(cell)
        out[f.name] = v
    return out


def _split_quotes(quotes: Any) -> list[str]:
    """One field can carry several quotes stacked in its single source_quote cell."""
    out: list[str] = []
    for q in (quotes if isinstance(quotes, list) else [quotes]):
        if not q:
            continue
        out.extend(part.strip() for part in str(q).split(QUOTE_SEPARATOR) if part.strip())
    return out


def _quote_details(quotes: Any) -> Any:
    qs = _split_quotes(quotes)
    if not qs:
        return None
    label = "AI quote" if len(qs) == 1 else f"AI quotes ({len(qs)})"
    return html.Details(
        [html.Summary(html.Small(label, className="text-muted"))]
        + [html.Small(f"“{q}”", className="text-muted d-block fst-italic ms-3") for q in qs],
        open=True,
    )


def _ai_list_items(ai_val: Any) -> list[str]:
    if not isinstance(ai_val, list):
        return []
    return [str(_unwrap_cell(v)[0]) for v in ai_val if _unwrap_cell(v)[0] not in (None, "")]


def _ai_list_reference(field_name: str, ai_val: Any, ai_quote: Any = None, differs: bool = False) -> Any:
    """Read-only 'AI proposed' line for a list-of-string field (matches the leaf widget's reference).
    The quote renders even when AI proposed nothing, so an empty value never hides its evidence."""
    items = _ai_list_items(ai_val)
    quote_block = _quote_details(ai_quote)
    if not items and quote_block is None:
        return None
    return html.Div([
        html.Small(
            [
                _changed_badge(field_name, differs),
                "AI proposed: " + "; ".join(items),
                _use_ai_button(field_name),
            ],
            className="text-muted d-block fst-italic mt-1",
        ) if items else None,
        quote_block,
    ])


def _changed_badge(dotted: str, differs: bool = False) -> Any:
    """'changed from AI' marker, shown/hidden by the clientside diff callback as you type."""
    return dbc.Badge(
        "changed from AI",
        id={"type": "ex-diffbadge", "field": dotted},
        color="warning",
        className="me-2",
        style={} if differs else {"display": "none"},
    )


def _ai_grid_reference(ai_val: Any, item_fields: list[FieldSpec]) -> Any:
    """Collapsible read-only 'AI proposed' table for a list-of-object field, so you can compare your
    edits against AI's original rows (the editable grid above is pre-filled but loses the reference)."""
    if not isinstance(ai_val, list) or not ai_val:
        return None

    def _cell(item: Any, name: str) -> Any:
        v, q = _unwrap_cell(item.get(name) if isinstance(item, dict) else None)
        parts: list[Any] = [] if v is None else [html.Div(str(v))]
        if q:
            parts.append(html.Div(f"“{q}”", className="text-muted fst-italic", style={"fontSize": "0.7rem"}))
        return html.Td(parts, style={"whiteSpace": "pre-wrap", "fontSize": "0.75rem"})

    head = html.Thead(html.Tr([html.Th(s.name) for s in item_fields]))
    body = html.Tbody([html.Tr([_cell(it, s.name) for s in item_fields]) for it in ai_val])
    return html.Details(
        [
            html.Summary(html.Small("AI proposed (reference)", className="text-muted")),
            # Many wide columns (e.g. operationalization) overflow the pane; scroll horizontally inside
            # this container instead of pushing past the edge.
            html.Div(
                dbc.Table([head, body], bordered=True, size="sm", className="mt-1 mb-0", style={"fontSize": "0.75rem"}),
                style={"overflowX": "auto"},
            ),
        ],
        className="mt-1",
    )


def _leaf_widget(field: FieldSpec, dotted: str, prefill_cell: Any = None, ai_cell: Any = None) -> Any:
    label = html.Strong(field.name + (" *" if field.required else ""))
    ai_value, ai_quote = _unwrap_cell(ai_cell)
    # Editable widget shows the effective value (the human's saved value if any, else AI).
    pre_value, pre_quote = _unwrap_cell(prefill_cell)

    common: dict = {}
    if pre_value is not None:
        common["value"] = pre_value

    if field.type == "string" and field.enum:
        value_widget = dbc.Select(
            id={"type": "ex-value", "field": dotted},
            # The blank choice lets a reviewer clear a value the AI picked when the paper does not report it.
            options=[{"label": "(empty)", "value": ""}] + [{"label": e, "value": e} for e in field.enum],
            # dbc puts a hidden placeholder first that also holds "", and the browser shows it once "" is picked.
            placeholder="(empty)",
            **common,
        )
    elif field.type in ("integer", "number"):
        # A number input can't hold a non-numeric value (e.g. AI wrote "NR"); the browser logs
        # "value cannot be parsed". Fall back to a text box so the value still shows and stays editable.
        if _number_like(pre_value):
            value_widget = dbc.Input(
                id={"type": "ex-value", "field": dotted},
                type="number",
                step=1 if field.type == "integer" else "any",
                **common,
            )
        else:
            value_widget = dbc.Input(id={"type": "ex-value", "field": dotted}, type="text", **common)
    elif field.type == "boolean":
        value_widget = dbc.Checkbox(
            id={"type": "ex-value", "field": dotted},
            value=bool(pre_value) if pre_value is not None else False,
        )
    else:
        value_widget = dbc.Textarea(
            id={"type": "ex-value", "field": dotted},
            style={"height": "60px"},
            **common,
        )

    differs = (
        ai_value is not None
        and pre_value is not None
        and str(pre_value).strip() != str(ai_value).strip()
    )

    ai_conf = ai_cell.get("confidence") if isinstance(ai_cell, dict) else None
    children: list[Any] = [label, _desc(field), value_widget]
    if ai_value is not None:
        children.append(
            html.Small(
                [
                    _changed_badge(dotted),
                    f"AI proposed: {ai_value}",
                    html.Span(f"  · conf {ai_conf}", className="fw-bold ms-1") if ai_conf is not None else None,
                    _use_ai_button(dotted),
                ],
                className="text-muted d-block",
                style={"fontStyle": "italic"},
            )
        )
    if ai_quote:
        children.append(_quote_details(ai_quote))
    children.append(
        dbc.Textarea(
            id={"type": "ex-quote", "field": dotted},
            placeholder="verbatim quote (optional)",
            style={"height": "44px"},
            className="mt-1",
            value=pre_quote or "",
        )
    )
    return html.Div(
        children,
        id={"type": "ex-diff", "field": dotted},
        className="mb-2",
        style=_DIFF_STYLE if differs else {},
    )


def _desc(field: FieldSpec) -> Any:
    if field.description:
        return html.P(field.description, className="text-muted small mb-1")
    return html.Span()


_ISSUE_LABEL = {
    "quote_not_found": "quote not found",
    "value_not_in_quote": "value not in quote",
    "invalid_enum": "not an allowed option",
    "empty_required": "required, empty",
}


def _finding_label(f: dict) -> str:
    if f.get("check_kind") == "llm":
        return f"LLM {f.get('verdict') or 'flagged'}"
    return _ISSUE_LABEL.get(f.get("issue_code"), "flagged")


def _finding_detail(f: dict, offer_fill: bool = False) -> Any:
    body: list[Any] = [html.Span(f.get("reason") or "")]
    if f.get("suggested_value"):
        body.append(html.Span([" Suggested: ", html.Code(str(f["suggested_value"]))]))
        if offer_fill:
            body.append(dbc.Button(
                "Use this value",
                id={"type": "cc-use", "field": f.get("field_name")},
                size="sm", color="link", className="p-0 ms-2",
            ))
    return html.Div(body, className="small text-muted ms-3")


def _crosscheck_badge(findings: list[dict] | None, fillable: bool = False) -> Any:
    """Advisory marker for one field. A cross-check never blocks anything, and quote misses in
    particular can come from PDF conversion artifacts, so this stays a prompt to look, not a verdict."""
    if not findings:
        return None
    flagged = [f for f in findings if (f.get("verdict") or "") != "agree"]
    if not flagged:
        return dbc.Badge("checked", color="light", className="ms-2 text-muted fw-normal")
    labels = ", ".join(dict.fromkeys(_finding_label(f) for f in flagged))
    # 'uncertain' from the LLM layer is weaker than a real disagreement: the paper did not settle it.
    color = "warning" if any(f.get("verdict") == "disagree" for f in flagged) else "secondary"
    # At most one fill button per field: two would collide on the same pattern-matching id.
    fill_at = next((i for i, f in enumerate(flagged) if fillable and f.get("suggested_value")), None)
    return html.Details(
        [
            html.Summary(
                dbc.Badge(labels, color=color, className="ms-2 fw-normal"),
                style={"display": "inline", "cursor": "pointer", "listStyle": "none"},
            ),
        ]
        + [_finding_detail(f, offer_fill=(i == fill_at)) for i, f in enumerate(flagged)],
        style={"display": "inline"},
    )


def _crosscheck_summary(findings: dict[str, list[dict]]) -> Any:
    """Panel-level line. Also the only place a field the AI never extracted can surface, since
    those have no row of their own to hang a badge on."""
    flagged = sorted(
        name for name, rows in findings.items()
        if any((r.get("verdict") or "") != "agree" for r in rows)
    )
    if not flagged:
        return html.Div("Cross-checked, nothing flagged.", className="small text-muted mb-2")
    return html.Div(
        [
            html.Span(f"Cross-check flagged {len(flagged)} field(s): ", className="fw-bold"),
            html.Span(", ".join(flagged)),
            html.Div("Advisory only. Quote misses can also come from PDF conversion, so check the paper before changing a value.",
                     className="text-muted fst-italic"),
        ],
        className="small mb-2",
    )


def _ai_row_block(row: dict, findings: list[dict] | None = None, fillable: set[str] | None = None) -> Any:
    """One field of an AI extraction: value, its quote(s), and confidence."""
    quotes: list = []
    clean = _strip_nested_quotes(row["value"], quotes)
    if row.get("source_quote"):
        quotes.insert(0, row["source_quote"])
    block: list[Any] = [
        html.Div([
            html.Strong(f"{row['field_name']}: "),
            html.Code(json.dumps(clean, ensure_ascii=False), style={"whiteSpace": "pre-wrap", "wordBreak": "break-word"}),
            _crosscheck_badge(findings, row["field_name"] in (fillable or set())),
        ]),
    ]
    if quotes:
        block.append(html.Div(_quote_details(quotes), className="ms-3"))
    meta = []
    if row.get("confidence") is not None:
        meta.append(f"confidence: {row['confidence']}")
    if row.get("page_or_section"):
        meta.append(f"@ {row['page_or_section']}")
    if meta:
        block.append(html.Div(" • ".join(meta), className="text-muted ms-3", style={"fontSize": "0.75rem"}))
    return html.Div(block, className="small mb-2")


def _superseded_ai_block(runs: list[dict]) -> Any:
    """Collapsed view of AI extractions a re-run replaced. They stay in the database, so a re-run
    that reads the paper differently can still be compared against what it replaced."""
    if not runs:
        return None
    # One collapsible per run, all inside one outer collapsible: re-running several times would
    # otherwise dump every version into the panel at once.
    body = [
        html.Details(
            [html.Summary(html.Small(f"Run of {run['timestamp']}", className="text-muted"))]
            + [_ai_row_block(r) for r in run["rows"]],
            className="ms-2 mt-1",
        )
        for run in runs
    ]
    label = "Earlier AI version" if len(runs) == 1 else f"Earlier AI versions ({len(runs)})"
    return html.Details(
        [html.Summary(html.Small(label, className="text-muted"))] + body,
        className="mt-2",
    )


def _ai_panel(db: Any, src: Source, workflow: str, rid: str, *,
              ai_rows: list[dict] | None = None, superseded: list[dict] | None = None,
              fields: list[FieldSpec] | None = None) -> Any:
    if ai_rows is None:
        ai_rows = db.list_extractions(src.id, extractor_type="ai")
    flag_check = db.get_flag_check(src.id, extractor_type="ai")
    if not ai_rows and not flag_check:
        return html.P("No AI extraction yet.", className="text-muted small")

    # In `independent` mode, AI is hidden until the current human submits.
    # In `verify` mode, AI is always shown (and Batch 2 will pre-fill the form from it).
    if workflow == "independent" and not db.has_submitted(src.id, rid):
        return dbc.Alert("AI extraction hidden until you submit (workflow: independent).", color="secondary")

    findings = db.cross_checks_by_field(src.id, target_type="ai")
    # A suggested value is a plain string, so it can only be dropped into a scalar widget; list and
    # object fields show the suggestion but leave the edit to you.
    fillable = {
        f.name for f in (fields or [])
        if f.verify and f.type in ("string", "integer", "number", "boolean")
    }
    items: list[Any] = [html.H6("AI extraction")]
    if findings:
        items.append(_crosscheck_summary(findings))
    items.extend(_ai_row_block(row, findings.get(row["field_name"]), fillable) for row in ai_rows)
    if flag_check:
        from ailr.tasks.extract import _derive_ft_decision
        from ailr.ui._common import criterion_names

        names = criterion_names()
        ft_decision = _derive_ft_decision(flag_check)
        header = [html.Span("flag_check", className="me-2")]
        if ft_decision:
            header.append(dbc.Badge(f"full-text: {ft_decision.upper()}", color=_DECISION_COLOR.get(ft_decision, "secondary")))
        items.append(html.H6(header, className="mt-2"))
        for fc in flag_check:
            verdict = (fc.get("verdict") or "").upper()
            tag = {"PASS": "[PASS]", "FAIL": "[FAIL]", "UNCERTAIN": "[?]"}.get(verdict, "")
            cid = fc.get("criterion_id") or ""
            conf = fc.get("confidence")
            title = f"{tag} {names.get(cid, cid)}" + (f"  (conf {conf})" if conf is not None else "")
            items.append(html.Div(title, className="small fw-bold mb-0"))
            if fc.get("reason"):
                items.append(html.Div(fc["reason"], className="small ms-3 mb-1"))
            if fc.get("quote"):
                items.append(html.Div(_quote_details(fc["quote"]), className="ms-3 mb-1"))
    # Fetched here, past the two early returns above, so a hidden panel costs no query for it.
    items.append(_superseded_ai_block(
        db.list_superseded_ai_runs(src.id) if superseded is None else superseded))
    return dbc.Card(dbc.CardBody(items), color="light")


def _expected_form_keys(fields: list[FieldSpec]) -> tuple[set[str], set[str]]:
    """The (ex-value, ex-grid) ids _build_form renders for these fields. Mirrors _field_block's
    four branches, so a change there must be reflected here."""
    values: set[str] = set()
    grids: set[str] = set()
    for f in fields:
        if f.type == "object":
            values.update(f"{f.name}.{sub.name}" for sub in f.fields or [])
        elif f.type == "list" and f.item_type == "object":
            grids.add(f.name)
        else:
            values.add(f.name)
    return values, grids


def _missing_form_fields(fields: list[FieldSpec], val_ids: list, grid_ids: list) -> list[str]:
    """Schema fields that _save_extraction would write but which have no widget on screen.
    Extra widgets are harmless (the save reads the schema, not the form), so this only looks
    for what is absent."""
    want_values, want_grids = _expected_form_keys([f for f in fields if f.verify])
    have_values = {i["field"] for i in val_ids if isinstance(i, dict)}
    have_grids = {i["field"] for i in grid_ids if isinstance(i, dict)}
    return sorted((want_values - have_values) | (want_grids - have_grids))


def _submit_gaps(project: Any, src: Source, fields: list[FieldSpec], val_values: list, val_ids: list,
                 grid_rows: list, grid_ids: list) -> list[Gap]:
    values = {vid["field"]: v for vid, v in zip(val_ids, val_values)}
    grids = {gid["field"]: r for gid, r in zip(grid_ids, grid_rows)}
    record = {f.name: _form_value(f, values, {}, grids) for f in fields if f.verify}
    if project.config.extraction.workflow != "verify":
        return field_gaps(fields, record, compare_ai=False)
    ai_data, unreadable = _readable_ai_data(fields, _ai_data_from_rows(project.db.list_extractions(src.id, extractor_type="ai")))
    return field_gaps(fields, record, ai_data, unreadable)


def _gap_list(gaps: list[Gap]) -> Any:
    def _ai(g: Gap) -> str:
        shown = show_value(g.value)
        return f" (AI: {shown[:120]}{'…' if len(shown) > 120 else ''})" if shown else ""

    return html.Div([
        html.P("These fields are empty. If the paper does not report them, submit anyway and they are recorded "
               "as confirmed empty; otherwise go back and fill them.", className="mb-2"),
        html.Ul([html.Li([html.Strong(g.field), f": {ISSUE_LABELS.get(g.code, g.code)}", html.Span(_ai(g), className="text-muted")])
                 for g in gaps], className="mb-0"),
    ])


def _form_value(field: FieldSpec, values: dict[str, Any], quotes: dict[str, Any], grids: dict[str, Any]) -> Any:
    """A verified field's value as the form holds it, in the shape it is stored."""
    if field.type == "object":
        return {sub.name: {"value": values.get(f"{field.name}.{sub.name}"), "quote": quotes.get(f"{field.name}.{sub.name}")}
                for sub in field.fields or []}
    if field.type == "list" and field.item_type == "object":
        return _clean_grid_rows(grids.get(field.name))
    if field.type == "list":
        return [line.strip() for line in str(values.get(field.name) or "").splitlines() if line.strip()]
    return values.get(field.name)


def _save_extraction(
    db: Any,
    src: Source,
    rid: str,
    fields: list[FieldSpec],
    val_values: list,
    val_ids: list,
    quote_values: list,
    quote_ids: list,
    grid_rows: list,
    grid_ids: list,
    ai_rows: dict[str, Any] | None = None,
    include_autoaccept: bool = True,
) -> None:
    """Persist this reviewer's extraction in ONE batched commit. include_autoaccept=False (Save
    draft) writes only the human-verified fields; True (Submit) also takes AI's values for the
    fields not flagged for verification."""
    values: dict[str, Any] = {vid["field"]: v for vid, v in zip(val_ids, val_values)}
    quotes: dict[str, Any] = {qid["field"]: q for qid, q in zip(quote_ids, quote_values)}
    grids: dict[str, Any] = {gid["field"]: r for gid, r in zip(grid_ids, grid_rows)}
    ai_rows = ai_rows or {}

    results: list[ExtractionResult] = []
    for field in fields:
        # Fields not flagged for human verification take the AI value as-is (Submit only).
        if not field.verify:
            if not include_autoaccept:
                continue
            row = ai_rows.get(field.name)
            if row is not None:
                results.append(
                    ExtractionResult(
                        extractor_type="human", extractor_id=rid,
                        field_name=field.name, value=row.get("value"),
                        source_quote=row.get("source_quote"), source_id=src.id,
                        prompt_version="ai-accepted",
                    )
                )
            continue
        results.append(
            ExtractionResult(
                extractor_type="human", extractor_id=rid,
                field_name=field.name, value=_form_value(field, values, quotes, grids),
                source_quote=None if field.type in ("object", "list") else quotes.get(field.name),
                source_id=src.id, prompt_version="manual",
            )
        )

    db.insert_extractions(results)


def _compute_locked(db: Any, src: Source, rid: str, workflow: str) -> tuple[bool, list[str]]:
    """Whether this paper is read-only for the current reviewer, and whose extraction(s) to show.
    verify: another reviewer has claimed it (draft or submitted) → show that one reviewer.
    independent: every required reviewer has submitted → show all submitters."""
    if workflow == "verify":
        other = db.other_human_extracted(src.id, rid)
        return (other is not None), ([other] if other else [])
    if workflow == "independent":
        submitters = db.extraction_submitters(src.id)
        return (len(submitters) >= _REQUIRED_EXTRACTORS), submitters
    return False, []


def _claim_notice(workflow: str, display_ids: list[str]) -> Any:
    """Say WHY the form is read-only — a locked paper otherwise just looks broken."""
    who = ", ".join(i for i in display_ids if i) or "another reviewer"
    if workflow == "verify":
        msg = (f"Claimed by {who}. Saving a draft claims a paper and only one reviewer extracts each "
               f"paper, so this one is read-only for you.")
    else:
        msg = f"All required reviewers have submitted ({who}), so this paper is read-only."
    return dbc.Alert(msg, color="secondary", className="py-2 small")


def _readonly_tables(db: Any, src: Source, submitter_ids: list[str], fields: list[FieldSpec]) -> Any:
    """Read-only view of each submitter's extraction (one table per reviewer). Used when the paper
    is owned by another reviewer (verify) or all reviewers have submitted (independent)."""
    if not submitter_ids:
        return html.P("No submitted extraction to show yet.", className="text-muted small")
    field_order = [f.name for f in fields]
    human_rows = db.list_extractions(src.id, extractor_type="human")
    blocks: list[Any] = []
    for ext_id in submitter_ids:
        latest: dict[str, Any] = {}
        for r in human_rows:                      # ORDER BY id → later rows win
            if r.get("extractor_id") == ext_id:
                latest[r["field_name"]] = r["value"]
        ordered = field_order + [k for k in latest if k not in field_order]
        trs = []
        for fname in ordered:
            if fname not in latest:
                continue
            v = latest[fname]
            disp = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else ("" if v is None else str(v))
            trs.append(html.Tr([html.Td(html.Strong(fname)), html.Td(disp, style={"whiteSpace": "pre-wrap"})]))
        blocks.append(
            html.Div(
                [
                    html.H6(["Extraction by ", html.Span(ext_id, className="text-primary")], className="mt-3"),
                    dbc.Table([html.Tbody(trs)], bordered=True, hover=True, size="sm", striped=True)
                    if trs else html.P("(no values)", className="text-muted small"),
                ]
            )
        )
    return html.Div(
        [dbc.Alert("Read-only: you cannot edit another reviewer's extraction.", color="info", className="py-1 mb-2")]
        + blocks
    )
