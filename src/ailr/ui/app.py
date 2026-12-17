"""Dash app: review UI with a left-side nav. Launched by `ailr ui`."""

import os
import socket
from datetime import datetime

import dash_bootstrap_components as dbc
from dash import ALL, Dash, Input, Output, State, dcc, html, no_update
from flask import Response, abort, request, send_file

from ailr.core._db_facade import release_thread_connections
from ailr.ui import (
    calibration_view,
    conflicts_view,
    consensus_view,
    dashboard_view,
    database_view,
    duplicates_view,
    extract_view,
    ft_conflicts_view,
    full_text_view,
    import_view,
    modals,
    preprocess_view,
    project_manager_view,
    protocol_view,
    reports_view,
    screen_view,
    settings_view,
    sources_view,
    tags_view,
    template_view,
    workflow_view,
)
from ailr.ui._common import triggered_click_id, workflow_summary
from ailr.ui._project import (
    PROJECT_HEADER,
    get_project,
    has_project,
    project_token,
    resolve_pdf_path,
)


def _nav_section(label: str):
    return html.Div(
        label.upper(),
        className="small fw-bold mt-3 mb-1 px-2",
        style={"letterSpacing": "0.06em", "color": "var(--ailr-text)"},
    )


def _nav_link(label: str, tab: str):
    return dbc.NavLink(
        label,
        id={"type": "nav-link", "tab": tab},
        n_clicks=0,
        active=(tab == "dashboard"),
        href="#",
    )


def _build_sidebar():
    return dbc.Nav(
        [
            _nav_link("Projects", "projects"),
            _nav_link("Protocol", "protocol"),
            _nav_link("Summary", "dashboard"),
            _nav_section("Abstract"),
            _nav_link("Workflow", "workflow_abstract"),
            _nav_link("Screening", "screen"),
            _nav_link("Conflicts", "conflicts"),
            _nav_section("Full text"),
            _nav_link("Workflow", "workflow_fulltext"),
            _nav_link("Full-text review", "full_text"),
            _nav_link("FT Conflicts", "ft_conflicts"),
            _nav_section("Manage"),
            _nav_link("Import", "import"),
            _nav_link("Sources", "sources"),
            _nav_link("Tags", "tags"),
            _nav_link("Duplicates", "duplicates"),
            _nav_link("Database", "database"),
            _nav_link("Reports", "reports"),
            _nav_link("Settings", "settings"),
        ],
        vertical=True,
        pills=True,
    )


def _reconnect_control():
    return html.Div(
        [
            dbc.Button("Reconnect to the database", id="db-reconnect", color="link", size="sm", className="p-0 small"),
            html.Span(id="db-reconnect-status", className="small text-muted ms-2"),
            dbc.Tooltip(
                "If clicks stop responding after the laptop slept or the network changed, this drops the old "
                "connections so the next click connects afresh. A click that is already waiting finishes on its own.",
                target="db-reconnect", placement="bottom",
            ),
        ],
        className="mb-2",
    )


def _page_layout():
    return dbc.Container(
        fluid=True,
        children=[
            dbc.Row(
                [
                    dbc.Col(
                        [
                            dbc.Button(
                                "Hide nav",
                                id="sidebar-toggle",
                                color="link",
                                size="sm",
                                className="p-0 mt-3 mb-1 d-block",
                            ),
                            html.Div(id="app-header"),
                        ],
                        width=8,
                    ),
                    dbc.Col(
                        [
                            dbc.Label("Your reviewer ID", className="small fw-bold mt-3"),
                            dbc.Input(
                                id="shared-reviewer",
                                placeholder="your name or initials",
                                persistence=True,
                                persistence_type="local",
                                size="sm",
                            ),
                        ],
                        width=4,
                    ),
                ],
                className="mb-2",
            ),
            html.Hr(className="mt-0"),
            dbc.Row(
                [
                    dbc.Col(_build_sidebar(), id="sidebar-col", width=2, className="pe-3"),
                    dbc.Col(html.Div(id="tab-content"), id="content-col", width=10, className="ps-4"),
                ],
            ),
            dcc.Location(id="settings-redirect", refresh=True),
            # assets/project_guard.js sends this with every callback, so a tab left on an earlier project is refused.
            html.Div(id="project-tag", hidden=True, **{"data-project": project_token()}),
            dcc.Store(id="tabs", data="dashboard", storage_type="session"),
            dcc.Store(id="screen-store", data={"idx": 0}),
            dcc.Store(id="extract-store", data={"sid": None}, storage_type="session"),
            dcc.Store(id="extract-refresh", data={"ts": 0}),
            dcc.Store(id="cons-store", data={"sid": None}, storage_type="session"),
            dcc.Store(id="cons-refresh", data={"ts": 0}),
            dcc.Store(id="cons-saved", data=None),
            dcc.Store(id="screen-page", data={"page": 0}),
            dcc.Store(id="screen-refresh", data={"ts": 0}),
            dcc.Store(id="screen-last-action", data=None),
            dcc.Store(id="conflicts-refresh", data={"ts": 0}),
            dcc.Store(id="ft-refresh", data={"ts": 0}),
            dcc.Store(id="ft-last-action", data=None),
            dcc.Store(id="ft-page", data={"page": 0}),
            dcc.Store(id="ft-conflicts-refresh", data={"ts": 0}),
            dcc.Store(id="tags-refresh", data={"ts": 0}),
            dcc.Store(id="tags-delete-pending", data=None),
            *modals.layout(),
        ],
    )


