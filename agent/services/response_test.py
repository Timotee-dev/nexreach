"""Response test: I send one short enquiry BY HAND on Instagram or WhatsApp, log how long the business
takes to reply, and the honest result becomes the opening of the follow-up to the owner.

NexReach never sends an Instagram or WhatsApp message and never automates those apps. It only writes the
text, shows a link I tap myself, and records the times I log."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Q
from django.utils import timezone

from ..contacts import dm_link, whatsapp_digits, whatsapp_url
from ..models import AgentConfig, Lead, Message, ResponseTest, Suppression, log
from . import campaigns, llm, research

LAGOS = ZoneInfo("Africa/Lagos")
TEST_MARKETS = ("United Arab Emirates", "United Kingdom")   # sent in this order; US and Canada left out for now
LIST_SIZE = 20
EXPIRE_DAYS = 2            # listed but never sent: goes back to the normal pool
FAST_MINUTES = 60
NO_REPLY_HOURS = 24
EVENING = (19, 21)         # their local time, after closing
RESCAN_PER_BUILD = 60
S = ResponseTest.State
LABELS = {"instagram": "Instagram", "whatsapp": "WhatsApp"}


# ---------------------------------------------------------------- times and gaps

def gap_minutes(sent_at, reply_at) -> int:
    """Whole minutes between my message and their reply. A reply before the message is a mistake."""
    from datetime import timezone as _dt_tz
    # compare real moments (in UTC), so a clock change between the two can't add or lose an hour
    seconds = (reply_at.astimezone(_dt_tz.utc) - sent_at.astimezone(_dt_tz.utc)).total_seconds()
    if seconds < 0:
        raise ValueError("The reply time is before the time the message was sent.")
    return int(seconds // 60)


def format_gap(minutes: int) -> str:
    hours, mins = divmod(int(minutes), 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if mins or not hours:
        parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
    return " ".join(parts)


def outcome_for(minutes: int) -> str:
    """Under an hour is a fast responder: no pitch about slow replies."""
    return S.FAST if minutes < FAST_MINUTES else S.SLOW


def _clock(dt) -> str:
    hour = dt.hour % 12 or 12
    return f"{hour}{f':{dt.minute:02d}' if dt.minute else ''}{'am' if dt.hour < 12 else 'pm'}"


def _tz(name: str):
    try:
        return ZoneInfo(name) if name else LAGOS
    except (ZoneInfoNotFoundError, ValueError):
        return LAGOS


def evening_in_lagos(tz_name: str, day=None) -> tuple[str, str]:
    """('7pm–9pm', '4pm–6pm'): their evening window, and the same moments on a Lagos clock."""
    tz = _tz(tz_name)
    day = day or timezone.now().astimezone(tz).date()
    start = datetime(day.year, day.month, day.day, EVENING[0], tzinfo=tz)
    end = datetime(day.year, day.month, day.day, EVENING[1], tzinfo=tz)
    return (f"{_clock(start)}–{_clock(end)}",
            f"{_clock(start.astimezone(LAGOS))}–{_clock(end.astimezone(LAGOS))}")


def parse_typed(text: str):
    """A time I typed in (Lagos time), e.g. '2026-11-13T19:40' or '19:40' for today."""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            today = timezone.now().astimezone(LAGOS).date()
            parsed = parsed.replace(year=today.year, month=today.month, day=today.day)
        return parsed.replace(tzinfo=LAGOS)
    raise ValueError("Type the time like 19:40, or pick it with the date and time box.")


# ---------------------------------------------------------------- who can be tested

def channels_from(facts: dict) -> dict:
    """Only what their OWN website links to."""
    out = {}
    instagram = (facts.get("socials") or {}).get("instagram")
    if instagram:
        out["instagram"] = instagram
    if facts.get("whatsapp"):
        out["whatsapp"] = str(facts["whatsapp"][0])
    return out


def in_test_q() -> Q:
    """Leads the normal first email (and the generic DM writer) must leave alone."""
    return Q(response_test__state__in=ResponseTest.BLOCKING)


def link_for(test: ResponseTest, text: str | None = None) -> str:
    lead = test.lead
    channels = lead.site_channels or {}
    if test.channel == "whatsapp":
        return whatsapp_url(whatsapp_digits(channels.get("whatsapp", ""), lead.calling_code),
                            test.message if text is None else text)
    return dm_link("instagram", channels.get("instagram", ""))


def _pool():
    return (Lead.objects.filter(kind="business", campaign__active=True, campaign__paused=False,
                                market__name__in=TEST_MARKETS, response_test__isnull=True,
                                status__in=[Lead.Status.QUALIFIED, Lead.Status.NO_EMAIL],
                                whatsapp_sent_at__isnull=True)
            .exclude(website="")
            .exclude(messages__direction=Message.Direction.OUT,
                     messages__status__in=[Message.Status.DRAFT, Message.Status.APPROVED, Message.Status.SENT])
            .select_related("market", "campaign").distinct())


def refresh_channels(leads) -> int:
    """Re-read websites (free, no Claude) to learn which channels the business itself links to."""
    leads = list(leads)
    if not leads:
        return 0
    for lead, facts in zip(leads, research.scan_many(leads)):
        lead.site_channels = channels_from(facts)
        lead.site_channels_checked_at = timezone.now()
        lead.save(update_fields=["site_channels", "site_channels_checked_at", "updated_at"])
    return len(leads)


def candidates() -> list[Lead]:
    """Never-contacted businesses with an Instagram or WhatsApp link on their own site: those with an
    email first (so the follow-up can go by email), then UAE before UK, then best fit."""
    refresh_channels(_pool().filter(site_channels_checked_at__isnull=True).order_by("-fit_score")[:RESCAN_PER_BUILD])
    addresses, domains = campaigns.contact_index()
    order = {name: i for i, name in enumerate(TEST_MARKETS)}
    out = []
    for lead in _pool().filter(site_channels_checked_at__isnull=False):
        channels = lead.site_channels or {}
        if not (channels.get("instagram") or channels.get("whatsapp")):
            continue
        email = (lead.email or "").lower()
        if email:
            if Suppression.blocked(email) or addresses.get(email, set()) - {lead.pk}:
                continue
            if not campaigns.is_webmail(email) and domains.get(campaigns.domain_of(email), set()) - {lead.pk}:
                continue
        out.append(lead)
    out.sort(key=lambda l: (not l.email, order.get(l.market.name, 9), -(l.fit_score or 0), l.pk))
    return out


def build_today(config: AgentConfig | None = None) -> int:
    """Top today's list up to 20. Safe to run again: it only fills empty places."""
    config = config or AgentConfig.get()
    if not config.response_test_enabled:
        return 0
    today = timezone.now().astimezone(LAGOS).date()
    stale = ResponseTest.objects.filter(state=S.LISTED, list_date__lt=today - timedelta(days=EXPIRE_DAYS))
    for test in stale:
        test.state = S.EXPIRED
        test.save(update_fields=["state"])
        log(f"{test.lead.name}: response test wasn't sent in {EXPIRE_DAYS} days; back in the normal pool.", lead=test.lead)
    taken = (ResponseTest.objects.filter(list_date=today).exclude(state__in=[S.SKIPPED, S.EXPIRED]).count()
             + ResponseTest.objects.filter(state=S.LISTED, list_date__lt=today).count())
    room = LIST_SIZE - taken
    if room <= 0:
        return 0
    added = 0
    for lead in candidates()[:room]:
        channels = lead.site_channels
        ResponseTest.objects.create(lead=lead, list_date=today,
                                    channel="whatsapp" if channels.get("whatsapp") else "instagram")
        added += 1
    if added:
        log(f"Response test: {added} businesses added to today's list (kept out of the normal first email).")
    return added


