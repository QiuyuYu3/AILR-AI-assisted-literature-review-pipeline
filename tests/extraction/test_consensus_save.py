"""Consensus save: the two halves of the record must come from the same moment.

Fields the reviewers agree on are read fresh at save time; the answers picked for the fields they
disagree on come from the store written when the page rendered. If someone re-submits their
extraction in between, mixing the two writes a consensus record that matches neither reviewer.
"""

import pytest
from dash import no_update

from ailr.core.source import Source
from ailr.extraction import FieldSpec
from ailr.reviewers import ExtractionResult
from ailr.ui import consensus_view, full_text_view
from ailr.ui.consensus_view import (
    _compare,
    _custom_value,
    _custom_widget,
    _disagreement_row,
    _shape,
)
from tests.helpers import (
    add_source,
    callbacks_of,
    component_text,
    find_by_id,
    set_config,
    settle,
    walk,
)

_FIELD = "primary_research_goal"   # a plain string field in the default schema


@pytest.fixture
def project(tmp_project):
    """tmp_project switched to independent extraction, which is what consensus exists for."""
    return set_config(tmp_project, "extraction", workflow="independent")


@pytest.fixture
def save(click):
    """The consensus save callback, with a faked callback context (it reads ctx.triggered_id)."""
    fn = callbacks_of(consensus_view)["_save"]

    def call(*args, trigger="cons-save"):
        click(trigger)
        return fn(*args)

    return call


def _submit(project, sid: int, rid: str, value: str) -> None:
    project.db.insert_extractions([ExtractionResult(
        extractor_type="human", extractor_id=rid, source_id=sid,
        field_name=_FIELD, value=value, prompt_version="manual",
    )])
    project.db.mark_extraction_submitted(sid, rid)


@pytest.fixture
def disagreeing(project):
    sid = project.db.insert_source(Source(title="A", doi="10.1/a", project_id=project.project_id))
    _submit(project, sid, "amber", "synchrony")
    _submit(project, sid, "bo", "turn-taking")
    return sid


def _consensus(project, sid: int) -> dict:
    return {r["field_name"]: r["value"] for r in project.db.list_extractions(sid, extractor_type="consensus")}


def test_shape_lists_the_distinct_answers_per_disagreeing_field(project, disagreeing):
    _agreed, _cards, state = _compare(project, disagreeing)
    assert _shape(state) == {_FIELD: ["synchrony", "turn-taking"]}


def test_shape_of_nothing(project):
    assert _shape(None) == {} and _shape({}) == {}


def test_save_records_the_picked_answer(project, disagreeing, save):
    _agreed, _cards, state = _compare(project, disagreeing)
    picked = "synchrony"
    _fb, _refresh, tab, saved = save(1, None, {"sid": disagreeing}, state, "QY",
                                     [picked], [{"field": _FIELD}], [], [], [], [])
    assert tab == "full_text"
    assert saved == {"sid": disagreeing, "by": "QY"}   # the full-text page says so once
    assert _consensus(project, disagreeing)[_FIELD] == "synchrony"


def test_save_writes_the_answer_the_pick_stands_for(project, save):
    """The radio hands back a text key. The record must get the answer behind it: an integer stays
    an integer, and the quote and the adjudicator come along."""
    sid = project.db.insert_source(Source(title="B", doi="10.1/b", project_id=project.project_id))
    for rid, n, quote in (("amber", 24, "24 dyads took part"), ("bo", 30, "thirty dyads")):
        project.db.insert_extractions([ExtractionResult(
            extractor_type="human", extractor_id=rid, source_id=sid, field_name="sample_size",
            value=n, source_quote=quote, prompt_version="manual",
        )])
        project.db.mark_extraction_submitted(sid, rid)
    _agreed, _cards, state = _compare(project, sid)
    key = next(k for k, answer in state["sample_size"].items() if answer["value"] == 24)

    save(1, None, {"sid": sid}, state, "QY", [key], [{"field": "sample_size"}], [], [], [], [])
    [row] = [r for r in project.db.list_extractions(sid, extractor_type="consensus") if r["field_name"] == "sample_size"]
    assert row["value"] == 24 and isinstance(row["value"], int)
    assert (row["source_quote"], row["extractor_id"]) == ("24 dyads took part", "QY")


def test_save_is_refused_when_a_reviewer_resubmitted_meanwhile(project, disagreeing, save):
    _agreed, _cards, state = _compare(project, disagreeing)
    picked = "synchrony"
    _submit(project, disagreeing, "bo", "quasi-experimental")   # bo changes their mind

    fb, refresh, tab, _saved = save(1, None, {"sid": disagreeing}, state, "QY",
                                    [picked], [{"field": _FIELD}], [], [], [], [])
    assert "changed since you opened it" in component_text(fb)
    assert refresh                      # the comparison is re-rendered with the new answers
    assert tab != "full_text"           # you stay on the page
    assert _consensus(project, disagreeing) == {}   # nothing was written


