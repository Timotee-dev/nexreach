from django.conf import settings
from django.core.management.base import BaseCommand

from agent.models import AgentConfig, Campaign, Market
from agent.services import mailer

WEBSITE_OFFER = ("A new fast, mobile-friendly website that turns visitors into phone calls and quote requests. "
                 "Offer to send a free homepage mockup first. No prices.")
AUTOMATION_OFFER = ("Instant replies to every enquiry, including ones that come in while they're on a job, plus automatic "
                    "follow-ups on quotes that haven't been answered. No website changes.")
CLOSA_OFFER = ("Closa is an AI agent for clinics that answers Instagram DMs, WhatsApp and website chat within a minute and "
               "books the enquiry, including after hours. It is launching soon: offer an early-access pilot and a short "
               "demo call. Closa has no customers, results or case studies yet; never claim any.")
A_ICP = ("Small home-service trade businesses (roofers, plumbers, electricians, HVAC) that serve homeowners locally. "
         "Not national chains, franchises, directories or marketplaces.")
B_ICP = ("Independent aesthetic clinics and med spas that take enquiries by Instagram, WhatsApp, phone or web form. "
         "Not hospitals, large chains or product retailers.")

DEFAULTS = {
    "A": dict(
        name="Nexlab: home service trades", sender_name="Nexora", company_name="Nexlab",
        signature="Nexora from Nexlab\nhttps://nexlab0.netlify.app",
        niche_tags="craft=roofer\ncraft=plumber\ncraft=electrician\ncraft=hvac",
        icp=A_ICP, pitch_split=True, pitch_primary="website", pitch_secondary="automation",
        offer_primary=WEBSITE_OFFER, offer_secondary=AUTOMATION_OFFER,
        markets=["United Kingdom", "United States", "Canada"]),
    "B": dict(
        name="Closa: aesthetic clinics and med spas", sender_name="Timothy", company_name="Closa",
        signature="Timothy from Closa\nhttps://closa-f67c.onrender.com",
        niche_tags=("name~aesthetic|med ?spa|medi ?spa|medical spa|cosmetic clinic|skin clinic|botox|injectables\n"
                    "niche=med spa\nniche=aesthetic clinic"),
        icp=B_ICP, pitch_split=False, pitch_primary="closa", pitch_secondary="",
        offer_primary=CLOSA_OFFER, offer_secondary="",
        markets=["United Kingdom", "United Arab Emirates", "United States", "Canada"]),
}


class Command(BaseCommand):
    help = "Create (or repair) the two campaigns: A on your main inbox, B on your first extra inbox. Safe to run again."

    def handle(self, *args, **options):
        extra = [a for a, _ in mailer.accounts()[1:]]
        inboxes = {"A": settings.GMAIL_ADDRESS, "B": extra[0] if extra else ""}
        for key, d in DEFAULTS.items():
            d = dict(d)
            names = d.pop("markets")
            campaign, created = Campaign.objects.get_or_create(key=key, defaults=d)
            if created or not campaign.inbox:
                campaign.inbox = inboxes[key]
            if not campaign.markets.exists():
                campaign.markets.set(Market.objects.filter(name__in=names))
            campaign.save()
            where = campaign.inbox or "(no inbox yet: add a second Gmail to .env)"
            self.stdout.write(f"  {'created' if created else 'kept   '} campaign {key}: sends from {where}; "
                              f"countries: {', '.join(m.name for m in campaign.markets.all())}")
        # Any other inbox in .env that no campaign uses yet is shared out, alternating, to the campaign with fewer.
        campaigns = list(Campaign.objects.filter(key__in=["A", "B"]))
        used = {x.lower() for c in campaigns for x in c.inbox_list}
        for address in [a for a, _ in mailer.accounts() if a.lower() not in used]:
            smaller = min(campaigns, key=lambda c: len(c.inbox_list))
            smaller.extra_inboxes = (smaller.extra_inboxes.strip() + "\n" + address).strip()
            smaller.save(update_fields=["extra_inboxes"])
            self.stdout.write(f"  added inbox {address} to campaign {smaller.key}")
        for c in campaigns:
            self.stdout.write(f"  campaign {c.key} inboxes ({len(c.inbox_list)}): {', '.join(c.inbox_list)}")
        config = AgentConfig.get()
        if config.legacy_sending:
            self.stdout.write("  note: the old general campaign is switched ON in Settings.")
        else:
            self.stdout.write("  the old general campaign is paused (its leads and drafts are kept).")
