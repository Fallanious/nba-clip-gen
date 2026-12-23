"""Persist matcher output into existing clips (local fixtures or one Neon DEV endpoint).

One clips row per original PBP event. Members of a matched compound group
intentionally share that group's video_start_s/video_end_s (shared sequence
timing, not per-event timing). Each row keeps that event's own play_index,
period, game_clock, and description.

Writes run in one transaction after matcher output is complete.
Reruns refresh matched windows and grouping metadata in place. Unmatched rows
retain their last match, so partial runs can have different grouping hashes.
Changed PBP sources and conflicting event identities abort the transaction.
Each clip is linked to clip_players in that same pass, using the clip id just
inserted. A rerun that leaves the clip row unchanged still fills missing links.
A display name that is not exactly one player on the game's two teams is skipped.
The only schema change is adding UNIQUE (game_id, play_index) when it is missing.
duration_s is generated — omit it from INSERT.

Connection targets are checked from the URI and process environment before
connect. URI query keys use a narrow allowlist (sslmode only). Neon DEV
requires explicit sslmode=require or verify-full. libpq routing/service
environment variables are refused so they cannot fill hostaddr/service.
Connect uses explicit parameters, not the raw URI. Production is never
allowlisted. The Neon DEV hostname is the sanctioned metadata host only;
pooled or other endpoints are refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any, Mapping
from urllib.parse import parse_qsl, unquote, urlparse, urlunparse

from match_play_timestamps import (
    GROUP_WINDOW_S,
    cluster_play_groups,
    extract_action_type,
    original_members,
)

BBREF_ID_RE = re.compile(r"[0-9]{9}[A-Z]{3}")
_PLAYER_NAME = (
    r"[A-Z](?:\.[A-Z])*\. (?:[^\W\d_])(?:[^\W\d_]|['’\-])+(?: Jr\.| Sr\.| II| III| IV)?"
)
_ROLE_PATTERNS = (
    ("shot", re.compile(rf"^({_PLAYER_NAME}) (?i:makes|misses)\b")),
    ("assist", re.compile(rf"(?i:\bassist by) ({_PLAYER_NAME})")),
    ("block", re.compile(rf"(?i:\bblock by) ({_PLAYER_NAME})")),
    ("steal", re.compile(rf"(?i:\bsteal by) ({_PLAYER_NAME})")),
    ("rebound", re.compile(rf"(?i:\brebound by) ({_PLAYER_NAME})")),
    ("foul", re.compile(rf"(?i:\bfoul by) ({_PLAYER_NAME})")),
    ("fouled", re.compile(rf"(?i:\bdrawn by) ({_PLAYER_NAME})")),
    ("turnover", re.compile(rf"(?i:\bturnover by) ({_PLAYER_NAME})")),
)
_NAME_SUFFIX = re.compile(r" (?:Jr\.|Sr\.|II|III|IV)$")
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
PERSIST_APP_ENVS = frozenset({"dev", "test"})
ALLOWED_URI_QUERY_KEYS = frozenset({"sslmode", "channel_binding"})
DEV_SSLMODES = frozenset({"require", "verify-full"})
# libpq uses env vars as defaults for unspecified parameters, including
# hostaddr alongside a URI host (PGHOSTADDR). Refuse routing/service vars
# before connect; do not rely on a post-connect check.
LIBPQ_ROUTING_ENV = frozenset({
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGOPTIONS",
    "PGSYSCONFDIR",
    "PGTARGETSESSIONATTRS",
    "PGLOADBALANCEHOSTS",
    "PGREQUIRESSL",
    "PGSSLMODE",
})
# Sanctioned Neon METADATA-only lookup, 2026-11-08. Not a DSN. No pooled host.
DEV_ENDPOINT_ID = "ep-rapid-smoke-b4t1v549"
DEV_ENDPOINT_HOST = "ep-rapid-smoke-b4t1v549.c-6.us-east-2.aws.neon.tech"
DEV_REGION_ID = "aws-us-east-2"
DEV_PROJECT_ID = "morning-mud-60538825"
DEV_BRANCH_ID = "br-odd-smoke-b465tvf8"
DEV_DATABASE = "neondb"
VIDEO_SCALE = Decimal("0.001")
ATTR_INDEXES = "shared_sequence_indexes"
ATTR_PBP = "pbp_sha256"
ATTR_GROUPING = "grouping_sha256"
ATTR_TIMING = "timing"
TIMING_SHARED = "shared_sequence"


class PersistRefused(ValueError):
    pass


def quantize_video_s(value: Any, *, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PersistRefused(f"persist refused: {field} is not a video second")
    if isinstance(value, str):
        raise PersistRefused(f"persist refused: {field} is not a video second")
    try:
        quantized = Decimal(str(value)).quantize(VIDEO_SCALE, rounding=ROUND_HALF_EVEN)
    except Exception as exc:
        raise PersistRefused(f"persist refused: {field} is not a video second") from exc
    if not quantized.is_finite() or quantized < 0 or quantized >= Decimal("1000000"):
        raise PersistRefused(f"persist refused: {field} is out of clips.numeric(9,3) range")
    return quantized


def game_clock_interval(time_str: Any) -> timedelta:
    if not isinstance(time_str, str) or not time_str.strip():
        raise PersistRefused("persist refused: original game clock is missing")
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise PersistRefused("persist refused: original game clock is not MM:SS")
    try:
        minutes = int(parts[0])
        seconds = float(parts[1])
    except ValueError as exc:
        raise PersistRefused("persist refused: original game clock is not MM:SS") from exc
    if minutes < 0 or seconds < 0:
        raise PersistRefused("persist refused: original game clock is negative")
    return timedelta(minutes=minutes, seconds=seconds)


def period_value(quarter: Any) -> int:
    if type(quarter) is not int or quarter < 1 or quarter > 10:
        raise PersistRefused("persist refused: period must be an int 1-10")
    return quarter


def canonical_group_indexes(original_plays: Any) -> tuple[tuple[int, ...], ...]:
    """Full-PBP grouping membership. Independent of which groups were selected.

    Uses the same cluster_play_groups partition as matcher condense_plays.
    Only the index partition is used as group identity.
    """
    if not isinstance(original_plays, list):
        raise PersistRefused("persist refused: frozen PBP source must be a list")
    if not original_plays:
        return ()
    for play in original_plays:
        if not isinstance(play, Mapping):
            raise PersistRefused("persist refused: frozen PBP source is not indexed events")
        if type(play.get("play_index")) is not int:
            raise PersistRefused("persist refused: frozen PBP indexes are not 0..n-1")
    try:
        groups = cluster_play_groups(original_plays, time_window=GROUP_WINDOW_S)
    except (KeyError, TypeError) as exc:
        raise PersistRefused("persist refused: frozen PBP source is not indexed events") from exc
    return tuple(tuple(item["play_index"] for item in group) for group in groups)


def grouping_sha256(membership: tuple[tuple[int, ...], ...]) -> str:
    payload = json.dumps([list(group) for group in membership], separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def assert_persist_app_env() -> str:
    """Persist is allowed only when APP_ENV is exactly dev or test."""
    app_env = os.environ.get("APP_ENV")
    if app_env not in PERSIST_APP_ENVS:
        raise PersistRefused("persist refused: APP_ENV must be exactly dev or test")
    return app_env


def _database_name(path: str) -> str:
    name = (path or "").lstrip("/")
    if not name:
        return ""
    name = name.rstrip("/")
    if not name or "/" in name:
        return ""
    return name


def _uri_query(query: str) -> dict[str, str]:
    pairs = [(key.lower(), value) for key, value in parse_qsl(query or "", keep_blank_values=True)]
    keys = [key for key, _value in pairs]
    if len(keys) != len(set(keys)):
        raise PersistRefused("persist refused: database URI query has duplicate keys")
    disallowed = [key for key in keys if key not in ALLOWED_URI_QUERY_KEYS]
    if disallowed:
        raise PersistRefused("persist refused: database URI query is not allowlisted")
    return dict(pairs)


def assert_libpq_routing_env() -> None:
    """Refuse libpq env vars that can route or service-select before connect."""
    if any(name in os.environ for name in LIBPQ_ROUTING_ENV):
        raise PersistRefused("persist refused: libpq routing environment overrides the target")


def persist_connect_params(database_url: str) -> tuple[str, dict[str, Any]]:
    """Parse DATABASE_URL into explicit connect kwargs. Does not log userinfo."""
    if not database_url or not database_url.strip():
        raise PersistRefused("persist refused: missing DATABASE_URL")
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise PersistRefused("persist refused: DATABASE_URL must be postgres")
    netloc = parsed.netloc or ""
    if "," in netloc:
        raise PersistRefused("persist refused: database target is not allowlisted")
    query = _uri_query(parsed.query)
    sslmode = query.get("sslmode")
    channel_binding = query.get("channel_binding")
    try:
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError as exc:
        raise PersistRefused("persist refused: database target is not allowlisted") from exc
    if not host:
        raise PersistRefused("persist refused: database target is not allowlisted")
    if "," in host:
        raise PersistRefused("persist refused: database target is not allowlisted")
    dbname = _database_name(parsed.path)
    if not dbname:
        raise PersistRefused("persist refused: database target is not allowlisted")
    user = unquote(parsed.username) if parsed.username else ""
    if not user:
        raise PersistRefused("persist refused: database target is not allowlisted")
    password = unquote(parsed.password) if parsed.password is not None else ""
    params: dict[str, Any] = {
        "host": host,
        "port": port if port is not None else 5432,
        "dbname": dbname,
        "user": user,
        "password": password,
    }

    if channel_binding is not None:
        if channel_binding not in {"disable", "prefer", "require"}:
            raise PersistRefused("persist refused: channel_binding is not allowlisted")
        params["channel_binding"] = channel_binding

    if host in LOCAL_HOSTS:
        if sslmode is not None:
            params["sslmode"] = sslmode
        return "local", params

    if (
        host == DEV_ENDPOINT_HOST
        and host.startswith(DEV_ENDPOINT_ID + ".")
        and ".us-east-2.aws.neon.tech" in host
        and dbname == DEV_DATABASE
        and params["port"] == 5432
    ):
        if sslmode not in DEV_SSLMODES:
            raise PersistRefused(
                "persist refused: Neon DEV requires sslmode=require or verify-full"
            )
        params["sslmode"] = sslmode
        return "dev", params

    raise PersistRefused("persist refused: database target is not allowlisted")


def nba_season(game_date: str) -> str:
    """NBA season label. October through June belongs to the season that started that fall."""
    year_s, month_s, _day_s = game_date.split("-")
    year = int(year_s)
    month = int(month_s)
    start = year if month >= 10 else year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def game_identity(league_id, bbref_id, source_game_id):
    if league_id == "00" and not source_game_id and BBREF_ID_RE.fullmatch(bbref_id or ""):
        return "bbref_id", bbref_id
    if league_id == "20" and not bbref_id and re.fullmatch(r"20[0-9]{8}", source_game_id or ""):
        return "source_game_id", source_game_id
    raise PersistRefused("persist refused: expected an NBA Basketball-Reference id or official G League game ID")


def save_uploaded_game(
    *,
    database_url: str,
    bbref_id: str | None = None,
    league_id: str = "00",
    source_game_id: str | None = None,
    team_details: Mapping[str, tuple[str, str]] | None = None,
    game_date: str,
    home_code: str,
    away_code: str,
    s3_key: str,
    duration_s: Any = None,
    video_codec: str | None = None,
    audio_codec: str | None = None,
) -> int:
    """Insert the game row for an uploaded film. A repeat upload updates the S3 key."""
    conn_params = assert_persist_ready(database_url)
    column, key = game_identity(league_id, bbref_id, source_game_id)
    conflict = "bbref_id" if column == "bbref_id" else "league_id, source_game_id"
    if home_code == away_code:
        raise PersistRefused("persist refused: home and away team are the same")
    duration = None if duration_s is None else quantize_video_s(duration_s, field="duration_s")
    import psycopg

    with psycopg.connect(**conn_params) as conn:
        conn.autocommit = True
        with conn.transaction():
            if league_id == "20" and team_details:
                for abbr in sorted((home_code, away_code)):
                    city, name = team_details[abbr]
                    conn.execute(
                        "INSERT INTO teams (league_id, abbr, city, name) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (league_id, abbr) DO NOTHING", (league_id, abbr, city, name)
                    )
            home = conn.execute("SELECT id FROM teams WHERE league_id = %s AND abbr = %s", (league_id, home_code)).fetchone()
            away = conn.execute("SELECT id FROM teams WHERE league_id = %s AND abbr = %s", (league_id, away_code)).fetchone()
            if home is None or away is None:
                raise PersistRefused("persist refused: team is not in the teams table")
            row = conn.execute(
                f"""
                INSERT INTO games (
                  league_id, {column}, season, game_date, home_team_id, away_team_id, s3_key, duration_s, video_codec, audio_codec
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT ({conflict}) DO UPDATE
                  SET s3_key = EXCLUDED.s3_key,
                      duration_s = EXCLUDED.duration_s,
                      video_codec = EXCLUDED.video_codec,
                      audio_codec = EXCLUDED.audio_codec
                RETURNING id
                """,
                (
                    league_id,
                    key,
                    nba_season(game_date),
                    game_date,
                    home[0],
                    away[0],
                    s3_key,
                    duration,
                    video_codec,
                    audio_codec,
                ),
            ).fetchone()
    return int(row[0])


def direct_database_url(database_url: str) -> str:
    """Use the direct Neon host. The pooled host is not a persist target."""
    if not database_url:
        return database_url
    parsed = urlparse(database_url)
    host = (parsed.hostname or "").lower()
    if not host.endswith(".neon.tech") or "-pooler." not in host:
        return database_url
    direct_host = host.replace("-pooler.", ".", 1)
    userinfo, _, _old_host = parsed.netloc.rpartition("@")
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{userinfo}@{direct_host}{port}" if userinfo else f"{direct_host}{port}"
    return urlunparse(parsed._replace(netloc=netloc))


def assert_persist_database_url(database_url: str) -> str:
    """Allow isolated local fixtures or the single verified Neon DEV endpoint."""
    kind, _params = persist_connect_params(database_url)
    return kind


def assert_persist_ready(database_url: str) -> dict[str, Any]:
    """App env, libpq routing env, and URI allowlist. Call before connect."""
    assert_persist_app_env()
    assert_libpq_routing_env()
    _kind, params = persist_connect_params(database_url)
    return params


def expand_matched_groups(matched_plays: Any) -> list[dict[str, Any]]:
    """Turn matched groups into one persist row per original member."""
    if not isinstance(matched_plays, list):
        raise PersistRefused("persist refused: matcher output must be a list")
    expanded: list[dict[str, Any]] = []
    seen: set[int] = set()
    for group in matched_plays:
        if not isinstance(group, Mapping):
            raise PersistRefused("persist refused: matcher row must be an object")
        members = original_members(group)
        if not members:
            raise PersistRefused("persist refused: matched group has no original members")
        start = quantize_video_s(group.get("video_start"), field="video_start")
        end = quantize_video_s(group.get("video_end"), field="video_end")
        if end <= start:
            raise PersistRefused("persist refused: shared sequence window is not ordered")
        indexes = [item["play_index"] for item in members]
        listed = group.get("original_play_indexes", indexes)
        if listed != indexes:
            raise PersistRefused("persist refused: original_play_indexes does not match members")
        for item in members:
            index = item["play_index"]
            if index in seen:
                raise PersistRefused("persist refused: duplicate original play_index mapping")
            seen.add(index)
            expanded.append(
                {
                    "play_index": index,
                    "period": period_value(item["quarter"]),
                    "game_clock": game_clock_interval(item["time"]),
                    "description": item["description"],
                    "action_type": extract_action_type(item["description"]),
                    "video_start_s": start,
                    "video_end_s": end,
                    "shared_sequence_indexes": indexes,
                }
            )
    return expanded


def _parse_stored_attributes(attrs: Any) -> Mapping[str, Any] | None:
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except json.JSONDecodeError:
            return None
    if not isinstance(attrs, Mapping):
        return None
    return attrs


def game_source_conflict(existing_attributes: list[Any], pbp_hash: str) -> bool:
    """True when any stored clip is missing pbp_sha256 or disagrees with this source."""
    for attrs in existing_attributes:
        parsed = _parse_stored_attributes(attrs)
        if parsed is None or parsed.get(ATTR_PBP) != pbp_hash:
            return True
    return False


def assert_rows_match_frozen_source(
    rows: list[Mapping[str, Any]],
    original_plays: Any,
    pbp_hash: str,
) -> None:
    if not isinstance(pbp_hash, str) or not SHA256_HEX_RE.fullmatch(pbp_hash):
        raise PersistRefused("persist refused: pbp hash is not a sha256 hex digest")
    if not isinstance(original_plays, list):
        raise PersistRefused("persist refused: frozen PBP source must be a list")
    source_by_index: dict[int, Mapping[str, Any]] = {}
    for index, play in enumerate(original_plays):
        if not isinstance(play, Mapping):
            raise PersistRefused("persist refused: frozen PBP source is not indexed events")
        if play.get("play_index") != index:
            raise PersistRefused("persist refused: frozen PBP indexes are not 0..n-1")
        source_by_index[index] = play
    for row in rows:
        source = source_by_index.get(row["play_index"])
        if source is None:
            raise PersistRefused("persist refused: matched play_index is not in frozen PBP source")
        if period_value(source.get("quarter")) != row["period"]:
            raise PersistRefused("persist refused: matched event does not match frozen PBP source")
        if game_clock_interval(source.get("time")) != row["game_clock"]:
            raise PersistRefused("persist refused: matched event does not match frozen PBP source")
        if source.get("description") != row["description"]:
            raise PersistRefused("persist refused: matched event does not match frozen PBP source")


def _ensure_game_play_unique(conn) -> None:
    """One clip per game and play. Add the key when the table does not have it."""
    found = conn.execute(
        """
        SELECT pg_get_constraintdef(con.oid)
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = 'public'
          AND rel.relname = 'clips'
          AND con.contype = 'u'
        """
    ).fetchall()
    for (definition,) in found:
        if "".join(definition.split()) == "UNIQUE(game_id,play_index)":
            return
    try:
        conn.execute(
            """
            ALTER TABLE clips
            ADD CONSTRAINT clips_game_id_play_index_key UNIQUE (game_id, play_index)
            """
        )
    except Exception as exc:
        raise PersistRefused(
            "persist refused: clips needs a unique key on game_id and play_index"
        ) from exc


def name_key(value: str) -> str:
    """Fold case and accents for matching, retaining punctuation and spacing."""
    return "".join(c for c in unicodedata.normalize("NFD", value.casefold())
                   if not unicodedata.combining(c))


def clip_player_roles(description: str) -> list[tuple[str, str]]:
    """Names and roles named by one play-by-play sentence.

    A free throw is a shot. "Team" is not a player name, so a team rebound
    returns nothing. One sentence can name two people.
    """
    if not isinstance(description, str) or not description:
        return []
    description = unicodedata.normalize("NFC", description)
    found: list[tuple[int, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for role, pattern in _ROLE_PATTERNS:
        for match in pattern.finditer(description):
            item = (match.group(1), role)
            if item in seen:
                continue
            seen.add(item)
            found.append((match.start(1), item[0], role))
    found.sort()
    return [(name, role) for _start, name, role in found]


def player_initial_and_last(display: str) -> tuple[str, str] | None:
    """'P.J. Washington' -> ('P', 'Washington'). 'T. Hardaway Jr.' -> ('T', 'Hardaway')."""
    trimmed = _NAME_SUFFIX.sub("", display.strip())
    first, sep, last = trimmed.rpartition(" ")
    if not sep or not last or not first.endswith("."):
        return None
    initial = first[0]
    if not initial.isascii() or not initial.isupper():
        return None
    return initial, last


def _resolve_roster_player(conn, cache: dict[str, int | None], display: str, team_ids: tuple[Any, Any]):
    """One player on the game's two teams. Zero or several matches resolve to None."""
    if display in cache:
        return cache[display]
    parsed = player_initial_and_last(display)
    if parsed is None:
        cache[display] = None
        return None
    initial, last = parsed
    surname = name_key(last)
    candidates = conn.execute(
        "SELECT id, last_name FROM players WHERE left(first_name, 1) = %s "
        "AND (team_id IN (%s, %s) OR g_league_team_id IN (%s, %s))", (initial, *team_ids, *team_ids)
    )
    matches = [player_id for player_id, last_name in candidates if name_key(last_name) == surname]
    cache[display] = matches[0] if len(matches) == 1 else None
    return cache[display]


def score_attributes(plays, index):
    """Scores are away-home after each event, including unmatched events."""
    event = plays[index]
    if "score" not in event and "nba_action_id" not in event and "nba_game_id" not in event:
        # Older non-NBA feeds can lack score data entirely.
        return {}

    def score_at(i):
        raw = "0-0" if i < 0 else plays[i].get("score")
        match = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", str(raw))
        if not match:
            raise PersistRefused(f"persist refused: missing or invalid score at play {i}")
        return {"away": int(match[1]), "home": int(match[2])}

    return {"pre_play_score": score_at(index - 1), "post_play_score": score_at(index)}


def source_player_roles(event, plays):
    if "nba_action_id" not in event:
        return clip_player_roles(event["description"])
    role = {"Made Shot": "shot", "Missed Shot": "shot", "Free Throw": "shot", "Foul": "foul",
            "Turnover": "turnover", "Rebound": "rebound"}.get(event["action_type"])
    text = event["description"]
    if not role and event["action_type"] == "":
        role = "block" if " BLOCK " in text else "steal" if " STEAL " in text else None
    roles = [(event["player"], role)] if role and event["player"] else []
    assist = re.search(r"\(([^()]+) \d+ AST\)", text)
    if assist:
        names = {p["player"] for p in plays if p["team"] == event["team"]
                 and name_key(p["player"].partition(". ")[2]) == name_key(assist[1])}
        if len(names) == 1:
            roles.append((names.pop(), "assist"))
    return roles


def _link_clip_players(conn, cache, clip_id, roles, game_date, team_ids, report) -> None:
    """Write this clip's players before the next play is processed."""
    for display, role in roles:
        player_id = _resolve_roster_player(conn, cache, display, team_ids)
        if player_id is None:
            report["players_skipped"] += 1
            continue
        cur = conn.execute(
            """
            INSERT INTO clip_players (clip_id, player_id, role, game_date)
            VALUES (%s, %s, %s::clip_role, %s)
            ON CONFLICT (player_id, clip_id, role) DO NOTHING
            """,
            (clip_id, player_id, role, game_date),
        )
        report["players_linked"] += cur.rowcount


def persist_matched_output(
    matched_plays: Any,
    *,
    database_url: str,
    game_bbref_id: str | None = None,
    league_id: str = "00",
    source_game_id: str | None = None,
    pbp_hash: str,
    original_plays: Any,
) -> dict[str, int]:
    """Insert or refresh matched original events. One transaction. Guard before connect."""
    conn_params = assert_persist_ready(database_url)
    column, key = game_identity(league_id, game_bbref_id, source_game_id)
    if league_id == "20" and any(play.get("nba_game_id") != key for play in original_plays):
        raise PersistRefused("persist refused: play-by-play game ID does not match the G League game")
    rows = expand_matched_groups(matched_plays)
    assert_rows_match_frozen_source(rows, original_plays, pbp_hash)
    canonical = canonical_group_indexes(original_plays)
    grouping_hash = grouping_sha256(canonical)
    canonical_set = set(canonical)
    for row in rows:
        if tuple(row["shared_sequence_indexes"]) not in canonical_set:
            raise PersistRefused(
                "persist refused: matched group is not in the canonical full-PBP grouping"
            )
    report = {"inserted": 0, "updated": 0, "noop": 0, "players_linked": 0, "players_skipped": 0}

    import psycopg
    from psycopg.errors import UniqueViolation
    from psycopg.types.json import Jsonb

    with psycopg.connect(**conn_params) as conn:
        conn.autocommit = True
        try:
            with conn.transaction():
                game = conn.execute(
                    f"""
                    SELECT id, game_date, home_team_id, away_team_id
                    FROM games
                    WHERE league_id = %s AND {column} = %s
                    FOR UPDATE
                    """,
                    (league_id, key),
                ).fetchone()
                if game is None:
                    raise PersistRefused("persist refused: parent game is missing")
                game_id, game_date, home_team_id, away_team_id = game
                roster_cache: dict[str, int | None] = {}
                _ensure_game_play_unique(conn)

                existing_rows = conn.execute(
                    """
                    SELECT play_index, period, description, game_clock,
                           video_start_s, video_end_s, attributes, id
                    FROM clips
                    WHERE game_id = %s
                    FOR UPDATE
                    """,
                    (game_id,),
                ).fetchall()
                occupied: dict[int, dict[str, Any]] = {}
                existing_attrs: list[Any] = []
                for rec in existing_rows:
                    occupied[int(rec[0])] = {
                        "period": rec[1],
                        "description": rec[2],
                        "game_clock": rec[3],
                        "video_start_s": rec[4],
                        "video_end_s": rec[5],
                        "attributes": rec[6],
                        "id": rec[7],
                    }
                    if rec[0] >= 0 or (rec[6] or {}).get("nba_unmatched_for") != pbp_hash:
                        existing_attrs.append(rec[6])
                if game_source_conflict(existing_attrs, pbp_hash):
                    raise PersistRefused(
                        "persist refused: saved PBP does not match clips already stored for this game"
                    )

                for row in rows:
                    source = original_plays[row["play_index"]]
                    nba_identity = {k: source[k] for k in ("nba_action_id", "nba_game_id") if k in source}
                    metadata = {
                        **nba_identity,
                        **score_attributes(original_plays, row["play_index"]),
                        ATTR_INDEXES: row["shared_sequence_indexes"],
                        ATTR_PBP: pbp_hash,
                        ATTR_GROUPING: grouping_hash,
                        ATTR_TIMING: TIMING_SHARED,
                    }
                    existing = occupied.get(row["play_index"])
                    if existing is None:
                        inserted = conn.execute(
                            """
                            INSERT INTO clips (
                              game_id, game_date, play_index, period, game_clock,
                              description, action_type, attributes,
                              video_start_s, video_end_s
                            ) VALUES (
                              %s, %s, %s, %s, %s,
                              %s, %s, %s,
                              %s, %s
                            )
                            RETURNING id
                            """,
                            (
                                game_id,
                                game_date,
                                row["play_index"],
                                row["period"],
                                row["game_clock"],
                                row["description"],
                                row["action_type"],
                                Jsonb(metadata),
                                row["video_start_s"],
                                row["video_end_s"],
                            ),
                        ).fetchone()
                        report["inserted"] += 1
                        clip_id = inserted[0]
                    else:
                        attrs = existing["attributes"]
                        if any(existing[k] != row[k] for k in ("period", "game_clock", "description")) or any(
                            k in attrs and attrs[k] != v for k, v in nba_identity.items()
                        ):
                            raise PersistRefused(
                                "persist refused: occupied play_index does not match this event"
                            )
                        clip_id = existing["id"]
                        # Keep the ID, player links and unrelated attributes (including
                        # migration history). Only refresh events found by this scan.
                        changed = (
                            existing["video_start_s"] != row["video_start_s"]
                            or existing["video_end_s"] != row["video_end_s"]
                            or any(attrs.get(k) != v for k, v in metadata.items())
                        )
                        if changed:
                            conn.execute(
                                """
                                UPDATE clips
                                SET video_start_s = %s, video_end_s = %s,
                                    attributes = attributes || %s, updated_at = now()
                                WHERE id = %s AND game_id = %s
                                """,
                                (row["video_start_s"], row["video_end_s"], Jsonb(metadata),
                                 clip_id, game_id),
                            )
                            report["updated"] += 1
                        else:
                            report["noop"] += 1
                    _link_clip_players(
                        conn,
                        roster_cache,
                        clip_id,
                        source_player_roles(source, original_plays),
                        game_date,
                        (home_team_id, away_team_id),
                        report,
                    )
        except UniqueViolation as exc:
            raise PersistRefused("persist refused: concurrent write conflict") from exc
    return report
