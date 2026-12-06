"""Campaign logic: which pitch a business gets, who is allowed to be emailed, and how campaign emails
are written and checked. Everything lands as a DRAFT for approval (week one at least)."""
import re
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from ..models import AgentConfig, Campaign, Lead, Message, Suppression, log
from . import llm

STOCK_DAYS = 2           # keep about this many days of ready leads per pitch
SCAN_QUEUE = 40          # don't search while this many are waiting to be scanned
WEBMAIL = ("gmail.", "googlemail.", "yahoo.", "hotmail.", "outlook.", "live.", "icloud.", "aol.", "proton",
           "gmx.", "mail.ru", "yandex.", "zoho.", "msn.", "me.com")
ROLE_PREFIXES = ("info@", "contact@", "hello@", "office@", "enquiries@", "inquiries@", "admin@", "sales@", "mail@",
                 "reception@", "frontdesk@", "team@", "bookings@", "booking@", "appointments@", "service@", "support@")

LTD_RE = re.compile(r"\b(ltd|limited|llp|plc)\b|registered in (england|scotland|wales)|company (no|number)\b|registered (office|company)", re.I)
NO_SOLICIT_RE = re.compile(r"no (soliciting|solicitation)|unsolicited (emails?|messages?|offers?|commercial)|"
                           r"do not (send|email|contact)[^.]{0,60}(solicit|unsolicited|marketing)", re.I)
WEAK_SIGNALS = ("Site isn't served over HTTPS", "No mobile viewport", "Footer copyright says",
                "Homepage has no page title", "Built on ", "Website listed but didn't load", "Website returned an error",
                "No website listed")


def legal_hints(text: str) -> dict:
    return {"ltd": bool(LTD_RE.search(text or "")), "no_solicit": bool(NO_SOLICIT_RE.search(text or ""))}


def is_webmail(email: str) -> bool:
    domain = email.lower().split("@")[-1]
    return any(domain.startswith(w) for w in WEBMAIL)


def domain_of(email: str) -> str:
    return email.lower().split("@")[-1].removeprefix("www.")


def weak_site(facts: dict) -> bool:
    """No site, a broken one, or one that looks neglected. (Speed is ignored: we measure it from Nigeria.)"""
    if not facts.get("has_website", False) or facts.get("site_down"):
        return True
    return any(str(sig).startswith(WEAK_SIGNALS) for sig in facts.get("signals") or [])


# ---------------------------------------------------------------- choosing & eligibility

def assign(lead: Lead, facts: dict) -> str:
    """Pick the one pitch for this business and check we may email it. Returns '' if fine, else why not."""
    c = lead.campaign
    if not c:
        return ""
    if c.pitch_split:
        lead.pitch = c.pitch_primary if weak_site(facts) else c.pitch_secondary
    else:
        lead.pitch = c.pitch_primary
    country = lead.market.name if lead.market_id else ""
    if country == "Nigeria":
        return "Nigeria is excluded from the campaigns."
    email = (lead.email or "").strip()
    if not email:
        return ""
    if country == "United Kingdom":
        if is_webmail(email):
            return "UK: personal webmail address (likely a sole trader); not emailed."
        if not email.lower().startswith(ROLE_PREFIXES) and not facts.get("ltd"):
            return "UK: can't tell this is a limited company, and the address looks personal."
    if country == "Canada":
        site = [e.lower() for e in facts.get("site_emails") or []]
        if email.lower() not in site:
            return "Canada: email isn't published on the business's own website."
        if facts.get("no_solicit"):
            return "Canada: the site says no unsolicited messages."
    return ""


