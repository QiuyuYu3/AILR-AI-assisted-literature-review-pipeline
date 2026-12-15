"""Gaps a reviewer leaves and values outside the options: the submit reminder and the Summary data check."""

import yaml

from ailr.core.crosscheck import CrossCheckRecord
from ailr.data_check import (
    AI_VALUE_LEFT_EMPTY,
    AI_VALUE_UNREADABLE,
    NOT_AN_OPTION,
    REQUIRED_EMPTY,
    confirmed_from_marker,
    field_gaps,
    option_issues,
    project_issues,
)
from ailr.extraction import FieldSpec
from ailr.reviewers import ExtractionResult
from ailr.ui import extract_view
from tests.helpers import add_source, callbacks_of, component_text, set_config

FIELDS = [
    FieldSpec(name="design", type="string", enum=["Experimental", "Observational"], required=True),
    FieldSpec(name="n", type="integer"),
    FieldSpec(name="blinded", type="boolean"),
    FieldSpec(name="sample", type="object", fields=[FieldSpec(name="country", type="string")]),
    FieldSpec(name="tasks", type="list", item_type="object", item_fields=[FieldSpec(name="task", type="string")]),
    FieldSpec(name="doi_note", type="string", verify=False),
]
FULL = {
    "design": "Experimental", "n": 24, "blinded": False,
    "sample": {"country": {"value": "Japan", "quote": None}}, "tasks": [{"task": "free play"}],
}
AI = {
    "design": {"value": "Observational"}, "n": {"value": 24},
    "sample": {"country": {"value": "Japan", "quote": "q"}},
    "tasks": {"value": [{"task": {"value": "free play", "quote": "q"}}]},
    "doi_note": {"value": "x"},
}


def _codes(gaps):
    return {(g.field, g.code) for g in gaps}


# ----- field_gaps -----


def test_a_complete_record_has_no_gaps():
    assert field_gaps(FIELDS, FULL, AI) == []


def test_a_required_field_left_empty_is_a_gap_and_carries_the_ai_value():
    [gap] = field_gaps(FIELDS, {**FULL, "design": ""}, AI)
    assert (gap.field, gap.code, gap.value) == ("design", REQUIRED_EMPTY, "Observational")


def test_an_optional_field_left_empty_is_a_gap_only_when_the_ai_had_a_value():
    assert _codes(field_gaps(FIELDS, {**FULL, "n": None}, AI)) == {("n", AI_VALUE_LEFT_EMPTY)}
    assert field_gaps(FIELDS, {**FULL, "n": None}, {**AI, "n": {"value": None}}) == []


def test_sub_fields_and_rows_are_checked_too():
    record = {**FULL, "sample": {"country": {"value": "", "quote": None}}, "tasks": []}
    assert _codes(field_gaps(FIELDS, record, AI)) == {("sample.country", AI_VALUE_LEFT_EMPTY), ("tasks", AI_VALUE_LEFT_EMPTY)}


def test_an_unreadable_ai_value_left_empty_is_its_own_gap():
    gaps = field_gaps(FIELDS, {**FULL, "tasks": []}, {**AI, "tasks": {"value": None}}, {"tasks": '[{"task": "x"'})
    assert [(g.field, g.code, g.value) for g in gaps] == [("tasks", AI_VALUE_UNREADABLE, '[{"task": "x"')]


def test_false_is_an_answer_and_unverified_fields_are_skipped():
    assert field_gaps(FIELDS, {**FULL, "blinded": False}, {**AI, "blinded": {"value": True}}) == []
    assert "doi_note" not in {g.field for g in field_gaps(FIELDS, {}, AI)}


def test_without_the_ai_only_required_fields_count():
    # Independent extraction keeps the AI hidden until submit, so the reminder must not hint at it.
    assert _codes(field_gaps(FIELDS, {"design": None}, compare_ai=False)) == {("design", REQUIRED_EMPTY)}


# ----- option_issues and the marker -----


def test_values_outside_the_options_are_found_at_any_depth():
    fields = [
        FieldSpec(name="design", type="string", enum=["Experimental"]),
        FieldSpec(name="modality", type="list", item_type="string", enum=["Audio", "Video"]),
        FieldSpec(name="sample", type="object", fields=[FieldSpec(name="setting", type="string", enum=["lab"])]),
    ]
    record = {"design": "experimental", "modality": ["Audio", "Text"], "sample": {"setting": {"value": "home"}}}
    assert [(g.field, g.code, g.value) for g in option_issues(fields, record)] == [
        ("modality", NOT_AN_OPTION, "Text"), ("sample.setting", NOT_AN_OPTION, "home"),
    ]
    assert option_issues(fields, {"design": ""}) == []


