import json
from copy import deepcopy

import psycopg
import pytest
from psycopg.types.json import Jsonb

from backfill_clip_timing import changes, run
from match_play_timestamps import load_pbp_source
from test_persist_matcher_clips import GAME, _reset, postgres_url  # noqa: F401

pytestmark = pytest.mark.postgres


def test_reviewed_split_and_repeat(postgres_url, tmp_path):
    _reset(postgres_url)
    source = tmp_path / f"{GAME}.json"
    plays = [
        dict(quarter=4, time=t, description=d, team="FIC")
        for t, d in [("2:20.0", "Turnover"), ("2:20.0", "STEAL"),
                     ("2:16.0", "Layup"), ("2:16.0", "Timeout")]
    ]
    source.write_text(json.dumps(plays))
    digest, _ = load_pbp_source(source)
    attrs = dict(pbp_sha256=digest, shared_sequence_indexes=[0, 1, 2, 3],
                 pre_play_score={"home": 97, "away": 97})
    with psycopg.connect(postgres_url) as db:
        for i, play in enumerate(plays):
            db.execute("""INSERT INTO clips (game_id, game_date, play_index, period, game_clock,
                          description, attributes, video_start_s, video_end_s)
                          VALUES (1, '2026-01-01', %s, 4, %s, %s, %s, 885, 891)""",
                       (i, "00:" + play["time"], play["description"], Jsonb(attrs)))
        plan = run(db, GAME, tmp_path)
        assert plan["excluded"] == [4]
        assert plan["groups"][1]["candidates_s"] == [894]
        assert all(u[3] != 3 for u in changes(plan, plan, None))
        review = deepcopy(plan)
        group = review["groups"][1]
        for invalid in (True, -1, 930, float("nan")):
            group["verified_at_s"] = invalid
            with pytest.raises(ValueError, match="Invalid reviewed"):
                changes(plan, review, 920)
        group["verified_at_s"] = 894
        result = run(db, GAME, tmp_path, review)
        assert result["retimed"] == [3]
        rows = db.execute("SELECT video_start_s, video_end_s, attributes FROM clips ORDER BY id").fetchall()
        assert [r[:2] for r in rows] == [(885, 891), (885, 891), (889, 895), (885, 891)]
        assert rows[0][2]["shared_sequence_indexes"] == [0, 1]
        assert rows[2][2]["shared_sequence_indexes"] == [2]
        assert rows[2][2]["pre_play_score"] == attrs["pre_play_score"]
        assert rows[3][2] == attrs
        assert not run(db, GAME, tmp_path)["groups"]
        with pytest.raises(ValueError, match="Stale"):
            run(db, GAME, tmp_path, review)
        source.write_text("[]")
        with pytest.raises(ValueError, match="Unknown source"):
            run(db, GAME, tmp_path)
