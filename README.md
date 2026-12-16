# budget-analysis

Personal tooling for analyzing data from the [Buckets](https://www.budgetwithbuckets.com/) budgeting app.

> **Note:** the Buckets database (`*.buckets`), rendered charts, and CSV exports contain real financial data and are git-ignored. See `.gitignore`.

## Web app

Run `make` and open <http://buckets.localhost:8137/>. Everything runs locally;
your file never leaves the machine. Details in [`web/README.md`](web/README.md).

- **Pie charts** (`/`) — browser version of the pie-chart explorer. Read-only.
- **Categorize** (`/categorize.html`) — swipe through uncategorized transactions
  and put them into buckets. Works well on a phone (the server listens on all
  interfaces, so open `http://<this machine's IP>:8137/categorize.html` on the
  same Wi-Fi).
  - **Swipe right** (→ / Enter) accepts the top suggestion, **left** (←) skips,
    **up** (↑) marks a transfer. The card shows a colored ✓ / ✕ / transfer overlay
    while you drag, so you can back out before letting go. `1`–`5` pick other
    suggestions, `/` searches all buckets, `n` edits the note, `z` undoes.
  - **Suggestions** come from your history: past transactions from the same
    vendor (payee/memo, normalized), ranked by which buckets they went into.
  - **Apply to all N like this** (`a`) categorizes every uncategorized
    transaction with the same payee and memo in one step.
  - **Notes**: transaction notes are shown and editable; bucket notes show in
    search results.
  - **Safety**: writes straight to the live file, so Buckets sees the changes
    next time it opens it. The first time the page is opened in each server run,
    it saves a backup to a `backups/` folder next to the file,
    `backups/<name>-backup-<timestamp>.buckets`. It refuses to
    save while Buckets is running, while any other program has the file open, or
    if the schema doesn't match. Undo history is kept in a `categorize_undo`
    table in the file, so it survives restarts.
  - Doesn't support split transactions; skip those and do them in Buckets.

## Scripts

- **`budget_pie.py`** — An interactive pie-chart explorer for a Buckets `*.buckets` SQLite database, with a tree of bucket groups and tabs for allocations, actual income, and spending.
- **`serve.py`** — Local server behind `make`: serves `web/` and the categorizer's small JSON API (see [Web app](#web-app)).
- **`venmoToBuckets.py`** — Merges one or more Venmo CSV exports into a deduplicated `buckets.csv` for import.
- **`bankDiff.py`** — Diffs a bank export (QFX/OFX or CSV) against a Buckets account: lists bank transactions missing from Buckets, and Buckets transactions not in the export (flagging likely doubles). Never writes to the Buckets file.
- **`usageDirectAppToBucketsFile.sql`** — SQL that converts UsageDirect app-usage time into per-application cost rows for analysis.
