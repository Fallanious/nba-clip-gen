"""List completed NBA games and matching official highlights as JSON."""
import argparse
import json
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from routes.videos import TEAM_CODES, parse_video_filename


def yesterday():
    return datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=1)


def highlights():
    import yt_dlp
    options = dict(extract_flat=True, playlistend=150, quiet=True,
                   socket_timeout=10, retries=1, extractor_retries=1)
    with yt_dlp.YoutubeDL(options) as client:
        return client.extract_info("https://www.youtube.com/@NBA/videos", download=False)["entries"]


def discover(day):
    response = requests.get(
        "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
        params={"dates": day.strftime("%Y%m%d"), "limit": 100}, timeout=15)
    response.raise_for_status()
    games = []
    for event in response.json()["events"]:
        if not event["status"]["type"]["completed"]:
            continue
        teams = {t["homeAway"]: t["team"]["name"].upper()
                 for t in event["competitions"][0]["competitors"]}
        away, home = teams["away"], teams["home"]
        key = day.strftime("%Y%m%d0") + TEAM_CODES.get(home, "")
        title = f"{away} at {home}"
        query = f"NBA {title} FULL GAME HIGHLIGHTS {day:%B} {day.day}, {day.year}"
        games.append(dict(id=event["id"], title=title, away=TEAM_CODES.get(away),
                          key=key, urls=[], search="https://www.youtube.com/results?" +
                          urlencode({"search_query": query})))
    warning = ""
    if games:
        try:
            for entry in highlights():
                if not entry or not entry.get("id"):
                    continue
                parsed = parse_video_filename(entry.get("title") or "")
                if not parsed:
                    continue
                for game in games:
                    if (parsed.get("bbref_id") == game["key"] and game["away"]
                            and TEAM_CODES.get(parsed["away_team"]) == game["away"]):
                        url = "https://www.youtube.com/watch?v=" + entry["id"]
                        if url not in game["urls"]:
                            game["urls"].append(url)
        except Exception:
            warning = "Could not finish checking NBA uploads. Use YouTube search or retry."
    return dict(date=day.isoformat(), games=games, warning=warning)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", nargs="?", type=date.fromisoformat, default=yesterday())
    print(json.dumps(discover(parser.parse_args().date), indent=2))
