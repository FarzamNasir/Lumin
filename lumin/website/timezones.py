"""The time zones people can choose from, named after the cities they know."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from importlib.resources import files
from zoneinfo import ZoneInfo

ELSEWHERE = "Other"


@dataclass(frozen=True)
class Zone:
    name: str  # "Asia/Kolkata"
    city: str  # "Kolkata"
    # Names that some browsers and older settings still use, such as "Asia/Calcutta".
    old_names: tuple[str, ...] = ()


@lru_cache
def regions() -> dict[str, list[Zone]]:
    """Every city, by region and in alphabetical order."""
    data = files("tzdata") / "zoneinfo"
    lines = (data / "zone.tab").read_text(encoding="utf-8").splitlines()
    names = {line.split("\t")[2] for line in lines if line and not line.startswith("#")}
    renamed = dict(
        reversed(line.split()[1:3])
        for line in (data / "tzdata.zi").read_text(encoding="utf-8").splitlines()
        if line.startswith("L ")
    )
    old_names: dict[str, list[str]] = defaultdict(list)
    for old, new in renamed.items():
        while new not in names and new in renamed:
            new = renamed[new]
        if old not in names and new in names:
            old_names[new].append(old)

    found: dict[str, list[Zone]] = defaultdict(list)
    for name in names:
        region, _, place = name.partition("/")
        found[region].append(Zone(name, _city(place), tuple(sorted(old_names[name]))))
    ordered = {
        region: sorted(found[region], key=lambda zone: zone.city.casefold())
        for region in sorted(found)
    }
    return ordered | {ELSEWHERE: [Zone("UTC", "UTC", ("Etc/UTC", "Etc/GMT", "GMT"))]}


@lru_cache
def _by_name() -> dict[str, Zone]:
    zones = [zone for region in regions().values() for zone in region]
    return {name: zone for zone in zones for name in (zone.name, *zone.old_names)}


def find_zone(name: str) -> Zone | None:
    """The zone with this name, whether it's the current name or an old one."""
    return _by_name().get(name)


def city_of(name: str) -> str:
    zone = find_zone(name)
    return zone.city if zone else _city(name.rpartition("/")[2])


def choices(now: datetime) -> list[tuple[str, list[tuple[Zone, str]]]]:
    """Every zone for a list on a page, by region, such as "Kolkata (UTC+5:30)"."""
    return [
        (region, [(zone, f"{zone.city} ({offset(zone.name, now)})") for zone in zones])
        for region, zones in regions().items()
    ]


def offset(name: str, now: datetime) -> str:
    """How far this zone is from UTC today, such as "UTC+5:30"."""
    difference = now.astimezone(UTC).astimezone(ZoneInfo(name)).utcoffset() or timedelta()
    minutes = round(difference.total_seconds() / 60)
    if not minutes:
        return "UTC"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'+' if minutes > 0 else '-'}{hours}" + (f":{rest:02}" if rest else "")


def _city(place: str) -> str:
    """ "Argentina/Buenos_Aires" becomes "Buenos Aires, Argentina"."""
    *wider, city = place.replace("_", " ").split("/")
    return ", ".join([city, *wider])
