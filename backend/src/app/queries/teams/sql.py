"""PostgreSQL queries for teams."""

TEAM_SQL = """
SELECT id, nhl_team_id, abbreviation, name team_name, city team_city,
       active team_active
FROM teams WHERE id = :team_id
"""


TEAMS_SQL = "SELECT id, nhl_team_id, abbreviation, name team_name, city team_city, active team_active FROM teams WHERE active ORDER BY name, id"


ROSTER_COUNTS_SQL = """SELECT p.roster_status::text roster_status, COUNT(*) count
               FROM players p JOIN LATERAL (
                 SELECT team_id FROM player_team_stints pts WHERE pts.player_id = p.id
                 ORDER BY season_start_year DESC, (departed_on IS NULL) DESC,
                          departed_on DESC NULLS LAST, pts.id DESC LIMIT 1
               ) stint ON true WHERE stint.team_id = :team_id GROUP BY p.roster_status"""


CAP_SQL = """SELECT s.salary_cap_cents,
             COALESCE(SUM(cs.cap_hit_cents) FILTER (WHERE p.roster_status='ACTIVE'),0)::bigint active_cap,
             COALESCE(SUM(cs.cap_hit_cents) FILTER (WHERE p.roster_status='LTIR'),0)::bigint ltir_cap,
             COALESCE(SUM(GREATEST(cs.cap_hit_cents - :buried_relief_cents, 0))
                 FILTER (WHERE p.roster_status='MINORS'),0)::bigint minors_cap,
             COALESCE(SUM(CASE WHEN p.roster_status='MINORS'
                 THEN GREATEST(cs.cap_hit_cents - :buried_relief_cents, 0)
                 ELSE cs.cap_hit_cents END),0)::bigint total_cap
           FROM seasons s LEFT JOIN contract_seasons cs ON cs.season_start_year=s.start_year AND cs.owning_team_id=:team_id
           LEFT JOIN contracts c ON c.id=cs.contract_id LEFT JOIN players p ON p.id=c.player_id
           WHERE s.start_year=:season GROUP BY s.salary_cap_cents"""


SEARCH_TEAMS_SQL = """SELECT id, nhl_team_id, abbreviation, name team_name, city team_city, active team_active FROM teams
                              WHERE CONCAT_WS(' ', city, name, abbreviation) ILIKE :q ORDER BY active DESC, name, id LIMIT :limit"""
