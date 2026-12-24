"""Playoff fantasy draft + live scoring. Run: streamlit run app.py"""
import io
import random
import re
import pandas as pd
import requests
import streamlit as st
import firebase_admin
from firebase_admin import credentials, db

WEEKS = [(1, "Wild Card"), (2, "Divisional"), (3, "Conference"), (5, "Super Bowl")]
# who advances (by league size): after Wild Card, after Divisional, after Conference.
# The Divisional cut uses Wild Card + Divisional points combined.
ADVANCE = {8: [6, 4, 2], 9: [6, 4, 2], 10: [7, 4, 2], 11: [8, 4, 2], 12: [8, 4, 2]}
MIN_PLAYERS, MAX_PLAYERS = 8, 12
COPIES = [1, 1, 1, 1]           # teams allowed to draft the same player
SLOTS = {"QB": 1, "RB": 1, "WR": 2, "TE": 1, "K": 1}
PICKS = sum(SLOTS.values())
WHOLE_YARD_POINTS = False       # True: 49 passing yds = 1 pt, not 1.96
SEASON = int(st.secrets.get("SEASON", 2026))
TESTING = bool(st.secrets.get("TESTING", False))   # shows sim draft tools
NFLVERSE = "https://github.com/nflverse/nflverse-data/releases/download/"
REFRESH_SECONDS = 360               # how long ESPN game data is reused before asking again
ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/"


