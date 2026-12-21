# LagaQuizBot

> [!IMPORTANT]
> **This project is largely AI-generated.** The idea and the goals are the author's. Almost all of the code and all of the documentation (including this README) was written by Claude, Anthropic's AI assistant, in a long chat conversation. See [How this was made (AI disclosure)](#how-this-was-made-ai-disclosure) for exactly who did what, and for the caveats that come with AI-written code.

An unofficial bot for the "Ken je leden" ("know your members") quiz game on the Laga association's members website. For every question it answers from a local database of answers it has already learned, guesses when it does not know, and learns the correct answer from the server's reply so it does better the next time.

It runs locally (a laptop, or a Raspberry Pi) with your own login session, talks to the site's JSON endpoints directly with plain `requests` (no browser automation), and keeps everything in a single SQLite file.

---

## Table of contents

- [How this was made (AI disclosure)](#how-this-was-made-ai-disclosure)
- [What it does](#what-it-does)
- [How the game works (as observed)](#how-the-game-works-as-observed)
- [Question types](#question-types)
- [How an answer is chosen](#how-an-answer-is-chosen)
- [Architecture](#architecture)
- [The database](#the-database)
- [Setup](#setup)
- [Usage](#usage)
- [Configuration](#configuration)
- [Running on a Raspberry Pi (systemd)](#running-on-a-raspberry-pi-systemd)
- [Troubleshooting](#troubleshooting)
- [Responsible use, privacy and disclaimer](#responsible-use-privacy-and-disclaimer)
- [Known limitations](#known-limitations)
- [Project history and lessons learned](#project-history-and-lessons-learned)
- [Ideas for later](#ideas-for-later)
- [Repository layout](#repository-layout)
- [License](#license)

---

## How this was made (AI disclosure)

**Short version: the author had the idea and steered the project; Claude wrote nearly all of the code and documentation.**

**What the author (@8TheDJ) did**

- Came up with the idea and the requirements: a bot that answers the association's quiz game, guesses randomly when it does not know a question, and saves what it learns in a database it can query, fast enough for the per-question timer (about 10 seconds), running locally because it needs the author's own logged-in session.
- Made the main decisions about how it runs: locally, with their own login session, a local SQLite database, and on a Raspberry Pi.
- Inspected the site's network traffic in the browser and supplied real example requests and responses (the question and answer endpoints, the JSON shapes, the cookie structure). The bot is built on what those samples showed.
- Read through the code before running it, and made some edits to it by hand.
- Ran the bot on a laptop and on a Raspberry Pi, tested it against the live site, and reported what happened: question types stuck at 0 % correct, the site changing its response format, cookie problems. Those reports drove most of the fixes.
- Questioned and steered the design along the way (for example by challenging claims and design choices that did not hold up).

The bulk of the code was still written by Claude.

**What Claude did**

- Wrote essentially all of the code in this repository: the HTTP client, the answer logic, the SQLite schema and migrations, the relational inference for the arrival-order questions, the repair and backfill steps, the stats command, the systemd unit and the example configuration.
- Wrote the documentation, including this README.
- Proposed the detailed architecture and many of the technical design decisions (database layout, answer logic, repair steps), which the author accepted, questioned or redirected.

**Caveats you should know about**

- AI-written code can contain mistakes. The author read through the code before running it and has exercised it against the live site, and Claude ran offline tests with mock data while developing it, but **there is no automated test suite in this repository and no independent code review.**
- Several bugs were found only by running against the real site (see [Project history](#project-history-and-lessons-learned)). Others may remain.
- The behaviour described in this README is based on what the site was observed to do in December 2026. The site is not under the author's control and may change at any time.

If you reuse this code, read it before you run it, especially anything that handles your login cookies.

---

## What it does

- Reads each question from the game's JSON endpoint and answers it within the timer.
- Looks the question up in a local database. If the correct answer is known and among the options, it uses it (`known`).
- For "who arrived at Laga earlier / later" questions it works the answer out from facts about people instead of exact questions (`infer`), see [below](#the-arrival-order-questions).
- Otherwise it guesses, but only among options not already known to be wrong (`guess`).
- After every answer it reads the server's reply and stores the correct answer, so a wrong guess still teaches it the right one.
- Logs every round (the raw question and the raw reply) so the data can be analysed or the learning rebuilt later.
- Waits a random 1 to 3 seconds before answering and pauses between rounds, with optional quiet hours.
- Survives unattended runs: it retries network errors with backoff, sleeps on rate limits, saves refreshed cookies, and exits cleanly with a clear message when the login stops working.
- Prints rolling accuracy while running, and a `stats` command summarises the database.
- Fails closed: if the site's reply has a shape it does not understand, it stops instead of writing bad data into the database.

---

## How the game works (as observed)

All of this was reverse-engineered from the browser's network traffic, not from documentation. The site has no public API.

| | |
|---|---|
| Question | `GET https://laga.nl/games/kenjeleden/question` |
| Answer | `POST https://laga.nl/games/kenjeleden/answer` with JSON body `{"answer": "<value>"}` |
| Required headers | `X-Requested-With: XMLHttpRequest`, `X-XSRF-TOKEN: <URL-decoded XSRF-TOKEN cookie>`, a matching `Referer` |
| Authentication | Laravel-style cookies: a session cookie (`dsrv_laga_session`), `XSRF-TOKEN`, and a long-lived `remember_web_...` cookie |
| Timer | Each question has a timer of about 10 seconds |

**A question** (synthetic data):

```json
{
  "question": "In welk jaar kwam A. Voorbeeld op Laga aan?",
  "options": ["144", "142", "145"],
  "type": "LagaYearQuestion",
  "image_url": "/foto/bestand/12345/lightbox",
  "tag_x": 56.4,
  "tag_y": 57.5
}
```

**A question whose options are people** (synthetic data): the options are objects, and the server expects the **image path** as the answer, not the name.

```json
{
  "question": "Wie kwam er eerder op Laga aan?",
  "options": [
    {"image": "/foto/echoFoto/12345/lightbox", "name": "A. Voorbeeld", "tag_x": 52.9, "tag_y": 21.4},
    {"image": "/foto/echoFoto/67890/lightbox", "name": "B. Voorbeeld", "tag_x": 38.8, "tag_y": 54.3}
  ],
  "type": "ArrivalOrderQuestion"
}
```

**The answer and the reply:**

```json
// POST body
{"answer": "/foto/echoFoto/67890/lightbox"}

// reply (current format)
{"is_goed": false, "goed_antwoord": "/foto/echoFoto/12345/lightbox", "current_streak": 0, "beste_streak": 10}
```

The reply always reveals the correct answer, which is what makes the learning approach work. The site used to call these fields `correct`, `correct_answer` and `best_streak`; the bot accepts both spellings.

Things worth knowing:

- For options that are plain strings (a degree, an age, a year, a photo path) the string itself is the answer.
- For options that are people, the answer is the option's `image` path. For the profile-photo questions that path is stable per person. For the arrival-order questions the image is an event photo with a tag position, so it is *not* stable per person; the person's name is the stable identity there.

---

## Question types

The question text is Dutch. These are the types seen so far (examples use made-up names):

| Type | Example question | Options | Handling |
|---|---|---|---|
| `AgeQuestion` | `Hoe oud is A. Voorbeeld?` | numbers as text | exact-question lookup |
| `DegreeQuestion` | `Welke bachelor doet A. Voorbeeld?` | text | exact-question lookup |
| `LagaYearQuestion` | `In welk jaar kwam A. Voorbeeld op Laga aan?` | Laga years as text (e.g. `144`) | lookup, also feeds the join-year table |
| `WhichLagaaierQuestion` | `Wie is A. Voorbeeld?` | profile photo paths (strings) | lookup |
| `FunctieQuestion` | `Welke functie deed A. Voorbeeld in <commissie> <jaar>?` | text | lookup |
| `CommissieQuestion` | `In welke commissie zat A. Voorbeeld in <jaar>?` | text | lookup |
| `CommissieFunctieQuestion` | `Wie deed de functie "<functie>" in <commissie> <jaar>?` | people (objects)* | lookup, answer is the image path |
| `NotInBoatQuestion` | `Wie zat er niet in de boot die ... in <jaar>?` | people (objects) | lookup, answer is the image path |
| `StrokeQuestion` | `Wie sloeg de boot voor op ... in <jaar>?` | people (objects)* | lookup, answer is the image path |
| `PrestatieAmountQuestion` | `Hoeveel roei blikken heeft A. Voorbeeld?` | numbers as text | lookup |
| `ArrivalOrderQuestion` | `Wie kwam er eerder / later op Laga aan?` | people (objects with photo tags) | relational inference |

\* Same option shape as `NotInBoatQuestion` is assumed; this was not individually verified.

Any unknown future type falls back to exact-question lookup, and the tripwire (below) warns if such a type is consistently wrong.

---

## How an answer is chosen

The `how` value is stored with every logged round.

| `how` | Meaning |
|---|---|
| `known` | The answer for this exact question is stored and is among the options. |
| `infer` | Derived from relations between people (arrival order only). Exactly one option was left after eliminating the impossible ones. |
| `guess` | Random among the options not known to be wrong. This includes partly informed guesses, where some options were ruled out but more than one remained. |

**Learning rule.** After each answer the reply gives the correct answer. If the bot was right, that is the option it sent. If it was wrong, the reply's correct answer is stored and the wrong pick is added to the question's `wrong` list.

**Question identity.** A question is identified by `<Type>|<question text, lowercased with whitespace collapsed>`, for example `AgeQuestion|hoe oud is a. voorbeeld?`.

### The arrival-order questions

`Wie kwam er eerder/later op Laga aan?` contains no names in the question text, only in the options, so an exact-question key would be identical for every such question and could never learn anything. Instead the bot stores *facts about people*:

- **Edges**: every result implies "the correct person arrived before (or after) each of the other options". These are stored as pairs `(earlier, later)` of normalized names.
- **Join years**: taken from the answers to `LagaYearQuestion`.

Person A is known to be before person B if either

1. a chain of edges leads from A to B, or
2. someone known to be at or after A has a join year strictly lower than someone known to be at or before B.

For an "earlier" question an option is eliminated if some other option is known to be earlier (and mirrored for "later"). If one option remains the answer is `infer`; otherwise the bot guesses among the remaining ones. Names are matched after lowercasing and collapsing whitespace, which matters because the site sometimes has double spaces in names.

---

## Architecture

```mermaid
flowchart TD
    A["GET /games/kenjeleden/question"] --> B{"question type"}
    B -->|ArrivalOrderQuestion| C["Arrival.solve: people graph + join years"]
    B -->|any other type| D["look up type + normalized question in qa"]
    C --> E["pick: infer or guess"]
    D --> F["pick: known, or guess among options not known wrong"]
    E --> G["wait 1-3 s (random)"]
    F --> G
    G --> H["POST /games/kenjeleden/answer"]
    H --> I["read result: right or wrong + correct answer"]
    I --> J["update qa or arrival_edges, log raw round to rounds"]
    J --> K["short random pause"]
    K --> A
```

Everything lives in one file, `quizbot4.py`:

| Part | Responsibility |
|---|---|
| `make_session`, `save_cookies`, `xsrf_header` | Builds the `requests` session from `.env` or the saved `cookies.json`; keeps cookies fresh; derives the XSRF header from the cookie. |
| `request` | One place for HTTP: rate limits (429), server errors, expired logins, non-JSON replies. |
| `parse_result` | Reads the reply in either field naming; returns "unknown" if it matches neither. |
| `answer_value`, `option_name` | Turn an option into the value to send and, for people, its name. |
| `Store` | SQLite access, schema migration, the in-memory answer cache, repair and backfill at startup. |
| `Arrival` | Edges, join years, `is_before` and the eliminate-and-pick solver. |
| `choose` | The exact-question logic (`known` / `guess`). |
| `play_round` | One full round. |
| `Stats` | Rolling accuracy and the "0 of the last 50 right" tripwire. |
| `report` | Implements `stats`. |
| `main` | The loop, retries and backoff, quiet hours, exit codes. |

**Startup sequence in `Store`:** open the database in WAL mode, create or extend the schema (additive only), repair rounds recorded in the new reply format, load all answers into memory, load join years and arrival edges, and rebuild any missing edges from the raw round log.

**Speed.** Lookups happen in an in-memory dictionary, so the only real latency is the network round trip. The deliberate delay before answering is for looking natural, not because the logic is slow.

---

## The database

One SQLite file (default `answers.db`) in WAL mode. While the bot runs you will also see `answers.db-wal` and `answers.db-shm` next to it; they are part of the database.

```mermaid
erDiagram
    qa {
        text key PK
        text correct
        text wrong
    }
    rounds {
        integer id PK
        real ts
        text type
        text key
        text payload
        text picked
        text how
        text response
    }
    arrival_edges {
        text earlier PK
        text later PK
    }
    meta {
        text k PK
        text v
    }
    qa ||--o{ rounds : "same key, no enforced foreign key"
```

| Table | Purpose |
|---|---|
| `qa` | One row per distinct question: the stored correct answer (`correct`, may be empty until learned) and a JSON list of options known to be wrong (`wrong`). This is what the bot looks up. Arrival-order questions do not write here. |
| `rounds` | Append-only log with one row per round: the raw question JSON (`payload`), what was sent (`picked`), `how` it was chosen, and the raw reply (`response`). Roughly 0.5 KB per round. |
| `arrival_edges` | Pairs of normalized names, `earlier` joined before `later`. |
| `meta` | Markers for one-time rebuilds (`repair_is_goed_id`, `arrival_backfill_v3_id`). |

`PRAGMA user_version` is `2`. Schema changes so far were additive only, so older versions of the script can still open a newer database.

**Repair and backfill (automatic, at startup, incremental, safe to repeat)**

- **Repair**: when the site renamed its reply fields, an older version of the bot read every reply as a miss, stored no correct answers and put right answers on the `wrong` lists. Because every raw reply is in `rounds`, the bot re-learns those rounds on the next start.
- **Backfill**: rebuilds `arrival_edges` from the logged arrival-order rounds.

**Handy queries** (open with `sqlite3 answers.db`):

```sql
-- how much is stored
select count(*) from qa;
select count(*) from rounds;
select count(*) from arrival_edges;

-- questions per type
select substr(key, 1, instr(key, '|') - 1) as type, count(*) from qa group by type order by 2 desc;

-- accuracy by how the answer was chosen (works for both reply formats)
select how, count(*) as rounds,
       sum(coalesce(json_extract(response, '$.correct'), json_extract(response, '$.is_goed'))) as right_answers
from rounds group by how;

-- history of one question
select datetime(ts, 'unixepoch', 'localtime'), picked, how from rounds
where key = 'AgeQuestion|hoe oud is a. voorbeeld?';

-- questions with no learned answer yet
select key from qa where correct is null;

-- look at raw payloads of one type
select payload from rounds where type = 'ArrivalOrderQuestion' limit 3;
```

**Backups.** Use SQLite's own backup, which is safe while the bot runs:

```bash
sqlite3 answers.db ".backup answers.backup.db"
```

Do not copy only `answers.db` while the bot is running, because recent writes may still be in the `-wal` file. To move the database to another machine, stop the bot first.

---

## Setup

**Requirements:** Python 3.12 or newer, and a Laga website account that can play the game. Dependencies are `requests` and `python-dotenv` (see `pyproject.toml`; `uv.lock` is included).

**With [uv](https://docs.astral.sh/uv/):**

```bash
git clone https://github.com/8TheDJ/LagaQuizBot.git
cd LagaQuizBot
uv sync
cp env.example .env
```

**With plain pip:**

```bash
git clone https://github.com/8TheDJ/LagaQuizBot.git
cd LagaQuizBot
python3 -m venv .venv
.venv/bin/pip install requests python-dotenv
cp env.example .env
```

### Getting your cookies into `.env`

The bot uses your existing login session; it never sees your password.

1. Log in to the site in your browser and open the game page.
2. Open the developer tools, go to the **Network** tab, and find the `question` request.
3. Right-click it, choose **Copy → Copy as cURL**.
4. In the copied command find the part after `-b '` ... up to the closing `'`. That is the whole cookie header.
5. Put it on **one line** in `.env`, inside single quotes:

```
COOKIE_HEADER='remember_web_...=...; _ga=...; XSRF-TOKEN=...; dsrv_laga_session=...'
```

It must contain `XSRF-TOKEN` and a session cookie (any cookie whose name ends in `_session`; currently `dsrv_laga_session`). Keep the `remember_web_...` cookie too: it is Laravel's long-lived "remember me" login.

> [!WARNING]
> These cookies are effectively your login. Never commit `.env` or `cookies.json` (both are in `.gitignore`), never paste them into chats or issues, and do not log out of the site in your browser while the bot runs: that ends the session the bot is using. If you ever replace a cookie name with a placeholder to share a snippet, do not paste that edited line back into `.env`.

---

## Usage

The script is `quizbot4.py`.

```bash
python quizbot4.py once    # play a single round, good for the first test
python quizbot4.py stats   # print database and accuracy statistics, then exit
python quizbot4.py         # run until stopped (Ctrl+C)
```

With uv, prefix with `uv run`, for example `uv run quizbot4.py once`.

A normal round looks like this in the log:

```
2026-12-21 13:51:56 [known] OK  streak=3 best=11 | In welk jaar kwam A. Voorbeeld op Laga aan? -> 144
2026-12-21 13:51:59 [infer] OK  streak=4 best=11 | Wie kwam er eerder op Laga aan? -> /foto/echoFoto/12345/lightbox
2026-12-21 13:52:03 [guess] MISS streak=0 best=11 | Hoe oud is B. Voorbeeld? -> 21
```

Every 100 rounds it also prints a rolling summary, for example `last 500 rounds: 430 right | known 300/310, infer 40/45, guess 90/145`.

**`stats`** is read-only and shows: rows in `qa` and `rounds`, number of arrival edges and known join years, accuracy by `how` (all rounds and the last 2000), accuracy per question type over the last 5000 rounds, and how many new distinct questions appeared per 5000 rounds (a quick way to see whether the question pool is saturating).

**Exit codes**

| Code | Meaning |
|---|---|
| `0` | Stopped by hand. |
| `1` | Too many consecutive errors (30). |
| `2` | Login or session problem: paste fresh cookies and restart. |

**Tripwire.** If a question type gets 0 correct answers in a row 50 times, the bot logs a warning. Random guessing would almost never do that, so it points to an answer-format problem rather than bad luck.

---

## Configuration

Everything is optional except `COOKIE_HEADER`. Set values in `.env` (see `env.example`).

| Variable | Default | Meaning |
|---|---|---|
| `COOKIE_HEADER` | required | The whole cookie string from the browser. |
| `DELAY_MIN` / `DELAY_MAX` | `1.0` / `3.0` | Random pause (seconds) before answering. |
| `PAUSE_MIN` / `PAUSE_MAX` | `0.5` / `1.5` | Random pause (seconds) between rounds. |
| `QUIET_HOURS` | empty | No rounds between these local hours, e.g. `1-7`. Wraps past midnight, e.g. `23-6`. |
| `USER_AGENT` | a Chrome-on-Linux string | The `User-Agent` header to send. |
| `DB_PATH` | `answers.db` | Where the SQLite file lives. |
| `COOKIE_FILE` | `cookies.json` | Where refreshed cookies are saved. |

**Cookie handling.** The server rotates cookies while you play. After every successful round the bot saves the current cookies to `cookies.json` (file mode `600`), so a restart continues the same session. A saved `cookies.json` is used only if it is newer than `.env`; pasting fresh cookies into `.env` therefore always takes over.

**Error handling.** Network and server errors are retried with exponential backoff (10 s, 20 s, up to 5 minutes) and the bot gives up after 30 failures in a row. A `429` sleeps for the server's `Retry-After` (or 120 s). Replies of the wrong shape, or an expired login (`401`, `403`, `419`, or an HTML page instead of JSON), are treated as described under [Exit codes](#usage).

---

## Running on a Raspberry Pi (systemd)

The repository includes `quizbot.service`. Before installing it, edit three things so they match your machine:

- `User=` and `WorkingDirectory=` (the file ships with `pi` and `/home/pi/quizbot`).
- `ExecStart=`, which must point at the script that is actually in the repository, **`quizbot4.py`**, and at your virtual environment's Python.

```ini
[Service]
Type=simple
User=youruser
WorkingDirectory=/home/youruser/LagaQuizBot
ExecStart=/home/youruser/LagaQuizBot/.venv/bin/python quizbot4.py
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=2
```

`RestartPreventExitStatus=2` makes systemd leave the service stopped when the login has expired instead of restarting it in a loop.

```bash
sudo cp quizbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now quizbot
journalctl -u quizbot -f          # follow the log
```

After pasting fresh cookies into `.env`: `sudo systemctl restart quizbot`.

Tip: run `python quizbot4.py once` by hand first. And only run **one** copy of the bot per account and per database file.

---

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `Cookies missing: ... Cookie names found (no values): ...` | `COOKIE_HEADER` is incomplete, or a cookie name was replaced by a placeholder such as `***` | Copy the whole cookie string again. To see which names `.env` contains without printing values: `python3 -c "from dotenv import dotenv_values; print([p.split('=')[0].strip() for p in dotenv_values('.env')['COOKIE_HEADER'].split(';')])"` |
| `Session/login problem (HTTP 401/403/419 ...)` and exit code 2 | Session expired, you logged out, or the cookies are stale | Paste fresh cookies into `.env`, restart |
| It keeps using old cookies | `cookies.json` is newer than `.env` | Delete `cookies.json`, or save `.env` again so it is newer |
| `unexpected answer response: ...`, exit code 1 after 30 tries | The site changed its reply format | Look at the raw reply in the message and update `parse_result` |
| `WARNING: 0 of the last 50 <Type> rounds were right` | Wrong answer format for that type | Compare a few `payload` and `response` rows for the type in `rounds` |
| `rate limited` | The server answered `429` | The bot sleeps by itself; consider longer pauses |
| `database is locked` | Two processes are writing the same database | Run only one bot per database |
| Accuracy looks bad right after a long gap | Stored answers can be stale (ages change) | Run for a while; the bot re-learns from every reply |

---

## Responsible use, privacy and disclaimer

- **Unofficial, but not a secret.** This is not an official project of the Laga association and is not endorsed or supported by it; the association is aware that it exists. It reverse-engineers an interface that can change or disappear at any time.
- **Your account, their rules.** Only use it with your own account, and only where the association's rules and the site's terms allow it. Automating a game can make it less fair for other players. Keep the default pacing, do not run several copies, and stop if you are asked to.
- **Credentials.** The cookies in `.env` and `cookies.json` give full access to your account. Both files are git-ignored. Treat them like a password.
- **Personal data.** The database collects information about real people: names, photo paths, ages, degrees, committees, join years and boat results. **Do not publish `answers.db`** (it is git-ignored, along with `*.db`, `*.sqlite` and the WAL files) and do not share it casually. In the EU this is personal data.
- **No warranty.** The software is provided as is, without warranty of any kind. You are responsible for how you use it.

---

## Known limitations

- Built for one specific site and its current JSON shapes. A change on the site's side will break it; the bot is designed to stop rather than corrupt its data.
- `known` only means "answered from the stored answer", not "correct". Stored answers can be outdated (for example, ages change after birthdays).
- Different people sharing the exact same normalized name would be confused with each other in the arrival-order logic.
- The arrival-order inference assumes that arrival order within a year is unknown, and that the correct option is always the unique earliest or latest. Contradictory data falls back to guessing.
- Names are matched as text; if the site formats the same name differently in different question types, the years and edges will not connect.
- The question timer is respected only by being fast and by waiting a short random time; the bot does not read the timer from the server.
- There are no automated tests in the repository.
- The Dutch question text is parsed with a few regular expressions (currently only the join-year question). Other types rely on exact-question lookup.

---

## Project history and lessons learned

Documented here because the failures are instructive, and because they show why the logging design exists.

1. **First version**: a plain request loop, an SQLite table keyed by question text, random guess when unknown.
2. **Raw round logging and hardening**: every round and reply is stored; retries, backoff, cookie persistence, systemd unit.
3. **Four question types stuck at exactly 0 %.** The bot sent the person's *name* for questions whose options are people, but the server expects the option's *image path*. The reveal in every reply still contained the correct answer, so nothing was lost; the fix was to send the image path. A "0 of the last 50" warning was added to catch this kind of problem early.
4. **Arrival-order key collision.** The question text has no names, so every such question shared one of two database keys. It was replaced with the people graph plus join years (above), and the history in `rounds` was used to rebuild the facts.
5. **The site renamed its reply fields** (`correct` to `is_goed`, and so on). The old parsing read every reply as a miss and polluted the `wrong` lists. The fix accepts both spellings, refuses to learn from replies it does not understand, and repairs the damaged rows from the raw log.
6. **Cookie checks** were relaxed to accept any `*_session` cookie and now print the names found when something is missing.

---

## Ideas for later

These are ideas, not promises.

- Link people across question types: photo ID to name, and committee, function and year facts that could answer `FunctieQuestion`, `CommissieQuestion` and `CommissieFunctieQuestion` from each other.
- A real test suite with recorded, anonymised payloads.
- Rename the entry point (`quizbot4.py`) to something stable and update the service file and docstring to match.
- Export the database to CSV or a small web view for browsing.

---

## Repository layout

| File | Purpose |
|---|---|
| `quizbot4.py` | The whole bot: client, answer logic, database, stats. |
| `env.example` | Template for `.env`. |
| `pyproject.toml`, `uv.lock` | Project metadata and locked dependencies (Python 3.12+, `requests`, `python-dotenv`). |
| `quizbot.service` | systemd unit for running on a Raspberry Pi (edit paths, user and script name first). |
| `cookiesupdate.txt` | Scratch notes from debugging cookie problems; contains no credentials. |
| `.gitignore` | Keeps `.env`, `cookies.json`, databases and IDE and virtualenv folders out of git. |
| `LICENSE` | MIT License. |

Created at runtime and never committed: `.env`, `cookies.json`, `answers.db` (plus `-wal` and `-shm`).

---

## License

Released under the [MIT License](LICENSE). The software is provided as is, without warranty of any kind.

---

## Credits

- Idea, main design decisions, testing, some hand edits, and the real-world traffic samples: the author, [@8TheDJ](https://github.com/8TheDJ).
- Code and documentation: written with [Claude](https://www.anthropic.com/claude) (Anthropic) in a chat conversation. See [How this was made](#how-this-was-made-ai-disclosure).
