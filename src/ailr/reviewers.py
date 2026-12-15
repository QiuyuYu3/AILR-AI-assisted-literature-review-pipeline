"""Reviewers: abstraction, decision dataclasses, and the LLM-backed reviewer."""

import copy
import functools
import json
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from ailr.core.source import Source
from ailr.exceptions import LLMError
from ailr.extraction import (
    FieldSpec,
    build_extraction_tool_schema,
    compose_extraction_prompt,
    compose_screening_prompt,
    schema_to_markdown,
)
from ailr.flag_check import normalize_flag_check
from ailr.llm.base import CallMetadata, LLMClient, ToolSchema

# Several quotes can end up in one `source_quote` cell (a list field whose items each got their
# own quote). A blank line separates them: extracted quotes are contiguous sentences from the
# paper, so they never contain one themselves.
QUOTE_SEPARATOR = "\n\n"


@dataclass
class ScreeningDecision:
    """A single screening decision. One row in the screening_decisions table.

    `stage` distinguishes title/abstract screening from full-text re-verification.
    """
    decision: Literal["include", "exclude", "uncertain"]
    reasoning: str
    reviewer_type: str
    reviewer_id: str
    source_id: int | None = None
    stage: Literal["abstract", "full_text"] = "abstract"
    evidence_quotes: list[str] = field(default_factory=list)
    matched_criteria: list[str] = field(default_factory=list)
    flag_check: list[dict[str, Any]] | None = None
    confidence: float | None = None
    llm_params: dict[str, Any] | None = None
    prompt_version: str | None = None
    raw_output: str | None = None
    timestamp: datetime | None = None


@dataclass
class ExtractionResult:
    """One extracted field. One row in the extractions table."""
    extractor_type: str
    extractor_id: str
    field_name: str
    value: Any
    source_id: int | None = None
    source_quote: str | None = None
    page_or_section: str | None = None
    confidence: float | None = None
    is_newly_discovered: bool = False
    llm_params: dict[str, Any] | None = None
    prompt_version: str | None = None
    raw_output: str | None = None
    timestamp: datetime | None = None


@dataclass
class SourceExtraction:
    """All extraction results for a single source from one reviewer pass."""
    source_id: int
    results: list[ExtractionResult] = field(default_factory=list)
    flag_check: list[dict[str, Any]] | None = None
    raw_output: dict[str, Any] | None = None


class Reviewer(ABC):
    """Abstract reviewer. Either an LLM client wrapper or a human's identity tag."""

    @property
    @abstractmethod
    def reviewer_type(self) -> str:
        """'ai' or 'human'."""

    @property
    @abstractmethod
    def reviewer_id(self) -> str:
        """Stable identifier (e.g., 'anthropic:claude-haiku-4-5' or 'alice@team')."""

    @abstractmethod
    def screen(
        self,
        source: Source,
        criteria_text: str,
        prompt_template: str,
        additional_text: str = "",
        criterion_ids: list[str] | None = None,
        flag_check: bool = False,
    ) -> ScreeningDecision:
        """Make a screening decision for one source. Caller fills source_id afterward."""

    @abstractmethod
    def extract(
        self,
        source: Source,
        paper_text: str,
        fields: "list[FieldSpec]",
        prompt_template: str,
        criteria_text: str,
        *,
        additional_text: str = "",
        with_quotes: bool = True,
        flag_check: bool = True,
        criterion_ids: list[str] | None = None,
    ) -> SourceExtraction:
        """Extract structured fields from the full-text paper. Caller fills source_id afterward."""


SCREENING_TOOL = ToolSchema(
    name="record_screening_decision",
    description="Record the screening decision for the abstract in the user message.",
    input_schema={
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["include", "exclude", "uncertain"],
                "description": "include / exclude / uncertain. Use uncertain when full-text review is needed.",
            },
            "reasoning": {
                "type": "string",
                "description": "1-2 sentences justifying the decision.",
            },
            "matched_criteria": {
                "type": "array",
                "items": {"type": "string"},
                "description": "IDs of criteria that influenced the decision.",
            },
            "evidence_quotes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Short verbatim quotes from the title or abstract supporting the decision.",
            },
            "confidence": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "description": "Confidence 1-10.",
            },
        },
        # evidence_quotes is required so the cross-check has something to verify: an unsupported
        # decision is exactly the case the quote check exists to catch.
        "required": ["decision", "reasoning", "confidence", "evidence_quotes"],
    },
)