def contact_index() -> tuple[dict, dict]:
    """Who has already been contacted, by email and by (non-webmail) domain: {key: {lead ids}}.
    A response-test message counts as contact, so the same business is never approached twice by two paths."""
    done_statuses = [Lead.Status.CONTACTED, Lead.Status.REPLIED, Lead.Status.INTERESTED, Lead.Status.NOT_INTERESTED,
                     Lead.Status.UNSUBSCRIBED, Lead.Status.BOUNCED, Lead.Status.CLOSED]
    contacted = Lead.objects.exclude(email="").filter(
        Q(status__in=done_statuses) | Q(messages__status=Message.Status.SENT)
        | Q(response_test__sent_at__isnull=False)).distinct()
    addresses, domains = {}, {}
    for l in contacted:
        addresses.setdefault(l.email.lower(), set()).add(l.pk)
        if not is_webmail(l.email):
            domains.setdefault(domain_of(l.email), set()).add(l.pk)
    return addresses, domains


def dedupe_against_history() -> int:
    """Never email the same business twice, or from both inboxes: skip new leads whose address or
    (non-webmail) domain belongs to ANOTHER business record we already contacted or that is further along."""
    marked = 0
    waiting = Lead.objects.filter(campaign__isnull=False, kind="business",
                                  status__in=[Lead.Status.NEW, Lead.Status.QUALIFIED, Lead.Status.DRAFTED]).exclude(email="")
    addresses, domains = contact_index()
    for lead in waiting:
        email = lead.email.lower()
        why = ""
        if addresses.get(email, set()) - {lead.pk}:
            why = "already contacted"
        elif not is_webmail(email) and domains.get(domain_of(email), set()) - {lead.pk}:
            why = "same business domain already contacted"
        if why:
            lead.messages.filter(status__in=[Message.Status.DRAFT, Message.Status.APPROVED]).update(
                status=Message.Status.REJECTED, error="Duplicate business.")
            lead.status = Lead.Status.DISQUALIFIED
            lead.fit_reason = f"Duplicate: {why}."
            lead.save(update_fields=["status", "fit_reason", "updated_at"])
            marked += 1
    # two waiting campaign leads on one domain: keep the one furthest along
    seen: dict = {}
    rank = {Lead.Status.DRAFTED: 0, Lead.Status.QUALIFIED: 1, Lead.Status.NEW: 2}
    for lead in waiting.order_by("created_at"):
        if lead.status == Lead.Status.DISQUALIFIED or is_webmail(lead.email):
            continue
        d = domain_of(lead.email)
        keep = seen.get(d)
        if keep is None:
            seen[d] = lead
            continue
        loser = lead if rank.get(lead.status, 3) >= rank.get(keep.status, 3) else keep
        winner = keep if loser is lead else lead
        seen[d] = winner
        loser.messages.filter(status__in=[Message.Status.DRAFT, Message.Status.APPROVED]).update(
            status=Message.Status.REJECTED, error="Duplicate business.")
        loser.status = Lead.Status.DISQUALIFIED
        loser.fit_reason = f"Duplicate of {winner.name} (same business domain)."
        loser.save(update_fields=["status", "fit_reason", "updated_at"])
        marked += 1
    if marked:
        log(f"Set aside {marked} campaign leads that would have meant emailing a business twice.")
    return marked


# ---------------------------------------------------------------- stock & searching

def stock(campaign: Campaign) -> dict:
    """Ready-to-write leads per pitch (qualified or drafted, not yet emailed), plus unscanned ones."""
    ready = Lead.objects.filter(campaign=campaign, kind="business", status__in=[Lead.Status.QUALIFIED, Lead.Status.DRAFTED])
    return {p: ready.filter(pitch=p).count() for p in campaign.pitches}


