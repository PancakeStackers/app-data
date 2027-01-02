import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API_KEY = os.environ.get("OPEN_STATES_API_KEY", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "states")
OS_BASE = "https://v3.openstates.org"
HEADERS = {"User-Agent": "Mozilla/5.0 (voting-app-prototype)", "Accept": "application/json"}

STATES = dict(item.split(":") for item in (
    "AL:Alabama,AK:Alaska,AZ:Arizona,AR:Arkansas,CA:California,CO:Colorado,CT:Connecticut,"
    "DE:Delaware,FL:Florida,GA:Georgia,HI:Hawaii,ID:Idaho,IL:Illinois,IN:Indiana,IA:Iowa,"
    "KS:Kansas,KY:Kentucky,LA:Louisiana,ME:Maine,MD:Maryland,MA:Massachusetts,MI:Michigan,"
    "MN:Minnesota,MS:Mississippi,MO:Missouri,MT:Montana,NE:Nebraska,NV:Nevada,NH:New Hampshire,"
    "NJ:New Jersey,NM:New Mexico,NY:New York,NC:North Carolina,ND:North Dakota,OH:Ohio,"
    "OK:Oklahoma,OR:Oregon,PA:Pennsylvania,RI:Rhode Island,SC:South Carolina,SD:South Dakota,"
    "TN:Tennessee,TX:Texas,UT:Utah,VT:Vermont,VA:Virginia,WA:Washington,WV:West Virginia,"
    "WI:Wisconsin,WY:Wyoming").split(","))
FIRST = ["PA"]               # states to do before the others

BUDGET = 230                 # requests per run (the free tier stopped us at about 250)
RULES = 6                    # raise this to make failed states get checked again
PAUSE = 7                    # seconds between requests (about 10 a minute)
DAYS_BACK = 730              # covers both years of a two-year legislature
FULL_PAGES = 40              # most pages (20 bills each) for a first fill
UPDATE_PAGES = 10            # most pages for a daily update
KEEP_BILLS = 50
STOP_AT = 80
RECHECK_DAYS = 7             # how often to re-read the list of legislators
MIN_BILLS = 10
MIN_RESOLVED = 95            # percent of vote records whose voter we can identify
MIN_SEEN = 50                # percent of current legislators who appear in at least one vote
OPTION_CODES = {"yes": "Y", "no": "N"}

# States that don't mark final votes as "passage": recognise them by their wording instead
PASSAGE_WORDING = {"Alabama": r"third time and pass|third reading",
                   "Illinois": r"^third reading",
                   "Wyoming": r"^[HS] 3rd Reading:"}

used = 0
stats = {}


def reset_stats():
    stats.update(records=0, matched=0, departed=0, unresolved=0, linked=0,
                 departed_names=set(), unresolved_names=set(), motions=set())


class OutOfRequests(Exception):
    pass


class StateFailed(Exception):
    pass


def get_json(path, params):
    global used
    url = OS_BASE + path + "?" + urllib.parse.urlencode(params)
    limited = 0
    for attempt in range(1, 7):
        if used >= BUDGET:
            raise OutOfRequests()
        used += 1
        try:
            request = urllib.request.Request(url, headers=dict(HEADERS, **{"X-API-KEY": API_KEY}))
            with urllib.request.urlopen(request, timeout=120) as response:
                data = json.loads(response.read().decode("utf-8"))
            time.sleep(PAUSE)
            return data
        except urllib.error.HTTPError as error:
            print("Server said:", error.code, error.reason, "for", path)
            if error.code == 429:
                limited += 1
                if limited >= 3:
                    raise OutOfRequests()
                time.sleep(65)
                continue
            if error.code in (401, 403):
                raise SystemExit("Open States rejected the key.")
            if error.code in (400, 404, 422):
                break
        except Exception as error:
            print("Attempt", attempt, "failed:", str(error).replace(API_KEY or " ", "[KEY HIDDEN]"))
        time.sleep(PAUSE)
    raise StateFailed("a request to Open States failed")


