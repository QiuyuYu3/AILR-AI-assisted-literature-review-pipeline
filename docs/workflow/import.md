# Import & deduplicate

The first stage: bring your database search results in and flag duplicates, so that everything downstream works from one clean set of records. Sidebar: **Import**, with **Sources**, **Tags**, and **Duplicates** for managing the records afterwards.

## Import references

On the **Import** page, drop a **RIS / BibTeX / CSV** export of your search results. One file per database export is fine, and you can import several in turn (a paper found in two databases is caught at the deduplicate step). Pick the file's **source database** (a required selector with the common databases like WoS, PubMed, and Scopus, a custom field for anything else, and *Auto-detect*) so each record remembers where it came from. This is what lets the PRISMA flow report "records identified per database". A BibTeX file with an entry that cannot be read is refused as a whole, naming the line of each broken entry, so no record goes missing without notice.

![import](../figures/import.png)

Each imported record becomes a **source** with its bibliographic metadata (title, abstract, authors, year, journal, DOI/PMID). HTML tags and entities that some exports leave in titles and abstracts (Web of Science writes `& nbsp;` and `</p>`, for example) are removed on import, so they appear neither on the cards nor in the AI's prompt. Records imported before this cleaning keep the text as it was.

:::{note}
This bibliographic metadata is **never re-extracted by the AI**. It is the trusted record, and is joined back into every export by `source_id`. The AI only ever adds what the *full text* contains, so your citations stay authoritative.
:::

CLI equivalent:

```bash
ailr ingest <project-folder> results.ris --source-db PubMed
```

## Records found outside a database search

PRISMA 2020 reports studies found by **citation searching** (snowballing), **hand searching**, or on **websites and organisation pages** as a *separate arm* of the flow diagram, not mixed in with the database results. The source selector on the Import page has these as their own options, below the databases. Pick the matching one instead of typing it in as a custom database name: that is what puts those records in the second arm.

Both arms then run through exactly the same screening and full-text queues — the split only affects reporting. If a review has no such records, the flow diagram stays single-column as before.

:::{note}
Deduplication runs across both arms together. If a citation-searched record was already in your database results, it is dropped as a duplicate rather than counted twice, and it is counted under the arm it was imported through, so each arm's "records identified" is its count before deduplication, as PRISMA 2020 reads it.
:::

## Record your search strategy

For a reproducible review, PRISMA expects you to report *what you searched and how*. On the **Import** page you can **archive each database's search**: the query string, the date, any limits (years, language, and so on), and the number of records it returned. Recorded searches are listed on the page under **Recorded searches**, and are emitted in the **methods export**, so the search appendix writes itself instead of being reconstructed from memory.

This is optional but worth doing at import, while the details are fresh.

## Deduplicate

Duplicates are removed **automatically** on import, by two rules. Both are deliberately cautious: merging two different papers quietly drops one of them, while a duplicate that slips through only costs an extra screening decision.

- **DOI**: the same DOI, however it is written (bare, as a `https://doi.org/` link, or with a `doi:` prefix).
- **Title**: the same title once case, punctuation and spacing are ignored. Even then the two records are kept apart if the title is shorter than four words (an editorial, an introduction), if both carry DOIs and they differ, if their publication years are more than a year apart, or if their first authors share no name. A typo, a spelling variant or a reordered title is not merged.

When two records are merged on title, the more complete one is kept (DOI first, then authors, then the other fields) and the other is logged. A duplicate that gets through shows up in screening, where the card's **Duplicate** button flags it. Flagged records drop out of the queues and are counted in the PRISMA flow's "duplicates removed" box and in no box below it, so that number is auditable rather than a manual guess.

The **Duplicates** page lists both kinds: the records you flagged by hand and the records **removed at import**. Either can be **restored** if it was not a duplicate after all; a record removed at import keeps its full content, so it comes back complete.

![duplicates](../figures/duplicates.png)

## Manage records

| Page | Use it to |
|------|-----------|
| **Sources** | the master spreadsheet: filter, bulk-edit, tag, and inspect every record (see below) |
| **Tags** | create labels (e.g. by sub-question or source) to apply on Sources |
| **Duplicates** | review and resolve the auto-flagged duplicate pairs |

### Tags

Create tags on the **Tags** page, for example one per sub-question, per reviewer's batch, or to mark records that need a second look. Tags are then applied in bulk from the Sources page and can be used as a filter anywhere a record list appears, so they are a lightweight way to slice a large library without changing any screening decision.

![tags](../figures/tags.png)

### The Sources page

**Sources** is the workhorse table (an ag-grid spreadsheet) you will come back to throughout the review, not just at import. From here you can:

- **Choose which columns to show.** Presets (*Screening*, *Full-text & extraction*, *Bibliographic*, *All*) or a custom column picker, plus a **quick filter** box that searches every column.
- **Filter** by stage (abstract-human / full-text-human / AI) and by decision (include / exclude / uncertain / not yet decided), for example to find everything the AI marked *uncertain* but no human has touched.
- **Bulk-set a decision** on the selected rows: choose the **stage** (abstract or full-text), the decision (include / exclude / uncertain), and an optional reasoning. Useful for clearing an obvious batch without clicking through cards one by one. It goes through the **same vote lock** as the buttons on the cards, so under `assisted` a paper another reviewer has already screened is skipped rather than double-voted, and the result says how many were skipped and why.
- **Bulk-tag.** Add or remove a tag on the selected rows.
- **More bulk actions.** *Mark as duplicate*, *Move to abstract screening*, or *Move back to full-text* for the selected rows.
- **Edit a paper's metadata.** Select a row and click **Edit metadata** to fix its DOI, title, authors, year, journal, source database, or abstract (a confirm dialog). A **missing-DOI reminder** flags records without a DOI, since DOI is what keeps deduplication and PDF linking reliable.
- **View an extraction.** Open any source to see its AI-extracted fields (value, quote, confidence) and its flag-check verdicts, without leaving the table.

![sources](../figures/sources.png)

:::{tip}
Bulk-setting decisions here writes the same audited rows as the card UI; it does not bypass the trail. Use it to speed up the clear-cut cases, and the **Screening** cards for the judgement calls.
:::

When references are in and duplicates resolved, move on to [abstract screening](abstract-screening.md).
