#!/usr/bin/env python3
"""
serve.py — local server for the web app: the pie-chart explorer (/) and the
swipe categorizer (/categorize.html).

NOTE: the categorizer was never actually used on a real budget. It was only
tested on throwaway copies. It doesn't support split transactions. Treat it as
an unfinished experiment.

The pie charts only read. The categorizer writes straight to the live file,
so Buckets sees the changes the next time it opens it. Before the first write of
each server run it saves a backup to a "backups" folder next to it,
"backups/<name>-backup-<timestamp>.buckets". It
refuses to save while Buckets is running or any other program has the file open.

Suggestions come from history: transactions with the same (normalized)
payee/memo, ranked by which buckets they went into before.

  ./serve.py ["My Budget.buckets"] [--port 8137] [--bind ::]
"""
import argparse, contextlib, json, os, re, socket, sqlite3, subprocess, sys, threading, time
from collections import Counter, defaultdict
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# Columns this tool reads or writes. If a Buckets update changes them, stop.
REQUIRED = {
    "account": {"id", "name", "closed", "offbudget", "kind"},
    "account_transaction": {"id", "posted", "account_id", "amount", "memo", "payee", "general_cat"},
    "bucket": {"id", "name", "kicked", "group_id", "ranking"},
    "bucket_group": {"id", "name", "ranking"},
    "bucket_transaction": {"id", "posted", "bucket_id", "amount", "memo", "account_trans_id"},
}

class Refused(Exception):
    """A safety check failed; shown to the user, nothing written."""

def die(msg: str) -> None:
    raise Refused(msg)

def buckets_running() -> bool:
    """Buckets by process name, or its AppImage (whose processes may be named otherwise)."""
    if subprocess.run(["pgrep", "-ix", "buckets"], capture_output=True).returncode == 0:
        return True
    return subprocess.run(["pgrep", "-if", r"buckets.*\.appimage|/\.mount_bucket"],
                          capture_output=True).returncode == 0

def open_elsewhere(path: str) -> bool:
    """True if any other process has `path` (or its journal) open. Linux /proc scan."""
    want = {os.path.realpath(path + suf) for suf in ("", "-journal", "-wal")}
    me = str(os.getpid())
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == me:
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                if os.path.realpath(f"/proc/{pid}/fd/{fd}") in want:
                    return True
        except OSError:                      # gone, or not ours to inspect
            continue
    return False

def ensure_closed(path: str) -> None:
    if buckets_running():
        die("Buckets is running — close it first")
    if open_elsewhere(path):
        die(f"another program has {os.path.basename(path)!r} open — close it first")
    for suf in ("-journal", "-wal"):
        if os.path.exists(path + suf):
            die(f"{os.path.basename(path) + suf!r} exists — file may be open or mid-write")

def check_schema(db: sqlite3.Connection) -> None:
    for table, cols in REQUIRED.items():
        have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if missing := cols - have:
            die(f"{table} is missing {sorted(missing)} — Buckets schema changed; not touching it")

# Words that say nothing about the vendor: processors, wallets, places, filler.
NOISE = set("""sq tst sp pp paypal pos debit card purchase ach the inc llc co com www us usa
    online austin tx texas""".split())
WALLET = re.compile(r"(google|apple|samsung)\s*pay", re.I)
AMT_MIN = 3        # same vendor + same exact amount + same bucket this many times = a price trend

def vendor_tokens(payee: str, memo: str) -> frozenset:
    """'Blue Bottle Coffee Austin Tx' → {blue, bottle, coffee};
    'Bottle Coffee Austin Txgoogle Pay' → {bottle, coffee}."""
    text = WALLET.sub(" ", payee or memo or "").lower().replace("'", "")
    return frozenset(w for w in re.findall(r"[a-z]+", text) if len(w) > 1 and w not in NOISE)

def similar(a: frozenset, b: frozenset) -> bool:
    """Most of the shorter name's words appear in the longer one."""
    return len(a & b) / min(len(a), len(b)) >= 0.6

def same_key(payee: str, memo: str) -> str:
    """Stricter than vendor_tokens: same payee and memo, ignoring digits/punctuation."""
    return re.sub(r"[^a-z|]", "", f"{payee}|{memo}".lower())

UNCAT = """
    FROM account_transaction t JOIN account a ON a.id = t.account_id
    WHERE COALESCE(t.general_cat, '') = ''
      AND COALESCE(a.offbudget, 0) = 0 AND COALESCE(a.kind, '') != 'offbudget'  -- Buckets uses kind now
      AND t.id NOT IN (SELECT account_trans_id FROM bucket_transaction
                       WHERE account_trans_id IS NOT NULL)  -- built once; no index on that column
"""

