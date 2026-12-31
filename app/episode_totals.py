"""Count regular seasons on both sides of a series request."""
from typing import Literal

SPECIALS_SEASON = 0
Statistic = Literal["episodeCount", "episodeFileCount"]


def count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def regular(show: dict, field: Statistic = "episodeCount") -> int | None:
    """Remove specials only when the season breakdown proves they were included.

    Sonarr can include an acquired Christmas special in the series total even
    when nobody asked for specials. Partial season data or a total that already
    excludes them must never lead to a smaller target and a premature arrival.
    """
    total = _statistic(show, field)
    seasons = show.get("seasons")
    if total is None or not isinstance(seasons, list):
        return total
    breakdown = {}
    for season in seasons:
        if not isinstance(season, dict):
            return total
        number = count(season.get("seasonNumber"))
        episodes = _statistic(season, field)
        if number is None or number in breakdown or episodes is None:
            return total
        breakdown[number] = episodes
    if sum(breakdown.values()) != total:
        return total
    return total - breakdown.get(SPECIALS_SEASON, 0)


def _statistic(row: dict, field: Statistic) -> int | None:
    stats = row.get("statistics")
    return count(stats.get(field)) if isinstance(stats, dict) else None