# ---------- ESPN data ----------
def get(path, **params):
    r = requests.get(ESPN + path, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


@st.cache_data(ttl=REFRESH_SECONDS)
def fetch_games(week, season):
    events = get("scoreboard", seasontype=3, week=week, dates=season).get("events", [])
    # if ESPN has no playoff schedule for this season yet, it can show the previous one
    return [e for e in events if e.get("season", {}).get("year", season) == season]


def games(week):
    return fetch_games(week, SEASON)


def player_pool(week):
    return fetch_pool(week, SEASON)


@st.cache_data(ttl=3600)
def fetch_pool(week, season):
    pool = {}
    for g in games(week):
        for c in g["competitions"][0]["competitors"]:
            team = c["team"]
            if int(team["id"]) <= 0:      # matchup not set yet
                continue
            for group in get(f"teams/{team['id']}/roster")["athletes"]:
                for a in group["items"]:
                    pos = a["position"]["abbreviation"]
                    pos = "K" if pos == "PK" else pos
                    if pos in SLOTS:
                        pool[a["id"]] = dict(id=a["id"], name=a["displayName"],
                                             pos=pos, team=team["abbreviation"])
    return pool


# ---------- scoring ----------
def yards(y, per):
    return int(y / per) if WHOLE_YARD_POINTS else y / per


def clean(s):
    return re.sub(r"\b(jr|sr|ii|iii|iv)\b|[^a-z]", "", s.lower())


def who(abbrev, names):
    """Match a play-by-play name like 'H.Butker' to a player id."""
    first, _, last = abbrev.partition(".")
    hits = [i for i, n in names.items()
            if n.startswith(first) and clean(n.split(" ", 1)[-1]) == clean(last)]
    return hits[0] if len(hits) == 1 else None


NAME = r"([A-Z][a-z]*\.\s?(?:St\. )?[A-Z][\w'\-]+)"


RAW = ["Pass Yds", "Pass TD", "INT", "Rush Yds", "Rush TD", "Rec", "Rec Yds", "Rec TD",
       "Fumbles Lost", "2PT", "FG Made (yds)", "FG Missed (yds)", "PAT Made", "PAT Missed"]


def zero():
    return {k: [] if "yds)" in k else 0 for k in RAW}


def game_stats(summary):
    """Raw stat lines for every player in one game."""
    out, names = {}, {}
    line = lambda pid: out.setdefault(pid, zero())

    for team in summary.get("boxscore", {}).get("players", []):
        for cat in team["statistics"]:
            for row in cat["athletes"]:
                pid = row["athlete"]["id"]
                names[pid] = row["athlete"]["displayName"]
                s = dict(zip(cat["keys"], row["stats"]))
                x = line(pid)

                def num(key):
                    try:
                        return float(s.get(key, 0))
                    except ValueError:
                        return 0

                if cat["name"] == "passing":
                    x["Pass Yds"] += num("passingYards")
                    x["Pass TD"] += num("passingTouchdowns")
                    x["INT"] += num("interceptions")
                elif cat["name"] == "rushing":
                    x["Rush Yds"] += num("rushingYards")
                    x["Rush TD"] += num("rushingTouchdowns")
                elif cat["name"] == "receiving":
                    x["Rec"] += num("receptions")
                    x["Rec Yds"] += num("receivingYards")
                    x["Rec TD"] += num("receivingTouchdowns")
                elif cat["name"] == "fumbles":
                    x["Fumbles Lost"] += num("fumblesLost")
                elif cat["name"] == "kicking":
                    made, _, tried = s.get("extraPointsMade/extraPointAttempts", "0/0").partition("/")
                    x["PAT Made"] += int(made)
                    x["PAT Missed"] += int(tried) - int(made)

    # field goals and 2-point conversions come from play-by-play
    drives = summary.get("drives", {})
    all_drives = drives.get("previous", []) + ([drives["current"]] if drives.get("current") else [])
    plays = {p["id"]: p.get("text", "") for d in all_drives for p in d.get("plays", [])}
    for text in plays.values():
        text = text.split("REVERSED")[-1]      # keep only the corrected call
        if "No Play" in text:
            continue
        fg = re.search(NAME + r" (\d+) yard field goal is (GOOD|No Good|BLOCKED)", text)
        if fg and who(fg[1], names):
            line(who(fg[1], names))["FG Made (yds)" if fg[3] == "GOOD" else "FG Missed (yds)"].append(int(fg[2]))
        if "TWO-POINT CONVERSION" in text and "ATTEMPT SUCCEEDS" in text:
            t = text.split("TWO-POINT CONVERSION ATTEMPT.")[-1]
            m = (re.search(r" to " + NAME, t) if " pass " in t else re.search(NAME, t))
            if m and who(m[1], names):
                line(who(m[1], names))["2PT"] += 1
    return out


def breakdown(raw):
    """Points for each scoring rule, plus the total."""
    x = {**zero(), **(raw or {})}
    pts = {
        "Pass Yds pts": yards(x["Pass Yds"], 25), "Pass TD pts": 4 * x["Pass TD"],
        "Pass 300 bonus": 3 * (x["Pass Yds"] >= 300), "INT pts": -2 * x["INT"],
        "Rush Yds pts": yards(x["Rush Yds"], 10), "Rush TD pts": 6 * x["Rush TD"],
        "Rush 100 bonus": 3 * (x["Rush Yds"] >= 100),
        "Rec pts": 0.5 * x["Rec"], "Rec Yds pts": yards(x["Rec Yds"], 10), "Rec TD pts": 6 * x["Rec TD"],
        "Rec 100 bonus": 3 * (x["Rec Yds"] >= 100),
        "2PT pts": 2 * x["2PT"], "Fumble pts": -2 * x["Fumbles Lost"],
        "FG pts": sum(x["FG Made (yds)"]) / 10,
        "FG miss pts": -sum(d <= 50 for d in x["FG Missed (yds)"]),
        "PAT pts": x["PAT Made"], "PAT miss pts": -x["PAT Missed"],
    }
    pts["Total"] = sum(pts.values())
    return pts


def week_stats(week):
    return fetch_week_stats(week, SEASON)


@st.cache_data(ttl=REFRESH_SECONDS)
def fetch_week_stats(week, season):
    out = {}
    for g in games(week):
        if g["status"]["type"]["state"] != "pre":
            for pid, x in game_stats(get("summary", event=g["id"])).items():
                out[pid] = x
    return out


def week_points(week):
    return {pid: breakdown(x)["Total"] for pid, x in week_stats(week).items()}


def scoring_table(s, cur):
    """One row per drafted player per round, showing how every point was earned."""
    rows = []
    for i in range(cur + 1):
        r = s["rounds"].get(f"r{i}", {})
        stats, adj = week_stats(WEEKS[i][0]), r.get("adjust", {})
        for p in r.get("picks", []):
            raw = {**zero(), **stats.get(p["id"], {})}
            b = breakdown(raw)
            row = {"Round": WEEKS[i][1], "Fantasy team": p["who"], "Player": p["name"],
                   "Pos": p["pos"], "NFL team": p["team"]}
            row.update({k: ", ".join(map(str, v)) if isinstance(v, list) else v for k, v in raw.items()})
            row.update({k: round(v, 2) for k, v in b.items() if k != "Total"})
            row["Adjustment"] = adj.get(p["id"], 0)
            row["Total"] = round(b["Total"] + row["Adjustment"], 2)
            rows.append(row)
    return pd.DataFrame(rows)


# ---------- regular season ranking ----------
def csv(path, cols):
    r = requests.get(NFLVERSE + path, timeout=60)
    r.raise_for_status()
    return pd.read_csv(io.BytesIO(r.content), usecols=cols, dtype={"espn_id": str}, low_memory=False)


def season_row(r):
    """One player's regular season game, scored with league rules."""
    n = lambda k: 0 if pd.isna(r[k]) else r[k]
    dists = lambda k: [int(float(d)) for d in re.split("[;,]", str(r[k])) if d] if pd.notna(r[k]) else []
    total = (yards(n("passing_yards"), 25) + 4 * n("passing_tds") - 2 * n("passing_interceptions")
             + 3 * (n("passing_yards") >= 300))
    for kind in ("rushing", "receiving"):
        y = n(kind + "_yards")
        total += yards(y, 10) + 6 * n(kind + "_tds") + 3 * (y >= 100) + 2 * n(kind + "_2pt_conversions")
    total += 0.5 * n("receptions")
    total -= 2 * (n("sack_fumbles_lost") + n("rushing_fumbles_lost") + n("receiving_fumbles_lost"))
    total += sum(dists("fg_made_list")) / 10 + n("pat_made") - (n("pat_att") - n("pat_made"))
    total -= sum(d <= 50 for d in dists("fg_missed_list") + dists("fg_blocked_list"))
    return total


@st.cache_data(ttl=86400, show_spinner="Loading season stats...")
def season_points(season):
    cols = ["player_id", "season_type", "passing_yards", "passing_tds", "passing_interceptions",
            "receptions", "sack_fumbles_lost", "fg_made_list", "fg_missed_list", "fg_blocked_list",
            "pat_made", "pat_att"]
    for kind in ("rushing", "receiving"):
        cols += [f"{kind}_{x}" for x in ("yards", "tds", "2pt_conversions", "fumbles_lost")]
    df = csv(f"stats_player/stats_player_week_{season}.csv", cols)
    df = df[df.season_type == "REG"]
    df = df.assign(pts=df.apply(season_row, axis=1))
    ids = csv("players/players.csv", ["gsis_id", "espn_id"]).dropna()
    espn = dict(zip(ids.gsis_id, ids.espn_id.str.replace(".0", "", regex=False)))
    return {espn[k]: float(v) for k, v in df.groupby("player_id").pts.sum().items() if k in espn}


def ranking():
    try:
        return season_points(SEASON)
    except Exception:          # not cached, so it retries on the next refresh
        st.caption("Season stats unavailable, so players are listed A to Z.")
        return {}


def allowed(picks, who, rnd, p):
    """Open slot at that position, and the player isn't already taken."""
    mine = [x for x in picks if x["who"] == who]
    return (sum(x["pos"] == p["pos"] for x in mine) < SLOTS[p["pos"]]
            and all(x["id"] != p["id"] for x in mine)
            and sum(x["id"] == p["id"] for x in picks) < COPIES[rnd])


def available(pool, picks, who, rnd, rank):
    """Players `who` can still take, best regular season first."""
    out = [p for p in pool.values() if allowed(picks, who, rnd, p)]
    return sorted(out, key=lambda p: (-rank.get(p["id"], 0), p["name"]))


def filled(picks, who):
    out = []
    for pos, need in SLOTS.items():
        have = sum(p["who"] == who and p["pos"] == pos for p in picks)
        out.append(f"{'✅' if have == need else '⬜'} {pos} {have}/{need}")
    return "  ·  ".join(out)


def sim(rnd, order, picks, pool, rank, count):
    """Auto-pick: random open position, then one of its top 3 players."""
    new = list(picks)
    for _ in range(count):
        up = turn(order, len(new))
        options = available(pool, new, up, rnd, rank) if up else []
        if not options:
            break
        pos = random.choice(sorted({p["pos"] for p in options}))
        player = random.choice([p for p in options if p["pos"] == pos][:3])
        new.append(dict(player, who=up))

    def fn(s):
        r = s["rounds"][f"r{rnd}"]
        if s["round"] == rnd and len(r.get("picks", [])) == len(picks):
            r["picks"] = new
    change(fn)


# ---------- Firebase ----------
@st.cache_resource
def league():
    if not firebase_admin._apps:
        cred = credentials.Certificate(dict(st.secrets["firebase"]))
        firebase_admin.initialize_app(cred, {"databaseURL": st.secrets["DB_URL"]})
    return db.reference("league")


def change(fn):
    """Atomic update, so two people can't take the same pick."""
    def apply(s):
        s = s or {}
        fn(s)
        return s or {"round": 0}
    league().transaction(apply)


def turn(order, n):
    if n >= len(order) * PICKS:
        return None
    r, i = divmod(n, len(order))
    return order[-1 - i] if r % 2 else order[i]      # snake


def join(name):
    def fn(s):
        names = s.setdefault("names", [])
        if len(names) < MAX_PLAYERS and name not in names:
            names.append(name)
        s.setdefault("round", 0)
    change(fn)


def start_draft():
    def fn(s):
        s["round"] = 0
        s["rounds"] = {"r0": {"order": random.sample(s["names"], len(s["names"]))}}
    change(fn)


def draft(rnd, seen, player):
    """Saves the pick. Returns False if it was refused (stale screen, player already taken)."""
    done = []

    def fn(s):
        done.clear()
        r = s["rounds"][f"r{rnd}"]
        picks = r.get("picks", [])
        if s["round"] != rnd or r.get("pending") or len(picks) != seen:
            return
        who_ = turn(r["order"], seen)
        if who_ and allowed(picks, who_, rnd, player):
            r["picks"] = picks + [dict(player, who=who_)]
            done.append(True)
    change(fn)
    return bool(done)


def undo(rnd):
    def fn(s):
        picks = s["rounds"][f"r{rnd}"].get("picks", [])
        if picks:
            picks.pop()
    change(fn)


def set_member(name, add):
    def fn(s):
        names = s.setdefault("names", [])
        if "rounds" in s:                 # locked once the draft starts
            return
        if add and name not in names and len(names) < MAX_PLAYERS:
            names.append(name)
        elif not add and name in names:
            names.remove(name)
    change(fn)


def adjust(rnd, pid, delta):
    def fn(s):
        adj = s["rounds"][f"r{rnd}"].setdefault("adjust", {})
        adj[pid] = delta
    change(fn)


def swap(rnd, index, old_id, player):
    def fn(s):
        picks = s["rounds"][f"r{rnd}"].get("picks", [])
        if index < len(picks) and picks[index]["id"] == old_id:
            picks[index] = dict(player, who=picks[index]["who"])
    change(fn)


def set_order(rnd, order):
    def fn(s):
        r = s["rounds"][f"r{rnd}"]
        if r.get("pending") and not r.get("picks"):
            r["order"] = order
            r.pop("pending")
    change(fn)


def restart_round(rnd):
    def fn(s):
        if s["round"] == rnd:
            r = s["rounds"][f"r{rnd}"]
            for k in ("picks", "adjust", "final", "totals"):
                r.pop(k, None)
    change(fn)


def restart_all():
    def fn(s):
        s.pop("rounds", None)         # keeps the list of players
        s["round"] = 0
    change(fn)


def finish(rnd, ranked, scores, size, totals):
    order = ranked[:ADVANCE[size][rnd]] if rnd < 3 else ranked      # survivors, best first
    if rnd == 0:                         # Divisional is a random draw
        order = random.sample(order, len(order))

    def fn(s):
        r = s["rounds"][f"r{rnd}"]
        if s["round"] != rnd or r.get("final"):
            return
        r["final"], r["totals"] = scores, totals
        if rnd < 3:
            s["round"] = rnd + 1
            # Conference and Super Bowl: the commissioner sets the pick order
            s["rounds"][f"r{rnd + 1}"] = {"order": order, **({"pending": True} if rnd >= 1 else {})}
    change(fn)


# ---------- page ----------
st.set_page_config(page_title="Playoff Draft", page_icon="🏈")
st.title("Playoff Draft")

with st.sidebar:
    me = st.text_input("Your name").strip().title()
    pin = st.text_input("PIN (commissioner only for now)", type="password")
    boss = me == str(st.secrets["COMMISH"]).title() and pin == str(st.secrets["PIN"])
    if boss:
        st.success("Commissioner mode")
    # PLAYER PINS (turn on after testing). Uncomment the 3 lines below and add to Secrets,
    # after the [firebase] block:   [PLAYER_PINS]   then one line per person:  Nik = "1234"
    # if me and not boss and pin != str(st.secrets["PLAYER_PINS"].get(me, "")):
    #     st.warning("Enter your PIN to join or draft.")
    #     me = ""


@st.fragment(run_every=15)
def board():
    s = league().get() or {}
    names = s.get("names", [])

    if "rounds" not in s:
        st.subheader(f"Lobby: {len(names)} joined ({MIN_PLAYERS}-{MAX_PLAYERS} to start)")
        st.write(", ".join(names) or "Nobody yet. Enter your name in the sidebar.")
        if me and me not in names and st.button(f"Join as {me}"):
            join(me)
            st.rerun()
        if boss:
            new = st.text_input("Add a player").strip().title()
            if st.button("Add", disabled=not new):
                set_member(new, True)
                st.rerun()
            gone = st.selectbox("Remove a player", names, index=None)
            if st.button("Remove", disabled=not gone):
                set_member(gone, False)
                st.rerun()
        if boss and TESTING and st.button("Fill with test players"):
            for k in range(1, MIN_PLAYERS - len(names) + 1):
                set_member(f"Test {k}", True)
            st.rerun()
        if boss and st.button("Start draft", disabled=len(names) < MIN_PLAYERS):
            start_draft()
            st.rerun()
        return

    if st.session_state.get("notice"):
        st.error(st.session_state.pop("notice"))
    cur = s["round"]
    v = st.radio("Round", range(cur + 1), index=cur, key=f"view{cur}",
                 format_func=lambda i: WEEKS[i][1], horizontal=True)
    r = s["rounds"][f"r{v}"]
    order, picks, week = r["order"], r.get("picks", []), WEEKS[v][0]
    base = r.get("final") or week_points(week)
    adj = r.get("adjust", {})
    scores = {p["id"]: base.get(p["id"], 0) + adj.get(p["id"], 0) for p in picks}
    rosters = {n: [p for p in picks if p["who"] == n] for n in order}
    total = {n: round(sum(scores.get(p["id"], 0) for p in rosters[n]), 2) for n in order}
    prev = {d["n"]: d["t"] for d in s["rounds"]["r0"].get("totals", [])} if v == 1 else {}
    cut = {n: total[n] + prev.get(n, 0) for n in order}      # Divisional cut = Wild Card + Divisional
    ranked = sorted(order, key=cut.get, reverse=True)
    pending = bool(r.get("pending"))
    up = None if pending else turn(order, len(picks))

    if up:
        st.warning(f"On the clock: **{up}** (pick {len(picks) + 1} of {len(order) * PICKS})")
    if pending:
        st.info("Waiting for the commissioner to set the pick order for this round.")
        if boss and v == cur:
            chosen = [st.selectbox(f"Pick {i + 1}", order, index=i, key=f"ord{v}{i}") for i in range(len(order))]
            if st.button("Lock in order", disabled=len(set(chosen)) < len(order)):
                set_order(v, chosen)
                st.rerun()
        else:
            st.write("Advancing: " + ", ".join(order))
    if me in order:
        st.caption(f"Your roster: {filled(picks, me)}")
    if up and v == cur and (me == up or boss):
        rank, pool = ranking(), player_pool(week)
        if not pool:
            st.info(f"The {WEEKS[v][1]} matchups aren't set yet, so there are no players to draft. Check back once ESPN posts the games.")
        options = available(pool, picks, up, v, rank)
        st.markdown(f"**Drafting for {up}**")
        st.caption(filled(picks, up))
        for pos, need in SLOTS.items():
            have = sum(p["pos"] == pos for p in rosters[up])
            if have == need:
                st.write(f"✅ {pos} filled ({have}/{need})")
                continue
            left, right = st.columns([4, 1], vertical_alignment="bottom")
            pick = left.selectbox(f"{pos} ({have}/{need} filled)", [p for p in options if p["pos"] == pos],
                                  index=None, key=f"{pos}{v}-{len(picks)}",
                                  format_func=lambda p: f"{p['name']} ({p['team']}) · {rank.get(p['id'], 0):.1f}")
            if right.button("Draft", key=f"btn{pos}", disabled=pick is None):
                if not draft(v, len(picks), pick):
                    st.session_state["notice"] = "That pick didn't go through (the player was just taken or the board changed). It's refreshed, so try again."
                st.rerun()

    if boss and TESTING and up and v == cur:
        with st.expander("Testing: sim draft", expanded=True):
            one, rest = st.columns(2)
            count = 1 if one.button("Sim next pick") else 0
            if rest.button("Sim rest of draft"):
                count = len(order) * PICKS
            if count:
                sim(v, order, picks, player_pool(week), ranking(), count)
                st.rerun()

    st.subheader("Standings")
    for i, n in enumerate(ranked, 1):
        label = f"{i}. {n}: {total[n]:.2f}" + (f"  (combined {cut[n]:.2f})" if v == 1 else "")
        with st.expander(label):
            for p in rosters[n]:
                st.write(f"{p['pos']} {p['name']} ({p['team']}): {scores.get(p['id'], 0):.2f}")

    if boss and v == cur and not r.get("final"):
        if picks and st.button("Undo last pick"):
            undo(v)
            st.rerun()
        done = not pending and not up and all(g["status"]["type"]["completed"] for g in games(week))
        if st.button("Finish round", disabled=not done):
            finish(v, ranked, base, len(names), [{"n": n, "t": total[n]} for n in order])
            st.rerun()

    if boss:
        with st.expander("Commissioner: restart"):
            options = {
                "round": (f"Restart the {WEEKS[cur][1]} draft",
                          "Clears every pick and score fix in this round. The pick order stays.",
                          lambda: restart_round(cur)),
                "all": ("Restart everything",
                        "Deletes all picks, scores and rounds and goes back to the lobby. Player names stay.",
                        restart_all)}
            for key, (label, warning, action) in options.items():
                if st.session_state.get("ask") != key:
                    if st.button(label, key=f"ask{key}"):
                        st.session_state["ask"] = key
                        st.rerun()
                    continue
                st.warning(warning)
                yes, no = st.columns(2)
                if yes.button("Yes, restart", key=f"yes{key}"):
                    action()
                    st.session_state["ask"] = None
                    st.rerun()
                if no.button("Cancel", key=f"no{key}"):
                    st.session_state["ask"] = None
                    st.rerun()

    if boss and picks:
        with st.expander("Commissioner: manual fixes"):
            drafted = {p["id"]: p for p in picks}
            pid = st.selectbox("Correct a player's score", list(drafted), index=None,
                               format_func=lambda i: drafted[i]["name"], key=f"adj{v}")
            if pid:
                delta = st.number_input("Points to add (negative subtracts). Replaces any earlier fix.",
                                        value=float(adj.get(pid, 0)), step=0.1, key=f"d{v}{pid}")
                if st.button("Save score fix"):
                    adjust(v, pid, delta)
                    st.rerun()
            i = st.selectbox("Change a pick", range(len(picks)), index=None, key=f"sw{v}",
                             format_func=lambda i: f"{picks[i]['who']}: {picks[i]['name']}")
            if i is not None:
                old = picks[i]
                taken = {p["id"] for p in picks if p["who"] == old["who"]}
                options = sorted((p for p in player_pool(week).values()
                                  if p["pos"] == old["pos"] and p["id"] not in taken),
                                 key=lambda p: p["name"])
                new = st.selectbox("Replace with", options, index=None, key=f"new{v}{i}",
                                   format_func=lambda p: f"{p['name']} ({p['team']})")
                if st.button("Swap", disabled=new is None):
                    swap(v, i, old["id"], new)
                    st.rerun()

    table = scoring_table(s, cur)
    if not table.empty:
        st.subheader("How every point was scored")
        st.download_button("Download scoring CSV", table.to_csv(index=False), "playoff_scoring.csv", "text/csv")
        teams = sorted(table["Fantasy team"].unique())
        for tab, name in zip(st.tabs(["All"] + teams), [None] + teams):
            with tab:
                if name is None:
                    st.dataframe(table, hide_index=True)
                    continue
                mine = table[table["Fantasy team"] == name].drop(columns="Fantasy team")
                by_round = mine.groupby("Round", sort=False).Total.sum()
                st.caption("  ·  ".join(f"{rnd}: {pts:.2f}" for rnd, pts in by_round.items()))
                st.dataframe(mine, hide_index=True)


@st.fragment(run_every=5)
def tracker():
    """Live pick order: who's on the clock, who's next, and the latest picks."""
    s = league().get() or {}
    if "rounds" not in s:
        return
    cur = s["round"]
    r = s["rounds"][f"r{cur}"]
    order, picks = r.get("order", []), r.get("picks", [])
    st.subheader(f"{WEEKS[cur][1]} draft")
    if r.get("pending"):
        st.info("Waiting for the commissioner to set the pick order.")
        return
    total, n = len(order) * PICKS, len(picks)
    if n >= total:
        st.success("Draft complete")
    else:
        mark = lambda name: f"**{name}** (you)" if name == me else name
        st.markdown("\n".join(
            f"{'👉 ' if k == n else ''}{k + 1}. {mark(turn(order, k))}" + ("  ← on the clock" if k == n else "")
            for k in range(n, min(n + 10, total))))
        if total - n > 10:
            st.caption(f"+ {total - n - 10} more picks after these")
    if picks:
        st.markdown("**Latest picks**")
        st.markdown("\n".join(f"{n - i}. {p['who']}: {p['pos']} {p['name']}"
                              for i, p in enumerate(reversed(picks[-6:]))))


main, side = st.columns([3, 1])
with main:
    board()
with side:
    tracker()