def words_of(text):
    return re.sub(r"[^a-z ]", " ", (text or "").lower()).split()


def same_person(voter_name, leg):
    words = words_of(voter_name)
    if not words or not leg["family"] or leg["family"] not in words:
        return False
    initials = {w[0] for w in words if w != leg["family"]}
    return not (initials and leg["given"] and leg["given"][0] not in initials)


def assign_casts(legs, records):
    """One character per legislator: Y, N, V (did not vote) or - (could not tell)."""
    linked = {}              # record number -> legislator id, when Open States provides it
    for j, record in enumerate(records):
        voter = record.get("voter")
        if isinstance(voter, dict) and voter.get("id"):
            linked[j] = voter["id"]
    # When Open States links most records to a person, trust only those links.
    # A bare last name could belong to someone who has since left office.
    by_names = len(linked) < 0.5 * len(records)
    by_word = {}
    for j, record in enumerate(records):
        words = words_of(record.get("voter_name"))
        if j not in linked and (by_names or len(words) > 1):
            for word in set(words):
                by_word.setdefault(word, []).append(j)
    by_id = {}
    for j, person in linked.items():
        by_id.setdefault(person, []).append(j)
    owners = {}
    mine = []
    for i, leg in enumerate(legs):
        hits = by_id.get(leg["id"]) or [
            j for j in by_word.get(leg["family"], [])
            if same_person(records[j].get("voter_name"), leg)]
        mine.append(hits)
        for j in hits:
            owners.setdefault(j, []).append(i)
    chars = []
    good = set()
    for hits in mine:
        if len(hits) == 1 and len(owners[hits[0]]) == 1:
            good.add(hits[0])
            option = (records[hits[0]].get("option") or "").lower()
            chars.append(OPTION_CODES.get(option, "V"))
        else:
            chars.append("-")
    # keep count of why records did or did not match, for the log
    stats["records"] += len(records)
    stats["linked"] += len(linked)
    stats["matched"] += len(good)
    for j, record in enumerate(records):
        if j in good:
            continue
        # linked to a known person who is not a current legislator: they have left office
        kind = "departed" if (j in linked and j not in owners) else "unresolved"
        stats[kind] += 1
        if len(stats[kind + "_names"]) < 8:
            stats[kind + "_names"].add(record.get("voter_name"))
    return "".join(chars)


def resolved_percent():
    if not stats.get("records"):
        return None
    return round(100 * (stats["matched"] + stats["departed"]) / stats["records"], 1)


def print_stats():
    if stats.get("records"):
        print("  vote records read: %d | matched: %d | left office: %d | unresolved: %d"
              % (stats["records"], stats["matched"], stats["departed"], stats["unresolved"]))
        print("  examples unresolved:", sorted(str(n) for n in stats["unresolved_names"]))


def fetch_legislators(state_name):
    people = []
    page = 1
    while True:
        data = get_json("/people", {"jurisdiction": state_name, "per_page": 50, "page": page})
        people.extend(data.get("results") or [])
        if page >= ((data.get("pagination") or {}).get("max_page") or 1) or page >= 20:
            break
        page += 1
    out = {"upper": [], "lower": []}
    for p in people:
        role = p.get("current_role") or {}
        chamber = role.get("org_classification")
        if chamber not in out:
            continue
        name = p.get("name") or ""
        parts = words_of(name)
        family = words_of(p.get("family_name"))[-1:] or parts[-1:]
        given = words_of(p.get("given_name")) or parts[:1]
        out[chamber].append({
            "id": p.get("id"), "name": name, "party": p.get("party") or "",
            "district": str(role.get("district") or ""),
            "family": family[0] if family else "", "given": given[0] if given else "",
        })
    for chamber in out:
        out[chamber].sort(key=lambda x: (x["district"], x["name"], x["id"] or ""))
    return out


def same_roster(a, b):
    return all([x["id"] for x in a.get(c, [])] == [x["id"] for x in b.get(c, [])]
               for c in ("upper", "lower"))


