"""Playoff fantasy draft + live scoring. Run: streamlit run app.py"""
import re
import requests
import streamlit as st
import firebase_admin
from firebase_admin import credentials, db

WEEKS = [(1, "Wild Card"), (2, "Divisional"), (3, "Conference"), (5, "Super Bowl")]
# league size: survivors after Wild Card, Divisional, Conference
ADVANCE = {8: [6, 4, 4], 9: [6, 5, 5], 10: [7, 5, 5], 11: [8, 6, 6], 12: [8, 6, 6]}
MIN_PLAYERS, MAX_PLAYERS = 8, 12
COPIES = [1, 1, 2, 3]           # teams allowed to draft the same player
SLOTS = {"QB": 1, "RB": 1, "WR": 2, "TE": 1, "K": 1}
PICKS = sum(SLOTS.values())
WHOLE_YARD_POINTS = False       # True: 49 passing yds = 1 pt, not 1.96
SEASON = int(st.secrets.get("SEASON", 2026))
ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/"


# ---------- ESPN data ----------
def get(path, **params):
    r = requests.get(ESPN + path, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


@st.cache_data(ttl=60)
def games(week):
    return get("scoreboard", seasontype=3, week=week, dates=SEASON).get("events", [])


@st.cache_data(ttl=3600)
def player_pool(week):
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


def game_points(summary):
    pts, names = {}, {}

    def add(pid, x):
        if pid:
            pts[pid] = pts.get(pid, 0) + x

    for team in summary.get("boxscore", {}).get("players", []):
        for cat in team["statistics"]:
            for row in cat["athletes"]:
                pid = row["athlete"]["id"]
                names[pid] = row["athlete"]["displayName"]
                s = dict(zip(cat["keys"], row["stats"]))

                def num(key):
                    try:
                        return float(s.get(key, 0))
                    except ValueError:
                        return 0

                if cat["name"] == "passing":
                    y = num("passingYards")
                    add(pid, yards(y, 25) + 4 * num("passingTouchdowns")
                        + 3 * (y >= 300) - 2 * num("interceptions"))
                elif cat["name"] in ("rushing", "receiving"):
                    y = num(cat["name"] + "Yards")
                    add(pid, yards(y, 10) + 6 * num(cat["name"] + "Touchdowns")
                        + 3 * (y >= 100) + 0.5 * num("receptions"))
                elif cat["name"] == "fumbles":
                    add(pid, -2 * num("fumblesLost"))
                elif cat["name"] == "kicking":
                    key = "extraPointsMade/extraPointAttempts"
                    made, _, tried = s.get(key, "0/0").partition("/")
                    add(pid, int(made) - (int(tried) - int(made)))

    # field goals and 2-point conversions come from play-by-play
    drives = summary.get("drives", {})
    all_drives = drives.get("previous", []) + ([drives["current"]] if drives.get("current") else [])
    plays = {p["id"]: p.get("text", "") for d in all_drives for p in d.get("plays", [])}
    for text in plays.values():
        text = text.split("REVERSED")[-1]      # keep only the corrected call
        if "No Play" in text:
            continue
        fg = re.search(NAME + r" (\d+) yard field goal is (GOOD|No Good|BLOCKED)", text)
        if fg:
            dist = int(fg[2])
            add(who(fg[1], names), dist / 10 if fg[3] == "GOOD" else -1 if dist <= 50 else 0)
        if "TWO-POINT CONVERSION" in text and "ATTEMPT SUCCEEDS" in text:
            t = text.split("TWO-POINT CONVERSION ATTEMPT.")[-1]
            m = (re.search(r" to " + NAME, t) if " pass " in t else re.search(NAME, t))
            if m:
                add(who(m[1], names), 2)
    return pts


@st.cache_data(ttl=60)
def week_points(week):
    total = {}
    for g in games(week):
        if g["status"]["type"]["state"] != "pre":
            for pid, x in game_points(get("summary", event=g["id"])).items():
                total[pid] = total.get(pid, 0) + x
    return total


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
    import random

    def fn(s):
        s["rounds"] = {"r0": {"order": random.sample(s["names"], len(s["names"]))}}
    change(fn)


def draft(rnd, seen, player):
    def fn(s):
        r = s["rounds"][f"r{rnd}"]
        picks = r.setdefault("picks", [])
        if s["round"] == rnd and len(picks) == seen:
            picks.append(dict(player, who=turn(r["order"], seen)))
    change(fn)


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


def finish(rnd, ranked, scores, size):
    import random
    order = ranked[:ADVANCE[size][rnd]] if rnd < 3 else ranked       # survivors, highest score first
    if rnd == 0:                         # Divisional is also a random draw
        order = random.sample(order, len(order))

    def fn(s):
        if s["round"] != rnd or s["rounds"][f"r{rnd}"].get("final"):
            return
        s["rounds"][f"r{rnd}"]["final"] = scores
        if rnd < 3:
            s["round"] = rnd + 1
            s["rounds"][f"r{rnd + 1}"] = {"order": order}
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
        if boss and st.button("Start draft", disabled=len(names) < MIN_PLAYERS):
            start_draft()
            st.rerun()
        return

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
    ranked = sorted(order, key=total.get, reverse=True)
    up = turn(order, len(picks))

    if up:
        st.warning(f"On the clock: **{up}** (pick {len(picks) + 1} of {len(order) * PICKS})")
    if up and v == cur and (me == up or boss):
        mine = rosters[up]
        pool = player_pool(week)
        open_ = [p for p in pool.values()
                 if sum(x["pos"] == p["pos"] for x in mine) < SLOTS[p["pos"]]
                 and all(x["id"] != p["id"] for x in mine)
                 and sum(x["id"] == p["id"] for x in picks) < COPIES[v]]
        pick = st.selectbox("Search for a player", sorted(open_, key=lambda p: (p["pos"], p["name"])),
                            index=None, format_func=lambda p: f"{p['pos']}  {p['name']} ({p['team']})")
        if st.button("Draft", disabled=pick is None):
            draft(v, len(picks), pick)
            st.rerun()

    st.subheader("Standings")
    for i, n in enumerate(ranked, 1):
        with st.expander(f"{i}. {n}: {total[n]:.2f}"):
            for p in rosters[n]:
                st.write(f"{p['pos']} {p['name']} ({p['team']}): {scores.get(p['id'], 0):.2f}")

    if boss and v == cur and not r.get("final"):
        if picks and st.button("Undo last pick"):
            undo(v)
            st.rerun()
        done = not up and all(g["status"]["type"]["completed"] for g in games(week))
        if st.button("Finish round", disabled=not done):
            finish(v, ranked, base, len(names))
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


board()