class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()

    @contextlib.contextmanager
    def conn(self):
        """Connection to the copy. Undo history is the categorize_undo table in the copy itself."""
        c = sqlite3.connect(self.path, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("""CREATE TABLE IF NOT EXISTS categorize_undo (
                         batch INTEGER NOT NULL, kind TEXT NOT NULL, txn_id TEXT NOT NULL,
                         bt_id TEXT, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        try:
            yield c
        finally:
            c.close()                # an unfinished BEGIN is rolled back here

    def history(self, c) -> tuple:
        """vendor tokens → Counter((amount, bucket_id) → times), a word → token-sets index,
        and vendor tokens → past notes [{id, date, amount, buckets, note}]."""
        hist: dict = defaultdict(Counter)
        for r in c.execute("""
                SELECT t.payee, t.memo, t.amount, b.bucket_id FROM bucket_transaction b
                JOIN account_transaction t ON t.id = b.account_trans_id
                JOIN bucket k ON k.id = b.bucket_id WHERE COALESCE(k.kicked, 0) = 0"""):
            hist[vendor_tokens(r["payee"], r["memo"])][(r["amount"], r["bucket_id"])] += 1
        for r in c.execute("SELECT payee, memo, amount FROM account_transaction WHERE general_cat = 'transfer'"):
            hist[vendor_tokens(r["payee"], r["memo"])][(r["amount"], "__transfer__")] += 1
        # One pass over bucket rows (no index on account_trans_id, so no per-txn subqueries).
        bks_of, bnotes_of = defaultdict(list), defaultdict(list)
        for r in c.execute("SELECT account_trans_id, bucket_id, notes FROM bucket_transaction "
                           "WHERE account_trans_id IS NOT NULL"):
            bks_of[r[0]].append(r[1])
            if r[2]:
                bnotes_of[r[0]].append(r[2])
        notes: dict = defaultdict(list)
        for r in c.execute("SELECT id, payee, memo, substr(posted,1,10) AS date, amount, general_cat, "
                           "COALESCE(notes,'') AS notes FROM account_transaction"):
            note = " · ".join(x for x in [r["notes"].strip(), *bnotes_of.get(r["id"], ())] if x)
            if note:
                bks = bks_of.get(r["id"]) or (["__transfer__"] if r["general_cat"] == "transfer" else [])
                notes[vendor_tokens(r["payee"], r["memo"])].append(
                    {"id": r["id"], "date": r["date"], "amount": r["amount"], "buckets": bks, "note": note})
        hist.pop(frozenset(), None)
        notes.pop(frozenset(), None)
        self.notes = notes
        index: dict = defaultdict(set)
        for toks in notes:                       # vendors that only have notes are findable too
            hist.setdefault(toks, Counter())
        for toks in hist:
            for w in toks:
                index[w].add(toks)
        return hist, index

    @staticmethod
    def suggest(hist: dict, index: dict, toks: frozenset, amount: int) -> list:
        """Buckets ranked by how often similar vendors went there; a bucket with a consistent
        price trend for this exact amount (see below) ranks first."""
        by_bucket, at_amt = Counter(), Counter()
        for h in {h for w in toks for h in index.get(w, ())}:
            if similar(toks, h):
                for (amt, b), n in hist[h].items():
                    by_bucket[b] += n
                    if amt == amount:
                        at_amt[b] += n
        # A price "trend": ≥ AMT_MIN at this exact amount went to one bucket, and that bucket
        # got most (≥ 2/3) of this vendor's transactions at this amount. Else vendor-only.
        total_at = sum(at_amt.values())
        trend = {b for b, n in at_amt.items() if n >= AMT_MIN and n * 3 >= total_at * 2}
        ranked = sorted(by_bucket, key=lambda b: (b in trend, by_bucket[b]), reverse=True)
        return [{"id": b, "n": by_bucket[b], "amt": at_amt[b] if b in trend else 0} for b in ranked[:5]]

    def past_notes(self, index: dict, toks: frozenset, txn_id: str, limit: int = 10) -> list:
        """Notes on other transactions from similar vendors, newest first."""
        out = [n for h in {h for w in toks for h in index.get(w, ())} if similar(toks, h)
               for n in self.notes.get(h, ()) if n["id"] != txn_id]
        return sorted(out, key=lambda n: n["date"], reverse=True)[:limit]

    def state(self) -> dict:
        with self.lock, self.conn() as c:
            buckets = [dict(r) for r in c.execute("""
                SELECT b.id, b.name, COALESCE(g.name, '') AS grp, COALESCE(b.notes, '') AS notes,
                       COALESCE(u.n, 0) AS uses
                FROM bucket b
                LEFT JOIN bucket_group g ON g.id = b.group_id
                LEFT JOIN (SELECT bucket_id, COUNT(*) AS n FROM bucket_transaction
                           WHERE account_trans_id IS NOT NULL GROUP BY bucket_id) u ON u.bucket_id = b.id
                WHERE COALESCE(b.kicked, 0) = 0
                ORDER BY g.ranking, g.name, b.ranking, b.name""")]
            hist, index = self.history(c)
            queue = []
            for r in c.execute("SELECT t.id, substr(t.posted,1,10) AS date, t.payee, t.memo, "
                               "COALESCE(t.notes, '') AS notes, "
                               "t.amount, a.name AS account " + UNCAT + " ORDER BY substr(t.posted,1,7) DESC, t.posted ASC"):  # newest month first, oldest→newest within it
                toks = vendor_tokens(r["payee"], r["memo"])
                queue.append({**dict(r), "same": same_key(r["payee"], r["memo"]),
                              "suggest": self.suggest(hist, index, toks, r["amount"]),
                              "past": self.past_notes(index, toks, r["id"])})
            same = Counter(t["same"] for t in queue)
            # Skipped = has a 'skip' row in the undo log; order by most recent skip.
            skipped = dict(c.execute("SELECT txn_id, MAX(rowid) FROM categorize_undo "
                                     "WHERE kind = 'skip' GROUP BY txn_id").fetchall())
            for t in queue:
                t["like"] = same[t.pop("same")]
                t["skipped"] = t["id"] in skipped
            # Skipped ones go last, least recently skipped first, so skipping cycles through them.
            queue.sort(key=lambda t: (t["skipped"], skipped.get(t["id"], 0)))
            return {"file": os.path.basename(self.path), "buckets": buckets,
                    "queue": queue,
                    "undo": c.execute("SELECT COUNT(DISTINCT batch) FROM categorize_undo").fetchone()[0]}

    def _uncat(self, c, txn_id: str):
        return c.execute("SELECT t.* " + UNCAT + " AND t.id = ?", (txn_id,)).fetchone()

    def _assign_one(self, c, txn_id: str, bucket_id: str) -> tuple:
        t = self._uncat(c, txn_id)
        if not t:
            raise ValueError("transaction is not uncategorized")
        if bucket_id == "__transfer__":
            c.execute("UPDATE account_transaction SET general_cat = 'transfer' WHERE id = ?", (txn_id,))
            return ("transfer", txn_id, None)
        if not c.execute("SELECT 1 FROM bucket WHERE id = ? AND COALESCE(kicked,0) = 0",
                         (bucket_id,)).fetchone():
            raise ValueError("unknown bucket")
        bt = c.execute("""INSERT INTO bucket_transaction
                (bucket_id, amount, memo, posted, account_trans_id)
                VALUES (?, ?, ?, ?, ?) RETURNING id""",
            (bucket_id, t["amount"], t["memo"], t["posted"], txn_id)).fetchone()[0]
        return ("bucket", txn_id, bt)

    def assign_many(self, pairs: list) -> int:
        """All-or-nothing: [(txn_id, bucket_id), …] → one undo step."""
        with self.lock, self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                batch = [self._assign_one(c, t, b) for t, b in pairs]
                n = c.execute("SELECT COALESCE(MAX(batch), 0) + 1 FROM categorize_undo").fetchone()[0]
                c.executemany("INSERT INTO categorize_undo (batch, kind, txn_id, bt_id) VALUES (?, ?, ?, ?)",
                              [(n, *row) for row in batch])
            except Exception:
                c.execute("ROLLBACK"); raise
            c.execute("COMMIT")
            return len(batch)

    def assign(self, txn_id: str, bucket_id: str, like: bool = False) -> int:
        ids = [txn_id]
        if like:
            with self.conn() as c:
                t = c.execute("SELECT payee, memo FROM account_transaction WHERE id = ?", (txn_id,)).fetchone()
                if not t:
                    raise ValueError("unknown transaction")
                k = same_key(t["payee"], t["memo"])
                ids = [r["id"] for r in c.execute("SELECT t.id, t.payee, t.memo " + UNCAT)
                       if same_key(r["payee"], r["memo"]) == k]
        return self.assign_many([(i, bucket_id) for i in ids])

    def auto(self, min_n: int) -> int:
        """Accept every suggestion where the vendor went to one bucket ≥ min_n times, never elsewhere."""
        picks = []
        for t in self.state()["queue"]:
            s = t["suggest"]
            if len(s) == 1 and s[0]["n"] >= min_n:
                picks.append((t["id"], s[0]["id"]))
        return self.assign_many(picks)

    def skip(self, txn_id: str) -> None:
        """Log a skip in categorize_undo (moves it to the end of the queue across reloads)."""
        with self.lock, self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if not self._uncat(c, txn_id):
                c.execute("ROLLBACK"); raise ValueError("transaction is not uncategorized")
            n = c.execute("SELECT COALESCE(MAX(batch), 0) + 1 FROM categorize_undo").fetchone()[0]
            c.execute("INSERT INTO categorize_undo (batch, kind, txn_id) VALUES (?, 'skip', ?)", (n, txn_id))
            c.execute("COMMIT")

    def set_note(self, txn_id: str, notes: str) -> None:
        with self.lock, self.conn() as c:
            if c.execute("UPDATE account_transaction SET notes = ? WHERE id = ?",
                         (notes, txn_id)).rowcount != 1:
                raise ValueError("unknown transaction")

    def pop_undo(self) -> list:
        """Reverse the newest batch; returns its transaction ids so the page can show them."""
        with self.lock, self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            n = c.execute("SELECT MAX(batch) FROM categorize_undo").fetchone()[0]
            if n is None:
                c.execute("ROLLBACK"); raise ValueError("nothing to undo")
            rows = c.execute("SELECT kind, txn_id, bt_id FROM categorize_undo WHERE batch = ?", (n,)).fetchall()
            for r in rows:
                if r["kind"] == "skip":
                    pass                        # deleting its undo row (below) un-skips it
                elif r["kind"] == "transfer":
                    c.execute("UPDATE account_transaction SET general_cat = '' "
                              "WHERE id = ? AND general_cat = 'transfer'", (r["txn_id"],))
                else:
                    c.execute("DELETE FROM bucket_transaction WHERE id = ?", (r["bt_id"],))
            c.execute("DELETE FROM categorize_undo WHERE batch = ?", (n,))
            c.execute("COMMIT")
            return [r["txn_id"] for r in rows]

def open_live(src: str) -> Store:
    """Safety checks, back up src into backups/ beside it, and return a Store that writes to src."""
    if not os.path.isfile(src):
        die(f"{src!r} not found")
    ensure_closed(src)
    folder, name = os.path.split(os.path.abspath(src))
    root, ext = os.path.splitext(name)                    # same naming style as Buckets' own backups
    os.makedirs(os.path.join(folder, "backups"), exist_ok=True)
    bak = os.path.join(folder, "backups", f"{root}-backup-{time.strftime('%Y-%m-%d-%H%M%S')}{ext}")
    with contextlib.closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as s, \
         contextlib.closing(sqlite3.connect(bak)) as d:
        if s.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            die(f"{src!r} failed integrity_check — not touching it")
        s.backup(d)                           # consistent snapshot, not a raw byte copy
    print(f"Categorizer: backed up to {bak}", flush=True)
    store = Store(src)
    with store.conn() as c:
        check_schema(c)
    print(f"Categorizer: writing to {src}", flush=True)
    return store

class Lazy:
    """Back up and open on first use, so the pie charts work even while Buckets is open."""
    def __init__(self, src: str):
        self.src, self.store, self.lock = src, None, threading.Lock()

    def get(self, writing: bool) -> Store:
        with self.lock:
            if self.store is None:
                self.store = open_live(self.src)
        if writing:
            ensure_closed(self.src)            # re-check before every save
        return self.store

def make_handler(lazy: Lazy, webdir: str):
    class H(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=webdir, **k)

        def log_message(self, *a):  # quiet
            pass

        def send(self, code: int, obj) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/api/state":
                return super().do_GET()
            try:
                self.send(200, lazy.get(False).state())
            except Refused as e:
                self.send(409, {"error": str(e)})

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/assign":
                    out = {"n": lazy.get(True).assign(body["txn"], body["bucket"], bool(body.get("like")))}
                elif self.path == "/api/skip":
                    lazy.get(True).skip(body["txn"]); out = {}
                elif self.path == "/api/note":
                    lazy.get(True).set_note(body["txn"], str(body["notes"])); out = {}
                elif self.path == "/api/undo":
                    out = {"txns": lazy.get(True).pop_undo()}
                elif self.path == "/api/auto":
                    out = {"n": lazy.get(True).auto(int(body.get("min", 3)))}
                else:
                    return self.send(404, {})
                self.send(200, out)
            except Refused as e:
                self.send(409, {"error": str(e)})
            except (ValueError, KeyError) as e:
                self.send(400, {"error": str(e)})
    return H

def main() -> None:
    ap = argparse.ArgumentParser(description="Serve the web app (pie charts + categorizer).")
    ap.add_argument("file", nargs="?", default="My Budget.buckets")
    ap.add_argument("--port", type=int, default=8137)
    ap.add_argument("--bind", default="::1", help="address to listen on (default: %(default)s)")
    args = ap.parse_args()

    webdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in args.bind else socket.AF_INET
    srv = Server((args.bind, args.port), make_handler(Lazy(args.file), webdir))
    print("Ctrl-C to stop", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")

if __name__ == "__main__":
    try:
        main()
    except Refused as e:
        sys.exit(f"error: {e}")
