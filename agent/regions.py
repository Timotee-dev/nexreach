"""Time zones for cities, and the three sending regions used to rotate through the day."""

# City -> IANA time zone, for countries that span several (the Market only stores one).
CITY_TZ = {
    # United States
    "New York": "America/New_York", "Boston": "America/New_York", "Philadelphia": "America/New_York",
    "Washington": "America/New_York", "Atlanta": "America/New_York", "Miami": "America/New_York",
    "Orlando": "America/New_York", "Tampa": "America/New_York", "Charlotte": "America/New_York",
    "Raleigh": "America/New_York", "Jacksonville": "America/New_York", "Pittsburgh": "America/New_York",
    "Columbus": "America/New_York", "Indianapolis": "America/Indiana/Indianapolis",
    "Chicago": "America/Chicago", "Houston": "America/Chicago", "Dallas": "America/Chicago",
    "Austin": "America/Chicago", "San Antonio": "America/Chicago", "Nashville": "America/Chicago",
    "Minneapolis": "America/Chicago", "Kansas City": "America/Chicago",
    "Denver": "America/Denver", "Salt Lake City": "America/Denver", "Phoenix": "America/Phoenix",
    "Los Angeles": "America/Los_Angeles", "San Diego": "America/Los_Angeles",
    "San Francisco": "America/Los_Angeles", "Seattle": "America/Los_Angeles",
    "Portland": "America/Los_Angeles", "Las Vegas": "America/Los_Angeles", "Sacramento": "America/Los_Angeles",
    # Canada
    "Toronto": "America/Toronto", "Ottawa": "America/Toronto", "Hamilton": "America/Toronto",
    "Montreal": "America/Toronto", "Halifax": "America/Halifax", "Winnipeg": "America/Winnipeg",
    "Calgary": "America/Edmonton", "Edmonton": "America/Edmonton",
    "Vancouver": "America/Vancouver", "Victoria": "America/Vancouver",
}

EAST_US = {"America/New_York", "America/Chicago", "America/Indiana/Indianapolis", "America/Detroit"}

REGION_LABELS = {1: "UK & UAE", 2: "US East", 3: "US West & Canada"}


def tz_for(city: str, market_tz: str = "") -> str:
    """Time zone for a lead's city ('Houston, United States' or 'Houston'); falls back to the country's."""
    name = (city or "").split(",")[0].strip()
    return CITY_TZ.get(name) or market_tz or ""


def region_for(country: str, tz: str) -> int:
    """1 = UK/UAE (and anywhere else), 2 = US East & Central, 3 = US West & Mountain, and all of Canada."""
    if country == "Canada":
        return 3
    if country == "United States":
        return 2 if tz in EAST_US else 3
    return 1
