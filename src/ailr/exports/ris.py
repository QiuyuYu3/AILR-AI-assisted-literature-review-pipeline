"""Export the records carried into full-text review as a RIS file, for Zotero to fetch PDFs."""

import rispy

from ailr.core.project import Project
from ailr.core.source import Source


class _NoHeaderWriter(rispy.RisWriter):
    """rispy adds a "1." counter line per record by default; Zotero doesn't want it."""

    def set_header(self, count: int):
        return None


def _source_to_record(src: Source) -> dict:
    rec: dict = {"type_of_reference": "JOUR", "title": src.title or ""}
    if src.authors:
        rec["authors"] = list(src.authors)
    if src.year:
        rec["year"] = str(src.year)
    if src.journal:
        rec["secondary_title"] = src.journal
    if src.doi:
        rec["doi"] = src.doi
    if src.abstract:
        rec["abstract"] = src.abstract
    return rec


def _ris_sources(project: Project) -> list[Source]:
    # The full-text queue's rule: abstract screening settled on include, duplicates left out.
    return project.db.list_full_text_candidates(
        project.project_id, workflow=project.config.screening_workflow("abstract")
    )


def export_includes_ris(project: Project) -> str:
    records = [_source_to_record(s) for s in _ris_sources(project)]
    return rispy.dumps(records, implementation=_NoHeaderWriter)


def count_ris_missing_doi(project: Project) -> int:
    return sum(1 for s in _ris_sources(project) if not (s.doi or "").strip())
