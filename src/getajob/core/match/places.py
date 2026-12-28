"""Understand location text offline: 'Bengaluru', 'DL, India', 'Remote - USA'.

Anything not recognised stays unknown; it is never treated as a mismatch.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

import geonamescache
import pycountry

from getajob.core.search.schema import JobSearch

_COUNTRY_ALIASES = {
    "uk": "GB", "u.k.": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "northern ireland": "GB", "great britain": "GB", "us": "US", "u.s.": "US", "u.s.a.": "US",
    "america": "US", "uae": "AE", "south korea": "KR", "north korea": "KP", "russia": "RU",
    "turkey": "TR", "türkiye": "TR", "czech republic": "CZ", "vietnam": "VN", "taiwan": "TW",
    "iran": "IR", "bolivia": "BO", "venezuela": "VE", "tanzania": "TZ", "moldova": "MD",
    "ivory coast": "CI", "holland": "NL", "hong kong": "HK",
}  # fmt: skip
_REMOTE = re.compile(r"\b(remote|work from home|wfh|anywhere|worldwide)\b", re.I)
_SPLIT = re.compile(r"[,/|()&]|\s[-–]\s|\s?\b(?:or|and)\b\s?|(?<=\w)-(?=remote\b)|\bhybrid\b", re.I)


_COUNTRY_PREFIX = re.compile(r"\b([A-Z]{2})-\s?(?=[A-Z])")  # "US-NYC" -> "US, NYC"


def _fold(text: str) -> str:
    """Without accents. Other scripts are kept: dropping them would leave stray letters."""
    if text.isascii():
        return " ".join(text.casefold().split())
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


@lru_cache(maxsize=1)
def _every_city() -> dict[str, dict]:
    return geonamescache.GeonamesCache(min_city_population=15000).get_cities()


@lru_cache(maxsize=1)
def _cities() -> dict[str, list[tuple[int, str, str]]]:
    """Folded name -> [(population, city id, country)], largest first."""
    index: dict[str, list[tuple[int, str, str]]] = {}
    for city_id, city in _every_city().items():
        entry = (city["population"], city_id, city["countrycode"])
        for name in {_fold(n) for n in [city["name"], *city["alternatenames"]]}:
            if len(name) > 2:  # "N/A" and "na" are not places
                index.setdefault(name, []).append(entry)
    for entries in index.values():
        entries.sort(reverse=True)
    return index


@lru_cache(maxsize=1)
def _regions() -> dict[str, set[tuple[str, str]]]:
    """Folded state or province name -> {(subdivision code, country)}."""
    index: dict[str, set[tuple[str, str]]] = {}
    for region in pycountry.subdivisions:
        if len(_fold(region.name)) > 2:
            index.setdefault(_fold(region.name), set()).add((region.code, region.country_code))
    return index


@lru_cache(maxsize=4096)
def _country(part: str) -> str | None:
    key = part.casefold().strip()
    if key in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[key]
    if len(key) < 3:
        return None  # two letters are ambiguous: CA is California and Canada
    try:
        return pycountry.countries.lookup(key).alpha_2
    except LookupError:
        return None


@dataclass(frozen=True)
class Place:
    cities: frozenset[str] = frozenset()  # GeoNames ids
    regions: frozenset[str] = frozenset()  # ISO 3166-2 codes
    countries: frozenset[str] = frozenset()  # ISO 3166-1 alpha-2
    remote: bool = False


@lru_cache(maxsize=8192)
def parse_place(text: str) -> Place:
    """One location string. It may name several cities: 'Pune, Gurugram, India'."""
    text = _COUNTRY_PREFIX.sub(r"\1, ", text)
    remote = bool(_REMOTE.search(text))
    parts = [p.strip(" .-") for p in _SPLIT.split(_REMOTE.sub(" ", text))]
    parts = [p for p in parts if p]
    countries = {c for p in parts if (c := _country(p))}
    rest = [p for p in parts if not _country(p)]
    named = set(countries)  # countries stated outright restrict how the other parts are read

    cities: set[str] = set()
    regions: set[str] = set()
    codes = [p for p in rest if re.fullmatch(r"[A-Z]{2}", p)]
    for part in (p for p in rest if p not in codes):
        found = _cities().get(_fold(part), [])
        found = [c for c in found if not named or c[2] in named]
        areas = {r for r in _regions().get(_fold(part), set()) if not named or r[1] in named}
        if found:
            cities.add(found[0][1])
            countries.add(found[0][2])
        if areas and (named or not found) and len({c for _, c in areas}) == 1:
            regions |= {code for code, _ in areas}
            countries |= {c for _, c in areas}
    for code in codes:
        likely = countries or {"US"}
        states = {f"{c}-{code}" for c in likely | {"US"} if _subdivision(f"{c}-{code}")}
        exact = {s for s in states if s[:2] in countries}
        if exact or (states and not countries):
            regions |= exact or states
            countries |= {s[:2] for s in exact or states}
        elif not countries and pycountry.countries.get(alpha_2=code):
            countries.add(code)
    return Place(frozenset(cities), frozenset(regions), frozenset(countries), remote)


def _subdivision(code: str) -> bool:
    return pycountry.subdivisions.get(code=code) is not None


@lru_cache(maxsize=8192)
def display_place(text: str) -> str:
    """'DL, India' -> 'Delhi, India'. Other text is returned unchanged."""
    match = re.fullmatch(r"([A-Z]{2}), ?(.+)", text)
    country = _country(match[2]) if match else None
    region = pycountry.subdivisions.get(code=f"{country}-{match[1]}") if country else None
    if not region:
        return text
    name = unicodedata.normalize("NFKD", region.name).encode("ascii", "ignore").decode()
    return f"{name or region.name}, {match[2]}"


@dataclass(frozen=True)
class LocationFit:
    status: Literal["match", "elsewhere", "unknown"]
    rank: int = 0  # position in the user's list; 0 is most wanted


def _covers(wanted: str, job: Place) -> bool:
    target = parse_place(wanted)
    if target.cities or target.regions:
        # A city-state such as Delhi is both, and boards give either one.
        return bool(target.cities & job.cities or _areas(wanted, target) & job.regions)
    return bool(target.countries & job.countries)


def _areas(text: str, place: Place) -> set[str]:
    names = {_fold(p) for p in _SPLIT.split(text)}
    codes = {code for n in names for code, c in _regions().get(n, set()) if c in place.countries}
    return set(place.regions) | codes


def is_remote(locations: list[str], work_mode: str | None) -> bool:
    return work_mode == "remote" or any(parse_place(x).remote for x in locations)


def covered_by(places: list[str], locations: list[str]) -> bool:
    """True if any job location lies in any of the given places."""
    jobs = [parse_place(p) for loc in locations for p in loc.split(";")]
    return any(_covers(place, job) for place in places for job in jobs)


NEARBY_KM = 50


@lru_cache(maxsize=256)
def _around(place: str) -> frozenset[str]:
    """Ids of the cities within commuting distance of the cities named."""
    every = _every_city()
    found = set()
    for city_id in parse_place(place).cities:
        lat, lon = every[city_id]["latitude"], every[city_id]["longitude"]
        for other_id, other in every.items():
            north = (other["latitude"] - lat) * 111.2
            east = (other["longitude"] - lon) * 111.2 * math.cos(math.radians(lat))
            if math.hypot(north, east) <= NEARBY_KM:
                found.add(other_id)
    return frozenset(found)


def near(place: str, locations: list[str]) -> bool:
    """In the place, or in a town close to it."""
    if covered_by([place], locations):
        return True
    around = _around(place)
    return any(parse_place(p).cities & around for loc in locations for p in loc.split(";"))


def location_fit(locations: list[str], work_mode: str | None, search: JobSearch) -> LocationFit:
    wanted = search.locations.values if search.locations else []
    modes = search.work_modes.values if search.work_modes else []
    if not wanted:
        return LocationFit("match")
    jobs = [parse_place(p) for loc in locations for p in loc.split(";")]
    known = {c for j in jobs for c in j.countries}
    if is_remote(locations, work_mode) and (not modes or "remote" in modes):
        # Remote jobs are usually tied to a country, so "Remote - USA" is not remote for everyone.
        home = {c for w in wanted for c in parse_place(w).countries}
        if not known or not home or known & home:
            return LocationFit("match")
        return LocationFit("elsewhere")
    for rank, place in enumerate(wanted):
        if any(_covers(place, job) for job in jobs):
            return LocationFit("match", rank)
    if search.locations.strength != "must":  # someone firm means that place and no other
        for rank, place in enumerate(wanted):
            if near(place, locations):
                return LocationFit("match", rank)
    recognised = jobs and all(j.countries for j in jobs)
    return LocationFit("elsewhere" if recognised else "unknown")
