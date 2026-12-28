"""Sends APPROVED emails through Gmail SMTP (App Password)."""
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from ..models import AgentConfig, Lead, Message, Suppression, log


class MailConfigError(Exception):
    pass


class InboxUnavailable(Exception):
    """Gmail refused for reasons about the INBOX (daily limit, dropped connection), not about this email."""


_blocked_until: dict = {}
BLOCK_HOURS = 4


def is_inbox_problem(exc: Exception) -> bool:
    text = str(exc).lower()
    code = getattr(exc, "smtp_code", 0) or 0
    return (
        isinstance(exc, smtplib.SMTPServerDisconnected)
        or code in (421, 450, 451, 452, 454)
        or any(w in text for w in ("5.4.5", "sending limit", "daily user", "try again later", "connect() first",
                                   "unexpectedly closed", "rate limit"))
    )


def check_config():
    if not settings.GMAIL_ADDRESS or not settings.GMAIL_APP_PASSWORD:
        raise MailConfigError("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in your .env file.")


def accounts() -> list[tuple[str, str]]:
    """Your sending inboxes: the main one first, then any GMAIL_ADDRESS_2.. from .env."""
    main = [(settings.GMAIL_ADDRESS, settings.GMAIL_APP_PASSWORD)] if settings.GMAIL_ADDRESS else []
    extra = [a for a in getattr(settings, "EXTRA_GMAIL_ACCOUNTS", []) if a[0].lower() != settings.GMAIL_ADDRESS.lower()]
    return main + extra


def _day_start():
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


def sent_today_by(address: str) -> int:
    qs = Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT, sent_at__gte=_day_start())
    qs = qs.exclude(kind=Message.Kind.REPLY)
    if address.lower() == settings.GMAIL_ADDRESS.lower():
        return qs.filter(sender__in=["", address]).count()  # older emails have no sender recorded
    return qs.filter(sender__iexact=address).count()


def limit_for(address: str, config: AgentConfig, ceiling: int | None = None) -> int:
    """Main inbox: your daily limit. Extra inboxes warm up: 10 on day one, +3 a day, up to the limit."""
    ceiling = config.daily_send_limit if ceiling is None else ceiling
    if address.lower() == settings.GMAIL_ADDRESS.lower():
        return ceiling
    first = (Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT, sender__iexact=address)
             .order_by("sent_at").values_list("sent_at", flat=True).first())
    days = (timezone.localdate() - timezone.localtime(first).date()).days if first else 0
    return min(ceiling, settings.WARMUP_START + settings.WARMUP_STEP * days)


def blocked_bounces(address: str, hours: int | None = None) -> list:
    """Suppression rows for Gmail-style 'blocked' bounces of emails that went out from this inbox."""
    from ..models import Suppression
    hours = hours or settings.BLOCK_REST_HOURS
    since = timezone.now() - timedelta(hours=hours)
    found = []
    for sup in Suppression.objects.filter(reason__startswith="bounced (blocked)", created_at__gte=since):
        lead = Lead.objects.filter(email__iexact=sup.email).first()
        if lead and thread_sender(lead).lower() == address.lower():
            found.append(sup)
    return found


def inbox_resting(address: str) -> bool:
    """An inbox that Gmail keeps blocking rests for a few days; the other inboxes carry on."""
    return len(blocked_bounces(address)) >= settings.BLOCK_REST_AFTER


def campaign_limit(address: str, config: AgentConfig, campaign) -> int:
    """Cold emails allowed today from this inbox for a campaign: gentle warm-up (the main inbox too),
    a safe ceiling, a restart after any block, and none at all while the inbox is resting."""
    if inbox_resting(address):
        return 0
    ceiling = min(campaign.daily_cap, settings.INBOX_SAFE_CAP)
    first = (Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT, sender__iexact=address)
             .order_by("sent_at").values_list("sent_at", flat=True).first())
    if first is None and address.lower() == settings.GMAIL_ADDRESS.lower():
        first = (Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT, sender="")
                 .order_by("sent_at").values_list("sent_at", flat=True).first())
    base = timezone.localtime(first).date() if first else timezone.localdate()
    blocks = blocked_bounces(address, hours=24 * 14)
    if blocks:
        base = max(base, max(timezone.localtime(b.created_at).date() for b in blocks))
    days = (timezone.localdate() - base).days
    return max(0, min(ceiling, settings.CAMPAIGN_WARMUP_START + settings.CAMPAIGN_WARMUP_STEP * days))


