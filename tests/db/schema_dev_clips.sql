-- Isolated test schema. CREATE matches the 2026-11-08 DEV catalog snapshot,
-- plus video_codec and audio_codec. The ALTER below is the G League identity
-- change and is applied to the DEV catalog.

CREATE TYPE clip_role AS ENUM (
  'shot', 'assist', 'block', 'steal', 'rebound', 'foul', 'fouled', 'turnover'
);
CREATE TYPE clip_status AS ENUM ('pending', 'rendered', 'uploaded', 'failed');

CREATE TABLE teams (
  id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  abbr varchar(3) UNIQUE NOT NULL CHECK (abbr ~ '^[A-Z]{3}$'),
  city text NOT NULL,
  name text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE players (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  bbref_id text UNIQUE NOT NULL,
  full_name text NOT NULL,
  first_name text NOT NULL,
  last_name text NOT NULL,
  team_id smallint REFERENCES teams(id)
);

CREATE TABLE games (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  bbref_id text UNIQUE NOT NULL,
  season text NOT NULL,
  game_date date NOT NULL,
  home_team_id smallint NOT NULL REFERENCES teams(id),
  away_team_id smallint NOT NULL REFERENCES teams(id),
  s3_key text,
  video_codec text,
  audio_codec text,
  duration_s numeric(9,3),
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (home_team_id <> away_team_id)
);

CREATE TABLE clips (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  game_id bigint NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  team_id smallint REFERENCES teams(id),
  game_date date NOT NULL,
  play_index integer NOT NULL,
  period smallint NOT NULL CHECK (period >= 1 AND period <= 10),
  game_clock interval,
  description text NOT NULL,
  action_type text,
  shot_subtype text,
  outcome text,
  attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
  s3_key text UNIQUE,
  video_start_s numeric(9,3) NOT NULL,
  video_end_s numeric(9,3) NOT NULL,
  duration_s numeric(9,3) GENERATED ALWAYS AS (video_end_s - video_start_s) STORED,
  status clip_status NOT NULL DEFAULT 'pending'::clip_status,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (game_id, play_index),
  CHECK (video_end_s > video_start_s),
  CHECK (video_start_s >= 0::numeric)
);

CREATE TABLE clip_players (
  clip_id bigint NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  player_id bigint NOT NULL REFERENCES players(id) ON DELETE CASCADE,
  role clip_role NOT NULL,
  game_date date NOT NULL,
  PRIMARY KEY (player_id, clip_id, role)
);

BEGIN;

ALTER TABLE teams
    ADD COLUMN league_id text NOT NULL DEFAULT '00' CHECK (league_id IN ('00', '20')),
    DROP CONSTRAINT teams_abbr_key,
    ADD UNIQUE (league_id, abbr),
    ADD UNIQUE (league_id, id);

ALTER TABLE games
    ADD COLUMN league_id text NOT NULL DEFAULT '00' CHECK (league_id IN ('00', '20')),
    ADD COLUMN source_game_id text,
    ALTER COLUMN bbref_id DROP NOT NULL,
    ADD UNIQUE (league_id, source_game_id),
    ADD CHECK ((league_id = '00' AND bbref_id IS NOT NULL AND source_game_id IS NULL)
            OR (league_id = '20' AND source_game_id IS NOT NULL
                AND source_game_id ~ '^20[0-9]{8}$' AND bbref_id IS NULL)),
    ADD FOREIGN KEY (league_id, home_team_id) REFERENCES teams (league_id, id),
    ADD FOREIGN KEY (league_id, away_team_id) REFERENCES teams (league_id, id);

COMMIT;
BEGIN;
ALTER TABLE players
    ADD COLUMN nba_person_id bigint UNIQUE,
    ADD COLUMN g_league_team_id smallint REFERENCES teams(id) ON DELETE SET NULL,
    ALTER COLUMN bbref_id DROP NOT NULL,
    ADD CHECK (bbref_id IS NOT NULL OR nba_person_id IS NOT NULL);
COMMIT;
