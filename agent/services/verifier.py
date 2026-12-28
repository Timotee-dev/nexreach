"""Optional mailbox check run before a FIRST cold email: free built-in (EMAIL_VERIFIER=builtin) or paid (MillionVerifier / ZeroBounce).

Only this kind of service can tell whether a particular mailbox really exists. Off unless
EMAIL_VERIFIER and EMAIL_VERIFIER_KEY are set in .env. Each address is checked once and the answer is
remembered, so you are never charged twice. If the service is down, out of credits or the key is wrong,
sending carries on as before (it never blocks your outreach), and the problem is logged.
"""
from __future__ import annotations

import random
import re
import smtplib
import socket
import string
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

from ..models import EmailCheck

CACHE_DAYS = 30
BAD = "bad"
OK = "ok"
RISKY = "risky"   # catch-all / unknown: the server accepts anything, so we can't tell
ERROR = "error"   # the service itself failed: not the address's fault

# what each service calls "this mailbox does not exist / do not mail"
_MV_BAD = {"invalid", "disposable"}
_MV_RISKY = {"catch_all", "unknown"}
_ZB_BAD = {"invalid", "spamtrap", "abuse", "do_not_mail"}
_ZB_RISKY = {"catch-all", "unknown"}


def enabled() -> bool:
    provider = getattr(settings, "EMAIL_VERIFIER", "")
    return bool(provider == "builtin" or (provider and getattr(settings, "EMAIL_VERIFIER_KEY", "")))


# ---- free built-in checker: ask the recipient's own mail server "would you accept this address?" ----
# It stops before any message is sent. It only works if your internet connection allows outgoing port 25
# (many home/phone networks block it). When it can't reach a server it says "unknown" and sending carries on.
_NO_SUCH_USER = re.compile(r"5\.1\.[01]\b|user unknown|unknown user|no such (user|mailbox|recipient)|"
                           r"(recipient|mailbox|address|account).{0,40}(not found|does not exist|doesn't exist|rejected|invalid|unavailable|disabled)|"
                           r"does not exist|invalid (recipient|mailbox)|not a valid mailbox", re.I)
_port25_blocked_until = {"at": None}


def _mx_hosts(domain: str) -> list[str]:
    import dns.exception
    import dns.resolver
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=5)
        return [str(r.exchange).rstrip(".") for r in sorted(answers, key=lambda r: r.preference)][:2]
    except dns.resolver.NoAnswer:
        return [domain]
    except dns.exception.DNSException:
        return []


def _rcpt(host: str, address: str) -> tuple[int, str]:
    """Ask one mail server about one address, then hang up without sending anything."""
    smtp = smtplib.SMTP(timeout=12)
    try:
        smtp.connect(host, 25)
        smtp.ehlo_or_helo_if_needed()
        smtp.mail(getattr(settings, "GMAIL_ADDRESS", "") or "postmaster@localhost")
        code, msg = smtp.rcpt(address)
        return code, msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass


def _probe(email: str) -> tuple[str, str]:
    now = timezone.now()
    if _port25_blocked_until["at"] and _port25_blocked_until["at"] > now:
        return ERROR, "this internet connection blocks mail servers (port 25)"
    domain = email.rsplit("@", 1)[-1]
    hosts = _mx_hosts(domain)
    if not hosts:
        return BAD, "domain has no mail server"
    for host in hosts:
        try:
            code, msg = _rcpt(host, email)
            if 200 <= code < 300:
                fake = "".join(random.choices(string.ascii_lowercase, k=14)) + "@" + domain
                try:
                    fcode, _ = _rcpt(host, fake)
                except (smtplib.SMTPException, OSError):
                    return OK, "accepted"
                return (RISKY, "catch-all: accepts any address") if 200 <= fcode < 300 else (OK, "accepted")
            if code >= 500 and _NO_SUCH_USER.search(msg):
                return BAD, f"{code} {msg[:80]}"
            return RISKY, f"server would not say ({code})"
        except (socket.timeout, ConnectionRefusedError, TimeoutError, OSError) as exc:
            if isinstance(exc, (smtplib.SMTPException,)):
                continue
            _port25_blocked_until["at"] = now + timedelta(minutes=30)
            return ERROR, "could not reach the mail server on port 25 (your connection probably blocks it)"
        except smtplib.SMTPException:
            continue
    return RISKY, "server did not answer clearly"


def _call(email: str) -> tuple[str, str]:
    provider = settings.EMAIL_VERIFIER.lower()
    key = settings.EMAIL_VERIFIER_KEY
    if provider == "builtin":
        return _probe(email)
    if provider == "millionverifier":
        r = requests.get("https://api.millionverifier.com/api/v3/", params={"api": key, "email": email}, timeout=30)
        data = r.json()
        if data.get("error"):
            return ERROR, str(data["error"])[:120]
        result = str(data.get("result", "")).lower()
        if result == "ok":
            return OK, result
        if result in _MV_BAD:
            return BAD, result
        if result in _MV_RISKY:
            return RISKY, result
        return ERROR, result or "no answer"
    if provider == "zerobounce":
        r = requests.get("https://api.zerobounce.net/v2/validate", params={"api_key": key, "email": email}, timeout=30)
        data = r.json()
        if data.get("error"):
            return ERROR, str(data["error"])[:120]
        status = str(data.get("status", "")).lower()
        if status == "valid":
            return OK, status
        if status in _ZB_BAD:
            return BAD, f"{status} {data.get('sub_status', '')}".strip()
        if status in _ZB_RISKY:
            return RISKY, status
        return ERROR, status or "no answer"
    return ERROR, f"unknown service '{provider}' (use builtin, millionverifier or zerobounce)"


def check(email: str) -> tuple[str, str]:
    """('ok'|'bad'|'risky'|'error', detail). Remembered for 30 days; errors are never remembered."""
    email = (email or "").strip().lower()
    if not email or not enabled():
        return ERROR, "verifier is off"
    cached = EmailCheck.objects.filter(email=email, checked_at__gte=timezone.now() - timedelta(days=CACHE_DAYS)).first()
    if cached:
        return cached.verdict, cached.detail
    try:
        verdict, detail = _call(email)
    except (requests.RequestException, ValueError) as exc:
        return ERROR, f"could not reach the service ({str(exc)[:80]})"
    if verdict != ERROR:
        EmailCheck.objects.update_or_create(email=email, defaults={"verdict": verdict, "detail": detail[:120], "checked_at": timezone.now()})
    return verdict, detail


def problem(email: str) -> str:
    """Reason NOT to send ('' if fine or unknown). Catch-all/unknown addresses are sent unless EMAIL_VERIFIER_SKIP_RISKY=True."""
    verdict, detail = check(email)
    if verdict == BAD:
        return f"the mailbox does not exist ({detail})"
    if verdict == RISKY and getattr(settings, "EMAIL_VERIFIER_SKIP_RISKY", False):
        return f"the mailbox can't be confirmed ({detail})"
    if verdict == ERROR and detail != "verifier is off":
        from .mailer import _log_once
        _log_once(f"Address checker problem: {detail}. Sending carries on without it.", level="error", minutes=720)
    return ""
