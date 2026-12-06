"""Per-campaign, per-pitch and per-country results, the Sunday summary and the 300-email verdict."""
from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

from ..models import AgentConfig, Campaign, Lead, Message, ResponseTest, log

VERDICT_AFTER = 300
MIN_SUBJECT_SENDS = 5


def _stats(leads):
    """leads: queryset of leads that got a first email."""
    out = {"first": 0, "followups": 0, "replies": 0, "positive": 0, "calls": 0}
    for lead in leads:
        out["first"] += 1
        out["followups"] += lead.messages.filter(kind=Message.Kind.FOLLOWUP, status=Message.Status.SENT).count()
        inbound = list(lead.messages.filter(direction=Message.Direction.IN))
        if inbound:
            out["replies"] += 1
        if any(m.classification == "interested" for m in inbound):
            out["positive"] += 1
        if lead.call_booked_at:
            out["calls"] += 1
    out["sent"] = out["first"] + out["followups"]
    return out


def contacted(campaign: Campaign, since=None):
    qs = Lead.objects.filter(campaign=campaign, messages__kind=Message.Kind.INITIAL,
                             messages__status=Message.Status.SENT)
    if since:
        qs = qs.filter(messages__sent_at__gte=since)
    return qs.distinct().select_related("market")


def subject_lines(campaign: Campaign, since=None):
    rows = defaultdict(lambda: [0, 0])
    for lead in contacted(campaign, since):
        first = lead.messages.filter(kind=Message.Kind.INITIAL, status=Message.Status.SENT).order_by("sent_at").first()
        if not first:
            continue
        key = first.subject.strip().lower()
        rows[key][0] += 1
        if lead.messages.filter(direction=Message.Direction.IN).exists():
            rows[key][1] += 1
    ranked = [(s, n, r) for s, (n, r) in rows.items() if n >= MIN_SUBJECT_SENDS or len(rows) <= 3]
    ranked.sort(key=lambda x: (-(x[2] / x[1]), -x[1]))
    return ranked[:1], ranked[-1:] if len(ranked) > 1 else []


def verdict(campaign: Campaign) -> dict:
    leads = list(contacted(campaign))
    n = len(leads)
    if n < VERDICT_AFTER:
        return {"ready": False, "text": f"{n} of {VERDICT_AFTER} first emails sent. The verdict comes after {VERDICT_AFTER}."}
    total = _stats(leads)
    pos, rep = total["positive"] / n, total["replies"] / n
    by_pitch = {}
    for p in campaign.pitches:
        subset = [l for l in leads if l.pitch == p]
        by_pitch[p] = (len(subset), _stats(subset)["positive"])
    if pos >= 0.02:
        call, why = "KEEP", f"{total['positive']} positive replies from {n} first emails ({pos:.1%}) is working."
    else:
        rated = {p: (pos_n / n_p) for p, (n_p, pos_n) in by_pitch.items() if n_p >= 100}
        if len(rated) > 1 and max(rated.values()) >= 2 * max(min(rated.values()), 0.002):
            best = max(rated, key=rated.get)
            call, why = "CHANGE THE PITCH", f"The '{best}' pitch is doing at least twice as well as the other. Lean on it."
        elif rep >= 0.03:
            call, why = "CHANGE THE PITCH", f"People reply ({rep:.1%}) but rarely with interest ({pos:.1%}). The offer isn't landing."
        else:
            call, why = "CHANGE THE NICHE", f"Only {rep:.1%} replied and {pos:.1%} were positive across {n} emails. This niche isn't responding."
    return {"ready": True, "call": call, "text": f"{call}: {why}"}


def build(campaign: Campaign, since=None) -> dict:
    leads = list(contacted(campaign, since))
    by_pitch, by_country = defaultdict(list), defaultdict(list)
    for lead in leads:
        by_pitch[lead.pitch or "-"].append(lead)
        by_country[lead.market.name if lead.market_id else "?"].append(lead)
    best, worst = subject_lines(campaign, since)
    return {
        "campaign": campaign,
        "total": _stats(leads),
        "pitches": {k: _stats(v) for k, v in by_pitch.items()},
        "countries": {k: _stats(v) for k, v in sorted(by_country.items())},
        "best": best, "worst": worst,
        "verdict": verdict(campaign),
        "paused": campaign.paused_reason if campaign.paused else "",
    }