def _keeps_usage(call):
    """A response rejected after the API billed it still reports what it cost."""

    @functools.wraps(call)
    def wrapper(self, *args, **kwargs):
        self._tls.metadata = None  # worker threads are reused, so this may hold an earlier paper's call
        try:
            return call(self, *args, **kwargs)
        except LLMError as e:
            e.metadata = e.metadata or self.last_metadata
            raise

    return wrapper


def note_usage(meta: CallMetadata | None, summary: Any, call_metas: list) -> None:
    """Book one LLM call on a run summary, usable response or not: the API has billed it either way."""
    if meta is None:
        return
    call_metas.append(meta)
    summary.total_input_tokens += meta.input_tokens
    summary.total_output_tokens += meta.output_tokens
    summary.total_cached_input_tokens += meta.cached_input_tokens


class LLMReviewer(Reviewer):
    def __init__(
        self,
        llm_client: LLMClient,
        *,
        prompt_version: str = "v1",
        # The API requires max_tokens on every call, so some cap must exist. 16K is the safe
        # ceiling for non-streaming SDK calls (HTTP timeout risk above that). Thinking counts against
        # it on current models, and it only caps a call: billing follows what the model writes.
        max_tokens: int = 16000,
        # Real extractions were measured brushing the old 8192 cap, and quotes lengthen output further.
        max_tokens_extract: int = 16000,
    ) -> None:
        self._client = llm_client
        self._prompt_version = prompt_version
        self._max_tokens = max_tokens
        self._max_tokens_extract = max_tokens_extract
        # Thread-local so concurrent screen/extract calls don't clobber each other's metadata;
        # read it on the same thread that made the call.
        self._tls = threading.local()

    @property
    def last_metadata(self) -> CallMetadata | None:
        return getattr(self._tls, "metadata", None)

    @property
    def reviewer_type(self) -> str:
        return "ai"

    @property
    def reviewer_id(self) -> str:
        return f"{self._client.provider_name}:{self._client.model_name}"

    def _llm_params(self, metadata: CallMetadata, max_tokens: int | None = None) -> dict[str, Any]:
        """What the call actually used, stored per decision. The methods export reads these back so
        it describes the runs that produced the data, not whatever the config says at export time."""
        params: dict[str, Any] = {
            "provider": metadata.provider,
            "model": metadata.model,
        }
        seed = self._client.effective_seed
        if seed is not None:
            params["seed"] = seed
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        return params

    @_keeps_usage
    def screen(
        self,
        source: Source,
        criteria_text: str,
        prompt_template: str,
        additional_text: str = "",
        criterion_ids: list[str] | None = None,
        flag_check: bool = False,
    ) -> ScreeningDecision:
        system_prompt = compose_screening_prompt(prompt_template, criteria=criteria_text, additional=additional_text)
        user_message = _format_source_message(source)

        tool_schema = _build_screening_tool(criterion_ids)
        if flag_check:
            tool_schema = _add_flag_check_to_schema(tool_schema, criterion_ids)

        output, metadata = self._client.complete_structured(
            system=system_prompt,
            user_message=user_message,
            tool_schema=tool_schema,
            max_tokens=self._max_tokens,
            cache_system=True,
        )
        self._tls.metadata = metadata

        decision_value = output.get("decision")
        if decision_value not in ("include", "exclude", "uncertain"):
            raise LLMError(f"Invalid decision from LLM: {decision_value!r}")

        return ScreeningDecision(
            decision=decision_value,
            reasoning=output.get("reasoning", ""),
            reviewer_type=self.reviewer_type,
            reviewer_id=self.reviewer_id,
            evidence_quotes=_string_list(output.get("evidence_quotes"), "evidence_quotes"),
            matched_criteria=_string_list(output.get("matched_criteria"), "matched_criteria"),
            flag_check=normalize_flag_check(output.get("_flag_check")) if flag_check else None,
            confidence=output.get("confidence"),
            llm_params=self._llm_params(metadata, self._max_tokens),
            prompt_version=self._prompt_version,
            raw_output=json.dumps(output, ensure_ascii=False, default=str),
        )


    @_keeps_usage
    def extract(
        self,
        source: Source,
        paper_text: str,
        fields: list[FieldSpec],
        prompt_template: str,
        criteria_text: str,
        *,
        additional_text: str = "",
        with_quotes: bool = True,
        flag_check: bool = True,
        criterion_ids: list[str] | None = None,
    ) -> SourceExtraction:
        tool_schema = build_extraction_tool_schema(
            fields,
            with_quotes=with_quotes,
            tool_name="record_extraction",
            tool_description="Record the structured extraction for the paper in the user message.",
        )
        if flag_check:
            tool_schema = _add_flag_check_to_schema(tool_schema, criterion_ids)

        schema_md = schema_to_markdown(fields)
        # The paper text is sent as a separate user message, so {{paper_text}} is intentionally dropped.
        system_prompt = compose_extraction_prompt(
            prompt_template, criteria=criteria_text, schema_md=schema_md, additional=additional_text
        )

        user_message = _format_paper_message(source, paper_text)

        output, metadata = self._client.complete_structured(
            system=system_prompt,
            user_message=user_message,
            tool_schema=tool_schema,
            max_tokens=self._max_tokens_extract,
            cache_system=True,
        )
        self._tls.metadata = metadata

        results: list[ExtractionResult] = []
        for spec in fields:
            if spec.name not in output:
                continue
            raw = _unpacked_wrapper(output[spec.name]) if with_quotes else output[spec.name]
            value, quote = _unwrap_value_quote(raw, with_quotes=with_quotes, field=spec)
            confidence = raw.get("confidence") if isinstance(raw, dict) else None
            results.append(
                ExtractionResult(
                    extractor_type=self.reviewer_type,
                    extractor_id=self.reviewer_id,
                    field_name=spec.name,
                    value=value,
                    source_quote=quote,
                    confidence=confidence,
                    llm_params=self._llm_params(metadata),
                    prompt_version=self._prompt_version,
                    raw_output=json.dumps(raw, ensure_ascii=False, default=str),
                )
            )

        verdicts = None
        if flag_check:
            # The full-text verdict comes from these, so a paper missing any of them is not done.
            try:
                verdicts = _complete_verdicts(normalize_flag_check(output.get("_flag_check")), criterion_ids)
            except LLMError as e:
                raise LLMError(f"{e} Re-run this paper.") from e
        return SourceExtraction(
            source_id=source.id or 0,
            results=results,
            flag_check=verdicts,
            raw_output=output,
        )