# ---------------------------------------------------------------- the enquiry I send by hand

STYLES = [
    "ask the price of the treatment",
    "ask if they have availability this week",
    "ask how to book it",
    "ask what is included, or how long it takes",
    "ask whether it suits a first-time customer",
]
MAX_WORDS = 25
PERSONAL = re.compile(r"my name|\bi am \w+ (years|yrs)|years old|\bi'?m a\b|pregnan|allerg|diabet|medication|my (number|phone|email|address)|"
                      r"\d{6,}|@", re.I)
BOOKING = re.compile(r"book me|i('d| would) like to book|i want to book|please book|i('ll| will) take|reserve (me|a)|"
                     r"confirm (my|the|an)|deposit|see you (on|at)", re.I)

ENQUIRY_PROMPT = """Write ONE short first message that an ordinary member of the public might send to {name}, a {category} in {city},
on {channel}. It asks about ONE service they really offer, taken from their own website text below.

Website text:
{text}

Style for this one: {style}.
Messages already written today (do not reuse their wording or opening):
{others}

Rules:
- Under {limit} words. Plain, natural, like a real person typing on a phone. No emoji, no link.
- Only ask (price, availability or how to book). Never say you want to book, never agree a date, never confirm anything.
- No name, age, phone number or any personal or medical detail.
- "evidence" must be an EXACT quote (3+ words) from the website text showing they offer that service.
- If the text lists no clear service, answer {{"skip": true}}.

JSON fields: "skip" (true/false), "treatment", "evidence", "message".
"""


