"""PostgreSQL queries for contracts."""

CONTRACT_SQL = """
SELECT c.id, c.player_id, c.signed_on, c.start_season, c.end_season,
    c.term_years, c.contract_type, c.expiry_status, c.total_value_cents,
    c.average_value_cents, c.is_entry_level,
    t.id signing_team_id, t.nhl_team_id signing_nhl_team_id,
    t.abbreviation signing_abbreviation, t.name signing_team_name,
    t.city signing_team_city, t.active signing_team_active
FROM contracts c LEFT JOIN teams t ON t.id = c.signing_team_id
WHERE c.player_id = :player_id
ORDER BY (:current_season BETWEEN c.start_season AND c.end_season) DESC,
         c.end_season DESC, c.signed_on DESC NULLS LAST, c.id DESC
LIMIT 1
"""


CONTRACT_SEASONS_SQL = """
SELECT cs.season_start_year, cs.base_salary_cents, cs.signing_bonus_cents,
    cs.performance_bonus_cents, cs.total_cash_cents, cs.cap_hit_cents,
    cs.cap_percentage, cs.is_slide,
    t.id team_id, t.nhl_team_id, t.abbreviation, t.name team_name,
    t.city team_city, t.active team_active
FROM contract_seasons cs LEFT JOIN teams t ON t.id = cs.owning_team_id
WHERE cs.contract_id = :contract_id ORDER BY cs.season_start_year
"""


CONTRACT_PLAYERS_SQL = """SELECT c.player_id FROM contracts c JOIN contract_seasons cs ON cs.contract_id=c.id
                           WHERE cs.owning_team_id=:team_id AND cs.season_start_year=:season ORDER BY c.player_id"""