def test_values_read_as_a_reviewer_reads_them():
    from ailr.data_check import show_value

    assert show_value(["Audio", {"value": "Video"}]) == "Audio; Video"
    assert show_value([{"task": "a"}, {"task": "b"}]) == "2 row(s)"
    assert show_value(None) == "" and show_value(24) == "24"


def test_the_marker_holds_the_confirmed_fields():
    assert confirmed_from_marker(True) == set()
    assert confirmed_from_marker({"confirmed_empty": ["n", "tasks"]}) == {"n", "tasks"}


def test_a_resubmit_updates_the_confirmed_fields_on_the_one_marker(tmp_project):
    db = tmp_project.db
    sid = add_source(tmp_project)
    db.mark_extraction_submitted(sid, "amber", confirmed_empty=["n"])
    db.mark_extraction_submitted(sid, "amber", confirmed_empty=["n", "tasks"])
    markers = [r for r in db.list_extractions(sid, extractor_type="human") if r["field_name"] == "_submitted"]
    assert [m["value"] for m in markers] == [{"confirmed_empty": ["n", "tasks"]}]


# ----- project_issues -----


def _schema(project, fields):
    (project.root / "schema.yaml").write_text(
        yaml.safe_dump({"include_core": False, "fields": fields}, sort_keys=False), encoding="utf-8")


def _human(db, sid, rid, field, value, quote=None):
    return db.insert_extraction(ExtractionResult(extractor_type="human", extractor_id=rid, field_name=field,
                                                 value=value, source_quote=quote, source_id=sid))


def _ai(db, sid, field, value):
    db.insert_extraction(ExtractionResult(extractor_type="ai", extractor_id="m", field_name=field, value=value, source_id=sid))


class TestProjectIssues:
    FIELDS = [FieldSpec(name="design", type="string", enum=["Experimental"]), FieldSpec(name="n", type="integer")]

    def test_only_submitted_records_count_and_confirmed_gaps_are_marked(self, tmp_project):
        db = tmp_project.db
        done, draft = add_source(tmp_project, "Done"), add_source(tmp_project, "Draft")
        for sid in (done, draft):
            _ai(db, sid, "n", 24)
            _human(db, sid, "amber", "design", "Case study")
            _human(db, sid, "amber", "n", None)
        db.mark_extraction_submitted(done, "amber", confirmed_empty=["n"])

        rows = project_issues(db, tmp_project.project_id, self.FIELDS)
        assert {(r["source_id"], r["field"], r["code"], r["confirmed"]) for r in rows} == {
            (done, "design", NOT_AN_OPTION, False), (done, "n", AI_VALUE_LEFT_EMPTY, True),
        }

    def test_a_flagged_duplicate_is_left_out(self, tmp_project):
        db = tmp_project.db
        sid = add_source(tmp_project)
        _human(db, sid, "amber", "design", "Case study")
        db.mark_extraction_submitted(sid, "amber")
        db.mark_source_duplicate(sid, True)
        assert project_issues(db, tmp_project.project_id, self.FIELDS) == []

    def test_a_quote_finding_counts_only_while_its_row_is_the_live_one(self, tmp_project):
        db = tmp_project.db
        sid = add_source(tmp_project)
        row = _human(db, sid, "amber", "design", "Experimental", quote="not in the paper")
        db.mark_extraction_submitted(sid, "amber")
        db.replace_cross_checks(sid, "extraction", "human", "amber", "deterministic", [CrossCheckRecord(
            source_id=sid, stage="extraction", target_type="human", target_id="amber", target_row_id=row,
            field_name="design", checker_type="ai", checker_id="ailr:deterministic", check_kind="deterministic",
            verdict="disagree", issue_code="quote_not_found", reason="Quote not found.",
        )])
        assert [r["code"] for r in project_issues(db, tmp_project.project_id, self.FIELDS)] == ["quote_not_found"]
        _human(db, sid, "amber", "design", "Experimental")  # edited since the check ran
        assert project_issues(db, tmp_project.project_id, self.FIELDS) == []


# ----- the submit reminder on the extraction page -----


