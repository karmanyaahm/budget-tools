#!/usr/bin/env python3
"""
bankDiff.py
Diff a bank export (QFX/OFX, or CSV with Date + Amount columns) against a
Buckets account.

  ./bankDiff.py statement.qfx [--db "My Budget.buckets"] [--window 5]

Pick the account from the list (Enter = the one that shares the most
transactions with the export). Transactions match one-to-one on exact amount
with posted dates within --window days, closest first. Prints bank txns missing
from Buckets, and Buckets txns not in the export; the latter are marked DOUBLE
when Buckets has another same-amount txn nearby.

The Buckets file is copied to a temp file first, so it is never modified or
locked.
"""
import argparse, atexit, csv, html, os, re, shutil, sqlite3, sys, tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import List, NamedTuple


class Txn(NamedTuple):
    day: date
    cents: int
    desc: str


def to_cents(raw: str) -> int:
    return int(Decimal(raw.strip().replace("$", "").replace(",", "")) * 100)


def read_qfx(path: str) -> List[Txn]:
    text = open(path, encoding="utf-8", errors="ignore").read()
    out = []
    for block in re.findall(r"<STMTTRN>(.*?)</STMTTRN>", text, re.S | re.I):
        def tag(name):
            m = re.search(rf"<{name}>([^<\r\n]*)", block, re.I)
            return html.unescape(m.group(1).strip()) if m else ""
        day = datetime.strptime(tag("DTPOSTED")[:8], "%Y%m%d").date()
        desc = " ".join(x for x in (tag("NAME"), tag("MEMO")) if x)
        out.append(Txn(day, to_cents(tag("TRNAMT")), desc))
    return out


def parse_date(s: str) -> date:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s.strip()[:10], fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognized date {s!r}")


def read_csv(path: str) -> List[Txn]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rows = [{k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
                for r in csv.DictReader(fh)]
    if rows and not {"date", "amount"} <= rows[0].keys():
        sys.exit(f"{path}: need Date and Amount columns, got {list(rows[0])}")
    return [Txn(parse_date(r["date"]), to_cents(r["amount"]),
                " ".join(r.get(k, "") for k in ("name", "description", "memo")).strip())
            for r in rows if r["date"]]


def open_db_readonly(path: str) -> sqlite3.Connection:
    tmp = tempfile.NamedTemporaryFile(suffix=".buckets", delete=False)
    with open(path, "rb") as src, tmp:
        shutil.copyfileobj(src, tmp)
    atexit.register(os.unlink, tmp.name)
    return sqlite3.connect(f"file:{tmp.name}?mode=ro", uri=True)


def read_buckets(db: sqlite3.Connection, acct_id: str) -> List[Txn]:
    rows = db.execute(
        "SELECT posted, amount, coalesce(nullif(payee,''), memo, '') "
        "FROM account_transaction WHERE account_id = ?", (acct_id,)).fetchall()
    return [Txn(date.fromisoformat(p[:10]), int(a or 0), d or "") for p, a, d in rows]


def match(bank: List[Txn], ours: List[Txn], window: int):
    """One-to-one on equal amount, closest dates first. Returns unmatched (bank, ours)."""
    by_amt = defaultdict(list)
    for j, t in enumerate(ours):
        by_amt[t.cents].append(j)
    pairs = sorted((abs((b.day - ours[j].day).days), i, j)
                   for i, b in enumerate(bank) for j in by_amt[b.cents])
    used_b, used_o = set(), set()
    for gap, i, j in pairs:
        if gap <= window and i not in used_b and j not in used_o:
            used_b.add(i); used_o.add(j)
    return ([t for i, t in enumerate(bank) if i not in used_b],
            [t for j, t in enumerate(ours) if j not in used_o])


def choose_account(accts: list, scores: dict, n_bank: int) -> tuple:
    best = max(range(len(accts)), key=lambda i: scores[accts[i][0]])
    default = best + 1 if scores[accts[best][0]] else None
    print(f"Match = bank txns found in that account / {n_bank} txns in the bank file\n")
    for i, (aid, name, closed) in enumerate(accts, 1):
        sc = f"{scores[aid]}/{n_bank}" if scores[aid] else ""
        print(f"{'*' if i == default else ' '}{i:3}. {sc:>9}  {name}{'  (closed)' if closed else ''}")
    while True:
        s = input(f"Account # [{default or ''}]: ").strip() or str(default)
        if s.isdigit() and 1 <= int(s) <= len(accts):
            return accts[int(s) - 1][:2]


def show(title: str, txns: List[Txn], tag=lambda t: "") -> None:
    print(f"\n{title}: {len(txns)} txns, net {sum(t.cents for t in txns) / 100:+,.2f}")
    for t in sorted(txns):
        print(f"  {t.day}  {t.cents / 100:>11,.2f}  {tag(t):7}{t.desc[:70]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", help="bank export (.qfx/.ofx or .csv)")
    ap.add_argument("--db", default="My Budget.buckets", help="Buckets file (default: %(default)s)")
    ap.add_argument("--window", type=int, default=5, help="max days between matched dates (default: %(default)s)")
    ap.add_argument("--closed", action="store_true", help="include closed accounts in the list")
    args = ap.parse_args()

    bank = (read_qfx if args.file.lower().endswith((".qfx", ".ofx")) else read_csv)(args.file)
    if not bank:
        sys.exit(f"No transactions found in {args.file}")
    lo, hi = min(t.day for t in bank), max(t.day for t in bank)
    pad = timedelta(days=args.window)  # so txns at the export's edges can still match

    db = open_db_readonly(args.db)
    in_range = lambda aid: [t for t in read_buckets(db, aid) if lo - pad <= t.day <= hi + pad]
    accts = [a for a in db.execute("SELECT id, name, closed FROM account ORDER BY closed, name COLLATE NOCASE")
             if args.closed or not a[2]]
    scores = {aid: len(bank) - len(match(bank, in_range(aid), args.window)[0]) for aid, *_ in accts}
    acct_id, acct_name = choose_account(accts, scores, len(bank))

    ours = in_range(acct_id)
    missing, extra = match(bank, ours, args.window)
    extra = [t for t in extra if lo <= t.day <= hi]
    is_double = lambda t: sum(u.cents == t.cents and abs((u.day - t.day).days) <= args.window
                              for u in ours) > 1

    print(f"\n{acct_name}\n{lo} .. {hi}: bank {len(bank)} txns, "
          f"Buckets {sum(lo <= t.day <= hi for t in ours)} txns, {len(bank) - len(missing)} matched")
    show("Missing from Buckets", missing)
    show("In Buckets but not in bank file", extra, lambda t: "DOUBLE" if is_double(t) else "")


if __name__ == "__main__":
    main()