def build_app() -> Dash:
    app = Dash(
        __name__,
        external_stylesheets=[dbc.themes.BOOTSTRAP],
        suppress_callback_exceptions=True,
        title="ailr review",
    )
    app.layout = _page_layout  # built per page load, so the page records the project open at that moment

    project_manager_view.register_callbacks(app)

    @app.callback(
        Output("app-header", "children"),
        Input("tabs", "data"),
    )
    def _app_header(_tab):
        if not has_project():
            return html.H4("ailr · no project open", className="mb-1 text-muted")
        project = get_project()
        cfg = project.config
        return [
            html.H4(f"ailr · {cfg.project.name}", className="mb-1"),
            html.P(workflow_summary(cfg), className="text-muted small mb-2"),
            _reconnect_control() if project.db.dialect == "postgresql" else None,
        ]

    @app.callback(
        Output("db-reconnect-status", "children"),
        Input("db-reconnect", "n_clicks"),
        prevent_initial_call=True,
    )
    def _reconnect_database(n_clicks):
        if not n_clicks:
            return no_update
        get_project().db.renew_pool()  # sends nothing over the old connections, so it answers while they hang
        return f"Reconnected at {datetime.now():%H:%M:%S}"

    @app.server.before_request
    def _refuse_a_stale_page():
        # After another tab switches project, this tab's ids would land on the new project's papers.
        if not request.path.endswith("_dash-update-component"):
            return None
        page = request.headers.get(PROJECT_HEADER)
        if page is None:
            return None
        try:
            current = project_token()
        except Exception:  # an unreadable project fails in the callback itself, with its own message
            return None
        if page != current:
            return Response("This page belongs to a project that is no longer open.", status=409, mimetype="text/plain")
        return None

    @app.server.teardown_request
    def _release_db_conn(_exc=None):
        # Werkzeug serves each HTTP connection on its own thread and the facade keeps one pooled
        # DB connection per thread. Without handing it back here, threads idling on keep-alive
        # hold the whole pool and the next callback dies on a checkout timeout.
        release_thread_connections()

    @app.server.route("/pdf/<int:sid>")
    def _serve_pdf(sid: int):
        project = get_project()
        src = project.db.get_source(sid)
        # get_source looks up by id alone; on a shared database that spans several projects the id
        # of a source in another project would otherwise serve its PDF from this project's UI.
        if src is None or src.project_id != project.project_id:
            abort(404)
        p = resolve_pdf_path(src)
        if p is None or not p.exists():
            abort(404)
        return send_file(str(p), mimetype="application/pdf")

    @app.callback(
        Output("tab-content", "children"),
        Input("tabs", "data"),
        State("shared-reviewer", "value"),
    )
    def _render_tab(tab: str, reviewer):
        # A failure while building a tab's layout (e.g. a transient DB hiccup) would otherwise be
        # swallowed and leave the content blank ("nothing happens until I refresh"); surface it instead.
        try:
            layout = _tab_layout(tab, reviewer)
            # Key by tab so switching forces a clean remount — avoids an async dcc.Markdown / Suspense teardown race that blanks the page.
            return html.Div(layout, key=f"tab-{tab}")
        except Exception as e:
            import traceback
            traceback.print_exc()
            return dbc.Alert(
                [
                    "Could not load this tab: ",
                    html.Code(str(e)),
                    html.Br(),
                    html.Small("Often a transient database hiccup. Click the tab again, and if it keeps happening, copy this message."),
                ],
                color="danger",
                className="m-3",
            )

    def _tab_layout(tab: str, reviewer):
        # Project gate: with no project open, every tab shows the project manager.
        if tab == "projects" or not has_project():
            return project_manager_view.layout()
        if tab == "protocol":
            return protocol_view.layout()
        if tab == "dashboard":
            return dashboard_view.layout(reviewer or "")
        if tab == "extract":
            return extract_view.layout()
        if tab == "consensus":
            return consensus_view.layout()
        if tab == "sources":
            return sources_view.layout()
        if tab == "conflicts":
            return conflicts_view.layout()
        if tab == "tags":
            return tags_view.layout()
        if tab in ("full_text", "workflow_fulltext", "ft_conflicts"):
            try:
                from ailr.ingest.pdf_link import auto_link_pdfs_on_entry

                auto_link_pdfs_on_entry(get_project())
            except Exception:
                pass
        if tab == "full_text":
            return full_text_view.layout()
        if tab == "ft_conflicts":
            return ft_conflicts_view.layout()
        if tab == "duplicates":
            return duplicates_view.layout()
        if tab == "database":
            return database_view.layout()
        if tab == "reports":
            return reports_view.layout()
        if tab == "import":
            return import_view.layout()
        if tab == "settings":
            return settings_view.layout()
        if tab == "workflow_abstract":
            return workflow_view.layout("abstract")
        if tab == "workflow_fulltext":
            return workflow_view.layout("full_text")
        return screen_view.layout()

    @app.callback(
        Output("tabs", "data"),
        Input({"type": "nav-link", "tab": ALL}, "n_clicks"),
        prevent_initial_call=True,
    )
    def _switch_tab(_clicks):
        triggered = triggered_click_id()
        if triggered is None:
            return no_update
        return triggered.get("tab", no_update)

    @app.callback(
        Output({"type": "nav-link", "tab": ALL}, "active"),
        Input("tabs", "data"),
        State({"type": "nav-link", "tab": ALL}, "id"),
    )
    def _set_active(current_tab, ids):
        return [link_id.get("tab") == current_tab for link_id in (ids or [])]

    @app.callback(
        Output("sidebar-col", "width"),
        Output("sidebar-col", "style"),
        Output("content-col", "width"),
        Output("sidebar-toggle", "children"),
        Input("sidebar-toggle", "n_clicks"),
        State("sidebar-col", "width"),
        prevent_initial_call=True,
    )
    def _toggle_sidebar(_n, current_width):
        if current_width == 2:
            return 0, {"display": "none"}, 12, "Show nav"
        return 2, {}, 10, "Hide nav"

    screen_view.register_callbacks(app)
    calibration_view.register_callbacks(app, "abstract")
    calibration_view.register_callbacks(app, "extraction")
    extract_view.register_callbacks(app)
    consensus_view.register_callbacks(app)
    sources_view.register_callbacks(app)
    conflicts_view.register_callbacks(app)
    dashboard_view.register_callbacks(app)
    tags_view.register_callbacks(app)
    full_text_view.register_callbacks(app)
    preprocess_view.register_callbacks(app)
    ft_conflicts_view.register_callbacks(app)
    reports_view.register_callbacks(app)
    import_view.register_callbacks(app)
    duplicates_view.register_callbacks(app)
    database_view.register_callbacks(app)
    template_view.register_callbacks(app)
    protocol_view.register_callbacks(app)
    settings_view.register_callbacks(app)
    workflow_view.register_callbacks(app)


    modals.register_callbacks(app)

    return app


