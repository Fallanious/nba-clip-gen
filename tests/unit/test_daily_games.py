from datetime import date
from unittest.mock import Mock

import daily_games


def test_discovery(monkeypatch):
    event = dict(id="1", status={"type": {"completed": True}}, competitions=[
        dict(competitors=[dict(homeAway=side, team=dict(name=name))
                          for side, name in [("home", "Suns"), ("away", "Lakers")]])])
    pending = dict(event, status={"type": {"completed": False}})
    response = Mock()
    response.json.return_value = {"events": [event, pending]}
    monkeypatch.setattr(daily_games.requests, "get", Mock(return_value=response))
    def upload(team, day):
        return dict(id=team + day, title=f"{team} at SUNS | FULL GAME HIGHLIGHTS | December {day}, 2024")
    monkeypatch.setattr(daily_games, "highlights", lambda: [
        upload("LAKERS", "25"), upload("CELTICS", "25"), upload("LAKERS", "24")])
    game, = daily_games.discover(date(2024, 12, 25))["games"]
    assert game["key"] == "202412250PHO"
    assert game["urls"] == ["https://www.youtube.com/watch?v=LAKERS25"]

    monkeypatch.setattr(daily_games, "highlights", Mock(side_effect=OSError))
    result = daily_games.discover(date(2024, 12, 25))
    assert result["warning"]
    assert result["games"][0]["search"]
    assert not result["games"][0]["urls"]
