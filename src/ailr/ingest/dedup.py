"""Deduplication: exact DOI match first, then exact title match, each guarded against merging distinct records."""

import html
import re
import unicodedata

from rapidfuzz import fuzz

from ailr.core.source import Source

# PDF linking picks the best-scoring record for a file; deduplication merges identical titles only.
TITLE_MATCH_SCORER = fuzz.token_sort_ratio
TITLE_MATCH_MAX_YEAR_GAP = 1      # online-first and print years of one paper can differ by one
TITLE_MIN_WORDS = 4               # "Editorial", "Introduction", "Reply": too generic to merge on title alone

_DOI_PREFIX = re.compile(r"^(?:https?://)?(?:(?:dx|www)\.)?doi\.org/|^doi:\s*", re.IGNORECASE)
_NO_ABSTRACT = {"no abstract available", "abstract not available", "no abstract"}

# Named tags only, so "p < 0.05" or "x<y" is never mistaken for markup.
_TAG = re.compile(
    r"<(/?)(?:jats:)?(p|br|hr|div|span|i|em|b|strong|u|sc|italic|bold|title|sec|list|list-item|sup|sub|inf)"
    r"(?=[\s/>])[^<>]*>",
    re.IGNORECASE,
)
_BLOCK_TAGS = {"p", "br", "hr", "div", "title", "sec", "list", "list-item"}
# Web of Science writes "&nbsp;" as "& nbsp;".
_ENTITY = re.compile(r"&\s?(#\d+|#x[0-9a-f]+|[a-z][a-z0-9]*);", re.IGNORECASE)


def _replace_tag(m: re.Match) -> str:
    name = m.group(2).lower()
    if name in _BLOCK_TAGS:
        return "\n"
    return "^" if name == "sup" and not m.group(1) else ""


def _replace_entity(m: re.Match) -> str:
    decoded = html.unescape(f"&{m.group(1)};")
    return m.group(0) if decoded == f"&{m.group(1)};" else decoded


def strip_markup(text: str | None, line_sep: str = "\n") -> str | None:
    """Text with the HTML/JATS tags and entities some exports leave in titles and abstracts resolved."""
    if not text or not (_TAG.search(text) or _ENTITY.search(text)):
        return text
    text = _ENTITY.sub(_replace_entity, _TAG.sub(_replace_tag, text))
    lines = (re.sub(r"[ \t ]+", " ", line).strip() for line in text.split("\n"))
    return line_sep.join(line for line in lines if line)


def normalize_title(title: str) -> str:
    title = strip_markup(title).lower()
    title = re.sub(r"[^\w\s]", " ", title)
    title = re.sub(r"\s+", " ", title)
    return title.strip()


def bare_doi(doi: str | None) -> str | None:
    """The DOI without a URL or doi: prefix or the punctuation a citation ends with, case kept; None when blank."""
    if not doi or not doi.strip():
        return None
    return _DOI_PREFIX.sub("", doi.strip()).strip().rstrip(".,;").strip() or None


def normalize_doi(doi: str | None) -> str | None:
    """One DOI written as a URL, with a doi: prefix, or in another case compares equal."""
    bare = bare_doi(doi)
    return bare.lower() if bare else None


def clean_abstract(abstract: str | None) -> str | None:
    """None for the placeholder some databases export in place of an abstract, e.g. Scopus."""
    if abstract and abstract.strip().strip("[].").strip().lower() in _NO_ABSTRACT:
        return None
    return abstract


def dedup_by_doi(sources: list[Source]) -> tuple[list[Source], list[Source]]:
    seen: dict[str, Source] = {}
    unique: list[Source] = []
    duplicates: list[Source] = []
    for s in sources:
        key = normalize_doi(s.doi)
        if key is None:
            unique.append(s)
        elif key in seen:
            duplicates.append(s)
        else:
            seen[key] = s
            unique.append(s)
    return unique, duplicates


def _years_agree(a: int | None, b: int | None) -> bool:
    return a is None or b is None or abs(a - b) <= TITLE_MATCH_MAX_YEAR_GAP


def _first_author_words(src: Source) -> set[str]:
    first = str(src.authors[0]) if src.authors else ""
    ascii_text = unicodedata.normalize("NFKD", first).encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z]+", ascii_text) if len(w) > 1 and w != "and"}


def _nothing_tells_them_apart(a: Source, b: Source) -> bool:
    doi_a, doi_b = normalize_doi(a.doi), normalize_doi(b.doi)
    if doi_a and doi_b and doi_a != doi_b:
        return False
    if not _years_agree(a.year, b.year):
        return False
    words_a, words_b = _first_author_words(a), _first_author_words(b)
    return not (words_a and words_b and words_a.isdisjoint(words_b))


def dedup_by_title_within(sources: list[Source], score) -> tuple[list[Source], list[Source]]:
    """The same title rule inside one import; of a matching pair, the record `score` ranks higher stays."""
    kept: list[Source] = []
    slots: dict[str, list[int]] = {}
    dropped: list[Source] = []
    for new in sources:
        norm = normalize_title(new.title)
        same = slots.get(norm, []) if len(norm.split()) >= TITLE_MIN_WORDS else []
        hit = next((i for i in same if _nothing_tells_them_apart(new, kept[i])), None)
        if hit is None:
            slots.setdefault(norm, []).append(len(kept))
            kept.append(new)
        elif score(new) > score(kept[hit]):
            dropped.append(kept[hit])
            kept[hit] = new
        else:
            dropped.append(new)
    return kept, dropped


def dedup_by_title(
    sources: list[Source],
    existing: list[Source],
) -> tuple[list[Source], list[tuple[Source, Source]]]:
    """Merge only identical titles that nothing else tells apart; the rest is left for screening.
    A record absorbs one new record at most: two versions that differ from each other (different
    DOIs, say) would otherwise overwrite it in turn and the first would vanish without a trace."""
    by_title: dict[str, list[Source]] = {}
    for e in existing:
        by_title.setdefault(normalize_title(e.title), []).append(e)

    kept: list[Source] = []
    matched: list[tuple[Source, Source]] = []
    claimed: set[int] = set()
    for new in sources:
        norm = normalize_title(new.title)
        candidates = by_title.get(norm, []) if len(norm.split()) >= TITLE_MIN_WORDS else []
        match = next((e for e in candidates if id(e) not in claimed and _nothing_tells_them_apart(new, e)), None)
        if match is not None:
            claimed.add(id(match))
            matched.append((new, match))
        else:
            kept.append(new)
    return kept, matched
