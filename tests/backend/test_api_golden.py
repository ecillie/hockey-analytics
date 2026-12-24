"""Golden HTTP responses of the read-only API over seeded PostgreSQL.

Each case is one request against the real application. The status code and the
response bytes must equal the committed recording; only player ages, which come
from the database's CURRENT_DATE, are checked against the birth date and then
replaced with a placeholder.

A normal run only compares. To rewrite the recordings from the current code,
which skips the comparisons, pass ``--record-golden`` and review the diff.

The recordings assume the PostgreSQL image CI uses (name ordering follows its
collation).
"""

import json
import re
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from pathlib import Path
from typing import get_args
from urllib.parse import quote, urlsplit

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, MetaData, Table, select, text
from sqlalchemy.orm import Session

from app.api.domain import PlayerSort
from app.api.service import TradeValueService
from app.api.tests.fixtures import SEED_SQL
from app.main import create_app
from app.queries.repository import SqlApiRepository
from app.routes.dependencies import get_service

pytestmark = pytest.mark.integration

RECORDINGS_PATH = Path(__file__).parent / "fixtures" / "golden" / "api_responses.json"
PINNED_DATE = date(2026, 6, 30)
AGE_PLACEHOLDER = b'"<age>"'
AGE_FIELD = re.compile(
    rb'"birthDate":(?P<birth>null|"\d{4}-\d{2}-\d{2}"),"age":(?P<age>null|\d+)(?=[,}])'
)

