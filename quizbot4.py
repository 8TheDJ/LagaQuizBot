"""Quiz bot for laga.nl/games/kenjeleden.

Loop: GET question -> pick an answer -> POST answer -> learn from the response.

How an answer is picked (the `how` column in `rounds`):
  known  the answer for this exact question is stored in `qa`
  infer  derived from relations between people (ArrivalOrderQuestion, see Arrival)
  guess  random among the options not known to be wrong

Every round (raw question payload + answer response) is also logged to `rounds`.

  python quizbot.py once    play a single round (testing)
  python quizbot.py stats   print database and accuracy statistics, then exit
  python quizbot.py         run until stopped

Exit codes: 0 stopped by hand, 1 too many consecutive errors, 2 login/session problem.
"""
import json
import os
import random
import re
import sqlite3
import sys
import time
from collections import deque
from datetime import datetime
from urllib.parse import unquote

import requests
from dotenv import load_dotenv

load_dotenv()

BASE = "https://laga.nl/games/kenjeleden"


def _num(name, default):
    return float(os.environ.get(name, default))


DELAY = (_num("DELAY_MIN", 1.0), _num("DELAY_MAX", 3.0))        # pause before answering
ROUND_PAUSE = (_num("PAUSE_MIN", 0.5), _num("PAUSE_MAX", 1.5))  # pause between rounds
QUIET_HOURS = os.environ.get("QUIET_HOURS", "")  # e.g. "1-7" = no rounds 01:00-07:00 local
DB_PATH = os.environ.get("DB_PATH", "answers.db")
COOKIE_FILE = os.environ.get("COOKIE_FILE", "cookies.json")
MAX_FAILS = 30  # consecutive errors before giving up
SCHEMA_VERSION = 2
RIGHT = "coalesce(json_extract(response, '$.correct'), json_extract(response, '$.is_goed'))"

ARRIVAL_TYPE = "ArrivalOrderQuestion"
YEAR_TYPE = "LagaYearQuestion"
YEAR_RE = re.compile(r"^in welk jaar kwam (.+) op laga aan\?$")


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


class AuthExpired(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, wait):
        super().__init__(f"rate limited, wait {wait}s")
        self.wait = wait


# ---------- helpers ----------
def normalize(text):
    return " ".join(str(text).lower().split())


def answer_value(option):
    """What the server expects as the answer for this option. Options that are people are
    objects {image, name, ...} and the server wants the *image path*; plain options (a
    degree, a number, a photo path) are strings and are sent as they are."""
    if isinstance(option, dict):
        return option.get("image") or option.get("name")
    return option


def option_name(option):
    return option.get("name") if isinstance(option, dict) else None


def parse_result(res):
    """(ok, correct_answer, current_streak, best_streak) from an answer response.
    The site renamed its keys at some point (correct / correct_answer / best_streak ->
    is_goed / goed_antwoord / beste_streak), so both spellings are accepted.
    ok is None when the response has neither, i.e. we don't understand it."""
    ok = res.get("correct", res.get("is_goed"))
    answer = res.get("correct_answer", res.get("goed_antwoord"))
    best = res.get("best_streak", res.get("beste_streak"))
    return (None if ok is None else bool(ok)), answer, res.get("current_streak"), best