def check_enquiry(message: str) -> list[str]:
    problems = []
    if campaigns.words(message) > MAX_WORDS or not message.strip():
        problems.append(f"must be under {MAX_WORDS} words")
    if campaigns.LINK_RE.search(message):
        problems.append("no links")
    if PERSONAL.search(message):
        problems.append("no personal or medical details")
    if BOOKING.search(message):
        problems.append("must not book or confirm anything")
    return problems


def _evidence_ok(evidence: str, text: str) -> bool:
    ev = campaigns._norm(evidence)
    return len(ev) >= 8 and ev in campaigns._norm(text)


def write_enquiry(test: ResponseTest, others: list[str] | None = None) -> bool:
    """Draft the message for one listed business. Returns False (and frees the lead) if nothing true can be asked."""
    lead = test.lead
    facts = research.gather(lead, lead.calling_code)
    text = " ".join([facts.get("title") or "", facts.get("text") or ""]).strip()
    style = STYLES[lead.pk % len(STYLES)]
    feedback = ""
    for attempt in range(2):
        data = llm.ask_json(ENQUIRY_PROMPT.format(
            name=lead.name, category=lead.category or "business", city=(lead.city or "").split(",")[0],
            channel=LABELS.get(test.channel, test.channel), text=text[:3000] or "(none)", style=style,
            others="\n".join(f"- {o}" for o in (others or [])[-8:]) or "(none yet)", limit=MAX_WORDS) + feedback, llm.cheap())
        if data.get("skip") is True or not text:
            break
        message = str(data.get("message", "")).strip()
        problems = check_enquiry(message)
        if not _evidence_ok(str(data.get("evidence", "")), text):
            problems.append("the evidence was not an exact quote from the website text")
        if not problems:
            test.message, test.treatment = message, str(data.get("treatment", ""))[:200]
            test.evidence = str(data.get("evidence", ""))[:500]
            test.save(update_fields=["message", "treatment", "evidence"])
            return True
        feedback = "\nFix these problems from your last answer: " + "; ".join(problems) + ".\n"
    test.state = S.SKIPPED
    test.save(update_fields=["state"])
    log(f"{lead.name}: no real service to ask about on their site; left out of the response test.", lead=lead)
    return False


def write_enquiries(config: AgentConfig | None = None) -> int:
    config = config or AgentConfig.get()
    today = [t.message for t in ResponseTest.objects.exclude(message="").order_by("-id")[:8]]
    count = 0
    for test in ResponseTest.objects.filter(state=S.LISTED, message="").select_related("lead", "lead__market")[: config.drafts_per_tick]:
        if write_enquiry(test, today):
            today.append(test.message)
            count += 1
    return count


# ---------------------------------------------------------------- logging what happened

CLOSINGS = [
    "Thank you for getting back to me, I really appreciate it. That's all I needed for now.",
    "Thanks so much for the reply, that's helpful. I don't need anything else at the moment.",
    "Thank you, that answers my question. I appreciate you taking the time to reply.",
    "Thanks for coming back to me, much appreciated. That's everything I wanted to know for now.",
]


def mark_sent(test: ResponseTest, at=None):
    at = at or timezone.now()
    if at > timezone.now() + timedelta(minutes=2):
        raise ValueError("The sent time can't be in the future.")
    test.sent_at, test.state = at, S.SENT
    test.save(update_fields=["sent_at", "state"])
    log(f"Response test sent to {test.lead.name} on {LABELS.get(test.channel, test.channel)}.", lead=test.lead)


