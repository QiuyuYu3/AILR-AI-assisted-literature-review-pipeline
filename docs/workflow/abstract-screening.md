# Abstract screening

Title & abstract screening with the AI as a second reviewer. This is where the bulk of the library is narrowed down, so the workflow is built to keep the two reviewers independent and to let you trust the AI before you rely on it. Sidebar (under **Abstract**): **Workflow**, **Screening**, **Conflicts**.

## 1. Set up the prompt

Who screens this stage, `assisted` (AI + 1 human) or `independent` (2 humans), is set once on [**Protocol → Workflow**](../protocol.md#workflow) alongside the other two stages, not here. It decides who reviews what and what stays blinded (see [workflow modes](../concepts.md#workflow-modes)).

The **Workflow** page (abstract) has three tabs:

- **Prompt.** Edit the screening prompt and optional **additional instructions** (stage-specific guidance). Your **criteria** are *not* here: they are shared with extraction and defined once on the [Protocol](../protocol.md) page, and the prompt refers to them as `{{criteria}}`, which is filled in when the AI runs. A **Full prompt preview** below the editor shows the finished prompt exactly as sent, with the criteria already filled in. A second, collapsed section holds the optional [cross-check](#screening-cross-check) prompt.
- **Calibration.** Test the prompt on a sample before committing to it (see below).
- **AI screening.** Run the AI, or import results you ran externally.

![abstract prompt tab, with the full prompt preview](../figures/abstract_workflow_prompt.png)

![abstract AI screening tab](../figures/abstract_workflow_ai.png)

![abstract calibration tab](../figures/abstract_workflow_calibration.png)

### Calibrate the prompt

Calibration tests the prompt on a small sample, so you trust it before spending tokens on the whole library:

**Quick test** runs the prompt on a few abstracts and lets you read the AI's reasoning *without* touching your real decisions. Use it while you are still editing the wording. Choose **Random sample** (N) or **Pick specific papers** (search by author / title / DOI / id) to test on cases you care about.

To judge those same papers yourself, go to **Screening → status "Last quick test"**: it lists exactly the papers the most recent quick test covered, without showing you the AI's verdict. Decide them, then compare against the AI's output on the calibration page. The calibration κ counts uncertain as include, the way the methods text reports κ, and the stricter three-way κ is shown beside it. Cohen's κ against every AI decision in the review is on the [Reports](reports.md) page.

Iterate the prompt until agreement is acceptable. Each run snapshots a **prompt version**, so every later decision can be traced back to the exact wording that produced it, and you never lose track of which prompt screened which papers.

:::{tip}
If κ is low, read the disagreements rather than just lowering the bar: usually a couple of criteria are ambiguous, and tightening their wording in the prompt fixes far more than a longer prompt would.
:::

## 2. Run AI screening

With a calibrated prompt, use the **AI screening** tab to run screening across the un-screened sources. Use **Mock** if you just want to populate the UI with no API call (e.g. to rehearse the workflow before paying for tokens). The run makes several AI calls in parallel: 4 by default, set by `screening.workers` in `lit_review.yaml` (see [per-stage models](../concepts.md#per-stage-models)).

Importing results you ran elsewhere asks for the **model** that produced them and records it on every decision, so the methods text names the model that actually screened rather than the one in the current configuration. A record whose `source_id` and `doi` point to different papers is skipped and listed in the import message. If a paper appears more than once in the file, only its last record is imported.

CLI equivalent:

```bash
ailr screen <project-folder> --limit 50        # real AI, first 50
ailr screen <project-folder> --mock            # no API call
```

## 3. Human screening

The **Screening** page is a card list: each paper shows its title and abstract with **Include / Exclude / Uncertain** buttons. Work through the queue at your own pace. The page remembers where you are.

:::{important}
The **AI's decision stays blinded** until you commit yours. This keeps your judgement independent, the whole point of a second reviewer. Only after you decide is the AI's verdict revealed and any disagreement logged.
:::

In `assisted` mode the queue **divides the work** between humans (one human per paper), so two people screening at once never double up. In `independent` mode every human screens every paper, and the two passes are reconciled afterwards.

Three aids for working through the list: **sort by AI confidence (lowest first)** to surface the papers the AI was least sure about, an **AI outdated** badge that flags any paper the AI screened under criteria or a prompt that have since changed (so you know which to re-run), and a **search** box that takes text or the **`#123`** number printed on the card. `#123` opens that one paper, while a bare `123` matches it *and* runs the usual text search.

:::{note}
When the AI's verdict is revealed, it comes with a **per-criterion breakdown**: for each of your criteria, the AI gives a **PASS / FAIL / UNCERTAIN** verdict with its reason and a supporting quote. So an include/exclude is auditable criterion by criterion, not just a single label. It is the same structured check the full-text stage uses.
:::

![screening card](../figures/abstract_screening1.png)

![screening card, AI revealed](../figures/abstract_screening2.png)

## 4. Reconcile conflicts

Where the AI and human (or two humans) disagree, the pair appears on the **Conflicts** page. Read both verdicts side by side. The card shows the AI's **per-criterion** PASS / FAIL / UNCERTAIN verdicts (with confidence and quote) under its rationale, so you can see exactly which criterion drove the disagreement. Then record the final decision. This is the adjudication step that PRISMA expects to be documented. Included papers move on to [full text](full-text.md), and excluded papers are counted on the PRISMA diagram with their reason.

:::{important}
A paper leaves this stage only once it is **settled**: everyone the workflow calls for has voted, and any disagreement has been adjudicated. Until then it stays here, out of the full-text queue, and PRISMA counts it as neither included nor excluded.

In `assisted` that includes the AI. A paper you screened before the AI did, such as one imported after the last AI run, waits until AI screening has run on it. The **Awaiting AI** status filter lists these papers and the dashboard counts them.
:::

![abstract conflicts](../figures/abstract_conflicts.png)

(screening-cross-check)=
## 5. Cross-check (optional)

:::{warning}
Not yet tested in production.
:::

Optional, and off the critical path: a cross-check **audits decisions that already exist** rather than making any of its own. It never overrides a decision, never enters conflict resolution or agreement statistics, and nothing it finds blocks anything. See [Cross-check](../concepts.md#cross-check) for why it is kept out of those. This is the same feature the [full-text stage](extraction.md#extraction-cross-check) uses, pointed at screening records.

Both layers run from the **AI screening** tab, over the whole project:

- **Deterministic** (free, no API call). It checks four things: every evidence quote appears verbatim in the title or abstract, every cited criterion ID exists, every criterion carries a PASS / FAIL / UNCERTAIN verdict, and the decision does not contradict those verdicts (*include* while a criterion is marked FAIL, or *exclude* while every criterion passes). UNCERTAIN verdicts are deliberately not flagged in either direction: leaving a doubtful abstract for full text is the correct call at this stage, not an inconsistency.
- **LLM** (costs tokens). A second model is given the recorded decision, its reason and quotes, plus the title and abstract, and returns agree / disagree / uncertain with a one-sentence reason. It is not shown the screener's confidence, which would anchor it. One call per screened paper, so at this stage that is the whole corpus. Off until enabled under **Settings → Cross-check**, where the checker's model is set. It refuses to run on the model that did the screening.

Findings surface only once you have voted on a paper. Before that they would give away that the AI has acted, which is what the blinding exists to prevent. A flagged card shows a **Cross-check flagged** badge and a **Cross-check** link that opens the findings, and the queue has a **Cross-check flagged** status filter. A finding goes stale, and drops out of both, when the decision it judged is re-screened.

A quote that fails to match is a prompt to look, not a verdict: models trim and lightly reword quotes, and that alone is enough to miss a substring match.