_UI_HOST = "127.0.0.1"
_PORT_TRIES = 25
_PORT_BLOCK_HOPS = 8


def _can_bind(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # Werkzeug binds with SO_REUSEADDR, so without it here a port left in TIME_WAIT by the
        # previous run reads as taken while the real server would take it fine. Windows is left
        # strict on purpose: there SO_REUSEADDR also lets you bind over a live listener.
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((_UI_HOST, port))
            return True
        except OSError:
            return False


def _port_candidates(start: int, tries: int, hops: int):
    yield from range(start, start + tries)
    # Hyper-V reservations come in 100-port blocks, so a contiguous scan can sit entirely
    # inside one. Restart the scan at each following hundred to step past it.
    block = (start // 100 + 1) * 100
    for _ in range(hops):
        yield from range(block, block + tries)
        block += 100


def _bindable_port(start: int, tries: int = _PORT_TRIES, hops: int = _PORT_BLOCK_HOPS) -> int:
    """First port at or after `start` the OS will actually hand us."""
    for port in _port_candidates(start, tries, hops):
        if _can_bind(port):
            return port
    if os.name == "nt":
        hint = (
            "On Windows this is usually Hyper-V holding those ranges. To see the reserved blocks:\n"
            "    netsh interface ipv4 show excludedportrange protocol=tcp"
        )
    else:
        hint = (
            "To see what is holding a port:\n"
            f"    lsof -i :{start}"
        )
    raise SystemExit(
        f"No port could be opened near {start}.\n"
        f"{hint}\n"
        "Then re-run with --port set to something free."
    )


def main() -> None:
    app = build_app()
    requested = int(os.environ.get("AILR_UI_PORT", "8050"))
    port = _bindable_port(requested)
    if port != requested:
        print(f"Port {requested} is unavailable; using {port} instead.")
        print(f"Open http://localhost:{port}")
    app.run(host=_UI_HOST, port=port, debug=False)


if __name__ == "__main__":
    main()
