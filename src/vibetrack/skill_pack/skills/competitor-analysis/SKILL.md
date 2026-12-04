---
name: competitor-analysis
description: 'Map the real competitors from the customer''s alternatives: what each promises, pricing and packaging, strengths and gaps from public evidence, a positioning map, and where to differ and where to match, every claim with a dated source. Use for "analyze competitors", "who are we up against", "compare us with", "how do others price this", "competitive landscape".'
---

# Competitor analysis

A picture of what the customer chooses between, built only from what can be seen in public, ending in a short list of where to differ and where to match.

## 1. Frame

- The product, the customer segment and the job the customer hires it for, in one sentence each. Take them from the repository (README, landing page, docs, pricing) and the task. Analyze one segment at a time: competitors differ by segment.
- The decision this serves: positioning, pricing, roadmap, a sales comparison page. It decides which columns matter.

## 2. Who the real competitors are

Start from the customer's alternatives, not from a list of similar companies. Find what people do today to get the job done:

| Type | What it is | Where to find it |
|---|---|---|
| Direct | same job, same kind of product | search results for the job, "alternatives to" pages, review sites, app stores |
| Indirect | same job, different kind of product | forums, communities, "how do you handle" threads |
| Do it by hand | spreadsheet, documents, a general tool, an in-house script | customer quotes, templates people share |
| Do nothing | living with the problem | reviews and threads on why people gave up or never started |

Pick 4 to 7 to study in depth, including at least one indirect alternative and always "do nothing". Say why each is on the list (who names it, and where) and who was left out.

## 3. Profile each one

Read the primary pages yourself: home page, pricing, docs, changelog or release notes, public roadmap, help center, status page, job posts. Then outside views: review sites, community threads, app store reviews. Record for each:

- **Promise**: the headline and subhead quoted exactly, the audience it names, the main proof it shows.
- **Pricing and packaging**: plans, price per unit and billing period, the value metric (per seat, per usage, flat), free tier or trial and its limits, what pushes a customer to the next plan, what is "contact sales". Record currency, region and the date seen.
- **Product**: the 5 to 8 capabilities that matter for the job, each marked yes, partly, no or not found, with the page that shows it. "Not found" is not "no".
- **Strengths**: what reviewers praise repeatedly (3 or more independent mentions) and what the product visibly does well.
- **Gaps**: repeated complaints, missing capabilities confirmed in docs, slow or silent changelog, limits in the pricing.
- **Direction**: what the last 6 to 12 months of changelog and job posts show they are building.

Reviews: read at least 15 to 20 per competitor where they exist, recent first, and separate the segment being analyzed from the rest. Quote under 25 words, with link and date. A single angry review is an anecdote, not a gap.

## 4. Evidence rules

- Every claim carries a source URL and the date it was seen (and the publication date when the page shows one). A page behind a login or a paywall is not used unless the task gives access; read only.
- No guessing at private numbers: revenue, customer counts, churn, conversion, internal costs. Use only what the company or a filing states, quoted as their claim. Unknown is written as unknown.
- Do not sign up with false details, contact their sales, or use anything not public. Third-party traffic or headcount estimates are labeled as estimates with their source.
- Describe the user's own product with the same rules and the same harshness.

## 5. Compare

- **Comparison table**: rows are the alternatives including the user's product and "do nothing"; columns are promise, audience, price for a typical customer (state the assumed size, for example 5 seats on a monthly plan), value metric, the key capabilities, main strength, main gap.
- **Positioning map**: choose 2 axes that customers actually trade off (taken from reviews and the promises, for example price against depth, or self-serve against assisted). Place each alternative with one line of justification. Give it as a table of coordinates and a short reading: which corner is crowded, which is empty, and whether the empty one is empty for a reason.

## 6. Where to differ and where to match

- **Match** (table stakes): what every serious alternative has and customers assume. Missing any of these loses the deal before the comparison starts.
- **Differ**: 2 or 3 places where the product can be clearly better for this segment, each backed by a competitor gap from step 3 and a real ability of the product. A difference the customer does not care about is not listed.
- **Leave**: where a competitor is stronger and catching up is not worth it; say for whom the competitor is the better choice.
- For each recommendation: the evidence, the confidence (high, medium, low) and what would confirm it.

## Output

Save under `research/competitors/` in the task's repository, unless the task says otherwise:

1. `YYYY-MM-DD-competitor-analysis.md`: the verdict in 5 sentences, the list of alternatives and why, the comparison table, the positioning map, match, differ and leave, then one profile per competitor, then what could not be found.
2. `YYYY-MM-DD-competitor-sources.csv`: competitor, claim, source URL, date seen, date published, type (own site, docs, pricing, changelog, review, other).

Write in the language of the reader; keep quotes in the original. The summary in the answer: who the real competitors are, the crowded and the empty positions, the 2 or 3 places to differ, and the gaps in the evidence.

Rules: read only in any external account or site; never publish, post or send anything. Do not commit or push unless the task says so. When blocked, say exactly what is needed to continue.