# Rows added on top of SEED_SQL so that every query branch has an observable
# effect. Insertion order is deliberately different from the expected result
# order, so a query that loses an ORDER BY term returns different bytes.
EXTRA_SQL = r"""
DELETE FROM seasons WHERE start_year NOT BETWEEN 2005 AND 2026;
-- Moves 2005 to the end of the table, so an unordered season query shows.
UPDATE seasons SET label = label WHERE start_year = 2005;

INSERT INTO teams (id, nhl_team_id, abbreviation, name, city, active) VALUES
    (107, 7, 'GA2', 'Gammas', 'Gamma Port', TRUE),
    (104, 4, 'GA1', 'Gammas', 'Gamma City', TRUE),
    (105, NULL, 'NOM', 'Nomads', NULL, TRUE),
    (106, 6, 'AAR', 'Aardvarks', 'Zed City', TRUE),
    (109, 9, 'ANT', 'Ancients', 'Gamma Cove', FALSE);

INSERT INTO players (id, first_name, last_name, birth_date, primary_position, shoots_catches, nationality, active, roster_status) VALUES
    (1102, 'Twin', 'Skater', '2000-12-31', 'C', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1101, 'Twin', 'Skater', '2000-12-31', 'C', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1103, 'Nineteen', 'Games', '2002-01-01', 'LW', 'R', 'USA', TRUE, 'ACTIVE'),
    (1104, 'Deep', 'Defender', '1995-12-31', 'D', 'R', 'SWE', TRUE, 'ACTIVE'),
    (1105, 'Pair', 'Defender', '1994-07-15', 'D', 'L', 'USA', TRUE, 'LTIR'),
    (1106, 'Top', 'Defender', '1993-08-20', 'D', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1107, 'Open', 'Position', '2001-09-09', NULL, NULL, NULL, TRUE, 'UNKNOWN'),
    (1108, 'Backup', 'Tender', '1999-03-03', 'G', 'L', 'FIN', TRUE, 'ACTIVE'),
    (1109, 'Zero', 'Ice', '2003-10-10', 'RW', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1110, 'Double', 'Deal', '1992-02-02', 'C', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1111, 'Free', 'Agent', '1990-11-11', 'RW', 'R', 'USA', TRUE, 'UNKNOWN'),
    (1112, 'Stint', 'Only', NULL, 'F', NULL, NULL, TRUE, 'ACTIVE'),
    (1113, 'Cap', 'Only', '1991-04-04', 'D', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1114, 'Future', 'Extension', '1996-01-15', 'LW', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1115, 'Expired', 'Later', '1988-01-15', 'C', 'L', 'CAN', FALSE, 'UNKNOWN'),
    (1116, 'Signed', 'Unknown', '1987-01-15', 'C', 'R', 'CAN', FALSE, 'UNKNOWN'),
    (1117, 'Same', 'Terms', '1986-01-15', 'RW', 'R', 'CAN', FALSE, 'UNKNOWN'),
    (1118, 'Blank', 'Contract', '1985-01-15', 'D', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1120, 'Open', 'First', '1998-12-31', 'C', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1121, 'Late', 'Leaver', '1998-01-01', 'LW', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1122, 'Late', 'Joiner', '1997-01-01', 'RW', 'R', 'CAN', TRUE, 'MINORS'),
    (1123, 'Same', 'Day', '1997-02-01', 'D', 'R', 'CAN', TRUE, 'UNKNOWN'),
    (1124, 'Split', 'Tie', '1997-03-01', 'C', 'R', 'CAN', TRUE, 'LTIR'),
    (1131, 'Buried', 'Veteran', '1989-05-05', 'LW', 'L', 'CAN', TRUE, 'MINORS'),
    (1132, 'Cheap', 'Prospect', '2006-05-05', 'C', 'L', 'CAN', TRUE, 'MINORS'),
    (1133, 'Unsure', 'Status', '1995-05-05', 'RW', 'R', 'CAN', TRUE, 'UNKNOWN'),
    (1140, 'Peter', 'Abbot', '1970-05-05', 'D', 'L', 'CAN', FALSE, 'UNKNOWN'),
    (1150, 'Idle', 'Netminder', '2000-05-05', 'G', 'L', 'CAN', TRUE, 'MINORS'),
    (1151, 'Rostered', 'Netminder', '2000-06-06', 'G', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1152, 'Plain', 'Netminder', '2000-07-07', 'G', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1160, 'Sixth', 'Defender', '2000-08-08', 'D', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1170, 'Relief', 'Netminder', '2000-09-09', 'G', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1171, 'Third', 'Center', '2000-10-10', 'C', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1172, 'Fourth', 'Center', '2000-11-11', 'C', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1173, 'Seventh', 'Defender', '2000-01-20', 'D', 'L', 'CAN', TRUE, 'ACTIVE'),
    (1174, 'Eighth', 'Defender', '2000-02-20', 'D', 'R', 'CAN', TRUE, 'ACTIVE'),
    (1175, 'Ninth', 'Defender', '2000-03-20', 'D', 'L', 'CAN', TRUE, 'ACTIVE');

INSERT INTO player_team_stints (player_id, season_start_year, team_id, joined_on, departed_on) VALUES
    (1002, 2024, 104, '2024-07-01', NULL),
    (1102, 2025, 101, '2025-07-01', NULL),
    (1101, 2025, 101, '2025-07-01', NULL),
    (1103, 2025, 102, '2025-07-01', NULL),
    (1104, 2025, 101, '2025-07-01', NULL),
    (1105, 2025, 102, '2025-07-01', NULL),
    (1106, 2025, 102, '2025-07-01', NULL),
    (1107, 2025, 104, '2025-07-01', NULL),
    (1108, 2025, 101, '2025-07-01', '2026-01-01'),
    (1108, 2025, 102, '2026-01-02', NULL),
    (1109, 2025, 102, '2025-07-01', NULL),
    (1110, 2025, 101, '2025-07-01', NULL),
    (1112, 2025, 102, '2025-07-01', NULL),
    (1114, 2025, 102, '2025-07-01', NULL),
    (1115, 2024, 101, '2024-07-01', NULL),
    (1118, 2025, 101, '2025-07-01', NULL),
    (1120, 2025, 104, '2025-07-01', NULL),
    (1120, 2025, 106, '2025-09-01', '2026-01-01'),
    (1120, 2024, 107, '2024-07-01', NULL),
    (1121, 2025, 104, '2025-07-01', '2026-03-01'),
    (1121, 2025, 106, '2025-12-01', '2026-01-01'),
    (1121, 2024, 107, '2024-07-01', NULL),
    (1122, 2025, 104, '2026-01-01', NULL),
    (1122, 2025, 106, NULL, NULL),
    (1122, 2025, 107, '2025-07-01', NULL),
    (1123, 2025, 104, '2025-10-01', NULL),
    (1123, 2025, 106, '2025-10-01', NULL),
    (1124, 2025, 104, '2026-01-01', NULL),
    (1124, 2025, 107, '2025-07-01', NULL),
    (1131, 2025, 101, '2025-07-01', NULL),
    (1132, 2025, 101, '2025-07-01', NULL),
    (1133, 2025, 101, '2025-07-01', NULL),
    (1150, 2025, 104, '2025-07-01', NULL),
    (1151, 2025, 104, '2025-07-01', NULL),
    (1152, 2025, 106, '2025-07-01', NULL),
    (1160, 2025, 106, '2025-07-01', NULL),
    (1170, 2025, 101, '2025-07-01', '2026-01-01'),
    (1170, 2025, 102, '2026-01-02', NULL),
    (1171, 2025, 107, '2025-07-01', NULL),
    (1172, 2025, 107, '2025-07-01', NULL),
    (1173, 2025, 107, '2025-07-01', NULL),
    (1174, 2025, 107, '2025-07-01', NULL),
    (1175, 2025, 107, '2025-07-01', NULL);

INSERT INTO skater_season_stats
    (player_id, season_start_year, team_id, stat_scope, game_type, source_id,
     games_played, goals, assists, points, plus_minus, penalty_minutes,
     power_play_goals, power_play_points, short_handed_goals, shots)
VALUES
    (1102, 2025, NULL, 'TOTAL', 2, 1, 25, 8, 9, 17, -1, 4, 2, 3, 0, 40),
    (1101, 2025, NULL, 'TOTAL', 2, 1, 25, 8, 9, 17, -1, 4, 2, 3, 0, 40),
    (1103, 2025, NULL, 'TOTAL', 2, 1, 19, 9, 2, 11, -4, 2, 1, 1, 0, 30),
    (1104, 2025, NULL, 'TOTAL', 2, 1, 40, 1, 12, 13, 5, 22, 0, 2, 0, 44),
    (1105, 2025, NULL, 'TOTAL', 2, 1, 40, 4, 6, 10, 0, 18, 1, 1, 1, 61),
    (1106, 2025, NULL, 'TOTAL', 2, 1, 60, 14, 40, 54, 15, 30, 5, 22, 0, 150),
    (1107, 2025, NULL, 'TOTAL', 2, 1, 30, 11, 7, 18, 2, 6, 3, 4, 0, 55),
    (1108, 2025, NULL, 'TOTAL', 2, 1, 25, 0, 1, 1, 0, 0, 0, 0, 0, 0),
    (1109, 2025, NULL, 'TOTAL', 2, 1, 22, 0, 3, 3, -6, 0, 0, 0, 0, 0),
    (1110, 2025, NULL, 'TOTAL', 2, 1, 70, 22, 18, 40, -8, 44, 4, 9, 2, 171),
    (1111, 2025, NULL, 'TOTAL', 2, 1, 15, 7, 13, 20, 3, 8, 2, 6, 0, 35),
    (1123, 2025, NULL, 'TOTAL', 2, 1, 40, 2, 3, 5, -7, 26, 0, 0, 0, 39),
    (1160, 2025, NULL, 'TOTAL', 2, 1, 40, 6, 21, 27, 6, 12, 2, 9, 0, 88),
    (1171, 2025, NULL, 'TOTAL', 2, 1, 20, 4, 5, 9, -3, 8, 1, 2, 0, 33),
    (1172, 2025, NULL, 'TOTAL', 2, 1, 20, 6, 8, 14, 1, 4, 2, 4, 0, 41),
    (1173, 2025, NULL, 'TOTAL', 2, 1, 20, 2, 7, 9, 2, 10, 0, 1, 0, 29),
    (1174, 2025, NULL, 'TOTAL', 2, 1, 20, 3, 10, 13, 7, 6, 1, 3, 0, 37),
    (1175, 2025, NULL, 'TOTAL', 2, 1, 20, 1, 9, 10, -1, 14, 0, 2, 0, 31),
    (1004, 2024, NULL, 'TOTAL', 2, 1, 20, 5, 6, 11, 0, 2, 1, 2, 0, 40),
    (1110, 2024, NULL, 'TOTAL', 2, 1, 20, 7, 4, 11, -2, 8, 2, 3, 0, 46),
    (1122, 2024, NULL, 'TOTAL', 2, 1, 20, 3, 9, 12, 4, 6, 0, 1, 0, 38),
    (1131, 2024, NULL, 'TOTAL', 2, 1, 20, 2, 5, 7, -4, 12, 0, 0, 0, 27),
    (1001, 2025, NULL, 'TOTAL', 3, 1, 5, 3, 1, 4, 1, 2, 1, 1, 0, 12),
    (1002, 2025, NULL, 'TOTAL', 3, 1, 6, 6, 6, 12, 6, 6, 6, 6, 6, 60),
    (1002, 2024, NULL, 'TOTAL', 2, 1, 10, 1, 1, 2, 0, 0, 0, 0, 0, 9),
    (1001, 2024, NULL, 'TOTAL', 2, 1, 70, 28, 44, 72, 9, 18, 9, 21, 1, 210),
    (1003, 2024, NULL, 'TOTAL', 2, 1, 25, 6, 6, 12, -2, 4, 1, 3, 0, 48),
    (1005, 2024, NULL, 'TOTAL', 2, 1, 10, 0, 2, 2, 1, 2, 0, 0, 0, 11),
    (1001, 2023, NULL, 'TOTAL', 3, 1, 4, 1, 1, 2, 0, 0, 0, 0, 0, 7),
    (1001, 2022, 101, 'TEAM', 2, 1, 33, 9, 9, 18, 0, 6, 1, 2, 0, 66),
    (1001, 2022, NULL, 'TOTAL', 2, 1, 33, 9, 9, 18, 0, 6, 1, 2, 0, 66);

INSERT INTO skater_advanced_season_stats
    (player_id, season_start_year, team_id, stat_scope, game_type, situation,
     source_id, games_played, ice_time_seconds, shifts, game_score,
     individual_expected_goals, on_ice_expected_goals_pct, shots_blocked,
     takeaways, giveaways, penalties, penalties_drawn)
VALUES
    (1102, 2025, NULL, 'TOTAL', 2, 'all', 2, 25, 25000, 300, 10.0, 6, 0.50, 5, 6, 4, 2, 2),
    (1101, 2025, NULL, 'TOTAL', 2, 'all', 2, 25, 25000, 300, 10.0, 6, 0.50, 5, 6, 4, 2, 2),
    (1103, 2025, NULL, 'TOTAL', 2, 'all', 2, 19, 5700, 200, -5.0, 2, 0.35, 2, 1, 3, 1, 0),
    (1104, 2025, NULL, 'TOTAL', 2, 'all', 2, 40, 32000, 500, 4.0, 1, 0.44, 55, 4, 9, 8, 2),
    (1105, 2025, NULL, 'TOTAL', 2, 'all', 2, 40, 36000, 520, 8.0, 3, 0.48, 70, 9, 11, 6, 3),
    (1106, 2025, NULL, 'TOTAL', 2, 'all', 2, 60, 90000, 900, 40.0, 9.5, 0.58, 80, 30, 25, 10, 12),
    (1107, 2025, NULL, 'TOTAL', 2, 'all', 2, 30, 15000.4, 250, 10.0, 8, 0.47, 3, 7, 2, 1, 5),
    (1108, 2025, NULL, 'TOTAL', 2, 'all', 2, 25, 5000, 60, 1.0, 0.25, 0.50, 0, 0, 0, 0, 0),
    (1109, 2025, NULL, 'TOTAL', 2, 'all', 2, 22, 0, 0, 0.0, 0.0, NULL, 0, 0, 0, 0, 0),
    (1110, 2025, NULL, 'TOTAL', 2, 'all', 2, 70, 70000, 1000, 35.0, 17, 0.49, 30, 22, 31, 22, 19),
    (1111, 2025, NULL, 'TOTAL', 2, 'all', 2, 15, 13500.7, 220, 9.0, 5.5, 0.53, 4, 5, 6, 2, 4),
    (1123, 2025, NULL, 'TOTAL', 2, 'all', 2, 40, 28000, 480, 2.0, 1, 0.41, 61, 7, 13, 12, 3),
    (1160, 2025, NULL, 'TOTAL', 2, 'all', 2, 40, 52000, 610, 20.0, 4.5, 0.54, 49, 17, 14, 7, 6),
    (1171, 2025, NULL, 'TOTAL', 2, 'all', 2, 20, 22000, 280, 8.0, 3, 0.47, 6, 7, 5, 2, 3),
    (1172, 2025, NULL, 'TOTAL', 2, 'all', 2, 20, 23000, 290, 12.0, 5, 0.52, 7, 9, 6, 1, 4),
    (1173, 2025, NULL, 'TOTAL', 2, 'all', 2, 20, 20000, 300, 9.0, 2, 0.49, 31, 5, 7, 4, 2),
    (1174, 2025, NULL, 'TOTAL', 2, 'all', 2, 20, 24000, 340, 14.0, 3, 0.55, 33, 8, 6, 3, 5),
    (1175, 2025, NULL, 'TOTAL', 2, 'all', 2, 20, 28000, 390, 11.0, 2.5, 0.46, 44, 6, 9, 7, 1),
    (1004, 2024, NULL, 'TOTAL', 2, 'all', 2, 20, 18000, 250, 6.0, 4, 0.51, 5, 6, 4, 1, 2),
    (1110, 2024, NULL, 'TOTAL', 2, 'all', 2, 20, 22000, 270, 9.0, 5, 0.48, 8, 7, 8, 4, 3),
    (1122, 2024, NULL, 'TOTAL', 2, 'all', 2, 20, 24000, 310, 10.0, 3, 0.53, 9, 4, 3, 2, 2),
    (1131, 2024, NULL, 'TOTAL', 2, 'all', 2, 20, 26000, 330, 7.0, 2, 0.44, 11, 3, 6, 5, 1),
    (1001, 2025, NULL, 'TOTAL', 3, 'all', 2, 5, 6000, 60, 9.0, 3, 0.70, 1, 1, 1, 1, 1),
    (1001, 2025, NULL, 'TOTAL', 2, '5on5', 2, 82, 70000, 700, 30.0, 12, 0.52, 9, 9, 9, 9, 9),
    (1002, 2025, NULL, 'TOTAL', 3, 'all', 2, 6, 9000, 90, 9.0, 3, 0.90, 9, 9, 9, 9, 9),
    (1002, 2025, NULL, 'TOTAL', 2, '5on5', 2, 20, 9000, 70, 2.0, 1, 0.80, 8, 8, 8, 8, 8),
    (1002, 2024, NULL, 'TOTAL', 2, 'all', 2, 10, 6000, 90, 1.0, 1, 0.45, 2, 2, 2, 2, 2),
    (1001, 2024, NULL, 'TOTAL', 2, 'all', 2, 70, 70000, 800, 50.0, 20, 0.56, 20, 25, 15, 8, 9),
    (1003, 2024, NULL, 'TOTAL', 2, 'all', 2, 25, 20000, 300, 5.0, 4, 0.46, 5, 5, 5, 2, 2),
    (1005, 2024, NULL, 'TOTAL', 2, 'all', 2, 10, 9000, 120, 3.0, 1, 0.50, 9, 2, 2, 1, 1);

INSERT INTO goalie_season_stats
    (player_id, season_start_year, team_id, stat_scope, game_type, source_id,
     games_played, wins, losses, overtime_losses, shots_against, saves,
     goals_against, shutouts, time_on_ice_seconds)
VALUES
    (1108, 2025, 101, 'TEAM', 2, 1, 10, 4, 5, 1, 250, 220, 30, 0, 35000),
    (1108, 2025, 102, 'TEAM', 2, 1, 8, 5, 2, 1, 210, 199, 11, 2, 27000),
    (1108, 2025, NULL, 'TOTAL', 3, 1, 3, 1, 2, 0, 90, 80, 10, 0, 10000),
    (1108, 2024, NULL, 'TOTAL', 2, 1, 30, 15, 12, 3, 900, 820, 80, 1, 100000),
    (1006, 2025, NULL, 'TOTAL', 3, 1, 4, 2, 2, 0, 111, 100, 11, 0, 14000),
    (1006, 2024, NULL, 'TOTAL', 2, 1, 11, 6, 4, 1, 330, 300, 30, 1, 39000),
    (1150, 2025, NULL, 'TOTAL', 2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0),
    (1152, 2025, NULL, 'TOTAL', 2, 1, 5, 2, 3, 0, 150, 130, 20, 0, 18000),
    (1170, 2025, 101, 'TEAM', 2, 1, 6, 3, 2, 1, 170, 153, 17, 0, 21000),
    (1170, 2025, 102, 'TEAM', 2, 1, 9, 4, 4, 1, 260, 236, 24, 1, 31000),
    (1170, 2024, NULL, 'TOTAL', 2, 1, 20, 9, 8, 3, 600, 544, 56, 2, 70000),
    (1170, 2025, NULL, 'TOTAL', 3, 1, 2, 1, 1, 0, 55, 49, 6, 0, 7000),
    (1006, 2023, NULL, 'TOTAL', 3, 1, 7, 4, 3, 0, 200, 182, 18, 1, 25000);

INSERT INTO goalie_advanced_season_stats
    (player_id, season_start_year, team_id, stat_scope, game_type, situation,
     source_id, games_played, ice_time_seconds, expected_goals_against, goals_against)
VALUES
    (1006, 2025, 101, 'TEAM', 2, 'all', 2, 10, 36000, 20, 25),
    (1006, 2025, 102, 'TEAM', 2, 'all', 2, 12, 43200, 40, 30),
    (1006, 2025, NULL, 'TOTAL', 2, '5on5', 2, 22, 60000, 33, 31),
    (1108, 2025, 101, 'TEAM', 2, 'all', 2, 10, 35000, 27.5, 30),
    (1108, 2025, 102, 'TEAM', 2, 'all', 2, 8, 27000, 14.5, 11),
    (1108, 2025, NULL, 'TOTAL', 2, '5on5', 2, 18, 50000, 30, 33),
    (1108, 2025, NULL, 'TOTAL', 3, 'all', 2, 3, 10000, 7, 10),
    (1108, 2024, NULL, 'TOTAL', 2, 'all', 2, 30, 100000, 90, 80),
    (1150, 2025, NULL, 'TOTAL', 2, 'all', 2, 1, 0, 0.5, NULL);

INSERT INTO contracts
    (id, player_id, signing_team_id, source_id, external_id, signed_on,
     start_season, end_season, term_years, contract_type, expiry_status,
     total_value_cents, average_value_cents, is_entry_level)
VALUES
    (2115, 1133, 101, 3, 'g-2115', '2025-07-01', 2025, 2025, 1, 'STANDARD', 'UFA', 50000000, 50000000, FALSE),
    (2114, 1132, 101, 3, 'g-2114', '2025-07-01', 2025, 2025, 1, 'ENTRY', 'RFA', 90000000, 90000000, TRUE),
    (2113, 1131, 101, 3, 'g-2113', '2025-07-01', 2025, 2025, 1, 'ONE_WAY', 'UFA', 200000000, 200000000, FALSE),
    (2111, 1118, NULL, NULL, NULL, NULL, 2024, 2025, 2, NULL, NULL, NULL, NULL, TRUE),
    (2101, 1110, 101, 3, 'g-2101', '2025-07-01', 2025, 2025, 1, 'STANDARD', 'UFA', 300000000, 300000000, FALSE),
    (2102, 1110, 104, 3, 'g-2102', '2025-08-01', 2025, 2025, 1, 'STANDARD', 'UFA', 450000000, 450000000, FALSE),
    (2112, 1113, 102, 3, 'g-2112', '2025-07-01', 2025, 2025, 1, 'STANDARD', 'UFA', 77000000, 77000000, FALSE),
    (2103, 1114, 101, 3, 'g-2103', '2024-07-01', 2025, 2025, 1, 'STANDARD', 'RFA', 100000000, 100000000, FALSE),
    (2104, 1114, 101, 3, 'g-2104', '2026-01-01', 2026, 2026, 1, 'STANDARD', 'UFA', 200000000, 200000000, FALSE),
    (2105, 1115, 101, 3, 'g-2105', '2021-07-01', 2023, 2024, 2, 'STANDARD', 'UFA', 120000000, 60000000, FALSE),
    (2106, 1115, 102, 3, 'g-2106', '2022-07-01', 2022, 2023, 2, 'STANDARD', 'RFA', 140000000, 70000000, FALSE),
    (2107, 1116, 101, 3, 'g-2107', '2023-07-01', 2023, 2024, 2, 'STANDARD', 'UFA', 160000000, 80000000, FALSE),
    (2108, 1116, 102, 3, 'g-2108', NULL, 2023, 2024, 2, 'STANDARD', 'UFA', 180000000, 90000000, FALSE),
    (2109, 1117, 101, 3, 'g-2109', '2024-07-01', 2024, 2024, 1, 'STANDARD', 'UFA', 81000000, 81000000, FALSE),
    (2110, 1117, 102, 3, 'g-2110', '2024-07-01', 2024, 2024, 1, 'STANDARD', 'UFA', 82000000, 82000000, FALSE),
    (2116, 1124, 104, 3, 'g-2116', '2025-01-01', 2025, 2025, 1, 'STANDARD', 'UFA', 83000000, 83000000, FALSE),
    (2117, 1124, 106, 3, 'g-2117', '2025-06-01', 2025, 2025, 1, 'STANDARD', 'UFA', 84000000, 84000000, FALSE);

INSERT INTO contract_seasons
    (contract_id, season_start_year, owning_team_id, base_salary_cents,
     signing_bonus_cents, performance_bonus_cents, total_cash_cents,
     cap_hit_cents, cap_percentage, is_slide)
VALUES
    (2115, 2025, 101, 50000000, 0, 0, 50000000, 50000000, 0.00523560, FALSE),
    (2114, 2025, 101, 90000000, 0, 5000000, 90000000, 90000000, 0.00942408, FALSE),
    (2113, 2025, 101, 200000000, 0, 0, 200000000, 200000000, 0.02094241, FALSE),
    (2111, 2025, 101, NULL, NULL, NULL, NULL, 92500000, NULL, TRUE),
    (2111, 2024, NULL, 90000000, 0, 0, 90000000, 90000000, 0.01022727, FALSE),
    (2101, 2025, 101, 300000000, 0, 0, 300000000, 300000000, 0.03141361, FALSE),
    (2102, 2025, 101, 450000000, 0, 0, 450000000, 450000000, 0.04712042, FALSE),
    (2112, 2025, 102, 77000000, 0, 0, 77000000, 77000000, 0.00806283, FALSE),
    (2103, 2025, 102, 100000000, 0, 0, 100000000, 100000000, 0.01047120, FALSE),
    (2104, 2026, 102, 200000000, 0, 0, 200000000, 200000000, 0.01923077, FALSE),
    (2105, 2023, 101, 60000000, 0, 0, 60000000, 60000000, 0.00718563, FALSE),
    (2105, 2024, 101, 60000000, 0, 0, 60000000, 60000000, 0.00681818, FALSE),
    (2106, 2022, 102, 70000000, 0, 0, 70000000, 70000000, 0.00848485, FALSE),
    (2106, 2023, 102, 70000000, 0, 0, 70000000, 70000000, 0.00838323, FALSE),
    (2107, 2023, 101, 80000000, 0, 0, 80000000, 80000000, 0.00958084, FALSE),
    (2107, 2024, 101, 80000000, 0, 0, 80000000, 80000000, 0.00909091, FALSE),
    (2108, 2023, 102, 90000000, 0, 0, 90000000, 90000000, 0.01077844, FALSE),
    (2108, 2024, 102, 90000000, 0, 0, 90000000, 90000000, 0.01022727, FALSE),
    (2109, 2024, 101, 81000000, 0, 0, 81000000, 81000000, 0.00920455, FALSE),
    (2110, 2024, 102, 82000000, 0, 0, 82000000, 82000000, 0.00931818, FALSE),
    (2116, 2025, 104, 83000000, 0, 0, 83000000, 83000000, 0.00869110, FALSE),
    (2117, 2025, 106, 84000000, 0, 0, 84000000, 84000000, 0.00879581, FALSE);

INSERT INTO model_versions
    (id, model_type, version, artifact_uri, feature_schema,
     training_start_season, training_end_season, active, created_at)
VALUES
    (3003, 'skater_value', 'inactive-newer', 'memory://inactive', '{}', 2024, 2025, FALSE, '2099-01-01'),
    (3004, 'contract_value', 'other-type', 'memory://other', '{}', 2024, 2025, TRUE, '2099-01-01');

INSERT INTO predictions
    (model_version_id, player_id, target_season, position_group,
     predicted_aav_cents, input_features, created_at)
VALUES
    (3001, 1001, 2026, 'forward', 1, '{"predicted_hockey_value": 1.0}', '2000-01-01'),
    (3001, 1001, 2025, 'forward', 1, '{"predicted_hockey_value": 7.5}', '2021-01-01'),
    (3001, 1003, 2026, 'forward', 1, '{"predicted_hockey_value": 5.0}', '2020-01-01'),
    (3001, 1003, 2026, 'forward', 1, '{"predicted_hockey_value": 6.25}', '2021-01-01'),
    (3001, 1003, 2026, 'forward', 1, '{}', '2022-01-01'),
    (3001, 1004, 2026, 'forward', 1, '{"predicted_hockey_value": ""}', '2021-01-01'),
    (3001, 1005, 2025, 'defense', 1, '{"predicted_hockey_value": 99.0}', '2099-01-01'),
    (3001, 1112, 2026, 'forward', 1, '{"predicted_hockey_value": 3.5}', '2021-01-01'),
    (3003, 1106, 2026, 'defense', 1, '{"predicted_hockey_value": 77.0}', '2099-01-01'),
    (3004, 1106, 2026, 'defense', 1, '{"predicted_hockey_value": 66.0}', '2099-01-01');
"""