class TestSubmitReminder:
    def _paper(self, project):
        _schema(project, [{"name": "design", "type": "string", "required": True}, {"name": "n", "type": "integer"}])
        sid = add_source(project)
        _ai(project.db, sid, "n", 24)
        return sid

    def _check(self, sid, values):
        ids = [{"type": "ex-value", "field": f} for f in ("design", "n")]
        return callbacks_of(extract_view)["_check_before_submit"](1, {"sid": sid}, "amber", values, ids, [], [])

    def test_a_complete_form_submits_straight_away(self, tmp_project):
        go, is_open, _body, pending = self._check(self._paper(tmp_project), ["Observational", 24])
        assert go["confirmed"] == [] and is_open is False and pending == []

    def test_gaps_open_the_reminder_instead_of_submitting(self, tmp_project):
        go, is_open, body, pending = self._check(self._paper(tmp_project), ["", None])
        assert is_open is True and pending == ["design", "n"]
        assert go is extract_view.no_update
        text = component_text(body)
        assert "required, left empty" in text and "AI had a value, left empty" in text and "AI: 24" in text

    def test_independent_mode_does_not_mention_the_ai(self, tmp_project):
        sid = self._paper(tmp_project)
        set_config(tmp_project, "extraction", workflow="independent")
        _go, _open, body, pending = self._check(sid, ["", None])
        assert pending == ["design"] and "AI" not in component_text(body)

    def test_submit_anyway_records_the_confirmed_fields(self, tmp_project, click):
        sid = self._paper(tmp_project)
        click("extract-confirm-submit")
        go, is_open = callbacks_of(extract_view)["_confirm_submit"](1, None, ["design", "n"])
        assert go["confirmed"] == ["design", "n"] and is_open is False

        click("extract-submit-go", prop="data")
        ids = [{"type": "ex-value", "field": f} for f in ("design", "n")]
        callbacks_of(extract_view)["_actions"](go, None, None, None, None, None, {"sid": sid}, "amber",
                                               ["", None], ids, [], [], [], [])
        assert tmp_project.db.has_submitted(sid, "amber")
        marker = [r for r in tmp_project.db.list_extractions(sid, extractor_type="human") if r["field_name"] == "_submitted"]
        assert marker[0]["value"] == {"confirmed_empty": ["design", "n"]}

    def test_go_back_submits_nothing(self, tmp_project, click):
        click("extract-confirm-back")
        go, is_open = callbacks_of(extract_view)["_confirm_submit"](None, 1, ["design"])
        assert go is extract_view.no_update and is_open is False


# ----- the Summary card -----


class TestSummaryCard:
    def _project(self, project):
        _schema(project, [{"name": "design", "type": "string", "enum": ["Experimental"]}, {"name": "n", "type": "integer"}])
        db = project.db
        sid = add_source(project, "A paper")
        _ai(db, sid, "n", 24)
        _human(db, sid, "amber", "design", "Case study")
        _human(db, sid, "amber", "n", None)
        db.mark_extraction_submitted(sid, "amber", confirmed_empty=["n"])
        return sid

    def test_the_card_counts_open_issues_and_hides_confirmed_ones(self, tmp_project):
        from ailr.ui import dashboard_view
        from tests.helpers import find_by_id

        self._project(tmp_project)
        page = dashboard_view.layout("amber")
        text = component_text(page)
        assert "Data check" in text and "not one of the options: 1" in text
        assert "AI had a value, left empty" not in text and "1 empty field(s) the reviewer confirmed" in text
        assert [r["field"] for r in find_by_id(page, "dc-grid").rowData] == ["design"]
        assert len(find_by_id(page, "dc-all").data) == 2

    def test_the_switch_brings_back_the_confirmed_ones(self, tmp_project):
        from ailr.ui import dashboard_view

        self._project(tmp_project)
        rows = project_issues(tmp_project.db, tmp_project.project_id,
                              [FieldSpec(name="design", type="string", enum=["Experimental"]), FieldSpec(name="n", type="integer")])
        show = callbacks_of(dashboard_view)["_show_confirmed"]
        assert {r["field"] for r in show(True, rows)} == {"design", "n"}
        assert {r["field"] for r in show(False, rows)} == {"design"}

    def test_no_submitted_extraction_means_no_details(self, tmp_project):
        from ailr.ui import dashboard_view

        text = component_text(dashboard_view.layout("amber"))
        assert "Data check" in text and "Show details" not in text
