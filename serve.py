#!/usr/bin/env python3
"""
serve.py — local server for the web app: the pie-chart explorer (/) and the
swipe categorizer (/categorize.html).

NOTE: the categorizer was never actually used on a real budget. It was only
tested on throwaway copies. It doesn't support split transactions. Treat it as
an unfinished experiment.

The pie charts only read. The categorizer writes straight to the live file,
so Buckets sees the changes the next time it opens it. Before the first write of
each server run it saves a backup next to it, "<name>-backup-<timestamp>.buckets". It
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
    "account": {"id", "name", "closed", "offbudget"},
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

NOISE = re.compile(r"^(sq|tst|sp|pp|paypal|pos|debit|card|purchase|ach|the)$")

def vendor_key(payee: str, memo: str) -> str:
    """'SQ *BLUE BOTTLE #1234 OAKLAND CA' → 'blue bottle'."""
    words = re.findall(r"[a-z]+", (payee or memo or "").lower().replace("'", ""))
    words = [w for w in words if len(w) > 1 and not NOISE.match(w)]
    return " ".join(words[:2])

def same_key(payee: str, memo: str) -> str:
    """Stricter than vendor_key: same payee and memo, ignoring digits/punctuation."""
    return re.sub(r"[^a-z|]", "", f"{payee}|{memo}".lower())

UNCAT = """
    FROM account_transaction t JOIN account a ON a.id = t.account_id
    WHERE COALESCE(t.general_cat, '') = ''
      AND COALESCE(a.offbudget, 0) = 0
      AND NOT EXISTS (SELECT 1 FROM bucket_transaction b WHERE b.account_trans_id = t.id)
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

    def history(self, c) -> dict:
        """vendor key → Counter(bucket_id → times used)."""
        hist: dict = defaultdict(Counter)
        for r in c.execute("""
                SELECT t.payee, t.memo, b.bucket_id FROM bucket_transaction b
                JOIN account_transaction t ON t.id = b.account_trans_id
                JOIN bucket k ON k.id = b.bucket_id WHERE COALESCE(k.kicked, 0) = 0"""):
            hist[vendor_key(r["payee"], r["memo"])][r["bucket_id"]] += 1
        for r in c.execute("SELECT payee, memo FROM account_transaction WHERE general_cat = 'transfer'"):
            hist[vendor_key(r["payee"], r["memo"])]["__transfer__"] += 1
        hist.pop("", None)
        return hist

    def state(self) -> dict:
        with self.lock, self.conn() as c:
            buckets = [dict(r) for r in c.execute("""
                SELECT b.id, b.name, COALESCE(g.name, '') AS grp, COALESCE(b.notes, '') AS notes FROM bucket b
                LEFT JOIN bucket_group g ON g.id = b.group_id
                WHERE COALESCE(b.kicked, 0) = 0
                ORDER BY g.ranking, g.name, b.ranking, b.name""")]
            hist = self.history(c)
            queue = []
            for r in c.execute("SELECT t.id, substr(t.posted,1,10) AS date, t.payee, t.memo, "
                               "COALESCE(t.notes, '') AS notes, "
                               "t.amount, a.name AS account " + UNCAT + " ORDER BY substr(t.posted,1,7) DESC, t.posted ASC"):  # newest month first, oldest→newest within it
                h = hist.get(vendor_key(r["payee"], r["memo"]), Counter())
                queue.append({**dict(r), "same": same_key(r["payee"], r["memo"]), "suggest": [
                    {"id": b, "n": n} for b, n in h.most_common(5)]})
            same = Counter(t["same"] for t in queue)
            for t in queue:
                t["like"] = same[t.pop("same")]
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

    def set_note(self, txn_id: str, notes: str) -> None:
        with self.lock, self.conn() as c:
            if c.execute("UPDATE account_transaction SET notes = ? WHERE id = ?",
                         (notes, txn_id)).rowcount != 1:
                raise ValueError("unknown transaction")

    def pop_undo(self) -> None:
        with self.lock, self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            n = c.execute("SELECT MAX(batch) FROM categorize_undo").fetchone()[0]
            if n is None:
                c.execute("ROLLBACK"); raise ValueError("nothing to undo")
            for r in c.execute("SELECT kind, txn_id, bt_id FROM categorize_undo WHERE batch = ?", (n,)).fetchall():
                if r["kind"] == "transfer":
                    c.execute("UPDATE account_transaction SET general_cat = '' "
                              "WHERE id = ? AND general_cat = 'transfer'", (r["txn_id"],))
                else:
                    c.execute("DELETE FROM bucket_transaction WHERE id = ?", (r["bt_id"],))
            c.execute("DELETE FROM categorize_undo WHERE batch = ?", (n,))
            c.execute("COMMIT")

def open_live(src: str) -> Store:
    """Safety checks, back up src next to itself, and return a Store that writes to src."""
    if not os.path.isfile(src):
        die(f"{src!r} not found")
    ensure_closed(src)
    root, ext = os.path.splitext(os.path.abspath(src))   # same naming style as Buckets' own backups
    bak = f"{root}-backup-{time.strftime('%Y-%m-%d-%H%M%S')}{ext}"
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
                elif self.path == "/api/note":
                    lazy.get(True).set_note(body["txn"], str(body["notes"])); out = {}
                elif self.path == "/api/undo":
                    lazy.get(True).pop_undo(); out = {}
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
