"""Roster player name parsing."""


def extract_roster_player_name(first_name: str | None, last_name: str | None) -> str:
    first = "" if first_name is None else first_name
    last = "" if last_name is None else last_name
    return f"{first} {last}".strip()