@dataclass(slots=True, kw_only=True, frozen=True)
class DatasetVariant:
    apply: str
    revert: str


VARIANTS = {
    "no-active-model": DatasetVariant(
        apply="UPDATE model_versions SET active = FALSE WHERE id = 3001",
        revert="UPDATE model_versions SET active = TRUE WHERE id = 3001",
    ),
    # One player and one team whose names hold %, _ and backslash, spelled with
    # chr() so the driver does not read the percent sign as a placeholder.
    "literal-search-characters": DatasetVariant(
        apply="""
            INSERT INTO players (id, first_name, last_name, primary_position, active, roster_status)
            VALUES (9001, 'Mark', chr(37) || chr(95) || chr(92) || 'Name', 'C', TRUE, 'ACTIVE');
            INSERT INTO player_team_stints (player_id, season_start_year, team_id)
            VALUES (9001, 2025, 101);
            INSERT INTO teams (id, nhl_team_id, abbreviation, name, city, active)
            VALUES (9001, 9001, 'MRK', 'Mark ' || chr(37) || chr(95) || chr(92) || 'Name', NULL, TRUE);
        """,
        revert="""
            DELETE FROM player_team_stints WHERE player_id = 9001;
            DELETE FROM players WHERE id = 9001;
            DELETE FROM teams WHERE id = 9001;
        """,
    ),
    "hyphenated-model": DatasetVariant(
        apply="""
            INSERT INTO model_versions
                (id, model_type, version, artifact_uri, feature_schema,
                 training_start_season, training_end_season, active, created_at)
            VALUES (3002, 'skater-value', 'hyphen-v2', 'memory://hyphen', '{}',
                    2024, 2025, TRUE, '2098-01-01');
            INSERT INTO predictions
                (model_version_id, player_id, target_season, position_group,
                 predicted_aav_cents, input_features)
            VALUES (3002, 1001, 2026, 'forward', 1,
                    '{"predicted_hockey_value": 11.5}');
        """,
        revert="""
            DELETE FROM predictions WHERE model_version_id = 3002;
            DELETE FROM model_versions WHERE id = 3002;
        """,
    ),
}


