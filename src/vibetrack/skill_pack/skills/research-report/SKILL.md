---
name: research-report
description: 'Answer a question with evidence: a search plan, primary sources first, an evidence table with dates and quality, disagreements weighed, confidence levels and a short conclusion with every claim linked. Use for "research this", "find out whether", "what do we know about", "is it true that", "compare the options".'
---

# Research report

A short answer the reader can act on, and under it the evidence that lets them check every sentence.

## 1. Frame the question

- Restate the question in one sentence. Split a broad one into 3 to 6 sub-questions that can each be answered yes, no or with a number.
- Write down the decision behind it and **what would change it**: "if X is above N, we do A; otherwise B". This decides where depth is spent. If the decision is unknown and the question is wide, ask once.
- Set the limits: geography, time period, language, how recent a source must be (default: the last 2 years for markets and software, any age for stable facts).
- Read what the repository already holds on the topic (`research/`, docs, earlier reports) so nothing is repeated.

## 2. Search plan

Before searching, list for each sub-question: where the answer most likely lives, 3 to 5 queries (include the terms an expert would use and the terms a critic would use), and what a good source for it looks like. Search in the language of the subject as well as in English. Stop a sub-question when 3 independent sources agree or when 2 further searches bring nothing new; write down which.

## 3. Sources: primary first

Order of preference:

1. **Primary**: official statistics, filings, laws and standards, original papers and datasets, the product's own documentation, pricing pages and changelogs, first-hand statements.
2. **Secondary with method**: surveys and reports that show sample and method, review articles, quality journalism that names its sources.
3. **Weak**: blogs without sources, vendor marketing, forum posts, aggregator pages, undated pages. Use only as a lead to something better, or mark the claim as weak.

Open the source itself: never cite a claim from a search snippet or from a page that only repeats another. Trace a number to where it was first published. Note the publication date and the date the data covers; they often differ. Two articles that quote the same report are one source.

## 4. Evidence table

One row per claim that the conclusion rests on:

| # | Claim | Source (title, URL) | Published | Data period | Quality | Notes |
|---|---|---|---|---|---|---|

Quality is one of: primary, secondary with method, weak. Notes hold the exact figure or a quote under 25 words, the sample size, the definition used, and any interest the source has in the result.

## 5. Disagreement

When sources disagree, do not average and do not pick silently. Show both figures side by side, then check in this order: different definitions, different periods, different populations, different methods, an interested party. State which is more believable and why, or state that it cannot be settled and what would settle it.

## 6. Confidence

Label every finding:

- **High**: 2 or more independent primary sources agree, recent, no serious counter-evidence.
- **Medium**: one primary source, or several secondary ones that agree.
- **Low**: weak sources only, old data, or an estimate built by the report itself. Show the arithmetic of every estimate and label it as an estimate.

## 7. What could not be found

List each sub-question left open or partly open: what was searched, where, and what would answer it (a paid database, a data request, an interview, access the task did not give). An honest gap is part of the result. Never fill it with a plausible guess.

## Output

Save under `research/` in the task's repository, unless the task says otherwise:

1. `YYYY-MM-DD-<slug>.md`, in this order: the conclusion in 3 to 6 sentences with its confidence, the answer to each sub-question, what it means for the decision, disagreements, what could not be found, the method (queries, dates searched, limits), the source list.
2. `YYYY-MM-DD-<slug>-evidence.csv`: the evidence table.

Every factual sentence carries a link to its source or a row number of the evidence table. Write the report in the language of its reader; keep quotes in the original with a translation.

The summary in the answer: the conclusion, the confidence, the 3 strongest pieces of evidence with links, and the open gaps.

Rules: never invent a source, a quote, a number or a date. A source that could not be opened is listed as not verified. Read only: no sign-ups, no forms, no messages sent to anyone. Do not commit or push unless the task says so. When blocked, say exactly what is needed to continue.
