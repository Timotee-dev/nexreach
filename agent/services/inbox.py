"""Reads your Gmail inbox (IMAP), matches replies to leads, classifies them
with Claude and drafts answers. Uses BODY.PEEK so it never marks mail as read."""
import email
import imaplib
import re
from datetime import timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

from bs4 import BeautifulSoup
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from ..models import Lead, Message, Suppression, log
from . import llm, writer
from .mailer import _log_once, accounts, check_config

BOUNCE_SENDERS = ("mailer-daemon", "postmaster")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

CLASSIFY_PROMPT = """Classify this reply to our cold email.

Our last email:
{ours}

Their reply:
{theirs}

Categories:
- "interested": wants to talk, asks for price/proposal/call, or says yes
- "question": asks something but isn't clearly interested yet
- "not_now": interested in principle but wants us to come back later ("not right now", "maybe next quarter")
- "not_interested": declines
- "unsubscribe": asks not to be contacted again (e.g. "no thanks", "remove me", "stop")
- "out_of_office": auto-reply / away message
- "other": anything else

JSON fields: "category" (one of the above), "summary" (one sentence).
"""


def _decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def body_text(msg: email.message.Message) -> str:
    plain, html = "", ""
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if part.get_content_type() == "text/plain" and not plain:
            plain = text
        elif part.get_content_type() == "text/html" and not html:
            html = BeautifulSoup(text, "html.parser").get_text("\n")
    return (plain or html).strip()


def strip_quoted(text: str) -> str:
    """Keep only the new part of a reply."""
    lines = []
    for line in text.splitlines():
        if line.startswith(">") or re.match(r"^On .+wrote:\s*$", line.strip()):
            break
        lines.append(line)
    return "\n".join(lines).strip() or text.strip()


def match_lead(sender: str, in_reply_to: str, references: str):
    ids = [i for i in re.findall(r"<[^>]+>", f"{in_reply_to} {references}")]
    if ids:
        hit = Message.objects.filter(message_id__in=ids, direction=Message.Direction.OUT).select_related("lead").first()
        if hit:
            return hit.lead
    return Lead.objects.filter(email__iexact=sender).first() if sender else None


BOUNCE_KINDS = [
    # Gmail itself refused to send (it happens for yahoo/gmail/business recipients alike): our inbox's reputation
    ("blocked", r"message rejected\.?\s*for more information, go to https://support\.google\.com"),
    ("refused", r"message blocked\s*\*\*\s*your message to \S+ has been blocked"),   # their own mail policy turned us away: neither bad data nor our reputation
    ("address", r"address not found|couldn't be found|could not be found|doesn't exist|does not exist|5\.1\.[0-9]|user unknown|"
                r"no such user|unknown user|nxdomain|domain not found|recipient (address )?rejected|invalid (recipient|address)"),
    ("full", r"mailbox (is )?full|over quota|quota exceeded|5\.2\.2"),
    ("blocked", r"suspicious|blocked|spam|5\.7\.[0-9]|policy|reputation|denied|rejected|blacklist|not authorized"),
]


def bounce_kind(text: str) -> tuple[str, str]:
    """('address' | 'full' | 'blocked' | 'other', short reason): wrong addresses are a data problem,
    blocks are a reputation problem, and they need different fixes."""
    low = (text or "").lower()
    kind = next((k for k, pattern in BOUNCE_KINDS if re.search(pattern, low)), "other")
    match = re.search(r"the response was:\s*(.{0,200})", text or "", re.I | re.S)
    body = " ".join((match.group(1) if match else (text or "")).split())
    code = re.search(r"\b[45]\d\d[ -]\d\.\d\.\d+\b|\b[45]\.\d\.\d+\b", text or "")
    link = re.search(r"[?&]p=(\w+)", text or "")
    tag = ", ".join(x for x in (code.group(0) if code else "", f"p={link.group(1)}" if link else "") if x) or "none"
    return kind, f"[code: {tag}] {body}"[:150]


def handle_bounce(text: str) -> int:
    marked = 0
    kind, snippet = bounce_kind(text)
    for address in set(a.lower() for a in EMAIL_RE.findall(text)):
        for lead in Lead.objects.filter(email__iexact=address).exclude(status=Lead.Status.BOUNCED):
            lead.status = Lead.Status.BOUNCED
            lead.save(update_fields=["status", "updated_at"])
            Suppression.objects.get_or_create(email=address, defaults={"reason": f"bounced ({kind}): {snippet}"[:200]})
            log(f"Email to {lead.name} bounced ({kind}): {snippet}", "warning", lead=lead)
            marked += 1
    return marked


def classify(lead: Lead, text: str) -> dict:
    ours = lead.messages.filter(direction=Message.Direction.OUT, status=Message.Status.SENT).order_by("-sent_at").first()
    data = llm.ask_json(CLASSIFY_PROMPT.format(ours=ours.body[:1500] if ours else "(none)", theirs=text[:3000]), llm.cheap())
    category = str(data.get("category", "other")).strip().lower()
    if category not in {"interested", "question", "not_now", "not_interested", "unsubscribe", "out_of_office", "other"}:
        category = "other"
    return {"category": category, "summary": str(data.get("summary", ""))[:500]}