def undo_sent(test: ResponseTest):
    if test.state == S.SENT:
        test.sent_at, test.state = None, S.LISTED
        test.save(update_fields=["sent_at", "state"])


def mark_replied(test: ResponseTest, at=None, typed: bool = False):
    """Record their reply. Under an hour: fast responder, back to the normal pool. Otherwise slow.
    A reply that only arrives after 24 hours is still 'no reply in 24 hours'."""
    if not test.sent_at:
        raise ValueError("Mark the test as sent first.")
    at = at or timezone.now()
    if at > timezone.now() + timedelta(minutes=2):
        raise ValueError("The reply time can't be in the future.")
    minutes = gap_minutes(test.sent_at, at)
    test.reply_at, test.reply_time_typed, test.gap_minutes = at, typed, minutes
    if minutes >= NO_REPLY_HOURS * 60 or test.state == S.NO_REPLY:
        test.state = S.NO_REPLY
    else:
        test.state = outcome_for(minutes)
    test.closing_message = CLOSINGS[test.lead_id % len(CLOSINGS)]
    test.save()
    if test.state == S.FAST:
        log(f"{test.lead.name} replied in {format_gap(minutes)}: fast responder, back in the normal pool.", "success", lead=test.lead)
    else:
        log(f"{test.lead.name} replied after {format_gap(minutes)}.", lead=test.lead)


def expire_no_replies(now=None) -> int:
    now = now or timezone.now()
    count = 0
    for test in ResponseTest.objects.filter(state=S.SENT, reply_at__isnull=True,
                                            sent_at__lte=now - timedelta(hours=NO_REPLY_HOURS)).select_related("lead"):
        test.state = S.NO_REPLY
        test.save(update_fields=["state"])
        log(f"{test.lead.name}: no reply in 24 hours to the response test.", lead=test.lead)
        count += 1
    return count


# ---------------------------------------------------------------- the honest follow-up to the owner

def fact_sentence(test: ResponseTest) -> str:
    """Built in code from the logged figures only: channel, their local time, and the real gap."""
    local = test.sent_at.astimezone(_tz(test.lead.tz_name))
    start = (f"I sent your business an enquiry on {LABELS.get(test.channel, test.channel)} at {_clock(local)} "
             f"your time to test response time, and ")
    if test.state == S.NO_REPLY:
        return start + "I hadn't had a reply 24 hours later."
    return start + f"the reply took {format_gap(test.gap_minutes)}."


FOLLOWUP_PROMPT = """You are finishing a short, honest email from {sender} at {company} to the owner of {name}, a {category} in {city}.

The email already opens with this sentence (written for you; do not repeat or change it):
"{fact}"

THE ONE OFFER
{offer}

Write what comes next:
- "pitch": one or two plain sentences linking that slow or missing reply to the offer. Friendly, not a telling-off.
- "question": ONE soft question as the call to action.
- "subject": 1-8 words, no numbers.

Rules: no numbers, times or statistics at all (the figures are already in the opening sentence). No links, prices,
guarantees, invented clients, results or testimonials. At most {limit} words across pitch and question together.
{extra}
{feedback}
JSON fields: "subject", "pitch", "question".
"""


def _pitch_for(campaign):
    """Slow replies are an enquiry-handling problem: Closa for the clinic campaign, automation for trades."""
    if campaign.pitch_split and campaign.pitch_secondary:
        return campaign.pitch_secondary, campaign.offer_secondary
    return campaign.pitch_primary, campaign.offer_primary


def compose_followup(test: ResponseTest) -> tuple[str, str, list[str]]:
    """(subject, body without signature, problems). The facts come from the log; Claude only adds the pitch."""
    lead, c = test.lead, test.lead.campaign
    pitch_key, offer = _pitch_for(c)
    greeting, fact = f"Hi {lead.name} team,", fact_sentence(test)
    limit = max(20, c.max_words - campaigns.words(greeting) - campaigns.words(fact) - 2)
    feedback, problems, subject, body = "", [], "", ""
    for _ in range(2):
        data = llm.ask_json(FOLLOWUP_PROMPT.format(
            sender=c.sender_name, company=c.company_name, name=lead.name, category=lead.category or "business",
            city=(lead.city or "").split(",")[0], fact=fact, offer=offer, limit=limit,
            extra=campaigns.PITCH_EXTRA.get(pitch_key, ""), feedback=feedback))
        subject = str(data.get("subject", "")).strip()
        pitch, question = str(data.get("pitch", "")).strip(), str(data.get("question", "")).strip()
        body = f"{greeting}\n\n{fact} {pitch}\n\n{question}"
        problems = campaigns.check_email(subject, body, c.max_words)
        if re.search(r"\d", pitch + question + subject):
            problems.append("no numbers or times outside the opening sentence")
        if not problems:
            break
        feedback = "\nFix these problems from your last answer: " + "; ".join(problems) + ".\n"
    return subject, body, problems