def is_passage(vote, state_name):
    if "passage" in (vote.get("motion_classification") or []):
        return True
    wording = PASSAGE_WORDING.get(state_name)
    return bool(wording and re.search(wording, vote.get("motion_text") or "", re.I))


def bill_record(b, legs, state_name=""):
    kinds = b.get("classification") or []
    is_bill = "bill" in kinds if kinds else bool(
        re.match(r"^(HB|SB|AB|HF|SF|LD)\b", (b.get("identifier") or "").upper()))
    if not is_bill:
        return None
    chambers = {}
    for v in b.get("votes") or []:
        org = (v.get("organization") or {}).get("classification")
        if len(stats.get("motions", ())) < 12:
            stats["motions"].add("%s | %s | %s" % (org, v.get("motion_classification"), (v.get("motion_text") or "")[:50]))
        if org not in legs or not is_passage(v, state_name):
            continue
        old = chambers.get(org)
        if old and old["date"] >= (v.get("start_date") or ""):
            continue
        counts = {c.get("option"): c.get("value") or 0 for c in v.get("counts") or []}
        chambers[org] = {
            "date": v.get("start_date") or "", "result": v.get("result") or "",
            "yes": counts.get("yes", 0), "no": counts.get("no", 0),
            "other": sum(n for opt, n in counts.items() if opt not in ("yes", "no")),
            "c": assign_casts(legs[org], v.get("votes") or []),
        }
    if not chambers:
        return None
    return {"id": (b.get("session") or "") + "-" + (b.get("identifier") or ""),
            "bill": b.get("identifier"), "title": b.get("title") or "",
            "session": b.get("session"), "url": b.get("openstates_url") or "",
            "votes": chambers}


def latest_vote_date(bill):
    return max([v.get("date") or "" for v in bill["votes"].values()] or [""])


def fetch_bills(state_name, legs, since, max_pages, known):
    """Adds new or changed bills into `known` (a dict by id)."""
    for page in range(1, max_pages + 1):
        data = get_json("/bills", [("jurisdiction", state_name), ("include", "votes"),
                                   ("action_since", since), ("sort", "latest_action_desc"),
                                   ("per_page", 20), ("page", page)])
        results = data.get("results") or []
        for b in results:
            record = bill_record(b, legs, state_name)
            if record:
                known[record["id"]] = record
        if len(results) < 20 or (max_pages == FULL_PAGES and len(known) >= STOP_AT):
            break


def check_quality(legs, bills, resolved, passed_before):
    """Returns (ok, reason, percent of current legislators seen voting)."""
    if len(legs["upper"]) < 15 or len(legs["lower"]) < 38:
        return False, "not enough legislators (or a one-chamber legislature)", 0
    everyone = legs["upper"] + legs["lower"]
    simple = sum(1 for l in everyone if re.match(r"^(\d+[A-Za-z]?|[A-Za-z])$", l["district"]))
    if simple < 0.95 * len(everyone):
        return False, "district names need special matching", 0
    if len(bills) < MIN_BILLS:
        return False, "too few passage votes", 0
    total = seen = 0
    for chamber in ("upper", "lower"):
        votes = [b["votes"][chamber]["c"] for b in bills if chamber in b["votes"]]
        if not votes:
            continue
        total += len(legs[chamber])
        seen += sum(1 for i in range(len(legs[chamber])) if any(c[i] != "-" for c in votes))
    percent = round(100 * seen / total) if total else 0
    # a small daily update is too little to judge a state that already passed
    if not (passed_before and stats.get("records", 0) < 2000):
        if resolved is not None and resolved < MIN_RESOLVED:
            return False, "too many voters cannot be identified", percent
    if percent < MIN_SEEN and not passed_before:
        return False, "too few current legislators have voting records", percent
    return True, "", percent


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def write_json(path, data):
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def build_state(abbr, today):
    """Returns the status entry for the index; writes the state file if it passes."""
    name = STATES[abbr]
    path = os.path.join(OUT_DIR, abbr + ".json")
    prev = read_json(path)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    usable = bool(prev and prev.get("legislators_checked"))
    if usable and (today - datetime.date.fromisoformat(prev["legislators_checked"])).days < RECHECK_DAYS:
        legs, checked = prev["legislators"], prev["legislators_checked"]
    else:
        legs, checked = fetch_legislators(name), today.isoformat()
    oldest = (today - datetime.timedelta(days=DAYS_BACK)).isoformat()
    if usable and same_roster(prev["legislators"], legs):
        known = {b["id"]: b for b in prev["bills"]}
        since = datetime.date.fromisoformat(prev["generated"][:10]) - datetime.timedelta(days=3)
        fetch_bills(name, legs, max(since.isoformat(), oldest), UPDATE_PAGES, known)
    else:
        known = {}
        fetch_bills(name, legs, oldest, FULL_PAGES, known)
    bills = sorted(known.values(), key=latest_vote_date, reverse=True)[:KEEP_BILLS]
    ok, reason, rate = check_quality(legs, bills, resolved_percent(), usable)
    entry = {"status": "ok" if ok else "unavailable", "reason": reason, "rules": RULES,
             "bills": len(bills), "match": rate, "generated": stamp}
    if ok:
        write_json(path, {"generated": stamp, "state": abbr, "name": name,
                          "legislators_checked": checked, "legislators": legs, "bills": bills})
    return entry