def capacity(config: AgentConfig) -> int:
    return sum(limit_for(a, config) for a, _ in accounts()) or config.daily_send_limit


def thread_sender(lead: Lead) -> str:
    """Follow-ups and replies go from the inbox that first wrote to them."""
    prev = (lead.messages.filter(direction=Message.Direction.OUT, status=Message.Status.SENT)
            .order_by("sent_at").values_list("sender", flat=True).first())
    if prev is None:
        return ""
    return prev or settings.GMAIL_ADDRESS


def _log_once(text: str, minutes: int = 120, level: str = "warning"):
    """Warn without filling Activity with the same line every check-in."""
    from datetime import timedelta
    from ..models import Activity
    if not Activity.objects.filter(text=text, created_at__gte=timezone.now() - timedelta(minutes=minutes)).exists():
        log(text, level)


def sent_today() -> int:
    return Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT, sent_at__gte=_day_start()).count()


def build(message: Message, config: AgentConfig, address: str = "") -> EmailMessage:
    address = address or settings.GMAIL_ADDRESS
    domain = address.split("@")[-1] or "localhost"
    em = EmailMessage()
    c = message.lead.campaign if message.lead.campaign_id else None
    em["From"] = formataddr((f"{c.sender_name} from {c.company_name}" if c else f"{config.sender_name} from {config.company_name}", address))
    em["To"] = message.lead.email
    em["Subject"] = message.subject
    em["Message-ID"] = make_msgid(domain=domain)
    # Lets Gmail/Outlook show a one-click "Unsubscribe" — good for deliverability and required by bulk-sender rules.
    em["List-Unsubscribe"] = f"<mailto:{address}?subject=unsubscribe>"
    if message.in_reply_to:
        em["In-Reply-To"] = message.in_reply_to
        em["References"] = message.in_reply_to
    em.set_content(message.body)
    return em


def send_message(message: Message, config: AgentConfig | None = None, smtp=None, address: str = "") -> bool:
    config = config or AgentConfig.get()
    lead = message.lead
    if message.status != Message.Status.APPROVED:
        return False
    if not lead.email:
        message.status, message.error = Message.Status.FAILED, "Lead has no email address."
        message.save(update_fields=["status", "error"])
        return False
    if Suppression.blocked(lead.email) or lead.status in {Lead.Status.UNSUBSCRIBED, Lead.Status.BOUNCED}:
        message.status, message.error = Message.Status.REJECTED, "Address is on the do-not-contact list."
        message.save(update_fields=["status", "error"])
        log(f"Skipped {lead.name}: on the do-not-contact list.", "warning", lead=lead)
        return False

    address = address or settings.GMAIL_ADDRESS
    em = build(message, config, address)
    try:
        smtp.send_message(em)
    except smtplib.SMTPException as exc:
        if is_inbox_problem(exc):
            raise InboxUnavailable(str(exc)) from exc  # the email stays approved and is tried again later
        message.status, message.error = Message.Status.FAILED, str(exc)[:1000]
        message.save(update_fields=["status", "error"])
        log(f"Sending to {lead.name} failed: {exc}", "error", lead=lead)
        return False

    now = timezone.now()
    message.status, message.message_id, message.sent_at, message.error = Message.Status.SENT, em["Message-ID"], now, ""
    message.sender = address
    message.save(update_fields=["status", "message_id", "sent_at", "error", "sender"])

    lead.last_contacted_at = now
    if lead.campaign_id and not lead.campaign.started_at:
        lead.campaign.started_at = now
        lead.campaign.save(update_fields=["started_at"])
    if message.kind == Message.Kind.FOLLOWUP:
        lead.followups_sent += 1
    if message.kind in (Message.Kind.INITIAL, Message.Kind.FOLLOWUP) and lead.status in {
        Lead.Status.DRAFTED, Lead.Status.QUALIFIED, Lead.Status.NEW, Lead.Status.CONTACTED
    }:
        lead.status = Lead.Status.CONTACTED
    lead.save()
    via = f" from {address}" if len(accounts()) > 1 else ""
    log(f"Sent {message.get_kind_display().lower()} to {lead.name} <{lead.email}>{via}.", "success", lead=lead)
    return True