def test_save_succeeds_once_the_comparison_is_refreshed(project, disagreeing, save):
    _submit(project, disagreeing, "bo", "quasi-experimental")
    _agreed, _cards, fresh = _compare(project, disagreeing)
    picked = sorted(fresh[_FIELD])[0]
    _fb, _refresh, tab, _saved = save(2, None, {"sid": disagreeing}, fresh, "QY",
                                      [picked], [{"field": _FIELD}], [], [], [], [])
    assert tab == "full_text"
    assert _consensus(project, disagreeing)[_FIELD] == picked


def test_save_needs_a_reviewer_id(project, disagreeing, save):
    _agreed, _cards, state = _compare(project, disagreeing)
    fb, _r, _t, _s = save(1, None, {"sid": disagreeing}, state, "  ",
                      ["synchrony"], [{"field": _FIELD}], [], [], [], [])
    assert "reviewer ID" in component_text(fb)
    assert _consensus(project, disagreeing) == {}


def test_save_refuses_while_a_field_is_undecided(project, disagreeing, save):
    _agreed, _cards, state = _compare(project, disagreeing)
    fb, _r, _t, _s = save(1, None, {"sid": disagreeing}, state, "QY",
                          [None], [{"field": _FIELD}], [], [], [], [])
    assert "Still undecided" in component_text(fb)
    assert _consensus(project, disagreeing) == {}


# ----- a value typed instead of either answer -----


def _counts(project) -> int:
    sid = project.db.insert_source(Source(title="C", doi="10.1/c", project_id=project.project_id))
    for rid, n in (("amber", 24), ("bo", 30)):
        project.db.insert_extractions([ExtractionResult(
            extractor_type="human", extractor_id=rid, source_id=sid, field_name="sample_size",
            value=n, prompt_version="manual",
        )])
        project.db.mark_extraction_submitted(sid, rid)
    return sid


def test_a_number_field_offers_a_number_box_for_the_typed_value():
    card = _disagreement_row(FieldSpec(name="sample_size", type="integer"), [("amber", 24, None), ("bo", 30, None)], True)
    assert find_by_id(card, {"type": "cons-custom", "field": "sample_size"}).type == "number"


@pytest.mark.parametrize("typed", [27, 0])
def test_a_typed_number_is_stored_as_that_number(project, save, typed):
    """0 is a value, not a blank."""
    sid = _counts(project)
    _agreed, _cards, state = _compare(project, sid)
    fb, _r, tab, _s = save(1, None, {"sid": sid}, state, "QY", ["__custom__"], [{"field": "sample_size"}],
                           [typed], [{"field": "sample_size"}], [""], [{"field": "sample_size"}])
    assert tab == "full_text", component_text(fb)
    assert _consensus(project, sid)["sample_size"] == typed


def test_a_typed_list_is_stored_one_item_per_line():
    field = FieldSpec(name="keywords", type="list", item_type="string")
    assert _custom_widget(field).placeholder.endswith("one per line")
    assert _custom_value(field, "alpha\n beta \n\n") == ["alpha", "beta"]


def test_a_typed_boolean_is_stored_as_true_or_false():
    field = FieldSpec(name="randomised", type="boolean")
    assert (_custom_value(field, "true"), _custom_value(field, "false")) == (True, False)


# ----- after saving -----


def test_the_full_text_page_says_once_that_the_consensus_was_saved():
    banner = callbacks_of(full_text_view)["_consensus_banner"]
    alert, cleared = banner(True, {"sid": 7, "by": "amber"})
    assert "Consensus saved for #7 by amber" in component_text(alert) and cleared is None
    assert banner(True, None) == (None, no_update)


def test_a_reconciled_paper_keeps_a_way_back_to_its_comparison(project, save):
    sid = add_source(project, with_md=True)
    settle(project.db, sid, "include", stage="abstract")
    settle(project.db, sid, "include", stage="full_text")
    _submit(project, sid, "amber", "synchrony")
    _submit(project, sid, "bo", "turn-taking")
    _agreed, _cards, state = _compare(project, sid)
    save(1, None, {"sid": sid}, state, "QY", ["synchrony"], [{"field": _FIELD}], [], [], [], [])

    render = callbacks_of(full_text_view)["_render"]
    cards, *_ = render("all", None, "amber", None, None, "", "title_and_abstract", None, None, "id", 50, None, None)
    assert "Consensus by QY" in component_text(cards)
    assert any(getattr(n, "id", None) == {"type": "ft-open-consensus", "source": sid} for n in walk(cards))
