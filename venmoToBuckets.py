#!/usr/bin/env python3
"""
venmoToBuckets.py
Merge one or more Venmo CSV exports into buckets.csv

  ID, Date (YYYY‑MM‑DD), Memo, Amount

• Amount keeps the sign but no dollar symbol.
• Deduplicates by ID across all inputs.
• Prints each file’s ending balance.
• Prompts on unknown Type rows.
"""
import sys, os, csv, subprocess, argparse, glob, re, datetime
from typing import List, Optional, Set, Tuple

def get_our_name() -> str:
    """Return the git user.name, lowercased. Requires two chunks of >3 chars each."""
    try:
        name = subprocess.run(
            ["git", "config", "user.name"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        name = ""
    chunks = name.split()
    if len(chunks) != 2 or any(len(c) <= 3 for c in chunks):
        sys.exit(f"Invalid git user.name {name!r}: need two chunks of >3 chars each")
    return name.lower()

OUR_NAME   = get_our_name()
OUTFILE    = "buckets.csv"

def confirm(msg: str) -> bool:
    return input(msg).strip().lower() in ("y", "yes")

def is_header(row: List[str]) -> bool:
    return "ID" in row and "Datetime" in row and "Ending Balance" in row

def clean_amt(raw: str) -> str:
    return raw.replace("$", "").replace(" ", "")

def process(path: str, writer: csv.writer, seen: Set[str]) -> None:
    with open(path, newline="", encoding="utf-8", errors="ignore") as fh:
        rdr = csv.reader(fh)

        header = False
        id_i=dt_i=type_i=note_i=from_i=to_i=tot_i=end_i=None
        ending_bal = None

        for row in rdr:
            if not any(c.strip() for c in row):
                continue
            if not header:
                if is_header(row):
                    header = True
                    id_i, dt_i      = row.index("ID"), row.index("Datetime")
                    type_i, note_i  = row.index("Type"), row.index("Note")
                    from_i, to_i    = row.index("From"), row.index("To")
                    tot_i,  end_i   = row.index("Amount (total)"), row.index("Ending Balance")
                continue

            tx_id = row[id_i].strip()
            if tx_id == "":                        # balance line
                bal = row[end_i].strip()
                if bal:
                    ending_bal = clean_amt(bal)
                continue
            if tx_id in seen:                      # numeric or alphanumeric IDs both valid
                continue

            date     = row[dt_i].split("T")[0]
            tx_type  = row[type_i].strip()
            note     = row[note_i].strip()
            frm, to  = row[from_i].strip(), row[to_i].strip()
            amount   = clean_amt(row[tot_i].strip())

            ttype = tx_type.lower()
            memo  = ""

            if "transfer" in ttype:
                memo = "transfer" + (f" {note}" if note else "")

            elif ttype == "payment":
                if frm.lower() == OUR_NAME or to.lower() == OUR_NAME:
                    memo = f"{frm} to {to}" + (f" {note}" if note else "")
                else:
                    continue

            elif ttype == "charge":
                # NEW FORMAT → "<From> requested from <To> …"
                if frm.lower() == OUR_NAME or to.lower() == OUR_NAME:
                    memo = f"{frm} requested from {to}" + (f" {note}" if note else "")
                else:
                    continue

            else:                                  # unknown type
                print(f"\nUnknown Type '{tx_type}' in {path} (ID {tx_id})")
                if not confirm("Include this transaction? (y/n): "):
                    continue
                custom = input("Enter memo text: ").strip()
                if not custom:
                    continue
                memo = custom

            writer.writerow([tx_id, date, memo, amount])
            seen.add(tx_id)

        print(f"'{path}': Ending balance = {ending_bal or 'N/A'}")

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
STMT_RE = re.compile(r"VenmoStatement_([A-Za-z]+)_(\d{4})(?:\s*\((\d+)\))?\.csv$", re.I)

def stmt_key(path: str) -> Optional[Tuple[int, int, int]]:
    """(year, month, copy#) parsed from a VenmoStatement_<Month>_<Year>(n).csv name."""
    m = STMT_RE.search(os.path.basename(path))
    if not m or m.group(1)[:3].lower() not in MONTHS:
        return None
    return int(m.group(2)), MONTHS[m.group(1)[:3].lower()], int(m.group(3) or 0)

def default_months(n: int) -> Set[Tuple[int, int]]:
    """This month and the n-1 before it, as (year, month)."""
    t = datetime.date.today()
    y, m, out = t.year, t.month, set()
    for _ in range(n):
        out.add((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out

def checkbox(items: List[str], checked: List[bool]) -> Optional[List[bool]]:
    """Curses checklist. ↑/↓/j/k move, space toggles, a = all, n = none, enter accepts, q aborts."""
    import curses
    def run(scr) -> Optional[List[bool]]:
        curses.curs_set(0)
        cur, top, sel = 0, 0, list(checked)
        while True:
            scr.erase()
            h, w = scr.getmaxyx()
            scr.addnstr(0, 0, "space: toggle  a: all  n: none  enter: go  q: quit", w - 1, curses.A_BOLD)
            rows = max(1, h - 2)
            top = min(max(top, cur - rows + 1), cur)
            for i, it in enumerate(items[top:top + rows]):
                j = top + i
                scr.addnstr(i + 1, 0, f"[{'x' if sel[j] else ' '}] {it}", w - 1,
                            curses.A_REVERSE if j == cur else 0)
            k = scr.getch()
            if k in (curses.KEY_UP, ord("k")):     cur = max(0, cur - 1)
            elif k in (curses.KEY_DOWN, ord("j")): cur = min(len(items) - 1, cur + 1)
            elif k == ord(" "):                    sel[cur] = not sel[cur]
            elif k == ord("a"):                    sel = [True] * len(items)
            elif k == ord("n"):                    sel = [False] * len(items)
            elif k in (10, 13, curses.KEY_ENTER):  return sel
            elif k in (ord("q"), 27):              return None
    return curses.wrapper(run)

def find_statements(args: argparse.Namespace) -> List[str]:
    found = [p for p in glob.glob(os.path.join(os.path.expanduser(args.dir), args.glob))
             if stmt_key(p)]
    if not found:
        sys.exit(f"No files matching {args.glob!r} in {args.dir}")
    found.sort(key=stmt_key, reverse=True)
    want = default_months(args.months)
    checked = [stmt_key(p)[:2] in want for p in found]
    if args.interactive:
        res = checkbox([os.path.basename(p) for p in found], checked)
        if res is None:
            print("Aborted."); sys.exit(0)
        checked = res
    picked = [p for p, c in zip(found, checked) if c]
    picked.reverse()                               # oldest first
    return picked

def main() -> None:
    ap = argparse.ArgumentParser(description="Merge Venmo CSV exports into buckets.csv. "
        "With no files given, finds VenmoStatement_*.csv in --dir and preselects recent months.")
    ap.add_argument("files", nargs="*", help="explicit CSVs (skips auto-search)")
    ap.add_argument("--dir", default="~/Downloads", help="where to search (default: %(default)s)")
    ap.add_argument("--glob", default="VenmoStatement_*.csv", help="filename pattern (default: %(default)s)")
    ap.add_argument("--months", type=int, default=2,
                    help="preselect this many most recent months, incl. this one (default: %(default)s)")
    ap.add_argument("-i", "--interactive", action=argparse.BooleanOptionalAction, default=None,
                    help="checkbox picker (default: on when run in a terminal)")
    args = ap.parse_args()
    if args.interactive is None:
        args.interactive = sys.stdin.isatty() and sys.stdout.isatty()

    print(f"Using name: {OUR_NAME}")
    files = args.files or find_statements(args)
    if not files:
        print("No files selected."); sys.exit(0)
    print("Files:\n  " + "\n  ".join(files))

    if os.path.exists(OUTFILE) and not confirm(f"'{OUTFILE}' exists—overwrite? (y/n): "):
        print("Aborted."); sys.exit(0)

    seen: Set[str] = set()
    with open(OUTFILE, "w", newline="", encoding="utf-8") as out_fh:
        w = csv.writer(out_fh)
        w.writerow(["ID", "Date", "Memo", "Amount"])
        for in_path in files:
            if not in_path.lower().endswith(".csv"):
                print(f"Skipping '{in_path}' (not .csv)"); continue
            if not os.path.isfile(in_path):
                print(f"Skipping '{in_path}' (missing)");   continue
            process(in_path, w, seen)

    print(f"\nFinished — {len(seen)} unique transactions → '{OUTFILE}'")

if __name__ == "__main__":
    main()