def campaign_mode() -> bool:
    from ..models import Campaign
    return Campaign.objects.filter(active=True).exists()


def cold_hold_reason(message: Message, config: AgentConfig) -> str:
    """Why a cold email can't go out right now ('' if it can). Replies are never held."""
    if message.kind == Message.Kind.REPLY:
        return ""
    lead = message.lead
    if lead.market_id and lead.market.requires_postal_address and not config.postal_address.strip():
        return "postal_address"
    from . import response_test
    if response_test.blocks(message):
        return "in_response_test"
    campaign = lead.campaign if lead.campaign_id else None
    if campaign:
        if not campaign.is_live():
            return "paused"
        return "" if campaign.within_window(config.lead_local_now(lead)) else "outside_hours"
    if campaign_mode() and not config.legacy_sending:
        return "legacy_paused"
    if not config.within_send_window(config.lead_local_now(lead)):
        return "outside_hours"
    return ""


def campaign_inboxes(campaign, connections=None) -> list[str]:
    """The campaign's inboxes (as spelled in .env), limited to ones we're logged in to when given."""
    known = {a.lower(): a for a, _ in accounts()}
    names = [known[x.lower()] for x in (campaign.inbox_list or [settings.GMAIL_ADDRESS]) if x.lower() in known]
    if connections is not None:
        names = [n for n in names if n in connections]
    return names


def campaign_cap(campaign, config: AgentConfig) -> int:
    """Today's limit for a campaign: each inbox's own cap (follow-ups included), reduced while it warms up."""
    inboxes = campaign_inboxes(campaign) or [campaign.inbox or settings.GMAIL_ADDRESS]
    return sum(campaign_limit(a, config, campaign) for a in inboxes)


def campaign_sent_today(campaign) -> int:
    return _sent_today_q(sender__in=campaign_inboxes(campaign)).count() if campaign_inboxes(campaign) else 0


def _sent_today_q(**filters):
    return Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT,
                                  sent_at__gte=_day_start(), **filters)


def gap_ok(address: str, config: AgentConfig) -> bool:
    """Has this inbox waited long enough since its last cold email? (Replies don't count.)"""
    gap = config.send_gap_minutes
    if not gap:
        return True
    qs = Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.SENT).exclude(kind=Message.Kind.REPLY)
    qs = qs.filter(sender__in=["", address]) if address.lower() == settings.GMAIL_ADDRESS.lower() else qs.filter(sender__iexact=address)
    last = qs.order_by("-sent_at").values_list("sent_at", flat=True).first()
    return last is None or timezone.now() - last >= timedelta(minutes=gap)


def per_tick_limit(config: AgentConfig) -> int:
    return 1 if config.send_gap_minutes else config.sends_per_tick


