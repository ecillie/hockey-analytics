"""A renamed player's stored MoneyPuck link takes the new source name."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.backend.test_moneypuck_stale_rows import (
    count_identities,
    link,
    persist,
    stat,
)

pytestmark = pytest.mark.integration


def links(database: Engine) -> dict[tuple[str, str], tuple[str | None, datetime]]:
    """Each link as (source, external id) with its name and write time."""
    query = """
        SELECT sources.code, links.external_id, links.source_name, links.updated_at
        FROM player_external_ids links
        JOIN data_sources sources ON sources.id = links.source_id
    """
    with database.connect() as connection:
        return {
            (source, external_id): (name, updated_at)
            for source, external_id, name, updated_at in connection.execute(text(query))
        }


def rename(database: Engine, external_id: str, name: str) -> None:
    """Store an earlier name on a MoneyPuck link, as before a rename."""
    statement = """
        UPDATE player_external_ids SET source_name = :name
        WHERE external_id = :external_id
          AND source_id = (SELECT id FROM data_sources WHERE code = 'moneypuck')
    """
    with database.begin() as connection:
        connection.execute(text(statement), {"name": name, "external_id": external_id})


def test_a_renamed_player_link_takes_the_new_name(migrated_database):
    persist(stat("1"), stat("2"))
    rename(migrated_database, "1", "Former One")
    rename(migrated_database, "2", "Former Two")
    before = links(migrated_database)
    identities = count_identities(migrated_database)

    persist(stat("1"), stat("2"))

    after = links(migrated_database)
    for external_id in ("1", "2"):
        name, updated_at = after["moneypuck", external_id]
        assert name == f"Player {external_id}"
        assert updated_at > before["moneypuck", external_id][1]
    assert count_identities(migrated_database) == identities


def test_only_renamed_moneypuck_links_are_rewritten(migrated_database):
    persist(stat("1"), stat("2"))
    link(migrated_database, "1", source="nhl", player_of="1")
    rename(migrated_database, "2", "Former Two")
    before = links(migrated_database)
    identities = count_identities(migrated_database)

    persist(stat("1"), stat("2"))

    after = links(migrated_database)
    assert after["moneypuck", "1"] == before["moneypuck", "1"]
    assert after["nhl", "1"] == before["nhl", "1"]
    assert count_identities(migrated_database) == identities