@dataclass(slots=True, kw_only=True, frozen=True)
class GoldenCase:
    id: str
    url: str
    status: int = 200
    as_of: date = PINNED_DATE
    variant: str | None = None


def build_cases(
    urls: Mapping[str, str],
    *,
    status: int = 200,
    as_of: date = PINNED_DATE,
    variant: str | None = None,
) -> tuple[GoldenCase, ...]:
    return tuple(
        GoldenCase(id=name, url=url, status=status, as_of=as_of, variant=variant)
        for name, url in urls.items()
    )


SORT_KEYS: tuple[str, ...] = get_args(PlayerSort.__value__)
SORT_CASES = build_cases(
    {
        f"players-sort-{key}-{order}": f"/api/players?sort={key}&order={order}&pageSize=100"
        for key in SORT_KEYS
        for order in ("asc", "desc")
    }
)
UNFILTERED_ID = "players-unfiltered"
FILTER_CASES = build_cases(
    {
        "players-filter-team-lowercase": "/api/players?team=bbb&pageSize=100",
        "players-filter-position-center": "/api/players?position=C&pageSize=100",
        "players-filter-position-goalie": "/api/players?position=G&pageSize=100",
        "players-filter-position-forward": "/api/players?position=F&pageSize=100",
        "players-filter-status-active": "/api/players?rosterStatus=ACTIVE&pageSize=100",
        "players-filter-status-minors": "/api/players?rosterStatus=MINORS&pageSize=100",
        "players-filter-status-ltir": "/api/players?rosterStatus=LTIR&pageSize=100",
        "players-filter-status-unknown": "/api/players?rosterStatus=UNKNOWN&pageSize=100",
        "players-search-trimmed-any-case": "/api/players?search=%20%20forWARD%20&pageSize=100",
        "players-search-spans-first-and-last": "/api/players?search=ow%20For&pageSize=100",
        "players-filters-combined": "/api/players?team=bbb&position=C&rosterStatus=ACTIVE&search=High&sort=name&order=asc",
    }
)
LISTING_CASES = build_cases(
    {
        "players-search-wildcard-is-literal": "/api/players?search=L_w&pageSize=100",
        "players-default": "/api/players",
        UNFILTERED_ID: "/api/players?pageSize=100",
        "players-search-empty": "/api/players?search=&pageSize=100",
        "players-search-whitespace": "/api/players?search=%20%20%20&pageSize=100",
        "players-search-no-match": "/api/players?search=nobody-here",
        "players-team-unknown": "/api/players?team=zzz",
        "players-page-second": "/api/players?page=2&pageSize=4",
        "players-page-past-end": "/api/players?page=99&pageSize=4",
        "players-filtered-page-second": "/api/players?team=aaa&sort=name&order=asc&page=2&pageSize=3",
        "players-season-2024": "/api/players?season=2024&pageSize=100",
    }
)