def plan_campaign(campaign, ready, connections, config: AgentConfig) -> list[tuple]:
    """Pick which of a campaign's due emails go out now and from which inbox: [(message, inbox)].
    Follow-ups first and from the inbox that wrote first; new emails go to the inbox with most room.
    Each pitch gets at most half of the day's new first emails; each region gets its share, and a settled
    earlier region's leftovers move down."""
    inboxes = campaign_inboxes(campaign, connections)
    if not inboxes:
        return []
    cap_each = {a: campaign_limit(a, config, campaign) for a in inboxes}
    room = {a: cap_each[a] - _sent_today_q(sender__iexact=a).count() for a in inboxes}
    if all(r <= 0 for r in room.values()):
        return []
    total_cap = sum(cap_each.values())
    raw = campaign.shares
    scale = total_cap / (sum(raw) or 1)
    shares = [r * scale for r in raw]
    sent_region = [0, 0, 0]
    for m in _sent_today_q(sender__in=inboxes, lead__campaign=campaign).select_related("lead", "lead__market"):
        sent_region[m.lead.region - 1] += 1
    pending_region = [0, 0, 0]
    for m in ready:
        pending_region[m.lead.region - 1] += 1
    half = (total_cap + 1) // 2
    sent_pitch = {p: _sent_today_q(sender__in=inboxes, kind=Message.Kind.INITIAL, lead__campaign=campaign,
                                   lead__pitch=p).count() for p in campaign.pitches}
    per_tick = {a: 0 for a in inboxes}
    ordered = sorted(ready, key=lambda m: (m.kind == Message.Kind.INITIAL, m.created_at))
    chosen = []
    for m in ordered:
        r = m.lead.region - 1
        allowed = shares[r] + sum(max(0, shares[q] - sent_region[q]) for q in range(r) if pending_region[q] == 0)
        if sent_region[r] >= int(allowed + 0.5):
            continue
        if m.kind == Message.Kind.INITIAL and campaign.pitch_split and sent_pitch.get(m.lead.pitch, 0) >= half:
            continue
        owner = thread_sender(m.lead)
        owner = next((a for a in inboxes if a.lower() == owner.lower()), "") if owner else ""
        choices = [owner] if owner else sorted(inboxes, key=lambda a: -(room[a] - per_tick[a]))
        target = next((a for a in choices if room[a] - per_tick[a] > 0 and per_tick[a] < per_tick_limit(config) and gap_ok(a, config)), None)
        if target is None:
            continue
        chosen.append((m, target))
        per_tick[target] += 1
        sent_region[r] += 1
        pending_region[r] -= 1
        if m.kind == Message.Kind.INITIAL:
            sent_pitch[m.lead.pitch] = sent_pitch.get(m.lead.pitch, 0) + 1
    return chosen


def _drop_bad_address(message: Message) -> bool:
    """Don't send to an address that can't work: stop it here instead of bouncing and hurting the inbox."""
    from ..models import Suppression
    from . import research
    lead = message.lead
    problem = research.address_problem(lead.email)
    if not problem and message.kind == Message.Kind.INITIAL:
        from . import verifier
        problem = verifier.problem(lead.email)  # paid mailbox check (off unless set up in .env)
    if not problem:
        return False
    message.status = Message.Status.FAILED
    message.error = f"Not sent: {problem}."
    message.save(update_fields=["status", "error"])
    if lead.email:
        Suppression.objects.get_or_create(email=lead.email.lower(), defaults={"reason": f"not sent: {problem}"[:200]})
    if lead.status in (Lead.Status.NEW, Lead.Status.QUALIFIED, Lead.Status.DRAFTED):
        lead.status = Lead.Status.NO_EMAIL
        lead.save(update_fields=["status", "updated_at"])
    log(f"Skipped {lead.name}: {problem}. Not emailed.", "warning", lead=lead)
    return True