def draft_followup(test: ResponseTest, config: AgentConfig | None = None):
    """With an email: this becomes the business's FIRST campaign email (all the normal rules apply).
    Without one: the text waits on the Direct messages page for me to send by hand."""
    config = config or AgentConfig.get()
    lead, c = test.lead, test.lead.campaign
    if test.state not in (S.SLOW, S.NO_REPLY) or not c:
        return None
    subject, body, problems = compose_followup(test)
    email = (lead.email or "").strip()
    if not email or Suppression.blocked(email):
        test.followup_text = f"{body}\n\n{c.sender_name} from {c.company_name}"
        test.save(update_fields=["followup_text"])
        log(f"Response-test follow-up written for {lead.name} (no email: send it by hand from Direct messages).", lead=lead)
        return None
    lead.messages.filter(kind=Message.Kind.INITIAL, status__in=[Message.Status.DRAFT, Message.Status.APPROVED]).update(
        status=Message.Status.REJECTED, error="Replaced by the response-test follow-up.")
    msg = Message.objects.create(
        lead=lead, direction=Message.Direction.OUT, kind=Message.Kind.INITIAL, status=Message.Status.DRAFT,
        subject=subject[:300] or "a quick note on enquiries", body=body + campaigns.footer(c, config),
        error=("Check: " + "; ".join(problems)) if problems else "")
    lead.pitch = _pitch_for(c)[0]
    lead.observation = "Response test: " + fact_sentence(test)
    lead.evidence = f"Logged: sent {test.sent_at:%Y-%m-%d %H:%M} UTC" + (f", reply {test.reply_at:%Y-%m-%d %H:%M} UTC" if test.reply_at else ", no reply")
    lead.status = Lead.Status.DRAFTED
    lead.save(update_fields=["pitch", "observation", "evidence", "status", "updated_at"])
    test.followup_message = msg
    test.save(update_fields=["followup_message"])
    campaigns._maybe_auto_approve(msg, c)
    log(f"Response-test follow-up drafted for {lead.name} — waiting for your approval.", lead=lead)
    return msg


def draft_followups(config: AgentConfig | None = None) -> int:
    config = config or AgentConfig.get()
    count = 0
    waiting = (ResponseTest.objects.filter(state__in=[S.SLOW, S.NO_REPLY], followup_message__isnull=True, followup_text="",
                                           lead__campaign__active=True, lead__campaign__paused=False)
               .exclude(lead__status__in=[Lead.Status.DISQUALIFIED, Lead.Status.UNSUBSCRIBED, Lead.Status.BOUNCED])
               .select_related("lead", "lead__campaign", "lead__market")[: config.drafts_per_tick])
    for test in waiting:
        draft_followup(test, config)
        count += 1
    return count


def is_followup(message: Message) -> bool:
    test = getattr(message.lead, "response_test", None)
    return bool(test and test.followup_message_id == message.pk)


def blocks(message: Message) -> bool:
    """True if this first email must wait: the business is in a response test and this isn't its follow-up."""
    if message.kind != Message.Kind.INITIAL:
        return False
    test = ResponseTest.objects.filter(lead_id=message.lead_id).first()
    return bool(test and test.state in ResponseTest.BLOCKING and test.followup_message_id != message.pk)


def run(config: AgentConfig | None = None, claude: bool = True) -> int:
    """Each check-in: close out 24-hour waits, top up today's list, and (with Claude) write what's needed."""
    config = config or AgentConfig.get()
    done = expire_no_replies()
    if not config.response_test_enabled:
        return done
    done += build_today(config)
    if claude:
        done += write_enquiries(config)
        done += draft_followups(config)
    return done