def _rate(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def response_test(since=None) -> dict:
    """Response-test results, and its positive reply rate beside normal cold email for the same campaigns."""
    S = ResponseTest.State
    tests = ResponseTest.objects.filter(sent_at__isnull=False).select_related("lead", "followup_message")
    if since:
        tests = tests.filter(sent_at__gte=since)
    tests = list(tests)
    gaps = [t.gap_minutes for t in tests if t.gap_minutes is not None and t.state != S.NO_REPLY]
    resolved = [t for t in tests if t.state in (S.FAST, S.SLOW, S.NO_REPLY)]
    out = {"tests": len(tests), "fast": sum(t.state == S.FAST for t in tests),
           "avg_gap": round(sum(gaps) / len(gaps)) if gaps else None,
           "no_reply": sum(t.state == S.NO_REPLY for t in resolved),
           "no_reply_share": _rate(sum(t.state == S.NO_REPLY for t in resolved), len(resolved)),
           "followups": 0, "replies": 0, "positive": 0, "calls": 0}
    for t in tests:
        emailed = bool(t.followup_message and t.followup_message.status == Message.Status.SENT)
        if not (emailed or t.followup_sent_at):
            continue
        out["followups"] += 1
        inbound = list(t.lead.messages.filter(direction=Message.Direction.IN))
        out["replies"] += int(bool(inbound) or t.followup_replied)
        out["positive"] += int(any(m.classification == "interested" for m in inbound) or t.followup_positive)
        out["calls"] += int(bool(t.lead.call_booked_at))
    out["positive_rate"] = _rate(out["positive"], out["followups"])
    from .response_test import format_gap
    out["avg_gap_text"] = format_gap(out["avg_gap"]) if out["avg_gap"] is not None else "n/a"
    # normal cold email (no response test) for comparison, per campaign
    compare = []
    for c in Campaign.objects.all():
        normal = [l for l in contacted(c, since) if not ResponseTest.objects.filter(lead=l, followup_message__isnull=False).exists()]
        stats = _stats(normal)
        mine = [t for t in tests if t.lead.campaign_id == c.pk and ((t.followup_message and t.followup_message.status == Message.Status.SENT) or t.followup_sent_at)]
        pos = sum(int(any(m.classification == "interested" for m in t.lead.messages.filter(direction=Message.Direction.IN)) or t.followup_positive) for t in mine)
        compare.append({"campaign": c, "cold_first": stats["first"], "cold_positive": stats["positive"],
                        "cold_rate": _rate(stats["positive"], stats["first"]),
                        "test_followups": len(mine), "test_positive": pos, "test_rate": _rate(pos, len(mine))})
    out["compare"] = compare
    return out


def response_test_text(r: dict) -> str:
    lines = ["=== Response test ===",
             f"  tests sent {r['tests']} | average response gap {r['avg_gap_text']} | no reply in 24 hours "
             f"{r['no_reply_share'] if r['no_reply_share'] is not None else 'n/a'}% | follow-ups sent {r['followups']} | "
             f"replies {r['replies']} | positive {r['positive']} | calls booked {r['calls']}"]
    for row in r["compare"]:
        def pct(v):
            return f"{v}%" if v is not None else "n/a"
        lines.append(f"  Campaign {row['campaign'].key} positive reply rate: response test {pct(row['test_rate'])} "
                     f"({row['test_positive']}/{row['test_followups']}) vs normal cold email {pct(row['cold_rate'])} "
                     f"({row['cold_positive']}/{row['cold_first']})")
    return "\n".join(lines) + "\n"


def as_text(reports: list[dict], days: int = 7) -> str:
    lines = [f"NexReach weekly report (last {days} days)\n"]
    for r in reports:
        c = r["campaign"]
        lines.append(f"=== Campaign {c.key}: {c.name} ===")
        if r["paused"]:
            lines.append(f"PAUSED: {r['paused']}")

        def row(label, s):
            return f"  {label:<22} sent {s['sent']:>3} | replies {s['replies']:>3} | positive {s['positive']:>3} | calls booked {s['calls']:>3}"
        lines.append(row("All", r["total"]))
        for k, s in r["pitches"].items():
            lines.append(row(f"Pitch: {k}", s))
        for k, s in r["countries"].items():
            lines.append(row(f"Country: {k}", s))
        if r["best"]:
            s, n, rep = r["best"][0]
            lines.append(f"  Best subject: \"{s}\" ({rep}/{n} replied)")
        if r["worst"]:
            s, n, rep = r["worst"][0]
            lines.append(f"  Worst subject: \"{s}\" ({rep}/{n} replied)")
        lines.append(f"  Verdict: {r['verdict']['text']}\n")
    return "\n".join(lines)


def weekly(config: AgentConfig | None = None) -> bool:
    """On Sundays (once), log the report and email it to the alert address."""
    from . import campaigns
    config = config or AgentConfig.get()
    now = timezone.localtime()
    if now.weekday() != 6 or (config.last_weekly_report and timezone.localtime(config.last_weekly_report).date() == now.date()):
        return False
    live = list(Campaign.objects.filter(active=True))
    if not live:
        return False
    text = as_text([build(c, now - timedelta(days=7)) for c in live]) + "\n" + response_test_text(response_test(now - timedelta(days=7)))
    log("Sunday report ready (see Reports).\n" + text)
    campaigns.notify("NexReach Sunday report", text)
    config.last_weekly_report = timezone.now()
    config.save(update_fields=["last_weekly_report"])
    return True