def _format_paper_message(source: Source, paper_text: str) -> str:
    header_parts: list[str] = [f"Title: {source.title}"]
    if source.year:
        header_parts.append(f"Year: {source.year}")
    if source.doi:
        header_parts.append(f"DOI: {source.doi}")
    header = "\n".join(header_parts)
    return f"{header}\n\n--- FULL TEXT ---\n\n{paper_text}"


_VERDICTS = ("PASS", "FAIL", "UNCERTAIN")


def _flag_check_item_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": list(_VERDICTS)},
            "reason": {"type": "string", "description": "One sentence."},
            "confidence": {"type": "integer", "minimum": 1, "maximum": 10},
            "quote": {"type": ["string", "null"], "description": "Verbatim quote from the full text supporting this verdict, or null if not stated."},
        },
        "required": ["verdict", "reason", "confidence", "quote"],
    }


def _build_screening_tool(criterion_ids: list[str] | None = None) -> ToolSchema:
    """Constrain matched_criteria to the known criterion IDs (so the model can't invent labels)."""
    if not criterion_ids:
        return SCREENING_TOOL
    schema = copy.deepcopy(SCREENING_TOOL.input_schema)
    schema["properties"]["matched_criteria"]["items"]["enum"] = list(criterion_ids)
    return ToolSchema(name=SCREENING_TOOL.name, description=SCREENING_TOOL.description, input_schema=schema)


def _add_flag_check_to_schema(tool_schema: ToolSchema, criterion_ids: list[str] | None = None) -> ToolSchema:
    """Inject _flag_check: a named-slot object keyed by criterion_ids (each required), or the legacy
    free array when no IDs are known."""
    schema = dict(tool_schema.input_schema)
    props = dict(schema.get("properties", {}))
    if criterion_ids:
        props["_flag_check"] = {
            "type": "object",
            "description": "Re-verify each criterion against the full text. One entry per criterion, keyed by its ID.",
            "properties": {cid: _flag_check_item_schema() for cid in criterion_ids},
            "required": list(criterion_ids),
        }
    else:
        item = _flag_check_item_schema()
        item["properties"]["criterion_id"] = {"type": "string", "description": "Criterion identifier (e.g. B1, Population)"}
        item["required"] = ["criterion_id", "verdict", "reason"]
        props["_flag_check"] = {
            "type": "array",
            "description": "Re-verify each inclusion criterion against the full text. One item per criterion.",
            "items": item,
        }
    schema["properties"] = props
    schema["required"] = [*(r for r in schema.get("required", []) if r != "_flag_check"), "_flag_check"]
    return ToolSchema(
        name=tool_schema.name,
        description=tool_schema.description,
        input_schema=schema,
    )