def process_raw(raw: bytes) -> str | None:
    """Handle one email. Returns what happened, or None if it wasn't for us."""
    msg = email.message_from_bytes(raw)
    message_id = (msg.get("Message-ID") or "").strip()
    if message_id and Message.objects.filter(message_id=message_id).exists():
        return None  # already processed
    sender = parseaddr(msg.get("From", ""))[1].lower()
    text = body_text(msg)

    if any(sender.startswith(prefix) for prefix in BOUNCE_SENDERS):
        from . import campaigns
        marked = handle_bounce(text)
        if marked:
            hits = [l for a in set(x.lower() for x in EMAIL_RE.findall(text))
                    for l in Lead.objects.filter(email__iexact=a, campaign__isnull=False)]
            campaigns.flag_complaint(text, hits)
            campaigns.health_check()
        return "bounce" if marked else None

    lead = match_lead(sender, msg.get("In-Reply-To", ""), msg.get("References", ""))
    if not lead:
        return None

    try:
        received = parsedate_to_datetime(msg.get("Date"))
    except (TypeError, ValueError):
        received = timezone.now()
    new_text = strip_quoted(text)
    inbound = Message.objects.create(
        lead=lead,
        direction=Message.Direction.IN,
        kind=Message.Kind.INBOUND,
        status=Message.Status.RECEIVED,
        subject=_decode(msg.get("Subject"))[:300],
        body=new_text[:10000],
        message_id=message_id,
        in_reply_to=(msg.get("In-Reply-To") or "")[:300],
        received_at=received,
    )
    subject = inbound.subject.strip().lower()
    if subject == "unsubscribe" or (subject.startswith("unsubscribe") and len(new_text) < 40):
        result = {"category": "unsubscribe", "summary": "Clicked unsubscribe."}
    else:
        result = classify(lead, new_text)
    inbound.classification, inbound.summary = result["category"], result["summary"]
    inbound.save(update_fields=["classification", "summary"])

    # Any reply stops pending cold drafts so you don't double-email them.
    lead.messages.filter(
        status__in=[Message.Status.DRAFT, Message.Status.APPROVED],
        kind__in=[Message.Kind.INITIAL, Message.Kind.FOLLOWUP],
    ).update(status=Message.Status.REJECTED, error="Cancelled: they replied.")

    category = result["category"]
    from . import campaigns
    if category in ("unsubscribe", "not_interested", "other"):
        campaigns.flag_complaint(new_text, [lead])
    if category == "unsubscribe":
        lead.status = Lead.Status.UNSUBSCRIBED
        if lead.email:
            Suppression.objects.get_or_create(email=lead.email.lower(), defaults={"reason": "asked to stop"})
        log(f"{lead.name} asked not to be contacted. Done.", "warning", lead=lead)
    elif category == "not_interested":
        lead.status = Lead.Status.NOT_INTERESTED
        log(f"{lead.name} isn't interested: {result['summary']}", lead=lead)
    elif category == "not_now":
        lead.status = Lead.Status.REPLIED
        log(f"{lead.name} says not now: {result['summary']}", lead=lead)
    elif category == "out_of_office":
        log(f"{lead.name} sent an auto-reply; follow-ups continue later.", lead=lead)
        lead.save()
        return category
    else:
        lead.status = Lead.Status.INTERESTED if category == "interested" else Lead.Status.REPLIED
        lead.save()
        if category == "interested":
            campaigns.alert_interested(lead, result["summary"])  # flagged to you at once
        writer.draft_reply(lead, category)
        return category
    lead.save()
    return category


def check_inbox(days: int = 7) -> int:
    """Read every sending inbox (replies arrive at whichever one sent the email)."""
    check_config()
    handled = 0
    for address, password in accounts():
        try:
            handled += _check_one(address, password, days)
        except imaplib.IMAP4.error as exc:
            if address == settings.GMAIL_ADDRESS:
                raise
            _log_once(f"Can't log in to {address}: Google rejected its App Password. Check GMAIL_APP_PASSWORD for it in .env "
                      f"(it must be a 16-letter App Password, not the normal password), or remove those two lines.",
                      level="error")
    return handled


def _check_one(address: str, password: str, days: int) -> int:
    since = (timezone.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    handled = 0
    imap = imaplib.IMAP4_SSL(settings.IMAP_HOST)
    try:
        imap.login(address, password)
        imap.select("INBOX", readonly=True)
        status, data = imap.search(None, f"(SINCE {since})")
        if status != "OK":
            return 0
        for num in data[0].split()[-200:]:
            status, parts = imap.fetch(num, "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            try:
                if process_raw(parts[0][1]):
                    handled += 1
            except llm.LLMError as exc:
                log(f"Couldn't classify a reply: {exc}", "error")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return handled


def backfill_bounce_reasons(days: int = 21) -> int:
    """Read the bounce notices already in the inboxes and record the real reason for addresses
    that were marked bounced before reasons were being kept. Read-only (BODY.PEEK)."""
    since = (timezone.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    fixed = 0
    for address, password in accounts():
        imap = imaplib.IMAP4_SSL(settings.IMAP_HOST)
        try:
            imap.login(address, password)
            imap.select("INBOX", readonly=True)
            status, data = imap.search(None, f'(SINCE {since} FROM "mailer-daemon")')
            if status != "OK":
                continue
            for num in data[0].split()[-300:]:
                status, parts = imap.fetch(num, "(BODY.PEEK[])")
                if status != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                text = body_text(email.message_from_bytes(parts[0][1]))
                kind, snippet = bounce_kind(text)
                for found in set(a.lower() for a in EMAIL_RE.findall(text)):
                    fixed += Suppression.objects.filter(
                        Q(reason__startswith="bounced (refused)") | ~Q(reason__contains="[code:"),
                        email__iexact=found, reason__startswith="bounced").update(
                        reason=f"bounced ({kind}): {snippet}"[:200])
        except (imaplib.IMAP4.error, OSError):
            continue  # an inbox that won't log in just can't be read
        finally:
            try:
                imap.logout()
            except Exception:
                pass
    return fixed
