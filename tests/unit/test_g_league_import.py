from unittest.mock import Mock

import pytest

from g_league import validate_download_game
from routes.videos import parse_video_filename
from scrape_playbyplay import fetch_game
from services.storage import s3_key_for_game


def test_official_id_connects_film_and_pbp(tmp_path, monkeypatch):
    key = "2052600082"
    validate_download_game("20", key)
    for league, invalid in [("00", key), ("20", "0022600082")]:
        with pytest.raises(ValueError):
            validate_download_game(league, invalid)
    film = key + ".mp4"
    parsed = parse_video_filename(film)
    assert parsed["league_id"] == "20" and parsed["source_game_id"] == key
    assert s3_key_for_game(key, film) == "games/" + film
    pbp = Mock()
    pbp.return_value.get_dict.return_value = {"game": {"gameId": key, "actions": [{
        "actionId": 1, "scoreAway": "", "scoreHome": "", "clock": "PT12M00.00S",
        "period": 1, "teamTricode": "", "description": "Start", "actionType": "period",
        "playerNameI": "", "personId": 0,
    }]}}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("scrape_playbyplay.PlayByPlayV3", pbp)
    fetch_game(key, "json")
    pbp.assert_called_once_with(game_id=key, timeout=25)
    assert (tmp_path / "playbyplay" / parsed["expected_pbp"]).is_file()


def test_official_game_page_and_rematches():
    from datetime import date
    from g_league import match_schedule

    key = "2052600082"
    page = "https://gleague.nba.com/game/wes-vs-rap-" + key
    assert validate_download_game("20", page + "?view=box-score") == key
    with pytest.raises(ValueError):
        validate_download_game("20", page.replace("gleague.nba.com", "example.com"))
    game = dict(gameId=key, gameStatus=3, gameCode="20261120/WESRAP",
                homeTeam=dict(teamCity="Raptors", teamName="905"),
                awayTeam=dict(teamCity="Westchester", teamName="Knicks"))
    rematch = dict(game, gameId="2052600099", gameCode="20261122/WESRAP")
    schedule = {"gameDates": [{"games": [game, rematch]}]}
    title = "Westchester Knicks vs. Raptors 905 - Game Highlights"
    assert match_schedule(title, date(2026, 11, 21), schedule) == f"Westchester Knicks at Raptors 905 - 2026-11-20 [{key}]"
    with pytest.raises(ValueError, match="Possible games"):
        match_schedule(title, date(2026, 11, 22), schedule)


@pytest.mark.parametrize("suffix", ["Dec. 12/11/2026, 2026", "Dec. 11, 2026", "2026-12-11"])
def test_delayed_upload_matches_title_date_even_in_another_season(monkeypatch, suffix):
    from g_league import resolve_video_stem
    from nba_api.stats.endpoints import scheduleleaguev2

    game = dict(gameId="2052600123", gameStatus=3, gameCode="20261211/LINRAP",
                awayTeam=dict(teamCity="Long Island", teamName="Nets"),
                homeTeam=dict(teamCity="Raptors", teamName="905"))
    rematch = dict(game, gameId="2052600124", gameCode="20261213/LINRAP")
    endpoint = Mock()
    endpoint.return_value.get_dict.return_value = {"leagueSchedule": {"gameDates": [{"games": [game, rematch]}]}}
    monkeypatch.setattr(scheduleleaguev2, "ScheduleLeagueV2", endpoint)
    info = {"title": f"Long Island Nets vs. Raptors 905 - Game Highlights ({suffix})", "upload_date": "20271101"}
    assert resolve_video_stem(info, "20") == "Long Island Nets at Raptors 905 - 2026-12-11 [2052600123]"
    endpoint.assert_called_once_with(league_id="20", season="2026-27", timeout=25)
    info["title"] = "Long Island Nets vs. Raptors 905 (Dec. 12, 2026)"
    with pytest.raises(ValueError, match="No matching game"):
        resolve_video_stem(info, "20")

def test_named_download_is_uploadable_and_preserves_old_timestamp_links(tmp_path, monkeypatch):
    from routes import timestamps
    from routes.videos import game_output_name

    name = "Long Island Nets at Raptors 905 - 2026-12-11 [2052600184].mp4"
    _, parsed = game_output_name(name, ".mp4")
    assert parsed["source_game_id"] == "2052600184"
    assert parsed["expected_pbp"] == "nba/2052600184.json"
    film = tmp_path / "film"
    film.mkdir()
    (film / name).touch()
    monkeypatch.setattr(timestamps, "BASE_DIR", str(tmp_path))
    assert timestamps.infer_video_from_timestamps("2052600184_timestamps_20261213_164734.json") == "film/" + name
