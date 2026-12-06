"""Finds businesses on OpenStreetMap (free, no account needed).

Nominatim turns a city name into an area; Overpass lists businesses in it that
match an OSM tag such as shop=clothes. Please keep volumes modest — these are
free community services.
"""
import requests
from django.conf import settings

from ..contacts import social_url
from ..models import AgentConfig, Campaign, Lead, Market, SearchRun, log, tag_label

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Public copies of the same service, tried in order when one is busy or down.
OVERPASS_URLS = [
    OVERPASS_URL,
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


class OverpassBusy(Exception):
    pass


class OverpassBadQuery(Exception):
    """The server rejected the query itself (HTTP 400): try a different query style."""


def run_overpass(query: str):
    """Run a query, falling back to the next server on overload (429/5xx), timeouts or connection errors."""
    problems = []
    for url in OVERPASS_URLS:
        try:
            # Give the server its full time limit (see overpass_query) before giving up on it.
            resp = requests.post(url, data={"data": query}, headers=_headers(), timeout=150)
        except requests.RequestException as exc:
            problems.append(f"{url.split('/')[2]}: {exc.__class__.__name__}")
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            problems.append(f"{url.split('/')[2]}: HTTP {resp.status_code}")
            continue
        if resp.status_code == 400:
            raise OverpassBadQuery(resp.text[:300])
        resp.raise_for_status()
        return resp.json()
    raise OverpassBusy("All map servers are busy right now (" + "; ".join(problems) + "). The agent will try again next check-in.")


def _headers():
    return {"User-Agent": settings.HTTP_USER_AGENT}


CITY_TYPES = {"city", "town", "municipality", "village", "state", "county", "administrative", "suburb", "borough"}


def cached_area_id(city: str, market: Market | None) -> int | None:
    """City boundary lookups rarely change, so remember them per country (saves time and is polite
    to the free Nominatim service)."""
    if market is not None:
        known = (market.area_ids or {}).get(city)
        if known:
            return known
    area_id = city_area_id(city)
    if area_id and market is not None:
        market.area_ids = {**(market.area_ids or {}), city: area_id}
        Market.objects.filter(pk=market.pk).update(area_ids=market.area_ids)
    return area_id


def city_area_id(city: str):
    """Find the OpenStreetMap boundary for a city. Only accepts real places (not shops or
    streets that happen to share the name), most important match first."""
    resp = requests.get(
        NOMINATIM_URL,
        params={"q": city, "format": "jsonv2", "limit": 10},
        headers=_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    places = [
        p for p in resp.json()
        if p.get("osm_type") == "relation"
        and (p.get("category") in {"boundary", "place"} or p.get("class") in {"boundary", "place"})
        and (p.get("addresstype") in CITY_TYPES or p.get("type") in CITY_TYPES)
    ]
    if not places:
        return None
    best = max(places, key=lambda p: float(p.get("importance") or 0))
    log(f"Searching inside: {best.get('display_name', city)[:150]}")
    return 3600000000 + int(best["osm_id"])


CONTACT_KEYS = ["website", "contact:website", "url", "email", "contact:email"]


QUERY_STYLES = ["union", "pattern", "plain"]  # union first: the format proven to work
_working_style = {"style": None}


def overpass_query(area_id: int, tag: str, limit: int, contactable_only: bool = False, style: str = "union") -> str:
    """Businesses with this tag and a name. With contactable_only, only ones that list a website or
    email, which is where emails come from.
    - union:   one lookup per contact key (the format proven to work; tried first)
    - pattern: one lookup using a key pattern (lighter, untested on the live server)
    - plain:   no contact filter at all (always valid; the website scan sorts it out)"""
    if tag.startswith("name~"):  # businesses whose NAME matches, for niches OpenStreetMap has no tag for
        regex = tag[5:].replace('"', "")
        base = f'["name"~"{regex}",i]'
    else:
        key, value = [part.strip() for part in tag.split("=", 1)]
        base = f'["{key}"="{value}"]["name"]'
    head = f"[out:json][timeout:90];area(id:{area_id})->.a;"
    tail = f"out center tags {limit};"
    if not contactable_only or style == "plain":
        return f"{head}nwr{base}(area.a);{tail}"
    if style == "union":
        parts = "".join(f'nwr{base}["{k}"](area.a);' for k in CONTACT_KEYS)
        return f"{head}({parts});{tail}"
    keys = "|".join(CONTACT_KEYS)  # colons are literal in the pattern
    return f'{head}nwr{base}[~"^({keys})$"~"."](area.a);{tail}'


def run_search(area_id: int, tag: str, limit: int, contactable_only: bool) -> dict:
    """Run the search in the first style the map server accepts, and remember which one works."""
    styles = QUERY_STYLES if contactable_only else ["plain"]
    if _working_style["style"] in styles:
        styles = [_working_style["style"]] + [s for s in styles if s != _working_style["style"]]
    last = None
    for style in styles:
        try:
            result = run_overpass(overpass_query(area_id, tag, limit, contactable_only, style))
        except OverpassBadQuery as exc:
            last = exc
            log(f"Map search format '{style}' was rejected; trying another.", "warning")
            continue
        _working_style["style"] = style
        return result
    raise OverpassBusy(f"The map server rejected every search format ({last}).")


OSM_SOCIAL_TAGS = {
    "instagram": ("contact:instagram", "instagram"),
    "facebook": ("contact:facebook", "facebook"),
    "linkedin": ("contact:linkedin", "linkedin"),
    "x": ("contact:twitter", "twitter", "contact:x"),
    "tiktok": ("contact:tiktok", "tiktok"),
}


def _first(tags, *keys):
    for key in keys:
        if tags.get(key):
            return tags[key].split(";")[0].strip()
    return ""


def parse_element(element: dict, city: str, tag: str) -> dict | None:
    tags = element.get("tags", {})
    name = tags.get("name", "").strip()
    if not name:
        return None
    website = _first(tags, "website", "contact:website", "url")
    if website and not website.startswith(("http://", "https://")):
        website = "http://" + website
    address = ", ".join(
        part for part in [tags.get("addr:housenumber", ""), tags.get("addr:street", ""), tags.get("addr:city", "")] if part
    )
    return {
        "name": name[:255],
        "category": tag_label(tag),
        "city": city,
        "address": address[:255],
        "phone": (_first(tags, "contact:whatsapp") or _first(tags, "phone", "contact:phone", "contact:mobile"))[:60],
        "whatsapp_confirmed": bool(_first(tags, "contact:whatsapp")),
        "socials": {
            network: url
            for network, keys in OSM_SOCIAL_TAGS.items()
            if (url := social_url(network, _first(tags, *keys)))
        },
        "website": website[:500],
        "email": _first(tags, "email", "contact:email")[:254],
        "source": "osm",
        "source_id": f"osm:{element.get('type')}/{element.get('id')}",
    }


def discover(city: str, tag: str, limit: int = 60, market: Market | None = None, contactable_only: bool | None = None,
             run: SearchRun | None = None) -> int:
    if contactable_only is None:
        contactable_only = AgentConfig.get().only_contactable
    if tag.startswith("niche="):
        return 0  # no OpenStreetMap tag for this niche; Foursquare covers it
    area_id = cached_area_id(city, market)
    if not area_id:
        log(f"Couldn't find the area for '{city}' on OpenStreetMap.", "warning")
        return 0
    result = run_search(area_id, tag, limit, contactable_only)
    created = 0
    for element in result.get("elements", []):
        data = parse_element(element, city, tag)
        if not data or Lead.objects.filter(source_id=data["source_id"]).exists():
            continue
        if Lead.objects.filter(name__iexact=data["name"], city__iexact=city).exists():
            continue
        _create_lead(data, market, run)
        created += 1
    log(f"Found {created} new businesses for {tag} in {city}.", "success" if created else "info")
    return created


def _create_lead(data: dict, market: Market | None, run: SearchRun | None = None):
    """Save a found business; an email from the listing counts only if its domain can receive mail."""
    from django.utils import timezone

    from .research import usable_email

    if data.get("email") and not usable_email(data["email"]):
        data["email"] = ""
    from ..regions import tz_for
    campaign = run.campaign if run is not None and run.campaign_id else None
    lead = Lead(market=market, search_run=run, campaign=campaign,
                timezone=tz_for(data.get("city", ""), market.timezone if market else ""), **data)
    if lead.email:
        lead.email_found_at = timezone.now()
    lead.save()
    return lead


def search_plan(config: AgentConfig, campaign: Campaign | None = None) -> list[tuple[Market, str, str]]:
    """Every (market, city, sector) combination, interleaved so each country and sector gets a turn
    instead of exhausting one city first. A campaign searches only its own countries and niche."""
    markets = list(campaign.markets.all()) if campaign else list(Market.objects.filter(enabled=True))
    longest = max((len(m.city_list) for m in markets), default=0)
    tags = campaign.tag_list if campaign else config.categories
    plan = []
    for i in range(longest):
        for t in range(len(tags)):
            for m, market in enumerate(markets):
                cities = market.city_list
                if i < len(cities) and tags:
                    # Shift the sector per country so back-to-back searches cover different
                    # countries AND different sectors, not one sector everywhere.
                    plan.append((market, cities[i], tags[(t + m) % len(tags)]))
    return plan


POOR_SECTOR_MIN_SCANNED = 30
POOR_SECTOR_RATE = 0.08


def sector_email_rates() -> dict:
    """Share of scanned businesses with an email, per sector (category word)."""
    from django.db.models import Count, Q

    rows = (
        Lead.objects.filter(kind="business", contacts_checked_at__isnull=False)
        .values("category")
        .annotate(scanned=Count("id"), with_email=Count("id", filter=~Q(email="")))
    )
    return {r["category"]: (r["scanned"], r["with_email"] / r["scanned"]) for r in rows if r["scanned"]}


SHARE_MIN_LEADS = 50


def sector_shares(days: int = 7) -> tuple[dict, int]:
    """How many business leads each sector produced recently, and the total."""
    import datetime

    from django.db.models import Count
    from django.utils import timezone

    since = timezone.now() - datetime.timedelta(days=days)
    rows = Lead.objects.filter(kind="business", created_at__gte=since).values("category").annotate(n=Count("id"))
    counts = {r["category"]: r["n"] for r in rows}
    return counts, sum(counts.values())


def is_crowded_sector(tag: str, shares: tuple[dict, int], max_share: int) -> bool:
    from . import foursquare

    counts, total = shares
    if total < SHARE_MIN_LEADS or max_share >= 100:
        return False
    n = sum(counts.get(c, 0) for c in {tag.split("=", 1)[-1].replace("_", " "), foursquare.search_words(tag)})
    return n / total > max_share / 100


def is_poor_sector(tag: str, rates: dict) -> bool:
    from . import foursquare

    for category in {tag.split("=", 1)[-1].replace("_", " "), foursquare.search_words(tag)}:
        scanned, rate = rates.get(category, (0, 1.0))
        if scanned >= POOR_SECTOR_MIN_SCANNED and rate < POOR_SECTOR_RATE:
            return True
    return False


MIN_RUNS_TO_JUDGE = 3


def search_averages() -> tuple[dict, dict]:
    """Average emails per finished search, by city and by sector: {name: (searches, average)}."""
    from django.db.models import Count, Q

    runs = (
        SearchRun.objects.filter(reported=True)
        .annotate(n=Count("leads"), emails=Count("leads", filter=~Q(leads__email="")))
        .filter(n__gt=0)
        .values("city", "tag", "emails")
    )
    by_city, by_tag = {}, {}
    for r in runs:
        by_city.setdefault(r["city"], []).append(r["emails"])
        by_tag.setdefault(r["tag"], []).append(r["emails"])
    avg = lambda d: {k: (len(v), sum(v) / len(v)) for k, v in d.items()}
    return avg(by_city), avg(by_tag)


def falls_short(city: str, tag: str, averages: tuple[dict, dict], minimum: int) -> bool:
    by_city, by_tag = averages
    for count, average in (by_city.get(city, (0, 0)), by_tag.get(tag, (0, 0))):
        if count >= MIN_RUNS_TO_JUDGE and average < minimum:
            return True
    return False


# Sectors known to publish emails often (the original list). New sectors are tried now and then and
# earn more searches only once their websites show emails.
def _core_sectors() -> set:
    from ..models import HIGH_VALUE_SECTORS

    return {t.strip() for t in HIGH_VALUE_SECTORS.splitlines()[:29] if t.strip()}


CORE_PRIOR, NEW_PRIOR = 0.35, 0.10
EXPLORE_EVERY = 5          # 1 search in 5 tries a new or untested sector
LOOKAHEAD = 60             # how far ahead in the rotation to look for the best next search
RATE_MIN_SCANNED = 15
_explore_counter = {"n": 0}


def expected_rate(tag: str, rates: dict, core: set) -> float:
    from . import foursquare

    best = None
    for category in {tag.split("=", 1)[-1].replace("_", " "), foursquare.search_words(tag)}:
        scanned, rate = rates.get(category, (0, 0))
        if scanned >= RATE_MIN_SCANNED:
            best = max(best or 0, rate)
    if best is not None:
        return best
    return CORE_PRIOR if tag in core else NEW_PRIOR


def pick_search(plan, candidates: list, rates: dict) -> int:
    """Mostly take the search with the best expected email rate among the next few in rotation;
    every few searches take the next one in turn so new sectors still get tried."""
    if not candidates:
        return 0
    _explore_counter["n"] += 1
    if _explore_counter["n"] % EXPLORE_EVERY == 0:
        return candidates[0]
    core = _core_sectors()
    window = candidates[:LOOKAHEAD]
    return max(window, key=lambda i: (expected_rate(plan[i][2], rates, core), -window.index(i)))


_cursors: dict = {}


def campaign_cursor(campaign, size: int) -> int:
    return _cursors.get(campaign.pk, 0) % max(1, size)


def discover_next(config: AgentConfig | None = None, limit: int = 60) -> int:
    """Search the next country/city/sector in rotation, on Foursquare (when set up and within the
    monthly free allowance) and on OpenStreetMap."""
    from . import foursquare

    config = config or AgentConfig.get()
    from . import campaigns
    campaign = campaigns.next_to_search()
    if campaign is None and Campaign.objects.filter(active=True).exists():
        return 0  # every live campaign has enough leads in stock
    plan = search_plan(config, campaign)
    if campaign:
        config.discovery_cursor = campaign_cursor(campaign, len(plan))
    if not plan:
        log("Enable at least one market (Markets page) and add sectors in Settings so the agent can find businesses.", "warning")
        return 0
    all_rates = sector_email_rates()
    rates = all_rates if config.skip_poor_sectors else {}
    shares = sector_shares()
    # Pick the next search in turn, preferring (1) sectors that show emails and aren't already
    # over-represented, then (2) any sector that shows emails, then (3) simply the next one.
    order = [(config.discovery_cursor + i) % len(plan) for i in range(len(plan))]
    averages = search_averages() if config.min_emails_per_search else ({}, {})
    good = [
        i for i in order
        if not (rates and is_poor_sector(plan[i][2], rates))
        and not falls_short(plan[i][1], plan[i][2], averages, config.min_emails_per_search)
    ]
    balanced = [i for i in good if not is_crowded_sector(plan[i][2], shares, config.max_sector_share)]
    config.discovery_cursor = pick_search(plan, balanced or good or order, all_rates)
    market, city, tag = plan[config.discovery_cursor]
    run = SearchRun.objects.create(market=market, city=city, tag=tag, campaign=campaign)
    found = 0
    if foursquare.available(config):
        try:
            found += foursquare.discover(city, tag, market, run=run)
        except (foursquare.FoursquareError, requests.RequestException) as exc:
            log(f"Foursquare: {exc}", "warning")
    try:
        found += discover(city, tag, max(limit, config.search_size), market=market,
                          contactable_only=config.only_contactable, run=run)
    except OverpassBusy:
        if not found:
            run.delete()
        # Move on rather than repeating this exact search (and its Foursquare call) every minute;
        # it comes round again later in the rotation.
        config.discovery_cursor = (config.discovery_cursor + 1) % len(plan)
        if campaign:
            _cursors[campaign.pk] = config.discovery_cursor
        else:
            config.save(update_fields=["discovery_cursor"])
        raise
    run.businesses = found
    run.save(update_fields=["businesses"])
    config.discovery_cursor = (config.discovery_cursor + 1) % len(plan)
    if campaign:
        _cursors[campaign.pk] = config.discovery_cursor
    else:
        config.save(update_fields=["discovery_cursor"])
    return found