def target_per_pitch(campaign: Campaign) -> int:
    inboxes = max(1, len(campaign.inbox_list))
    return max(10, campaign.daily_cap * inboxes * STOCK_DAYS // max(1, len(campaign.pitches)))


def next_to_search(exclude_busy: bool = True):
    """The live campaign most short of leads, or None when every campaign has enough."""
    best, best_ratio = None, 1.0
    for c in Campaign.objects.filter(active=True, paused=False):
        queue = Lead.objects.filter(campaign=c, status=Lead.Status.NEW, kind="business",
                                    contacts_checked_at__isnull=True).count()
        if exclude_busy and queue >= SCAN_QUEUE:
            continue
        s, t = stock(c), target_per_pitch(c)
        ratio = min(s.values()) / t if s else 0
        if ratio < best_ratio:
            best, best_ratio = c, ratio
    return best


# ---------------------------------------------------------------- writing

BANNED = re.compile(r"guarantee|\d\s?%|percent|[$£€]\s?\d|\b\d+\s?(clients|customers|businesses)\b|trusted by|we've helped|we have helped|"
                    r"case stud|testimonial|award|best in|number one|#1|risk[- ]free", re.I)
LINK_RE = re.compile(r"https?://|www\.|\b\w+\.(com|co|io|net|org|app|dev)\b", re.I)


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def check_email(subject: str, body: str, limit: int, need_question: bool = True) -> list[str]:
    problems = []
    if words(body) > limit:
        problems.append(f"body is {words(body)} words; the limit is {limit}")
    if LINK_RE.search(body):
        problems.append("the body must contain no link (the signature has the one link)")
    if BANNED.search(body) or BANNED.search(subject):
        problems.append("contains a statistic, price, guarantee or claim we can't back up")
    if words(subject) > 8 or not subject.strip():
        problems.append("subject must be 1-8 words")
    if need_question and "?" not in body:
        problems.append("must end with one soft question")
    return problems


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def corpus_for(lead: Lead, facts: dict) -> str:
    return " ".join([facts.get("title") or "", facts.get("text") or "", " ".join(facts.get("signals") or [])])


def evidence_ok(evidence: str, lead: Lead, facts: dict) -> bool:
    ev = _norm(evidence)
    if len(ev) < 10:
        return False
    if not facts.get("has_website", True) and "no website" in ev:
        return True
    return ev in _norm(corpus_for(lead, facts))


def footer(c: Campaign, config: AgentConfig) -> str:
    address = f"\n{config.postal_address.strip()}" if config.postal_address.strip() else ""
    opt = config.opt_out_line.strip() or "If you'd rather not hear from me, just reply 'no thanks' and I won't email again."
    return f"\n\n{c.signature.strip()}{address}\n\n{opt}"


FIRST_PROMPT = """You write one plain-text cold email from {sender} at {company} to {name}, a {category} in {city}, {country}.

THE ONE OFFER (this is the only thing the email is about)
{offer}

WHAT WE ACTUALLY KNOW ABOUT THEM (all true, gathered from their own website)
Website: {website}
Page title: {title}
Website text: {text}
Checks we ran: {signals}

TASK
1. Find ONE specific, true observation about this business that you can prove from the text above (something on
   their site, a service they list, a place they serve, what they say about themselves). If their site is missing,
   say so only if "No website listed" appears in the checks. If nothing real can be found, answer {{"skip": true}}.
2. "evidence" must be an EXACT quote (5+ words) copied from the website text/checks above that proves the observation.
   (For a missing website the evidence is "no website listed".)
3. Email body: open with the observation, then the one offer in one or two sentences, then ONE soft question as the call to action.

Rules:
- Under {limit} words in the body. Plain text. No greeting names you don't know: start with "Hi," or "Hi {name} team,".
- No links, no images, no prices, no statistics, no guarantees, no invented clients, results or testimonials.
- Do not add a signature or opt-out line (added automatically).
- Never mention a second service. Sound like one person writing to another.
{extra}
{feedback}
JSON fields: "skip" (true/false), "observation", "evidence", "subject" (1-8 words, lowercase fine), "body".
"""

FOLLOW_PROMPT = """Write follow-up number {number} of {total} to a cold email that got no reply.

From {sender} at {company} to {name} ({category} in {city}, {country}).
The ONE offer: {offer}

Our first email:
{first}

{angle}

Rules:
- Under {limit} words in the body, and clearly shorter than the first email. Plain text.
- Add something NEW (a different small benefit or a quick concrete idea); don't just "bump" or repeat the first email.
- Same single offer only. No links, prices, statistics, guarantees, invented clients or results.
- End with one soft question. No signature or opt-out line (added automatically).
{feedback}
JSON fields: "subject" (1-8 words), "body".
"""

PITCH_EXTRA = {
    "closa": ("This email is about Closa, which is brand new and launching soon. Say we're inviting a small group of businesses to "
              "an early-access pilot and can show a short demo call. Do not claim customers, results, numbers or features beyond the offer text."),
    "website": "Mention the problem lightly (no site, or an out-of-date one) and offer a free homepage mockup, as in the offer text.",
    "automation": "Their website is fine, so do NOT criticise it or offer a website.",
}


def _facts(lead: Lead) -> dict:
    from . import research
    cache = lead.scan_cache or {}
    if cache.get("signals") is not None and lead.contacts_checked_at:
        return cache
    return research._facts_for(lead)


def _skip(lead: Lead, why: str):
    lead.status = Lead.Status.DISQUALIFIED
    lead.fit_reason = why
    lead.scan_cache = {}
    lead.save(update_fields=["status", "fit_reason", "scan_cache", "updated_at"])
    log(f"Skipped {lead.name}: {why}", lead=lead)


def draft_first(lead: Lead, config: AgentConfig) -> Message | None:
    c = lead.campaign
    facts = _facts(lead)
    feedback = ""
    problems: list[str] = []
    data: dict = {}
    for attempt in range(2):
        data = llm.ask_json(FIRST_PROMPT.format(
            sender=c.sender_name, company=c.company_name, name=lead.name, category=lead.category or "business",
            city=(lead.city or "").split(",")[0], country=lead.market.name if lead.market_id else "",
            offer=c.offer_for(lead.pitch), website=lead.website or "none",
            title=facts.get("title") or "n/a", text=(facts.get("text") or "(none)")[:2500],
            signals="; ".join(facts.get("signals") or []) or "none", limit=c.max_words - 5,
            extra=PITCH_EXTRA.get(lead.pitch, ""), feedback=feedback,
        ))
        if data.get("skip") is True:
            _skip(lead, "No specific, true observation could be found about this business.")
            return None
        subject, body = str(data.get("subject", "")).strip(), str(data.get("body", "")).strip()
        evidence = str(data.get("evidence", "")).strip()
        if not evidence_ok(evidence, lead, facts):
            feedback = ("\nYour last answer's evidence was not an exact quote from the text above. Quote exactly, or answer "
                        '{"skip": true}.\n')
            if attempt == 1:
                _skip(lead, "The observation couldn't be backed by anything on their site.")
                return None
            continue
        problems = check_email(subject, body, c.max_words)
        if not problems:
            break
        feedback = "\nFix these problems from your last answer: " + "; ".join(problems) + ".\n"
    subject, body = str(data.get("subject", "")).strip(), str(data.get("body", "")).strip()
    msg = Message.objects.create(
        lead=lead, direction=Message.Direction.OUT, kind=Message.Kind.INITIAL, status=Message.Status.DRAFT,
        subject=subject[:300] or f"quick question for {lead.name}"[:300], body=body + footer(c, config),
        error=("Check: " + "; ".join(problems)) if problems else "",
    )
    lead.observation = str(data.get("observation", ""))[:1000]
    lead.evidence = str(data.get("evidence", ""))[:1000]
    lead.status = Lead.Status.DRAFTED
    lead.scan_cache = {}
    lead.save(update_fields=["observation", "evidence", "status", "scan_cache", "updated_at"])
    _maybe_auto_approve(msg, c)
    log(f"Drafted first email to {lead.name} ({lead.pitch})" + (" — flagged, please check it." if problems else " — waiting for your approval."), lead=lead)
    return msg


def _maybe_auto_approve(msg: Message, c: Campaign):
    if c.auto_approve_after_week1 and not c.in_week_one() and not msg.error:
        msg.status = Message.Status.APPROVED
        msg.save(update_fields=["status"])


def draft_followup(lead: Lead, config: AgentConfig) -> Message | None:
    c = lead.campaign
    number = lead.followups_sent + 1
    total = len(c.schedule)
    first = lead.messages.filter(kind=Message.Kind.INITIAL, status=Message.Status.SENT).order_by("sent_at").first()
    first_body = (first.body.split("\n\n")[0] if first else "") or ""
    first_words = words(first_body) or c.max_words
    limit = max(25, min(int(c.max_words * 0.7), int(first_words * 0.8)))
    angle = ("This is the last follow-up: be brief and friendly, say you won't email again, leave the door open."
             if number >= total else "Add one new, useful idea for them related to the offer.")
    feedback, problems, data = "", [], {}
    for _ in range(2):
        data = llm.ask_json(FOLLOW_PROMPT.format(
            number=number, total=total, sender=c.sender_name, company=c.company_name, name=lead.name,
            category=lead.category or "business", city=(lead.city or "").split(",")[0],
            country=lead.market.name if lead.market_id else "", offer=c.offer_for(lead.pitch),
            first=first_body or "(not available)", angle=angle, limit=limit, feedback=feedback))
        subject, body = str(data.get("subject", "")).strip(), str(data.get("body", "")).strip()
        problems = check_email(subject, body, limit)
        if not problems:
            break
        feedback = "\nFix these problems from your last answer: " + "; ".join(problems) + ".\n"
    from .writer import _last_message_id, _thread_subject
    msg = Message.objects.create(
        lead=lead, direction=Message.Direction.OUT, kind=Message.Kind.FOLLOWUP, status=Message.Status.DRAFT,
        subject=_thread_subject(lead), body=str(data.get("body", "")).strip() + footer(c, config),
        in_reply_to=_last_message_id(lead), error=("Check: " + "; ".join(problems)) if problems else "",
    )
    _maybe_auto_approve(msg, c)
    log(f"Drafted follow-up #{number} to {lead.name}.", lead=lead)
    return msg


def followups_due(config: AgentConfig, limit: int = 20):
    """Campaign leads whose next follow-up date (counted from the FIRST email) has arrived. They never
    include anyone who replied (status moves off 'contacted' on a reply)."""
    due = []
    leads = (Lead.objects.filter(campaign__isnull=False, status=Lead.Status.CONTACTED, kind="business")
             .select_related("campaign", "market")
             .exclude(messages__status__in=[Message.Status.DRAFT, Message.Status.APPROVED]).distinct())
    for lead in leads:
        schedule = lead.campaign.schedule
        if lead.followups_sent >= len(schedule) or not lead.campaign.is_live():
            continue
        first = lead.messages.filter(kind=Message.Kind.INITIAL, status=Message.Status.SENT).order_by("sent_at").first()
        if not first or not first.sent_at:
            continue
        if timezone.now() >= first.sent_at + timedelta(days=schedule[lead.followups_sent]):
            due.append(lead)
        if len(due) >= limit:
            break
    return due


# ---------------------------------------------------------------- safety & alerts

BOUNCE_LIMIT = 0.03
BOUNCE_MIN_SENT = 30
COMPLAINT_RE = re.compile(r"mark(ed)? (it|you|this|your \w+) as spam|this is spam|\bspam\b|report(ed)? (you|this|your)|"
                          r"abuse|black ?list|unsolicited|spam complaint", re.I)


def notify(subject: str, body: str, campaign: Campaign | None = None):
    """Email an alert to the campaign's alert address (if set). Never raises; alerts also show in the app."""
    import smtplib
    from email.message import EmailMessage

    from django.conf import settings

    from . import mailer
    to = (campaign.alert_email if campaign else "") or next(
        (c.alert_email for c in Campaign.objects.exclude(alert_email="")), "")
    if not to or settings.TESTING:
        return False
    try:
        address, password = mailer.accounts()[0]
        em = EmailMessage()
        em["From"], em["To"], em["Subject"] = address, to, subject
        em.set_content(body)
        with smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=60) as smtp:
            smtp.login(address, password)
            smtp.send_message(em)
        return True
    except Exception as exc:  # an alert must never break the agent
        log(f"Couldn't email the alert to {to}: {str(exc)[:100]}", "warning")
        return False