PLAYER_IDS = (1001, 1002, 1003, 1005, 1006, 1007, 1112, 1120, 1121, 1122, 1123, 1124)
STATS_PLAYERS = (
    1001, 1002, 1004, 1006, 1007, 1107, 1108, 1109, 1112, 1150, 1151, 1152, 1170,
)  # fmt: skip
VALUE_PLAYERS = (1001, 1003, 1004, 1005, 1006, 1007, 1106, 1107, 1109, 1112)
HISTORY_PLAYERS = (1001, 1002, 1005, 1006, 1007, 1108, 1120)
CONTRACT_PLAYERS = (1001, 1007, 1110, 1114, 1115, 1116, 1117, 1118, 1124)

PLAYER_CASES = build_cases(
    {
        **{f"player-{i}": f"/api/players/{i}" for i in PLAYER_IDS},
        **{f"stats-{i}": f"/api/players/{i}/stats?season=2025" for i in STATS_PLAYERS},
        "stats-1001-season-2024": "/api/players/1001/stats?season=2024",
        "stats-1108-season-2024": "/api/players/1108/stats?season=2024",
        "stats-1120-season-2024": "/api/players/1120/stats?season=2024",
        **{f"value-{i}": f"/api/players/{i}/value?season=2025" for i in VALUE_PLAYERS},
        "value-1001-current-season": "/api/players/1001/value",
        "value-1001-season-2024": "/api/players/1001/value?season=2024",
        "value-1005-season-2024-no-replacement": "/api/players/1005/value?season=2024",
        **{f"seasons-{i}": f"/api/players/{i}/seasons" for i in HISTORY_PLAYERS},
        **{f"history-{i}": f"/api/players/{i}/value/history" for i in HISTORY_PLAYERS},
        **{f"contract-{i}": f"/api/players/{i}/contract" for i in CONTRACT_PLAYERS},
        "compare-two-keeps-request-order": "/api/players/compare?ids=1006,1001&season=2025",
        "compare-four": "/api/players/compare?ids=1007,1110,1108,1004&season=2025",
        "compare-season-2024": "/api/players/compare?ids=1001,1005&season=2024",
    }
) + build_cases(
    {"contract-1114-after-rollover": "/api/players/1114/contract"},
    as_of=date(2026, 7, 1),
)

