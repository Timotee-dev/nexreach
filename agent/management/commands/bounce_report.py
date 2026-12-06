from collections import Counter

from django.core.management.base import BaseCommand

from agent.models import Campaign, Lead, Suppression
from agent.services import campaigns, research


class Command(BaseCommand):
    help = "List every bounced campaign email: the address, why it bounced, where the address came from, and whether its domain still takes mail."

    def handle(self, *args, **options):
        from agent.services import inbox
        self.stdout.write("Reading the bounce notices in your inboxes to find the real reasons (read-only)...")
        self.stdout.write(f"  filled in {inbox.backfill_bounce_reasons()} reasons.")
        for c in Campaign.objects.all():
            bounced, emailed = campaigns.bounce_rate(c)
            self.stdout.write(f"\n=== Campaign {c.key}: {bounced} bounced of {emailed} emailed since the last check started ===")
            self.stdout.write(f"    by reason: {dict(campaigns.bounce_breakdown(c)) or 'none recorded'}")
            kinds = Counter()
            for lead in Lead.objects.filter(campaign=c, status=Lead.Status.BOUNCED).select_related("market").order_by("-updated_at"):
                sup = Suppression.objects.filter(email__iexact=lead.email).first()
                domain = lead.email.rsplit("@", 1)[-1] if "@" in lead.email else ""
                role = lead.email.lower().startswith(campaigns.ROLE_PREFIXES)
                sent = lead.messages.filter(kind="initial", status="sent").order_by("sent_at").first()
                site = lead.scan_cache.get("site_emails") if isinstance(lead.scan_cache, dict) else None
                source = lead.source
                mx = "mx ok" if domain and research.has_mx(domain) else "NO MAIL SERVER"
                kinds[(source, "role" if role else "personal")] += 1
                self.stdout.write(
                    f"  {lead.email:<42} {lead.market.name if lead.market_id else '?':<15} source={source:<10} "
                    f"{'role' if role else 'personal':<8} {mx:<15} from={(sent.sender if sent else '?'):<30} "
                    f"{(sup.reason if sup else 'reason not recorded')[:150]}")
            if kinds:
                self.stdout.write(f"    mix (source, kind): {dict(kinds)}")
            # Which kinds of address are the problem? Sent vs bounced by where the address came from.
            table = {}
            for lead in campaigns._emailed_leads(c):
                key = (lead.source, "found on own website" if lead.email_found_at else "from a listing",
                       "webmail" if campaigns.is_webmail(lead.email) else "business domain")
                row = table.setdefault(key, [0, 0])
                row[0] += 1
                row[1] += int(lead.status == Lead.Status.BOUNCED)
            self.stdout.write("    bounce rate by where the address came from:")
            for (source, how, kind), (sent, bad) in sorted(table.items(), key=lambda x: -x[1][0]):
                self.stdout.write(f"      {source:<10} {how:<20} {kind:<16} sent {sent:>3}  bounced {bad:>3}  ({100 * bad / sent:.0f}%)")
        from django.conf import settings
        from agent.services import mailer
        from agent.models import AgentConfig
        config = AgentConfig.get()
        self.stdout.write("\n=== Inbox status ===")
        for address, _ in mailer.accounts():
            n = len(mailer.blocked_bounces(address))
            state = "RESTING" if mailer.inbox_resting(address) else "ok"
            self.stdout.write(f"  {address:<34} {state:<8} Gmail blocks in last {settings.BLOCK_REST_HOURS}h: {n}  "
                              f"sent today: {mailer.sent_today_by(address)}")
        self.stdout.write("\nAddress errors mean bad data (stale listings, guessed or scraped addresses). "
                          "Blocked/spam means inbox reputation. They need different fixes.")