def pause(campaign: Campaign, reason: str):
    if campaign.paused:
        return
    campaign.paused, campaign.paused_reason = True, reason[:300]
    campaign.save(update_fields=["paused", "paused_reason"])
    log(f"CAMPAIGN {campaign.key} PAUSED: {reason}", "error")
    notify(f"NexReach paused campaign {campaign.key}", f"{reason}\n\nNothing more will be found, drafted or sent for this campaign until you resume it on the Campaigns page.", campaign)


def flag_complaint(text: str, leads) -> bool:
    """A spam complaint (or something that reads like one) pauses the campaign at once."""
    if not COMPLAINT_RE.search(text or ""):
        return False
    hit = False
    for lead in leads:
        if lead.campaign_id:
            pause(lead.campaign, f"Possible spam complaint from {lead.name}: \"{(text or '').strip()[:120]}\"")
            hit = True
    return hit


def _emailed_leads(campaign: Campaign):
    """Leads whose first email went out since the campaign's bounce check last started (when it was resumed)."""
    qs = Lead.objects.filter(campaign=campaign, messages__kind=Message.Kind.INITIAL, messages__status=Message.Status.SENT)
    if campaign.health_from:
        qs = qs.filter(messages__sent_at__gte=campaign.health_from)
    return qs.distinct()