RANKING_CASES = build_cases(
    {
        "rankings-default-limit": "/api/rankings/hockey-value?season=2025",
        "rankings-all": "/api/rankings/hockey-value?season=2025&limit=100",
        "rankings-limit-three": "/api/rankings/hockey-value?season=2025&limit=3",
        "rankings-position-center": "/api/rankings/hockey-value?season=2025&position=C",
        "rankings-position-goalie": "/api/rankings/hockey-value?season=2025&position=G",
        "rankings-team-lowercase": "/api/rankings/hockey-value?season=2025&team=bbb",
        "rankings-position-and-team": "/api/rankings/hockey-value?season=2025&position=C&team=BBB",
        "rankings-season-2024": "/api/rankings/hockey-value?season=2024",
        "rankings-empty-season": "/api/rankings/hockey-value?season=2010",
        "overview-2025": "/api/overview?season=2025",
        "overview-2024": "/api/overview?season=2024",
        "overview-empty-season": "/api/overview?season=2010",
    }
)

TEAM_IDS = (101, 102, 103, 104, 105, 106, 107)
TEAM_CASES = build_cases(
    {
        "teams": "/api/teams",
        **{f"team-{i}": f"/api/teams/{i}" for i in TEAM_IDS},
        **{
            f"roster-{i}": f"/api/teams/{i}/roster?season=2025"
            for i in (101, 102, 104, 105, 106)
        },
        **{
            f"roster-101-status-{status.lower()}": f"/api/teams/101/roster?season=2025&status={status}"
            for status in ("ACTIVE", "MINORS", "LTIR", "UNKNOWN")
        },
        "roster-107-season-2024": "/api/teams/107/roster?season=2024",
        **{
            f"team-contracts-{i}": f"/api/teams/{i}/contracts?season=2025"
            for i in (101, 102, 104, 105, 106)
        },
        "team-contracts-101-season-2024": "/api/teams/101/contracts?season=2024",
        **{
            f"cap-{i}": f"/api/teams/{i}/cap?season=2025"
            for i in (101, 102, 103, 104, 105)
        },
        "cap-101-season-2022": "/api/teams/101/cap?season=2022",
        "cap-102-season-2023": "/api/teams/102/cap?season=2023",
    }
) + build_cases(
    {"team-contracts-102-season-2026": "/api/teams/102/contracts?season=2026"},
    as_of=date(2026, 7, 1),
)

LEAGUE_CASES = (
    build_cases(
        {
            "health": "/api/health",
            "seasons": "/api/seasons",
            "search-both-types": "/api/search?q=er",
            "search-both-types-explicit": "/api/search?q=gamma&types=team,player",
            "search-player-only": "/api/search?q=er&types=player",
            "search-team-only": "/api/search?q=er&types=team",
            "search-player-order-and-tie": "/api/search?q=forward&types=player",
            "search-player-duplicate-name": "/api/search?q=Twin%20Skater",
            "search-player-wildcard-is-literal": "/api/search?q=L_w&types=player",
            "search-limit": "/api/search?q=er&limit=2",
            "search-team-by-city-and-name": "/api/search?q=City%20Alp&types=team",
            "search-team-by-abbreviation": "/api/search?q=aaa&types=team",
            "search-team-without-city": "/api/search?q=Nomads%20NOM&types=team",
            "search-team-name-order": "/api/search?q=City&types=team",
            "search-team-limit": "/api/search?q=City&types=team&limit=2",
            "search-nothing": "/api/search?q=qqqq",
        }
    )
    + build_cases({"seasons-after-rollover": "/api/seasons"}, as_of=date(2026, 7, 1))
    + build_cases(
        {
            "players-current-season-after-rollover": "/api/players?pageSize=5",
            "value-1001-after-rollover": "/api/players/1001/value",
        },
        as_of=date(2026, 7, 1),
    )
)

VARIANT_CASES = build_cases(
    {
        "no-model-value-1001": "/api/players/1001/value?season=2025",
        "no-model-value-1005": "/api/players/1005/value?season=2025",
        "no-model-value-1109": "/api/players/1109/value?season=2025",
        "no-model-players": "/api/players?pageSize=5",
    },
    variant="no-active-model",
) + build_cases(
    {
        "hyphen-model-value-1001": "/api/players/1001/value?season=2025",
        "hyphen-model-value-1003": "/api/players/1003/value?season=2025",
    },
    variant="hyphenated-model",
)

NO_SEASON_CASES = build_cases(
    {
        "error-no-seasons-catalog": "/api/seasons",
        "error-no-seasons-players": "/api/players",
        "error-no-seasons-value": "/api/players/1001/value",
    },
    status=503,
    as_of=date(2004, 1, 1),
)

NOT_FOUND_CASES = build_cases(
    {
        "error-unknown-player": "/api/players/9999",
        "error-unknown-player-stats": "/api/players/9999/stats?season=2025",
        "error-unknown-player-value": "/api/players/9999/value?season=2025",
        "error-unknown-player-seasons": "/api/players/9999/seasons",
        "error-unknown-player-history": "/api/players/9999/value/history",
        "error-unknown-player-contract": "/api/players/9999/contract",
        "error-unknown-player-compare": "/api/players/compare?ids=1001,9999&season=2025",
        "error-unknown-team": "/api/teams/999",
        "error-unknown-team-roster": "/api/teams/999/roster?season=2025",
        "error-unknown-team-contracts": "/api/teams/999/contracts?season=2025",
        "error-unknown-team-cap": "/api/teams/999/cap?season=2025",
    },
    status=404,
)

BAD_REQUEST_CASES = build_cases(
    {
        "error-season-not-started": "/api/players?season=2026",
        "error-season-not-seeded-stats": "/api/players/1001/stats?season=2004",
        "error-season-value": "/api/players/1001/value?season=2004",
        "error-season-roster": "/api/teams/101/roster?season=2004",
        "error-season-team-contracts": "/api/teams/101/contracts?season=2004",
        "error-season-cap": "/api/teams/101/cap?season=2004",
        "error-season-rankings": "/api/rankings/hockey-value?season=2004",
        "error-season-overview": "/api/overview?season=2004",
        "error-season-compare": "/api/players/compare?ids=1001,1006&season=2004",
        "error-param-season-out-of-range": "/api/players?season=1800",
        "error-param-season-missing": "/api/overview",
        "error-param-page-size": "/api/players?pageSize=101",
        "error-param-page": "/api/players?page=0",
        "error-param-sort": "/api/players?sort=salary",
        "error-param-order": "/api/players?order=up",
        "error-param-position": "/api/players?position=X",
        "error-param-roster-status": "/api/players?rosterStatus=INJURED",
        "error-param-roster-route-status": "/api/teams/101/roster?season=2025&status=INJURED",
        "error-param-team-too-short": "/api/players?team=a",
        "error-param-search-too-long": f"/api/players?search={'x' * 121}",
        "error-param-player-id-zero": "/api/players/0",
        "error-param-player-id-text": "/api/players/abc",
        "error-param-team-id-text": "/api/teams/abc",
        "error-param-ranking-limit": "/api/rankings/hockey-value?season=2025&limit=0",
        "error-search-too-short": "/api/search?q=a",
        "error-search-blank": "/api/search?q=%20%20",
        "error-search-unknown-type": "/api/search?q=er&types=coach",
        "error-search-empty-types": "/api/search?q=er&types=",
        "error-compare-not-integers": "/api/players/compare?ids=no,7&season=2025",
        "error-compare-one": "/api/players/compare?ids=1001&season=2025",
        "error-compare-five": "/api/players/compare?ids=1001,1002,1003,1004,1005&season=2025",
        "error-compare-duplicate": "/api/players/compare?ids=1001,1001&season=2025",
    },
    status=400,
)

