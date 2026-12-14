"""Sync current NBA G League rosters into the shared player catalog."""

import argparse
from collections import Counter, defaultdict
import os
import re

from dotenv import load_dotenv
from nba_api.stats.endpoints.commonallplayers import CommonAllPlayers
import psycopg

from persist_matcher_clips import assert_persist_ready, direct_database_url, name_key


# The existing NBA catalog omits the suffix for these two verified identities.
BBREF_IDS = {1642383: "claytwa01", 1641747: "holmeda01"}


def normalized(name):
    return "".join(ch for ch in name_key(name) if ch.isalnum())


def fetch_roster(season):
    data = CommonAllPlayers(league_id="20", season=season, is_only_current_season=1,
                            timeout=30).common_all_players.get_dict()
    rows = [dict(zip(data["headers"], values)) for values in data["data"]]
    active = [r for r in rows if int(r["ROSTERSTATUS"]) == 1]
    teams = {r["TEAM_ABBREVIATION"] for r in active}
    if len(teams) != 31 or any(not re.fullmatch("[A-Z]{3}", t) for t in teams):
        raise ValueError("Expected all 31 current G League teams with valid abbreviations")
    if len(active) != len({r["PERSON_ID"] for r in active}):
        raise ValueError("Multiple active assignments for one NBA Stats person")
    return active


def sync(conn, roster):
    # Serialize refreshes, including identity resolution for legacy player rows.
    conn.execute("LOCK TABLE players IN SHARE ROW EXCLUSIVE MODE")
    existing = conn.execute("SELECT id, nba_person_id, bbref_id, full_name FROM players").fetchall()
    ids, bbrefs, names = {}, {}, defaultdict(list)
    for pk, person, bbref, name in existing:
        if person is not None:
            ids[person] = pk
        if bbref:
            bbrefs[bbref] = (pk, person)
        names[normalized(name)].append((pk, person))
    counts = Counter()
    teams = {}
    assigned = set()
    for row in roster:
        person = int(row["PERSON_ID"])
        abbr = row["TEAM_ABBREVIATION"]
        if abbr not in teams:
            conn.execute(
                "INSERT INTO teams (league_id, abbr, city, name) VALUES ('20', %s, %s, %s) "
                "ON CONFLICT (league_id, abbr) DO NOTHING", (abbr, row["TEAM_CITY"], row["TEAM_NAME"]))
            teams[abbr], = conn.execute(
                "SELECT id FROM teams WHERE league_id='20' AND abbr=%s", (abbr,)).fetchone()
        team = teams[abbr]
        name = row["DISPLAY_FIRST_LAST"]
        pk = ids.get(person)
        if pk is None:
            alias = bbrefs.get(BBREF_IDS.get(person))
            if alias is not None:
                pk, existing_person = alias
                if existing_person not in (None, person):
                    raise ValueError(f"Conflicting NBA Stats identity for {name}")
        if pk is None:
            candidates = names[normalized(name)]
            if len(candidates) > 1 or any(old not in (None, person) for _, old in candidates):
                raise ValueError(f"Ambiguous existing identity for {name} ({person})")
            if candidates:
                pk = candidates[0][0]
        if pk is None:
            last, first = row["DISPLAY_LAST_COMMA_FIRST"].rsplit(", ", 1)
            last = re.sub(r",?\s+(?:Jr\.?|Sr\.?|II|III|IV)$", "", last)
            pk, = conn.execute(
                "INSERT INTO players (nba_person_id, full_name, first_name, last_name, team_id, g_league_team_id) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id", (person, name, first, last, team, team)).fetchone()
            counts["inserted"] += 1
        else:
            conn.execute("""
                UPDATE players SET nba_person_id=%s, g_league_team_id=%s,
                    team_id=CASE WHEN team_id IS NULL OR team_id IN (SELECT id FROM teams WHERE league_id='20')
                                 THEN %s ELSE team_id END
                WHERE id=%s AND (nba_person_id IS NULL OR nba_person_id=%s)
                  AND (nba_person_id IS NULL OR g_league_team_id IS DISTINCT FROM %s OR team_id IS NULL)
                """, (person, team, team, pk, person, team))
            if person not in ids:
                counts["linked"] += 1
        if pk in assigned:
            raise ValueError(f"Two official identities map to player {pk}")
        assigned.add(pk)
    counts["departed"] = conn.execute("""
        UPDATE players SET team_id=CASE WHEN team_id=g_league_team_id THEN NULL ELSE team_id END,
                           g_league_team_id=NULL
        WHERE g_league_team_id IS NOT NULL AND NOT (id=ANY(%s))
        """, (list(assigned),)).rowcount
    counts["active"] = len(assigned)
    counts["teams"] = len(teams)
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Commit the roster refresh")
    args = parser.parse_args()
    load_dotenv()
    from nba_api.stats.library.parameters import Season
    roster = fetch_roster(Season.current_season)
    params = assert_persist_ready(direct_database_url(os.environ["DATABASE_URL"]))
    with psycopg.connect(**params) as conn:
        print(sync(conn, roster))
        if not args.apply:
            conn.rollback()
            print("Preview only. Run with --apply to save.")


if __name__ == "__main__":
    main()