def bounce_rate(campaign: Campaign) -> tuple[int, int]:
    emailed = _emailed_leads(campaign)
    return emailed.filter(status=Lead.Status.BOUNCED).count(), emailed.count()


def hard_bounce_rate(campaign: Campaign) -> tuple[int, int]:
    """Bounces that point at bad data. Gmail 'blocked' bounces are handled per inbox (it rests) instead."""
    bounced, emailed = bounce_rate(campaign)
    return bounced - bounce_breakdown(campaign).get("blocked", 0), emailed


def bounce_breakdown(campaign: Campaign) -> dict:
    """{'address': n, 'blocked': n, ...} from the recorded reasons of this campaign's bounced leads."""
    counts: dict = {}
    for lead in _emailed_leads(campaign).filter(status=Lead.Status.BOUNCED):
        sup = Suppression.objects.filter(email__iexact=lead.email).first()
        m = re.match(r"bounced \((\w+)\)", sup.reason) if sup else None
        kind = m.group(1) if m else "unknown"
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def health_check() -> int:
    paused = 0
    for c in Campaign.objects.filter(active=True, paused=False):
        bounced, emailed = hard_bounce_rate(c)
        if emailed >= BOUNCE_MIN_SENT and bounced / emailed > BOUNCE_LIMIT:
            parts = ", ".join(f"{n} {k}" for k, n in sorted(bounce_breakdown(c).items(), key=lambda x: -x[1]))
            pause(c, f"Bounce rate is {bounced / emailed:.1%} ({bounced} of {emailed}; {parts or 'reasons not recorded'}); "
                     f"the limit is 3% (Gmail blocks are not counted here; the inbox rests instead). Run bounce_report to see which addresses, then resume.")
            paused += 1
    return paused


def alert_interested(lead: Lead, summary: str):
    c = lead.campaign
    text = f"INTERESTED: {lead.name} ({lead.city or ''}) replied: {summary}"
    log(text, "success", lead=lead)
    notify(f"Interested reply from {lead.name}", f"{text}\n\nA reply is drafted for your approval in the Approve emails page. Nothing is sent until you approve it.", c)
