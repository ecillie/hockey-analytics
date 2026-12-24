"""PostgreSQL queries for contracts."""

from sqlalchemy import bindparam, select

from app.db.models import Contract, ContractSeason, Team

CONTRACT = (
    select(
        Contract.id,
        Contract.player_id,
        Contract.signed_on,
        Contract.start_season,
        Contract.end_season,
        Contract.term_years,
        Contract.contract_type,
        Contract.expiry_status,
        Contract.total_value_cents,
        Contract.average_value_cents,
        Contract.is_entry_level,
        Team.id.label("signing_team_id"),
        Team.nhl_team_id.label("signing_nhl_team_id"),
        Team.abbreviation.label("signing_abbreviation"),
        Team.name.label("signing_team_name"),
        Team.city.label("signing_team_city"),
        Team.active.label("signing_team_active"),
    )
    .select_from(Contract)
    .outerjoin(Team, Team.id == Contract.signing_team_id)
    .where(Contract.player_id == bindparam("player_id"))
    .order_by(
        bindparam("current_season")
        .between(Contract.start_season, Contract.end_season)
        .desc(),
        Contract.end_season.desc(),
        Contract.signed_on.desc().nulls_last(),
        Contract.id.desc(),
    )
    .limit(1)
)


CONTRACT_SEASONS = (
    select(
        ContractSeason.season_start_year,
        ContractSeason.base_salary_cents,
        ContractSeason.signing_bonus_cents,
        ContractSeason.performance_bonus_cents,
        ContractSeason.total_cash_cents,
        ContractSeason.cap_hit_cents,
        ContractSeason.cap_percentage,
        ContractSeason.is_slide,
        Team.id.label("team_id"),
        Team.nhl_team_id,
        Team.abbreviation,
        Team.name.label("team_name"),
        Team.city.label("team_city"),
        Team.active.label("team_active"),
    )
    .select_from(ContractSeason)
    .outerjoin(Team, Team.id == ContractSeason.owning_team_id)
    .where(ContractSeason.contract_id == bindparam("contract_id"))
    .order_by(ContractSeason.season_start_year)
)


CONTRACT_PLAYERS = (
    select(Contract.player_id)
    .distinct()
    .select_from(Contract)
    .join(ContractSeason, ContractSeason.contract_id == Contract.id)
    .where(
        ContractSeason.owning_team_id == bindparam("team_id"),
        ContractSeason.season_start_year == bindparam("season"),
    )
    .order_by(Contract.player_id)
)
