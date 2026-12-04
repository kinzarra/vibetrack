---
name: seo-site-audit
description: 'Audit a website for search: indexing and technical health, on-page quality, content gaps, links and visibility in AI answers, using Ahrefs, Search Console data and the live pages. Returns a ranked fix list. Use for "audit my SEO", "why is traffic falling", "check the site", "technical SEO".'
---

# SEO site audit

The result is a ranked list of fixes with evidence, not a 200-item checklist. Ten fixes that move traffic beat a hundred warnings.

## 1. Collect (read only)

Ask for the domain if the task does not name it.

- **Ahrefs** (when the connector is there; read its `doc` tool before the first call of each tool): domain rating, organic traffic and keywords history, top pages, organic keywords with positions, organic competitors, backlinks and referring domains (new and lost), broken backlinks, the Site Audit project's issues when one exists, Search Console tools (clicks, impressions, CTR by query and page, position history) when the project has GSC linked, Brand Radar for mentions in AI answers.
- **Search Console in the browser** when Ahrefs has no GSC link: Performance (16 months, queries and pages), Pages indexing report, Core Web Vitals, Sitemaps, Manual actions.
- **The live site**: fetch `robots.txt`, the sitemap(s), the home page, and a sample of 15 to 30 pages across every template (home, category, product or article, landing). For each: status code, redirect chain, canonical, meta robots, title, description, H1, heading outline, word count, internal links in and out, images without alt, structured data, hreflang, Open Graph.
- **The code**, when the task's repository is the site: how titles, canonicals, the sitemap and structured data are generated. A template bug is fixed once, not page by page.

Only use the Ahrefs tools that read. Never create, change or delete Ahrefs projects, keyword lists or reports, and never post anything.

## 2. Check, in this order

1. **Can it be crawled and indexed?** robots.txt blocks, noindex by mistake, canonical pointing elsewhere, sitemap listing dead or redirected URLs, pages in the sitemap but not indexed, soft 404s, http/https and www duplicates, parameter and pagination duplicates, JavaScript-only content.
2. **Is it losing what it had?** Pages and queries whose clicks fell (compare 3 months with the 3 before, and year over year): position loss, CTR loss at the same position (title or snippet), cannibalization (several URLs swapping for one query), content that aged.
3. **Quick wins**: queries at positions 4 to 15 with real impressions (a better title, a section that answers the query, internal links); pages with high impressions and low CTR; pages with backlinks that return 404 (redirect them).
4. **On-page**: one topic and one H1 per page, a unique title under about 60 characters that names the query and the reason to click, a description that sells the click, headings that match what people ask, the answer early in the text, structured data that fits the page type (Organization, Product, Article, FAQ, Breadcrumb), internal links with descriptive anchors.
5. **Structure and internal links**: orphan pages, important pages deeper than 3 clicks, hubs without links to their articles.
6. **Speed and UX**: Core Web Vitals from field data first (Search Console, CrUX), lab numbers second; heavy images, render-blocking scripts, layout shift.
7. **Links**: referring domains trend, lost links worth recovering, toxic patterns only if a manual action exists, link gaps against 3 competitors.
8. **Content gap**: keywords competitors rank for and the site does not (hand the list to the `seo-growth-plan` skill for the plan).
9. **AI answers**: is the brand cited by AI assistants for its main topics, is there an `llms.txt`, are the key facts stated plainly on the page in text.
10. **International and local**, when relevant: hreflang pairs, language per market, business profile.

## 3. Report

Save as `marketing/seo/YYYY-MM-DD-site-audit.md` in the project's reports folder (VibeTrack names it in the task; without one, in the task's repository) and give the summary in the answer.

1. **Verdict** in 3 to 5 sentences, with the traffic trend and its main cause.
2. **Scorecard**: indexing, content, links, speed, each as good / needs work / broken with one line of evidence.
3. **Fix list**, ranked by impact over effort. Each item: what is wrong, the evidence (URL, query, number, period, source), the exact change (the new title text, the redirect map, the code location), who can make it (content, developer), how to check it worked.
4. **Quick wins for this week** (up to 10).
5. **Unknowns**: what could not be checked and which access would close the gap.

Rules: change the site only when the task asks for it; otherwise recommend. No hidden text, doorway pages, bought links or any tactic search engines penalize. A claim about how a search engine behaves needs a link to its own documentation.
