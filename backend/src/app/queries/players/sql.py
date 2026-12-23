"""PostgreSQL queries for players."""

PLAYER_IDENTITY_SQL = """
SELECT p.id, p.first_name, p.last_name,
    CONCAT_WS(' ', p.first_name, p.last_name) full_name, p.birth_date,
    CASE WHEN p.birth_date IS NULL THEN NULL
         ELSE EXTRACT(YEAR FROM age(CURRENT_DATE, p.birth_date))::int END age,
    p.primary_position, p.shoots_catches, p.nationality, p.active,
    p.roster_status::text roster_status,
    t.id team_id, t.nhl_team_id, t.abbreviation, t.name team_name,
    t.city team_city, t.active team_active
FROM players p
LEFT JOIN LATERAL (
    SELECT pts.team_id FROM player_team_stints pts
    WHERE pts.player_id = p.id
    ORDER BY pts.season_start_year DESC, (pts.departed_on IS NULL) DESC,
             pts.departed_on DESC NULLS LAST, pts.joined_on DESC NULLS LAST,
             pts.id DESC LIMIT 1
) latest ON true
LEFT JOIN teams t ON t.id = latest.team_id
WHERE p.id = :player_id
"""


GOALIE_SQL = """
        WITH basic AS (
          SELECT SUM(g.games_played)::int games_played, SUM(g.wins)::int wins,
            SUM(g.losses)::int losses, SUM(g.overtime_losses)::int overtime_losses,
            SUM(g.shots_against)::int shots_against, SUM(g.saves)::int saves,
            CASE WHEN SUM(g.shots_against) > 0 THEN SUM(g.saves)::float / SUM(g.shots_against) END save_percentage,
            SUM(g.goals_against)::int goals_against, SUM(g.time_on_ice_seconds)::int time_on_ice_seconds,
            CASE WHEN SUM(g.time_on_ice_seconds) > 0 THEN SUM(g.goals_against) * 3600.0 / SUM(g.time_on_ice_seconds) END gaa,
            SUM(g.shutouts)::int shutouts
          FROM goalie_season_stats g WHERE g.player_id=:player_id AND g.season_start_year=:season AND g.game_type=2
            AND (g.stat_scope='TOTAL' OR NOT EXISTS (SELECT 1 FROM goalie_season_stats x WHERE x.player_id=g.player_id AND x.season_start_year=g.season_start_year AND x.game_type=2 AND x.stat_scope='TOTAL'))
        ), advanced AS (
          SELECT SUM(a.expected_goals_against)::float xga, SUM(a.goals_against)::float ga
          FROM goalie_advanced_season_stats a WHERE a.player_id=:player_id AND a.season_start_year=:season AND a.game_type=2 AND a.situation='all'
            AND (a.stat_scope='TOTAL' OR NOT EXISTS (SELECT 1 FROM goalie_advanced_season_stats x WHERE x.player_id=a.player_id AND x.season_start_year=a.season_start_year AND x.game_type=2 AND x.situation=a.situation AND x.stat_scope='TOTAL'))
        ) SELECT *, CASE WHEN xga IS NOT NULL AND ga IS NOT NULL THEN xga-ga END gsae FROM basic CROSS JOIN advanced
        """


PLAYER_SEASONS_SQL = """SELECT DISTINCT season_start_year season FROM (
                 SELECT season_start_year FROM skater_season_stats WHERE player_id=:player_id AND game_type=2
                 UNION SELECT season_start_year FROM goalie_season_stats WHERE player_id=:player_id AND game_type=2
               ) history ORDER BY season DESC LIMIT 40"""


SEARCH_PLAYERS_SQL = "SELECT id FROM players WHERE CONCAT_WS(' ', first_name, last_name) ILIKE :q ORDER BY active DESC, last_name, first_name, id LIMIT :limit"