def _complete_verdicts(verdicts: list[dict[str, Any]] | None, criterion_ids: list[str] | None) -> list[dict[str, Any]]:
    """The verdicts for the known criteria, in order; LLMError unless every one is PASS, FAIL or UNCERTAIN."""
    if verdicts is None:
        raise LLMError("There is no usable _flag_check, so there is no full-text verdict.")
    missing: list[str] = []
    if criterion_ids:
        by_id = {str(v.get("criterion_id")): v for v in verdicts}
        missing = [c for c in criterion_ids if c not in by_id]
        verdicts = [by_id[c] for c in criterion_ids if c in by_id]
    invalid = [str(v.get("criterion_id", "?")) for v in verdicts if v.get("verdict") not in _VERDICTS]
    if missing or invalid or not verdicts:
        named = ", ".join(missing + invalid) or "any criterion"
        raise LLMError(
            f"The _flag_check has no valid verdict for {named}, so a full-text verdict would skip it."
        )
    return verdicts


def _string_list(raw: Any, name: str) -> list[str]:
    """A list-of-strings output field; a lone string or a list serialized to JSON is repaired, so the
    cross-check never iterates a string by character, and any other shape fails the paper."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text.startswith("["):
            return [text] if text else []
        try:
            raw = json.loads(text)
        except ValueError as e:
            raise LLMError(f"{name} came back as a JSON string that does not parse ({e}). Re-run this paper.") from e
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise LLMError(f"{name} is not a list of strings. Re-run this paper.")
    return raw


def _unpacked_wrapper(raw: Any) -> Any:
    """A {value, quote} wrapper serialized into a string is parsed back; anything else, including
    text that merely looks like JSON, stays as it is."""
    if not (isinstance(raw, str) and raw.lstrip().startswith("{")):
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw
    return parsed if isinstance(parsed, dict) and "value" in parsed else raw


def _parse_json_blob(raw: Any, field: FieldSpec, *, opens: str = "[{") -> Any:
    """Models sometimes serialize a structured field into a JSON string instead of returning the
    structure. Tool use only guarantees the whole tool_input is valid JSON, not that it matches the
    declared schema, so nothing has checked the inside of that string. Parse it back, and fail the
    paper if it does not parse rather than storing an unusable string silently — raw_output keeps
    the original text either way."""
    if not (isinstance(raw, str) and raw.strip()[:1] in opens):
        return raw
    try:
        return json.loads(raw)
    except ValueError as e:
        raise LLMError(
            f"Field {field.name!r} came back as a JSON string that does not parse ({e}). "
            f"Re-run this paper."
        ) from e


def _unwrap_value_quote(raw: Any, *, with_quotes: bool, field: FieldSpec) -> tuple[Any, str | None]:
    if not with_quotes:
        return raw, None
    if field.type in ("string", "integer", "number", "boolean"):
        if isinstance(raw, dict) and "value" in raw:
            return raw.get("value"), raw.get("quote")
        return raw, None
    # list of scalars (multi-select) is wrapped as {value: [...], quote}
    if field.type == "list" and field.item_type != "object":
        raw = _parse_json_blob(raw, field)
        outer_quote = None
        if isinstance(raw, dict) and "value" in raw:
            raw, outer_quote = raw.get("value"), raw.get("quote")
            raw = _parse_json_blob(raw, field, opens="[")
        # Model sometimes over-wraps each item as {value, quote} even though the schema asks for one
        # quote per field. Flatten to values, and keep EVERY quote — source_quote is a single column,
        # so they are stacked blank-line separated (QUOTE_SEPARATOR) and split again for display.
        if isinstance(raw, list) and raw and all(isinstance(x, dict) and "value" in x for x in raw):
            quotes = [str(x["quote"]).strip() for x in raw if x.get("quote")]
            joined = QUOTE_SEPARATOR.join(quotes) if quotes else None
            return [x.get("value") for x in raw], (outer_quote or joined)
        return raw, outer_quote
    # Object / list-of-objects: keep full structure (quotes live at leaves inside).
    return _parse_json_blob(raw, field), None


def _format_source_message(source: Source) -> str:
    parts: list[str] = [f"Title: {source.title}"]
    if source.year:
        parts.append(f"Year: {source.year}")
    # Venue + DOI help the model judge the publication type (journal article vs thesis vs conference paper).
    if source.journal:
        parts.append(f"Journal / Venue: {source.journal}")
    if source.doi:
        parts.append(f"DOI: {source.doi}")
    if source.authors:
        shown = "; ".join(source.authors[:5])
        if len(source.authors) > 5:
            shown += " et al."
        parts.append(f"Authors: {shown}")
    if source.abstract:
        parts.append("")
        parts.append("Abstract:")
        parts.append(source.abstract)
    else:
        parts.append("")
        parts.append("Abstract: (not available)")
    return "\n".join(parts)
