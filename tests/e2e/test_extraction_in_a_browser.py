"""The verify form in a real browser: unreadable AI rows, clearing an option, the submit reminder, and the
Summary data check that the reminder feeds."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ailr.core.project import Project
from ailr.core.source import Source
from ailr.criteria import save_criteria
from ailr.reviewers import ExtractionResult, ScreeningDecision
from tests.e2e.test_review_in_a_browser import (
    _go,
    _open_page,
    _pattern_id,
    _serve,
    _until,
    expect,
)

_BROKEN_ROWS = '[{"task": "free play"'


@pytest.fixture
def paper(tmp_path):
    """One paper ready to verify: settled at both screening stages, markdown but no PDF, AI values in."""
    root = tmp_path / "review"
    project = Project.init(root)
    save_criteria(root / project.config.screening.criteria_structured, [{"id": "I1", "name": "Population", "pass_if": "Dyads"}])
    (root / project.config.extraction.schema_path).write_text(yaml.safe_dump({"include_core": False, "fields": [
        {"name": "design", "type": "string", "enum": ["Experimental", "Observational"], "required": True},
        {"name": "n", "type": "integer"},
        {"name": "tasks", "type": "list", "item_type": "object", "item_fields": [{"name": "task", "type": "string"}]},
    ]}, sort_keys=False), encoding="utf-8")
    db = project.db
    sid = db.insert_source(Source(title="Joint attention in toddlers", project_id=project.project_id))
    for stage in ("abstract", "full_text"):
        for rtype, rid in (("ai", "model-a"), ("human", "amber")):
            db.insert_screening_decision(ScreeningDecision(decision="include", reasoning="r", reviewer_type=rtype,
                                                           reviewer_id=rid, source_id=sid, stage=stage))
    md = root / "data" / "markdown" / f"{sid}.md"
    md.write_text("# Paper\n\nForty-eight dyads took part in free play.", encoding="utf-8")
    db.update_markdown_path(sid, Path("data/markdown") / md.name)
    for field, value in (("design", "Observational"), ("n", 48), ("tasks", _BROKEN_ROWS)):
        db.insert_extraction(ExtractionResult(extractor_type="ai", extractor_id="model-a", field_name=field,
                                              value=value, source_id=sid))
    server, log, url = _serve(root, tmp_path)
    yield SimpleNamespace(db=db, sid=sid, url=url)
    server.terminate()
    server.wait(timeout=15)
    log.close()
    db.close()


def test_verifying_a_paper_through_the_submit_reminder(paper, browser):
    problems: list[str] = []
    page = _open_page(browser.new_context(), paper.url, problems)
    page.fill("#shared-reviewer", "amber")
    _go(page, "full_text")
    page.locator("input[value=to_extract]").first.check(force=True)
    page.click(_pattern_id(source=paper.sid, type="ft-open-extract"))
    design = page.locator(_pattern_id(field="design", type="ex-value"))
    expect(design).to_have_value("Observational")

    expect(page.locator("#extract-reader")).to_contain_text("so its markdown is shown")
    expect(page.locator("#extract-form-container")).to_contain_text(_BROKEN_ROWS)

    design.select_option(index=1)  # "(empty)"; index 0 is dbc's hidden placeholder
    page.fill(_pattern_id(field="n", type="ex-value"), "")
    page.click("#extract-submit")
    reminder = page.locator("#extract-confirm-body")
    expect(reminder).to_contain_text("required, left empty")
    expect(reminder).to_contain_text("AI had a value, left empty (AI: 48)")
    expect(reminder).to_contain_text("AI value unreadable")
    assert not paper.db.has_submitted(paper.sid, "amber")

    page.click("#extract-confirm-submit")
    _until(lambda: paper.db.has_submitted(paper.sid, "amber"), "the submission")
    [marker] = [r for r in paper.db.list_extractions(paper.sid, extractor_type="human") if r["field_name"] == "_submitted"]
    assert marker["value"] == {"confirmed_empty": ["design", "n", "tasks"]}

    _go(page, "dashboard")
    expect(page.locator("#tab-content")).to_contain_text("3 empty field(s) the reviewer confirmed")
    page.click("#dc-toggle")
    page.locator("#dc-include-confirmed").check()
    expect(page.locator("#dc-grid .ag-center-cols-container .ag-row")).to_have_count(3)
    assert problems == []