# ---------- relational knowledge: who joined Laga before whom ----------
class Arrival:
    """ArrivalOrderQuestion ("Wie kwam er eerder/later op Laga aan?") has no names in the
    question text, only in the options, so a per-question key can't learn it. Instead we
    store pairwise facts "A joined before B" (edges) and join years from LagaYearQuestion,
    and combine them: a < b if an edge path connects them, or if some person known to be
    >= a has a join year strictly below some person known to be <= b."""

    def __init__(self):
        self.succ = {}  # name -> names known to have joined later
        self.pred = {}  # name -> names known to have joined earlier
        self.year = {}  # name -> join year (int)

    @staticmethod
    def direction(question):
        t = question.lower()
        if "eerder" in t:
            return "earlier"
        if "later" in t:
            return "later"
        return None

    def add(self, a, b):
        if a == b or b in self.succ.get(a, ()):
            return False
        self.succ.setdefault(a, set()).add(b)
        self.pred.setdefault(b, set()).add(a)
        return True

    def learn_year(self, question, answer):
        m = YEAR_RE.match(normalize(question))
        if m:
            try:
                self.year[m.group(1)] = int(str(answer).strip())
            except ValueError:
                pass

    @staticmethod
    def _reach(start, graph):
        seen, stack = {start}, [start]
        while stack:
            for y in graph.get(stack.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        return seen

    def is_before(self, a, b):
        if a == b:
            return False
        fwd = self._reach(a, self.succ)  # a and everyone a is known to precede
        if b in fwd:
            return True
        back = self._reach(b, self.pred)  # b and everyone known to precede b
        ys_f = [self.year[x] for x in fwd if x in self.year]
        ys_b = [self.year[y] for y in back if y in self.year]
        return bool(ys_f) and bool(ys_b) and min(ys_f) < max(ys_b)

    @staticmethod
    def _people(options):
        """normalized name -> the value to send as the answer, for options that carry a name."""
        return {normalize(option_name(o)): answer_value(o) for o in options if option_name(o)}

    def solve(self, question, options):
        """Return (value to send, how) or None if this isn't an eerder/later question."""
        d = self.direction(question)
        people = self._people(options)
        if d is None or len(people) < 2:
            return None
        keys = list(people)
        if d == "earlier":  # can't be the earliest if someone else is known to be earlier
            cands = [k for k in keys if not any(self.is_before(z, k) for z in keys if z != k)]
        else:
            cands = [k for k in keys if not any(self.is_before(k, z) for z in keys if z != k)]
        cands = cands or keys  # contradictory data: fall back to a plain guess
        return people[random.choice(cands)], ("infer" if len(cands) == 1 else "guess")

    def learn(self, question, options, correct_answer):
        """Record edges implied by a result; returns the edges that were new.
        `correct_answer` is what the server returned: the image path of the right option."""
        d = self.direction(question)
        people = self._people(options)
        if d is None or not correct_answer:
            return []
        c = next((k for k, v in people.items()
                  if v == correct_answer or k == normalize(correct_answer)), None)
        if c is None:
            return []
        new = []
        for o in set(people) - {c}:
            a, b = (c, o) if d == "earlier" else (o, c)
            if self.add(a, b):
                new.append((a, b))
        return new


# ---------- storage: SQLite on disk, dict in memory for instant lookups ----------
class Store:
    def __init__(self, path=DB_PATH):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._migrate()
        self._repair_new_format()
        self.cache = {}
        for key, correct, wrong in self.db.execute("SELECT key, correct, wrong FROM qa"):
            self.cache[key] = {"correct": correct, "wrong": set(json.loads(wrong))}
        self.arrival = Arrival()
        self._load_arrival()

    def _migrate(self):
        # Additive only: qa and rounds are never altered, so older versions of the bot can
        # still open and use a migrated file.
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS qa (
                   key TEXT PRIMARY KEY,
                   correct TEXT,
                   wrong TEXT NOT NULL DEFAULT '[]'
               )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS rounds (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   ts REAL, type TEXT, key TEXT,
                   payload TEXT, picked TEXT, how TEXT, response TEXT
               )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS arrival_edges (
                   earlier TEXT NOT NULL,
                   later TEXT NOT NULL,
                   PRIMARY KEY (earlier, later)
               ) WITHOUT ROWID"""
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.db.commit()

    def _meta(self, k, default):
        r = self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return r[0] if r else default

    def _set_meta(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, str(v)))

    def _repair_new_format(self):
        """After the site renamed its answer keys, an older version of this bot read every
        answer as a miss: it stored no correct answers and put right answers on the `wrong`
        lists. The raw responses are in `rounds`, so redo that learning from them.
        Incremental and idempotent."""
        last = int(self._meta("repair_is_goed_id", "0"))
        top = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM rounds").fetchone()[0]
        if top <= last:
            return
        rows = self.db.execute(
            "SELECT key, picked, response FROM rounds "
            "WHERE id > ? AND type != ? AND response LIKE ? ORDER BY id",
            (last, ARRIVAL_TYPE, '%"is_goed"%'),
        ).fetchall()
        fixed = 0
        for key, picked, response in rows:
            try:
                ok, answer, _, _ = parse_result(json.loads(response))
            except (TypeError, ValueError):
                continue
            correct = picked if ok else answer
            if ok is None or not correct:
                continue
            row = self.db.execute("SELECT wrong FROM qa WHERE key = ?", (key,)).fetchone()
            wrong = set(json.loads(row[0])) if row else set()
            wrong.discard(correct)
            self.db.execute(
                "INSERT OR REPLACE INTO qa (key, correct, wrong) VALUES (?, ?, ?)",
                (key, correct, json.dumps(sorted(wrong))),
            )
            fixed += 1
        self._set_meta("repair_is_goed_id", top)
        self.db.commit()
        if fixed:
            log(f"repair: re-learned {fixed} rounds that were recorded with the new answer format")

    def _load_arrival(self):
        # join years come from answers already in qa (so legacy data is used as well)
        for key, entry in self.cache.items():
            if key.startswith(YEAR_TYPE + "|") and entry["correct"]:
                self.arrival.learn_year(key.split("|", 1)[1], entry["correct"])
        for a, b in self.db.execute("SELECT earlier, later FROM arrival_edges"):
            self.arrival.add(a, b)
        self._backfill_arrival()

    def _backfill_arrival(self):
        """Rebuild edges from the raw rounds log (history from before this table existed).
        Incremental: remembers the last round id it has processed."""
        last = int(self._meta("arrival_backfill_v3_id", "0"))
        top = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM rounds").fetchone()[0]
        if top <= last:
            return
        rows = self.db.execute(
            "SELECT payload, picked, response FROM rounds WHERE id > ? AND type = ? ORDER BY id",
            (last, ARRIVAL_TYPE),
        ).fetchall()
        edges = []
        for payload, picked, response in rows:
            try:
                q, res = json.loads(payload), json.loads(response)
            except (TypeError, ValueError):
                continue
            ok, answer, _, _ = parse_result(res)
            correct = picked if ok else answer
            edges += self.arrival.learn(q.get("question", ""), q.get("options", []), correct)
        self.db.executemany("INSERT OR IGNORE INTO arrival_edges (earlier, later) VALUES (?, ?)", edges)
        self._set_meta("arrival_backfill_v3_id", top)
        self.db.commit()
        if rows:
            log(f"backfill: {len(rows)} {ARRIVAL_TYPE} rounds -> {len(edges)} new edges")

    def get(self, key):
        return self.cache.get(key, {"correct": None, "wrong": set()})

    def record(self, key, correct, wrong, row, skip_qa=False, edges=()):
        if not skip_qa:
            entry = self.cache.setdefault(key, {"correct": None, "wrong": set()})
            if correct:
                entry["correct"] = correct
            if wrong:
                entry["wrong"].add(wrong)
            self.db.execute(
                "INSERT OR REPLACE INTO qa (key, correct, wrong) VALUES (?, ?, ?)",
                (key, entry["correct"], json.dumps(sorted(entry["wrong"]))),
            )
        if edges:
            self.db.executemany(
                "INSERT OR IGNORE INTO arrival_edges (earlier, later) VALUES (?, ?)", edges
            )
        self.db.execute(
            "INSERT INTO rounds (ts, type, key, payload, picked, how, response) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        self.db.commit()  # one commit per round


# ---------- HTTP session ----------
def make_session():
    s = requests.Session()
    s.headers.update(
        {
            "accept": "application/json, text/plain, */*",
            "x-requested-with": "XMLHttpRequest",
            "referer": "https://laga.nl/leden/games/kenjeleden",
            "user-agent": os.environ.get(
                "USER_AGENT",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
            ),
        }
    )
    # Saved cookies (refreshed by the server while running) win over .env only if
    # they are newer than .env, so pasting fresh cookies into .env always takes over.
    env_mtime = os.path.getmtime(".env") if os.path.exists(".env") else 0
    if os.path.exists(COOKIE_FILE) and os.path.getmtime(COOKIE_FILE) > env_mtime:
        with open(COOKIE_FILE) as f:
            jar = json.load(f)
        log(f"using saved cookies from {COOKIE_FILE}")
    else:
        jar = {}
        for part in os.environ["COOKIE_HEADER"].split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                jar[name] = value
    missing = {"XSRF-TOKEN", "dsrv_laga_session"} - set(jar)
    if missing:
        sys.exit(f"Cookies are missing: {', '.join(sorted(missing))}")
    for name, value in jar.items():
        s.cookies.set(name, value, domain="laga.nl")
    return s


_last_saved = {}


def save_cookies(s):
    global _last_saved
    jar = {c.name: c.value for c in s.cookies}
    if jar == _last_saved:
        return
    tmp = COOKIE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(jar, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, COOKIE_FILE)
    _last_saved = jar


def xsrf_header(s):
    # Laravel-style: the header carries the URL-decoded cookie value, and the cookie
    # is rotated by the server, so read it fresh from the session every request.
    return {"x-xsrf-token": unquote(s.cookies.get("XSRF-TOKEN", domain="laga.nl"))}


def request(s, method, path, **kw):
    r = s.request(method, f"{BASE}/{path}", headers=xsrf_header(s), timeout=5, **kw)
    if r.status_code == 429:
        ra = r.headers.get("retry-after", "")
        raise RateLimited(int(ra) if ra.isdigit() else 120)
    if r.status_code >= 500:
        r.raise_for_status()  # transient: retried by the main loop
    if r.status_code in (401, 403, 419) or "json" not in r.headers.get("content-type", ""):
        raise AuthExpired(f"HTTP {r.status_code} from {path}")
    r.raise_for_status()
    return r.json()


# ---------- decision logic ----------
def choose(labels, entry):
    if entry["correct"] in labels:
        return entry["correct"], "known"
    pool = [l for l in labels if l not in entry["wrong"]] or labels
    return random.choice(pool), "guess"


# ---------- one round ----------
def play_round(s, store):
    q = request(s, "GET", "question")
    if "options" not in q or "question" not in q:
        raise ValueError(f"unexpected question payload: {str(q)[:200]}")

    labels = [answer_value(o) for o in q["options"]]
    if any(v is None for v in labels):
        raise ValueError(f"unexpected option shape: {str(q['options'])[:200]}")
    qtype = q.get("type", "?")
    key = f"{qtype}|{normalize(q['question'])}"
    is_arrival = qtype == ARRIVAL_TYPE

    if is_arrival:
        pick, how = store.arrival.solve(q["question"], q["options"]) or (random.choice(labels), "guess")
    else:
        pick, how = choose(labels, store.get(key))

    time.sleep(random.uniform(*DELAY))

    res = request(s, "POST", "answer", json={"answer": pick})
    ok, correct_answer, streak, best = parse_result(res)
    if ok is None:
        # never learn from a response we don't understand: it would be stored as a miss
        raise ValueError(f"unexpected answer response: {str(res)[:200]}")
    correct = pick if ok else correct_answer
    row = (time.time(), qtype, key, json.dumps(q, ensure_ascii=False), pick, how,
           json.dumps(res, ensure_ascii=False))

    if is_arrival:
        # no qa row: the question text is identical for every arrival question
        edges = store.arrival.learn(q["question"], q["options"], correct)
        store.record(key, None, None, row, skip_qa=True, edges=edges)
    else:
        store.record(key, correct, None if ok else pick, row)
        if qtype == YEAR_TYPE and correct:
            store.arrival.learn_year(q["question"], correct)

    log(
        f"[{how:5}] {'OK ' if ok else 'MISS'} "
        f"streak={streak} best={best} | "
        f"{q['question']} -> {pick}"
    )
    return qtype, how, ok


class Stats:
    """Rolling accuracy over the last rounds, printed every 100 rounds."""

    def __init__(self, size=500):
        self.window = deque(maxlen=size)
        self.by_type = {}
        self.warned = set()
        self.n = 0

    def add(self, qtype, how, ok):
        self.window.append((how, ok))
        self.n += 1
        recent = self.by_type.setdefault(qtype, deque(maxlen=50))
        recent.append(ok)
        if ok:
            self.warned.discard(qtype)
        elif len(recent) == 50 and not any(recent) and qtype not in self.warned:
            self.warned.add(qtype)  # random guessing alone would almost never score 0/50
            log(f"WARNING: 0 of the last 50 {qtype} rounds were right - answer format problem?")

    def line(self):
        parts = []
        for h in ("known", "infer", "guess"):
            xs = [ok for hh, ok in self.window if hh == h]
            if xs:
                parts.append(f"{h} {sum(xs)}/{len(xs)}")
        right = sum(ok for _, ok in self.window)
        return f"last {len(self.window)} rounds: {right} right | " + ", ".join(parts)


def quiet_now():
    if not QUIET_HOURS:
        return False
    start, end = (int(x) for x in QUIET_HOURS.split("-"))
    h = datetime.now().hour
    return start <= h < end if start < end else (h >= start or h < end)


def report():
    """`python quizbot.py stats`: read-only overview of the database."""
    if not os.path.exists(DB_PATH):
        sys.exit(f"{DB_PATH} not found")
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)

    def rows(sql):
        try:
            return db.execute(sql).fetchall()
        except sqlite3.OperationalError:
            return []  # table does not exist yet

    def scalar(sql):
        r = rows(sql)
        return r[0][0] if r else "n/a"

    print(f"questions in qa : {scalar('select count(*) from qa')}")
    print(f"rounds logged   : {scalar('select count(*) from rounds')}")
    print(f"arrival edges   : {scalar('select count(*) from arrival_edges')}")
    years = scalar("select count(*) from qa where key like 'LagaYearQuestion|%' and correct is not null")
    print(f"join years known: {years}")

    for title, src in (("all rounds", "rounds"),
                       ("last 2000", "(select * from rounds order by id desc limit 2000)")):
        print(f"\naccuracy by how, {title}:")
        for how, n, right in rows(
            f"select how, count(*), sum({RIGHT}) from {src} group by how"
        ):
            right = right or 0
            print(f"  {how:6} {right:>6}/{n:<6} {100 * right / n:5.1f}%")

    print("\naccuracy by type, last 5000 rounds:")
    for t, n, right in rows(
        f"select type, count(*), sum({RIGHT}) "
        "from (select * from rounds order by id desc limit 5000) group by type order by 2 desc"
    ):
        right = right or 0
        print(f"  {t:28} {right:>5}/{n:<5} {100 * right / n:5.1f}%")

    print("\nnew distinct questions per 5000 rounds (newest batches last):")
    for batch, n in rows(
        "select first_id / 5000, count(*) from "
        "(select key, min(id) as first_id from rounds group by key) group by 1 order by 1"
    )[-8:]:
        print(f"  rounds {batch * 5000:>7}+  {n:>6} new")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        return report()
    store = Store()
    s = make_session()
    once = len(sys.argv) > 1 and sys.argv[1] == "once"
    stats = Stats()
    fails = 0
    try:
        while True:
            if not once and quiet_now():
                log(f"quiet hours ({QUIET_HOURS}), sleeping")
                time.sleep(300)
                continue
            try:
                qtype, how, ok = play_round(s, store)
                fails = 0
                save_cookies(s)
                stats.add(qtype, how, ok)
                if stats.n % 100 == 0:
                    log(stats.line())
            except AuthExpired as e:
                log(f"Session/login problem ({e}). Paste fresh cookies into .env and restart.")
                sys.exit(2)
            except RateLimited as e:
                log(f"{e}; sleeping")
                time.sleep(e.wait)
                continue
            except (requests.RequestException, ValueError, KeyError) as e:
                if once:
                    raise
                fails += 1
                wait = min(300, 5 * 2 ** min(fails, 6))
                log(f"error {fails}/{MAX_FAILS}: {e!r}; retrying in {wait}s")
                if fails >= MAX_FAILS:
                    sys.exit(1)
                time.sleep(wait)
                continue
            if once:
                break
            time.sleep(random.uniform(*ROUND_PAUSE))
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()