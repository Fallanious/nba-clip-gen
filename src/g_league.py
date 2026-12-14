"""Identify G League films by official game page or dated YouTube metadata."""

from datetime import date, datetime
from calendar import month_abbr, month_name
import re
import unicodedata
from urllib.parse import urlsplit

GAME_ID = re.compile(r"20[0-9]{8}")
CHANNEL_ID = "UCpGimyrbwRtrcJ-CIiRDXbA"


def validate_download_game(league_id, game_id):
    if league_id in ("00", "20") and game_id is None:
        return None
    if league_id == "20" and isinstance(game_id, str):
        if GAME_ID.fullmatch(game_id):
            return game_id
        url = urlsplit(game_id)
        if url.scheme == "https" and url.netloc == "gleague.nba.com":
            match = re.fullmatch(r"/game/(?:[a-z0-9-]+-)?(20[0-9]{8})/?", url.path)
            if match:
                return match[1]
    raise ValueError("Enter an official G League game URL or ten-digit game ID.")


def words(text):
    normalized = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in normalized if not unicodedata.combining(c))))


def title_game_date(title):
    """Read full US numeric, ISO, and English month dates from the video title."""
    dates = set()
    months = {name.casefold(): number for names in (month_abbr, month_name)
              for number, name in enumerate(names) if number}
    named = r"\b(" + "|".join(months) + r")\.?\s+(\d{1,2}),?\s+(\d{4})\b"
    try:
        for year, month, day in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", title):
            dates.add(date(int(year), int(month), int(day)))
        for month, day, year in re.findall(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", title):
            dates.add(date(int(year), int(month), int(day)))
        for month, day, year in re.findall(named, title, re.IGNORECASE):
            dates.add(date(int(year), months[month.casefold()], int(day)))
    except ValueError:
        raise ValueError("Invalid date in video title. Supply the official game page URL.") from None
    if len(dates) > 1:
        raise ValueError("Multiple dates in video title. Supply the official game page URL.")
    return next(iter(dates), None)


def film_stem(away, home, day, key):
    def team_label(name):
        return " ".join(re.sub(r"[^\w .'-]", " ", name).split())
    return f"{team_label(away)} at {team_label(home)} - {day} [{key}]"


def film_game_id(stem):
    if GAME_ID.fullmatch(stem):
        return stem
    match = re.search(r" - \d{4}-\d{2}-\d{2} \[(20[0-9]{8})\]$", stem)
    return match[1] if match else None


def match_schedule(title, reference_date, schedule, *, exact_date=False):
    title = f" {words(title)} "
    matches = {}
    for day in schedule["gameDates"]:
        for game in day["games"]:
            key = game["gameId"]
            if game["gameStatus"] != 3 or not GAME_ID.fullmatch(key):
                continue
            date = datetime.strptime(game["gameCode"][:8], "%Y%m%d").date()
            if date > reference_date or (exact_date and date != reference_date):
                continue
            teams = (game["awayTeam"], game["homeTeam"])
            names = [words(f"{team['teamCity']} {team['teamName']}") for team in teams]
            if all(f" {name} " in title for name in names):
                matches[key] = (date, teams)
    if len(matches) == 1:
        key, (day, teams) = next(iter(matches.items()))
        away, home = (f"{t['teamCity']} {t['teamName']}" for t in teams)
        return film_stem(away, home, day, key)
    options = ", ".join(f"{date}: {key}" for key, (date, _) in matches.items())
    reason = f"Possible games: {options}." if options else "No matching game found in the selected season."
    raise ValueError(f"{reason} Supply the official game page URL in the optional G League field.")


def resolve_video_stem(info, league_id):
    if league_id != "20" and info.get("channel_id") != CHANNEL_ID:
        return None
    from nba_api.stats.endpoints.scheduleleaguev2 import ScheduleLeagueV2
    from persist_matcher_clips import nba_season

    game_date = title_game_date(info["title"])
    reference_date = game_date
    if reference_date is None:
        try:
            reference_date = datetime.strptime(info.get("upload_date") or "", "%Y%m%d").date()
        except ValueError:
            raise ValueError("Missing game and upload dates. Supply the official game page URL.") from None
    schedule = ScheduleLeagueV2(league_id="20", season=nba_season(reference_date.isoformat()), timeout=25)
    return match_schedule(info["title"], reference_date, schedule.get_dict()["leagueSchedule"],
                          exact_date=game_date is not None)


def g_league_metadata(game_id):
    from nba_api.stats.endpoints.boxscoresummaryv3 import BoxScoreSummaryV3

    summary = BoxScoreSummaryV3(game_id=game_id, timeout=25)
    game_data = summary.game_summary.get_dict()
    (row,) = game_data["data"]
    game = dict(zip(game_data["headers"], row))
    lines = summary.line_score.get_dict()
    teams = {}
    for values in lines["data"]:
        team = dict(zip(lines["headers"], values))
        if team["gameId"] != game_id:
            raise ValueError("Unexpected team summary for G League game")
        teams[team["teamId"]] = team
    if game["gameId"] != game_id or len(teams) != 2:
        raise ValueError("Incomplete G League game summary")
    home = teams[game["homeTeamId"]]["teamTricode"]
    away = teams[game["awayTeamId"]]["teamTricode"]
    day, matchup = game["gameCode"].split("/")
    if matchup != away + home or away == home:
        raise ValueError("G League team codes do not match the game summary")
    return dict(
        league_id="20", source_game_id=game_id, home_code=home, away_code=away,
        game_date=datetime.strptime(day, "%Y%m%d").date().isoformat(),
        team_details={t["teamTricode"]: (t["teamCity"], t["teamName"]) for t in teams.values()},
    )