CASES: tuple[GoldenCase, ...] = (
    SORT_CASES
    + FILTER_CASES
    + LISTING_CASES
    + PLAYER_CASES
    + RANKING_CASES
    + TEAM_CASES
    + LEAGUE_CASES
    + VARIANT_CASES
    + NO_SEASON_CASES
    + NOT_FOUND_CASES
    + BAD_REQUEST_CASES
)


@dataclass(slots=True, kw_only=True, frozen=True)
class Recording:
    url: str
    status: int
    body: str


def completed_years(birth: date, today: date) -> int:
    return (
        today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    )


def mask_ages(body: bytes, todays: tuple[date, ...]) -> bytes:
    """Replace every age with a placeholder after checking it against its birth date.

    ``todays`` holds the database date before and after the request, so that a
    request that crosses midnight accepts either.
    """

    def replace_age(match: re.Match[bytes]) -> bytes:
        birth, age = match["birth"], match["age"]
        if birth == b"null" or age == b"null":
            assert birth == age == b"null", f"age does not match birth: {match[0]!r}"
            return match[0]
        born = date.fromisoformat(birth.strip(b'"').decode())
        expected = {completed_years(born, today) for today in todays}
        assert int(age) in expected, f"wrong age in {match[0]!r}, expected {expected}"
        return match[0][: match.start("age") - match.start()] + AGE_PLACEHOLDER

    masked, count = AGE_FIELD.subn(replace_age, body)
    assert count == body.count(b'"age":'), "an age was not next to its birth date"
    return masked


def database_date(engine: Engine) -> date:
    with engine.connect() as connection:
        return connection.execute(text("SELECT CURRENT_DATE")).scalar_one()


@contextmanager
def dataset_variant(engine: Engine, name: str | None) -> Generator[None]:
    if name is None:
        yield
        return
    variant = VARIANTS[name]
    with engine.begin() as connection:
        connection.exec_driver_sql(variant.apply)
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(variant.revert)


def request_api(engine: Engine, url: str, as_of: date = PINNED_DATE) -> Response:
    """Send one request to the real application with its service date pinned."""

    def provide_service() -> Generator[TradeValueService]:
        with Session(engine) as session:
            yield TradeValueService(
                repository=SqlApiRepository(session=session), as_of=as_of
            )

    application = create_app()
    application.dependency_overrides[get_service] = provide_service
    with TestClient(application, raise_server_exceptions=False) as client:
        return client.get(url)


def capture(engine: Engine, case: GoldenCase) -> Recording:
    with dataset_variant(engine, case.variant):
        before = database_date(engine)
        response = request_api(engine, case.url, case.as_of)
        after = database_date(engine)
    body = mask_ages(response.content, (before, after))
    return Recording(url=case.url, status=response.status_code, body=body.decode())