def order(index):
    """States never tried come first, then the ones updated longest ago."""
    def key(abbr):
        entry = index.get(abbr)
        first = FIRST.index(abbr) if abbr in FIRST else len(FIRST)
        return (1 if entry else 0, entry["generated"] if entry else "", first, abbr)
    return sorted(STATES, key=key)


def main():
    if not API_KEY:
        raise SystemExit("OPEN_STATES_API_KEY is missing.")
    os.makedirs(OUT_DIR, exist_ok=True)
    index_path = os.path.join(OUT_DIR, "index.json")
    index = (read_json(index_path) or {}).get("states", {})
    today = datetime.datetime.now(datetime.timezone.utc).date()
    queue = order(index)
    queue.sort(key=lambda a: 0 if a in index and index[a]["status"] != "ok" and index[a].get("rules") != RULES else 1)
    if os.path.exists(os.path.join(OUT_DIR, "PA.json")) and index.get("PA", {}).get("rules") != RULES:
        queue.remove("PA")
        queue.insert(0, "PA")
    done = 0
    for abbr in queue:
        entry = index.get(abbr)
        if entry and entry["status"] != "ok" and entry.get("rules") != RULES:
            entry = None
        if entry and entry["generated"][:10] == today.isoformat():
            continue
        # A state that failed the checks is only retried once a week
        if entry and entry["status"] == "unavailable" and \
                (today - datetime.date.fromisoformat(entry["generated"][:10])).days < 7:
            continue
        before = used
        print("State:", STATES[abbr])
        reset_stats()
        try:
            index[abbr] = build_state(abbr, today)
        except OutOfRequests:
            print("  Request budget reached. The rest will continue on the next run.")
            break
        except Exception as error:
            print("  Skipped this state:", error)
            continue
        done += 1
        e = index[abbr]
        print_stats()
        if e["bills"] < MIN_BILLS:
            print("  how votes are labelled here:")
            for line in sorted(stats["motions"]):
                print("   ", line)
        print("  %s | bills %d | current legislators seen %d%% | requests %d %s"
              % (e["status"], e["bills"], e["match"], used - before, e["reason"]))
        write_json(index_path, {"generated": e["generated"], "states": index})
    ready = sorted(a for a, e in index.items() if e["status"] == "ok")
    print()
    print("Done. States processed this run:", done, "| requests used:", used)
    print("States available:", len(ready), ready)
    print("Unavailable:", sorted((a, e["reason"]) for a, e in index.items() if e["status"] != "ok"))


if __name__ == "__main__":
    main()