def send_approved(config: AgentConfig | None = None) -> int:
    """Send approved emails. Cold emails go out only during each business's own working hours,
    within the daily limit; replies to people who wrote back go out straight away."""
    config = config or AgentConfig.get()
    queue = list(
        Message.objects.filter(direction=Message.Direction.OUT, status=Message.Status.APPROVED)
        .select_related("lead", "lead__market")
        .order_by("created_at")
    )
    if not queue:
        return 0
    ready = []
    for message in queue:
        reason = cold_hold_reason(message, config)
        if reason == "postal_address":
            _log_once("Cold emails to some countries are on hold: add your postal address in Settings (required by law).")
        elif not reason:
            if message.kind != Message.Kind.REPLY and _drop_bad_address(message):
                continue
            ready.append(message)
    if not ready:
        return 0
    check_config()

    import contextlib

    sent = 0
    limit_hit = False
    with contextlib.ExitStack() as stack:
        # Log in to every inbox FIRST and plan only with the ones that work, so emails are never handed
        # to an inbox whose password is wrong.
        connections = {}
        for address, password in accounts():
            until = _blocked_until.get(address.lower())
            if until and until > timezone.now():
                continue  # resting after Gmail's daily limit
            try:
                smtp = stack.enter_context(smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=60))
                smtp.login(address, password)
                connections[address] = smtp
            except (smtplib.SMTPException, OSError) as exc:
                if address.lower() == settings.GMAIL_ADDRESS.lower():
                    raise
                _log_once(f"Can't send from {address}: Google rejected its App Password, so it is skipped. "
                          f"Fix GMAIL_APP_PASSWORD for it in .env, or remove its lines. ({str(exc)[:80]})", level="error")
        if not connections:
            return 0
        main = settings.GMAIL_ADDRESS if settings.GMAIL_ADDRESS in connections else next(iter(connections))
        room = {a: max(0, limit_for(a, config) - sent_today_by(a)) for a in connections}
        plan = {a: [] for a in connections}
        per_tick = {a: 0 for a in connections}
        by_campaign = {}
        legacy_ready = []
        for message in ready:
            if message.kind != Message.Kind.REPLY and message.lead.campaign_id:
                by_campaign.setdefault(message.lead.campaign_id, []).append(message)
            else:
                legacy_ready.append(message)
        for group in by_campaign.values():
            campaign = group[0].lead.campaign
            for resting in campaign_inboxes(campaign, connections):
                if inbox_resting(resting):
                    _log_once(f"{resting} is resting for {settings.BLOCK_REST_HOURS // 24} days because Gmail kept blocking its "
                              f"mail. Other inboxes carry on; it restarts at a few emails a day. Run bounce_report to see the codes.",
                              minutes=720, level="error")
            picked = plan_campaign(campaign, group, connections, config)
            if not campaign_inboxes(campaign, connections):
                _log_once(f"Campaign {campaign.key} sends from {', '.join(campaign.inbox_list) or 'no inbox'}, but none of those inboxes is working right now.", level="error")
            for message, inbox in picked:
                plan[inbox].append(message)
        for message in legacy_ready:
            is_cold = message.kind != Message.Kind.REPLY
            owner = thread_sender(message.lead)
            if owner not in plan:
                owner = ""  # that inbox is gone or not working right now
            if not is_cold:
                plan[owner or main].append(message)
                continue
            choices = [owner] if owner else sorted(plan, key=lambda a: -(room[a] - per_tick[a]))
            target = next((a for a in choices if per_tick[a] < room[a] and per_tick[a] < per_tick_limit(config) and gap_ok(a, config)), None)
            if target is None:
                limit_hit = limit_hit or all(per_tick[a] >= room[a] for a in plan)
                continue
            plan[target].append(message)
            per_tick[target] += 1
        for address, messages in plan.items():
            for message in messages:
                try:
                    if send_message(message, config, smtp=connections[address], address=address):
                        sent += 1
                except InboxUnavailable as exc:
                    resume = timezone.now() + timedelta(hours=BLOCK_HOURS)
                    _blocked_until[address.lower()] = resume
                    _log_once(
                        f"Gmail stopped {address} from sending ({str(exc)[:90]}). Emails stay approved and "
                        f"sending from it resumes around {timezone.localtime(resume):%H:%M}. "
                        f"This usually means its daily limit was reached: let it rest and lower your daily limit.",
                        level="error")
                    break  # stop using this inbox for now; nothing is marked failed
    if limit_hit:
        _log_once(f"Today's limit of {capacity(config)} cold emails reached; the rest wait for tomorrow.", level="info")
    return sent
