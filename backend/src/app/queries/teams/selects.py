"""PostgreSQL queries for teams."""

from sqlalchemy import (
    BigInteger,
    Text,
    and_,
    bindparam,
    case,
    cast,
    func,
    select,
    true,
)

from app.db.models import (
    Contract,
    ContractSeason,
    Player,
    PlayerTeamStint,
    Season,
    Team,
)
from app.queries import shared

_TEAM_COLUMNS = (
    Team.id,
    Team.nhl_team_id,
    Team.abbreviation,
    Team.name.label("team_name"),
    Team.city.label("team_city"),
    Team.active.label("team_active"),
)


TEAM = select(*_TEAM_COLUMNS).where(Team.id == bindparam("team_id"))


TEAMS = select(*_TEAM_COLUMNS).where(Team.active).order_by(Team.name, Team.id)


# Unlike the player identity lookup, this order has no joined_on term.
_LATEST_STINT = shared.latest_stint(
    PlayerTeamStint.season_start_year.desc(),
    PlayerTeamStint.departed_on.is_(None).desc(),
    PlayerTeamStint.departed_on.desc().nulls_last(),
    PlayerTeamStint.id.desc(),
)

ROSTER_COUNTS = (
    select(
        cast(Player.roster_status, Text).label("roster_status"),
        func.count().label("count"),
    )
    .select_from(Player)
    .join(_LATEST_STINT, true())
    .where(_LATEST_STINT.c.team_id == bindparam("team_id"))
    .group_by(Player.roster_status)
)


_BURIED_CAP_HIT = func.greatest(
    ContractSeason.cap_hit_cents - bindparam("buried_relief_cents"), 0
)

CAP = (
    select(
        Season.salary_cap_cents,
        cast(
            func.coalesce(
                func.sum(ContractSeason.cap_hit_cents).filter(
                    Player.roster_status == "ACTIVE"
                ),
                0,
            ),
            BigInteger,
        ).label("active_cap"),
        cast(
            func.coalesce(
                func.sum(ContractSeason.cap_hit_cents).filter(
                    Player.roster_status == "LTIR"
                ),
                0,
            ),
            BigInteger,
        ).label("ltir_cap"),
        cast(
            func.coalesce(
                func.sum(_BURIED_CAP_HIT).filter(Player.roster_status == "MINORS"),
                0,
            ),
            BigInteger,
        ).label("minors_cap"),
        cast(
            func.coalesce(
                func.sum(
                    case(
                        (Player.roster_status == "MINORS", _BURIED_CAP_HIT),
                        else_=ContractSeason.cap_hit_cents,
                    )
                ),
                0,
            ),
            BigInteger,
        ).label("total_cap"),
    )
    .select_from(Season)
    .outerjoin(
        ContractSeason,
        and_(
            ContractSeason.season_start_year == Season.start_year,
            ContractSeason.owning_team_id == bindparam("team_id"),
        ),
    )
    .outerjoin(Contract, Contract.id == ContractSeason.contract_id)
    .outerjoin(Player, Player.id == Contract.player_id)
    .where(Season.start_year == bindparam("season"))
    .group_by(Season.salary_cap_cents)
)


SEARCH_TEAMS = (
    select(*_TEAM_COLUMNS)
    .where(
        func.concat_ws(" ", Team.city, Team.name, Team.abbreviation).ilike(
            bindparam("q")
        )
    )
    .order_by(Team.active.desc(), Team.name, Team.id)
    .limit(bindparam("limit"))
)
