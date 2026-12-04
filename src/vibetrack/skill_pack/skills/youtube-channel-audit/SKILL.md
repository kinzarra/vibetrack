---
name: youtube-channel-audit
description: Audit a YouTube channel from its real numbers (YouTube Studio analytics, public pages, competitor channels) and return a ranked list of what to fix and what to film next. Use for "analyze my YouTube", "why are views falling", "what should I post next", "audit the channel".
---

# YouTube channel audit

The result is a decision document, not a tour of the dashboard: what works, what is broken, what to do in the next 30 days, each claim tied to a number and a video.

## 1. Get the data (read only)

Ask which channel if the task does not name it. Never guess a handle.

Take the first source that works, and say in the report which one was used:

1. **YouTube Studio in the browser** (the owner is signed in): Analytics, Advanced mode. Period: last 28 days and last 365 days, plus lifetime for the top list. Collect:
   - Overview: views, watch time, subscribers gained and lost, by day.
   - Content table, one row per video published in the last 12 months: impressions, impressions click-through rate (CTR), views, average view duration (AVD), average percentage viewed (APV), watch time, subscribers gained, publish date, length, format (long, Short, live).
   - Reach: traffic sources (Browse, Suggested, Search, Shorts feed, External, Channel pages) and the top search terms.
   - Audience: returning vs new viewers, when viewers are online, top geographies, age, "what your audience watches", "channels your audience watches".
   - For the 5 best and 5 worst long videos: open the retention graph and note the percentage left at 0:30, the steepest drops and any spike, with timestamps.
2. **Exported files** the owner put in the repository (CSV from Studio's Advanced mode).
3. **Public data only** (no sign-in): channel page, video pages, upload dates, views, likes, comment counts, titles, thumbnails, descriptions, chapters. Say plainly that CTR, retention and traffic sources are then unknown, and do not estimate them.

In Studio only read. Never press Publish, Save, Delete, Monetization, Settings, never answer comments, never change a title or a thumbnail. Recommend; the owner applies.

## 2. Diagnose

Work per format (long videos and Shorts never share an average).

- **Baseline**: the channel's own median for impressions, CTR, AVD, APV and views at day 7 and day 28. Judge every video against this baseline, not against numbers from blog posts. Ignore CTR of videos with fewer than about 5,000 impressions.
- **The four-cell read** of each video against the baseline:
  - high CTR, high retention: a winner. Find what it shares with other winners (topic, promise, length, first 30 seconds) and make more.
  - high CTR, low retention: the packaging promised something the video did not deliver. Fix the opening and the pacing, or the promise.
  - low CTR, high retention: a good video nobody clicks. New title and thumbnail first; this is the cheapest win.
  - low CTR, low retention: wrong topic for this audience. Do not repeat.
- **Impressions trend**: are impressions falling (YouTube shows the channel less: usually retention or satisfaction dropped earlier) or stable with falling CTR (packaging)?
- **Traffic mix**: a healthy long-form channel grows through Browse and Suggested. Search-heavy means evergreen topics work and titles should match queries. A Shorts-heavy mix with no long-form lift means the Shorts audience is not the long-form audience.
- **Returning viewers**: is the returning line flat, growing or decaying? A decaying line with good new-viewer numbers means the channel has no reason to come back (no series, no clear promise).
- **Cadence and decay**: uploads per month, gaps, and how fast a video stops getting views.
- **Topic clusters**: group the last 12 months of videos by topic and format; give each cluster its median views, CTR and APV, and its share of subscribers gained.
- **Competitors**: 3 to 5 channels from "channels your audience watches" or the niche. For each: upload cadence, their outliers (videos with several times their own median views in the last 90 days), the topics and title patterns of those outliers. An outlier on a similar-size channel is the strongest topic signal there is.
- **Channel page**: banner promise, the description's first two lines, channel trailer, playlists as series, end screens and cards on the top videos, links.

## 3. Report

Save as `marketing/youtube/YYYY-MM-DD-channel-audit.md` in the project's reports folder (VibeTrack names it in the task; without one, in the task's repository) (unless the task names another place) and give the summary in the answer.

1. **Verdict** in 3 to 5 sentences: the one thing holding the channel back and the one thing to do more of.
2. **Numbers**: the baseline table per format and the 28-day vs previous 28-day change.
3. **Winners and why** (3 to 5 videos, with links and numbers).
4. **Fix list**, ranked by expected effect over effort. Each item: the video or page, the evidence (number vs baseline), the exact change, how to tell in 14 days whether it worked.
5. **What to film next**: 10 topics, each with a working title, the thumbnail idea in one line, why it should work (own winner, competitor outlier or search demand) and the format.
6. **30-day plan**: week by week.
7. **Unknowns**: what could not be read and what access would close the gap.

Every number carries its period and source. A claim about how YouTube's recommendations work needs a link to YouTube's own help or Creator Insider; otherwise mark it as an assumption.
