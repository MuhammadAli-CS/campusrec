# Evaluation

Two offline evals. Neither needs real users, but both need a person to label data;
the numbers mean nothing without honest labels, so don't let a model or a script fill them in.

## 1. Recommender ranking

**Question:** for a student with given interests, does the top of the feed contain events they'd go to?
And how much does each part of the hybrid ranker contribute?

**Protocol** (standard pooled relevance judgments, as in TREC):

1. Pick a profile, a short interest string like a student would type. `personas.json` has 12
   to start from. Use your own interests for a couple; those are the most honest labels.
2. Label it:
   ```bash
   python -m campusrec.evaluate label --profile ml-hiker --interests "machine learning, hiking, free food"
   ```
   This pins today's date, takes the top 15 from **every** ranking variant, merges them and shuffles
   them, so you can't tell which ranker proposed what. Rate each one 2 (great fit), 1 (might go) or 0
   (not for me). That's about 40 events, around 5 minutes. Ratings are saved as you go (`judgments.jsonl`); `q` quits and
   rerunning resumes.
3. Score:
   ```bash
   python -m campusrec.evaluate recommender
   ```
   This reports NDCG@10, P@10 and MRR@10 for each variant, plus a 95% bootstrap confidence interval
   for "hybrid minus X" over profiles.

| variant | what it ranks by |
|---|---|
| `chronological` | soonest first: what a campus calendar shows (baseline) |
| `tfidf` | word overlap with your interests only |
| `embeddings` | sentence-embedding similarity only |
| `hybrid` | everything: words + embeddings + topics (the production ranker) |

**How many profiles?** 12–15 profiles give a usable confidence interval; fewer than about 8 won't
separate the variants. Labelling is pinned to its date, so you can keep adding profiles later.
`judged@10` shows how much of each top 10 you've rated. If it drops below about 0.9 after you change the
ranker, run `label` again on the same profile to rate the new arrivals.

## 2. Email extraction

**Question:** given a real club announcement, how often does each extractor get the event's
title, start, end and location right?

1. Save about 50 real listserv emails as `.eml` files in `evals/emails/`. In Gmail, open the message, choose ⋮ →
   *Download message*. Mix single-event emails, newsletters with several events, and emails with no event.
   These files contain real people's email, so they're git-ignored; keep it that way.
2. `python -m campusrec.evaluate init-email-labels` adds a blank entry per email to
   `evals/emails/labels.json`.
3. For each email, fill in every attendable event (`title`, `start` as local `YYYY-MM-DDTHH:MM`,
   `end` or `""`, `location` or `""`), use `[]` if there are none, and set `"labeled": true`.
   **Label from the email, before running any extractor**, or the labels drift toward its output.
4. `python -m campusrec.evaluate extraction` (it adds `claude` automatically when `ANTHROPIC_API_KEY` is set).

The output gives event-level precision, recall and F1, plus per-field accuracy over gold events (a missed event
counts as wrong on every field), seconds per email and error count.