def write_recordings(engine: Engine) -> None:
    entries: dict[str, dict[str, str | int]] = {}
    for case in CASES:
        recording = capture(engine, case)
        # An unavailable database or a mistyped URL must not become the contract.
        assert recording.status == case.status, f"{case.id}: {recording}"
        entries[case.id] = {
            "url": recording.url,
            "status": recording.status,
            "body": recording.body,
        }
    RECORDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RECORDINGS_PATH.write_text(
        json.dumps(entries, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def load_recordings() -> dict[str, Recording]:
    entries = json.loads(RECORDINGS_PATH.read_text(encoding="utf-8"))
    return {name: Recording(**entry) for name, entry in entries.items()}


@pytest.fixture(scope="module")
def golden_engine(postgres_api_engine) -> Generator[Engine]:
    """The shared seeded database plus this module's rows, restored afterwards.

    Seasons are reference data that the shared seed leaves alone, so rows other
    tests added outside the migrated range are removed here and put back.
    """
    with postgres_api_engine.begin() as connection:
        seasons = Table("seasons", MetaData(), autoload_with=connection)
        outside = ~seasons.c.start_year.between(2005, 2026)
        removed = [
            dict(row)
            for row in connection.execute(select(seasons).where(outside)).mappings()
        ]
        connection.exec_driver_sql(EXTRA_SQL)
    try:
        yield postgres_api_engine
    finally:
        with postgres_api_engine.begin() as connection:
            connection.exec_driver_sql(SEED_SQL)
            if removed:
                connection.execute(seasons.insert(), removed)


@pytest.fixture(scope="module")
def recordings(request, golden_engine) -> dict[str, Recording]:
    if request.config.getoption("--record-golden"):
        write_recordings(golden_engine)
        raise pytest.skip.Exception(
            "recorded golden responses; rerun without --record-golden"
        )
    return load_recordings()


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_response_matches_recording(case, golden_engine, recordings):
    assert case.id in recordings, f"no recording for {case.id}"
    recorded = recordings[case.id]
    assert (recorded.url, recorded.status) == (case.url, case.status)
    assert capture(golden_engine, case) == recorded


def test_every_recording_belongs_to_exactly_one_case(recordings):
    names = [case.id for case in CASES]
    assert len(names) == len(set(names))
    assert sorted(recordings) == sorted(names)


def test_every_api_route_has_a_successful_recording():
    templates = set(create_app().openapi()["paths"])
    patterns = {
        template: re.compile(re.sub(r"\{[^}]+\}", "[^/]+", template))
        for template in templates
    }
    covered: set[str] = set()
    for case in CASES:
        if case.status != 200:
            continue
        path = urlsplit(case.url).path
        if path in templates:
            covered.add(path)
        else:
            covered.update(t for t, p in patterns.items() if p.fullmatch(path))
    assert templates - covered == set()


def recorded_player_ids(recording: Recording) -> tuple[int, ...]:
    return tuple(player["id"] for player in json.loads(recording.body)["data"])


def test_sort_recordings_can_tell_every_key_and_direction_apart(recordings):
    """Equal orders would let one sort column stand in for another unnoticed."""
    orders = {case.id: recorded_player_ids(recordings[case.id]) for case in SORT_CASES}
    same = [
        (first, second)
        for first, second in combinations(orders, 2)
        if orders[first] == orders[second]
    ]
    assert same == []


@pytest.mark.parametrize("case", FILTER_CASES, ids=[case.id for case in FILTER_CASES])
def test_filter_recording_keeps_some_players_and_drops_others(case, recordings):
    """An empty or unfiltered recording would accept an ignored or inverted filter."""
    everyone = set(recorded_player_ids(recordings[UNFILTERED_ID]))
    kept = set(recorded_player_ids(recordings[case.id]))
    assert kept and kept < everyone


@pytest.fixture
def crowded_roster(golden_engine) -> Generator[Engine]:
    """A team with 101 players whose name order is the reverse of their id order."""
    with golden_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            INSERT INTO teams (id, abbreviation, name) VALUES (150, 'CRD', 'Crowd');
            INSERT INTO players (id, first_name, last_name)
                SELECT n, 'Crowd', lpad((6000 - n)::text, 4, '0')
                FROM generate_series(5000, 5100) n;
            INSERT INTO player_team_stints (player_id, season_start_year, team_id)
                SELECT n, 2025, 150 FROM generate_series(5000, 5100) n;
            """
        )
    try:
        yield golden_engine
    finally:
        with golden_engine.begin() as connection:
            connection.exec_driver_sql(
                """
                DELETE FROM players WHERE id BETWEEN 5000 AND 5100;
                DELETE FROM teams WHERE id = 150;
                """
            )


def test_roster_returns_the_first_hundred_players_by_name(crowded_roster):
    response = request_api(crowded_roster, "/api/teams/150/roster?season=2025")
    assert response.status_code == 200
    ids = [player["id"] for player in response.json()["players"]]
    assert ids == list(range(5100, 5000, -1))


@pytest.fixture
def tied_stints(golden_engine) -> Generator[Engine]:
    """A player with two open stints; the later join has the lower stint id."""
    with golden_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            INSERT INTO teams (id, abbreviation, name)
                VALUES (151, 'JNL', 'Joined Later'), (152, 'JNE', 'Joined Earlier');
            INSERT INTO players (id, first_name, last_name, roster_status)
                VALUES (5400, 'Tied', 'Stint', 'MINORS');
            INSERT INTO player_team_stints
                (player_id, season_start_year, team_id, joined_on)
                VALUES (5400, 2025, 151, '2026-01-01');
            INSERT INTO player_team_stints
                (player_id, season_start_year, team_id, joined_on)
                VALUES (5400, 2025, 152, '2025-07-01');
            """
        )
    try:
        yield golden_engine
    finally:
        with golden_engine.begin() as connection:
            connection.exec_driver_sql(
                """
                DELETE FROM players WHERE id = 5400;
                DELETE FROM teams WHERE id IN (151, 152);
                """
            )


def test_roster_counts_follow_the_team_on_the_player_profile(tied_stints):
    profile = request_api(tied_stints, "/api/players/5400").json()
    counted = {
        team_id: request_api(tied_stints, f"/api/teams/{team_id}").json()[
            "rosterCounts"
        ]["MINORS"]
        for team_id in (151, 152)
    }
    assert profile["team"]["id"] == 151
    assert counted == {151: 1, 152: 0}


@pytest.fixture
def tied_rankings(golden_engine) -> Generator[Engine]:
    """Thirty centers with identical statistics, inserted in descending id order."""
    with golden_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            INSERT INTO players (id, first_name, last_name, primary_position)
                SELECT n, 'Tied', 'Ranking', 'C'
                FROM generate_series(5329, 5300, -1) n;
            INSERT INTO skater_season_stats
                (player_id, season_start_year, stat_scope, game_type, source_id,
                 games_played)
                SELECT n, 2025, 'TOTAL', 2, 1, 40
                FROM generate_series(5329, 5300, -1) n;
            INSERT INTO skater_advanced_season_stats
                (player_id, season_start_year, stat_scope, game_type, situation,
                 source_id, games_played, ice_time_seconds, game_score)
                SELECT n, 2025, 'TOTAL', 2, 'all', 2, 40, 40000, 25.0
                FROM generate_series(5329, 5300, -1) n;
            """
        )
    try:
        yield golden_engine
    finally:
        with golden_engine.begin() as connection:
            connection.exec_driver_sql(
                "DELETE FROM players WHERE id BETWEEN 5300 AND 5329"
            )


def test_rankings_list_tied_players_in_id_order(tied_rankings):
    """The recordings cannot show this tie-break; a large tie does.

    Without it the database sorts equal values in no particular order.
    """
    response = request_api(
        tied_rankings, "/api/rankings/hockey-value?season=2025&limit=100"
    )
    assert response.status_code == 200
    tied = [player for player in response.json() if 5300 <= player["id"] <= 5329]
    assert len({player["hockeyValue"] for player in tied}) == 1
    assert [player["id"] for player in tied] == list(range(5300, 5330))


@pytest.fixture
def long_career(golden_engine) -> Generator[Engine]:
    """A player with 41 seasons of statistics, more than the history returns."""
    with golden_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            INSERT INTO seasons (start_year, end_year, label)
                SELECT n, n + 1, 'g' || n FROM generate_series(1964, 2004) n;
            INSERT INTO players (id, first_name, last_name)
                VALUES (5200, 'Long', 'Career');
            INSERT INTO skater_season_stats
                (player_id, season_start_year, stat_scope, game_type, source_id,
                 games_played)
                SELECT 5200, n, 'TOTAL', 2, 1, 1 FROM generate_series(1964, 2004) n;
            """
        )
    try:
        yield golden_engine
    finally:
        with golden_engine.begin() as connection:
            connection.exec_driver_sql(
                """
                DELETE FROM players WHERE id = 5200;
                DELETE FROM seasons WHERE start_year BETWEEN 1964 AND 2004;
                """
            )


def test_history_returns_the_latest_forty_seasons_newest_first(long_career):
    response = request_api(long_career, "/api/players/5200/seasons")
    assert response.status_code == 200
    seasons = [row["season"] for row in response.json()]
    assert seasons == list(range(2004, 1964, -1))


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'{"birthDate":"2000-12-31","age":26}', id="year-difference"),
        pytest.param(b'{"birthDate":"2000-01-01","age":25}', id="one-too-few"),
        pytest.param(b'{"birthDate":"2000-01-01","age":null}', id="missing"),
        pytest.param(b'{"birthDate":null,"age":0}', id="invented"),
        pytest.param(b'{"birthDate":"2000-01-01","age":26.0}', id="not-an-integer"),
    ],
)
def test_age_check_rejects_a_wrong_age_before_masking(body):
    with pytest.raises(AssertionError):
        mask_ages(body, (date(2026, 6, 30),))


def test_age_check_masks_only_the_number():
    body = b'{"birthDate":"2000-07-01","age":25,"x":1},{"birthDate":null,"age":null}'
    assert mask_ages(body, (date(2026, 6, 30),)) == (
        b'{"birthDate":"2000-07-01","age":"<age>","x":1},{"birthDate":null,"age":null}'
    )


def test_team_contracts_lists_each_player_once(golden_engine):
    response = request_api(golden_engine, "/api/teams/101/contracts?season=2025")
    ids = [entry["player"]["id"] for entry in response.json()["contracts"]]
    assert 1110 in ids
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize(
    "term",
    ["%_", "_\\", "\\N"],
    ids=["percent-then-underscore", "underscore-then-backslash", "backslash"],
)
def test_search_treats_pattern_characters_as_ordinary_text(golden_engine, term):
    with dataset_variant(golden_engine, "literal-search-characters"):
        found = request_api(golden_engine, f"/api/search?q={quote(term)}").json()
        listed = request_api(golden_engine, f"/api/players?search={quote(term)}").json()
    assert [player["id"] for player in found["players"]] == [9001]
    assert [team["id"] for team in found["teams"]] == [9001]
    assert [player["id"] for player in listed["data"]] == [9001]


def test_player_listing_treats_a_lone_percent_sign_literally(golden_engine):
    """Only the listing accepts one character; longer terms also hold ``_`` or ``\\``."""
    with dataset_variant(golden_engine, "literal-search-characters"):
        listed = request_api(golden_engine, "/api/players?search=%25").json()
    assert [player["id"] for player in listed["data"]] == [9001]
