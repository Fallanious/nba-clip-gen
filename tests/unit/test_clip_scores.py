import pytest

from persist_matcher_clips import PersistRefused, score_attributes


def test_opening_event_starts_at_zero():
    assert score_attributes([{"score": "2-0"}], 0) == {
        "pre_play_score": {"away": 0, "home": 0},
        "post_play_score": {"away": 2, "home": 0},
    }


@pytest.mark.parametrize("plays", [
    [{"nba_action_id": 1}],
    [{"score": "bad"}, {"nba_action_id": 2, "score": "2-0"}],
    [{"score": "0-0"}, {"nba_game_id": "2052600082", "score": ""}],
])
def test_invalid_source_scores_refuse_import(plays):
    with pytest.raises(PersistRefused, match="score"):
        score_attributes(plays, len(plays) - 1)
