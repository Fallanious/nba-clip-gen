"""Regroup one game's existing clips. Require footage review before changing timing."""
import argparse
import json
import math
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from match_play_timestamps import load_pbp_source
from persist_matcher_clips import (
    GROUP_WINDOW_S, assert_persist_ready, canonical_group_indexes, direct_database_url,
    game_clock_interval, game_identity, grouping_sha256,
)


def make_plan(game, digest, plays, rows):
    groups = canonical_group_indexes(plays)
    grouping = grouping_sha256(groups)
    catalog = {}
    for row in rows:
        i, attrs = row["play_index"], row["attributes"]
        if i < 0 and attrs.get("nba_unmatched_for") == digest:
            continue
        if not 0 <= i < len(plays) or attrs.get("pbp_sha256") != digest:
            raise ValueError(f"Unknown source for clip {row['id']}")
        event = plays[i]
        if (row["period"], row["game_clock"], row["description"]) != (
            event["quarter"], game_clock_interval(event["time"]), event["description"]
        ) or any(attrs.get(k) != event.get(k) for k in ("nba_action_id", "nba_game_id")):
            raise ValueError(f"Source mismatch for clip {row['id']}")
        catalog[i] = row

    plan = dict(game=game["key"], game_id=game["id"], pbp_sha256=digest,
                grouping_sha256=grouping, window_s=GROUP_WINDOW_S, groups=[])
    for group in groups:
        members = [catalog[i] for i in group if i in catalog]
        if not members:
            continue
        anchor = plays[group[0]]
        previous = []
        candidates = set()
        for row in members:
            attrs = row["attributes"]
            old = attrs["shared_sequence_indexes"]
            if row["play_index"] not in old or not 0 <= old[0] < len(plays):
                raise ValueError(f"Invalid previous grouping for clip {row['id']}")
            start, end = float(row["video_start_s"]), float(row["video_end_s"])
            previous.append(dict(id=row["id"], index=row["play_index"], indexes=old,
                                 start=start, end=end, hash=attrs.get("grouping_sha256"),
                                 review=attrs.get("video_timing_review")))
            # The matcher ends a clip one second after its scoreboard sample.
            # Edited highlights can skip plays, so this is only a search hint.
            delta = game_clock_interval(plays[old[0]]["time"]) - game_clock_interval(anchor["time"])
            candidates.add(round(end - 1 + delta.total_seconds(), 3))
        if all(p["indexes"] == list(group) and p["hash"] == grouping for p in previous):
            continue
        review = (any(p["indexes"][0] != group[0] for p in previous)
                  or len({(p["start"], p["end"]) for p in previous}) > 1)
        entry = dict(indexes=list(group), previous=previous)
        if review:
            entry.update(period=anchor["quarter"], clock=anchor["time"], description=anchor["description"],
                         candidates_s=sorted(candidates), verified_at_s=None)
        plan["groups"].append(entry)
    active = {i for group in groups for i in group}
    plan["excluded"] = [r["id"] for r in rows if r["play_index"] not in active]
    return plan


def changes(plan, reviewed, duration):
    """Only reviewed timestamps may differ from the freshly computed plan."""
    copy = json.loads(json.dumps(reviewed))
    decisions = {}
    for group in copy["groups"]:
        if "verified_at_s" in group:
            decisions[group["indexes"][0]] = group["verified_at_s"]
            group["verified_at_s"] = None
    if copy != plan:
        raise ValueError("Stale or mismatched review. Generate a new plan.")
    updates = []
    for group in plan["groups"]:
        indexes = group["indexes"]
        timing = None
        if "verified_at_s" in group:
            t = decisions[indexes[0]]
            if t is None:
                continue
            if (type(t) not in (float, int) or not math.isfinite(t) or t < 0
                    or (duration is not None and t >= duration)
                    or min(abs(t - c) for c in group["candidates_s"]) > 10):
                raise ValueError(f"Invalid reviewed timestamp for group {indexes}")
            timing = (max(0, t - 5), min(t + 1, float(duration)) if duration else t + 1)
        for old in group["previous"]:
            start, end = timing or (old["start"], old["end"])
            attrs = dict(shared_sequence_indexes=indexes, grouping_sha256=plan["grouping_sha256"])
            if timing:
                attrs["video_timing_review"] = "verified"
            if (timing or old["indexes"] != indexes or old["hash"] != plan["grouping_sha256"]):
                updates.append((start, end, Jsonb(attrs), old["id"], plan["game_id"]))
    return updates


def run(conn, key, source_dir, reviewed=None):
    column, key = game_identity("20", None, key) if key.isdigit() else game_identity("00", key, None)
    digest, plays = load_pbp_source(source_dir / f"{key}.json")
    lock = " FOR UPDATE" if reviewed is not None else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT id, duration_s, {column} AS key FROM games WHERE {column}=%s" + lock, (key,))
        game = cur.fetchone()
        if not game:
            raise ValueError("Game not found")
        cur.execute("""SELECT id, play_index, period, game_clock, description, attributes,
                              video_start_s, video_end_s, s3_key
                       FROM clips WHERE game_id=%s ORDER BY play_index""" + lock, (game["id"],))
        rows = cur.fetchall()
        if not rows:
            raise ValueError("No clips for game")
        plan = make_plan(game, digest, plays, rows)
        if reviewed is None:
            return plan
        updates = changes(plan, reviewed, game["duration_s"])
        if updates:
            cur.executemany("""UPDATE clips SET video_start_s=%s, video_end_s=%s,
                               attributes=attributes || %s, updated_at=now()
                               WHERE id=%s AND game_id=%s AND s3_key IS NULL""", updates)
            if cur.rowcount != len(updates):
                raise ValueError("Unexpected update count or pre-rendered clips")
        return dict(game=key, updated=len(updates),
                    retimed=[p["id"] for g in reviewed["groups"] if g.get("verified_at_s") is not None
                             for p in g["previous"]],
                    pending=[p["id"] for g in reviewed["groups"] if "verified_at_s" in g
                             and g["verified_at_s"] is None for p in g["previous"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", required=True)
    parser.add_argument("--source-dir", type=Path, default=Path("playbyplay/nba"))
    parser.add_argument("--apply", type=Path, metavar="REVIEWED_PLAN")
    args = parser.parse_args()
    load_dotenv()
    params = assert_persist_ready(direct_database_url(os.environ["DATABASE_URL"]))
    reviewed = json.loads(args.apply.read_text()) if args.apply else None
    if args.apply and not isinstance(reviewed, dict):
        parser.error("Expected a reviewed JSON plan")
    with psycopg.connect(**params) as conn:
        conn.read_only = reviewed is None
        conn.execute("SET LOCAL lock_timeout = '5s'")
        result = run(conn, args.game, args.source_dir, reviewed)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
