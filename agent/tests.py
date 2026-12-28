import requests
"""Tests run with Claude, Gmail and the web mocked out: python manage.py test agent"""
import datetime
from datetime import timedelta
from email.message import EmailMessage
from unittest import mock

from django.contrib.auth.models import User
from django.db.models import Count
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Activity, AgentConfig, EmailCheck, Lead, Message, Suppression
from .services import discovery, inbox, llm, loop, mailer, research, verifier, writer

GMAIL = dict(GMAIL_ADDRESS="me@gmail.com", GMAIL_APP_PASSWORD="abcd")


def fake_claude(**answers):
    """One fake for all Claude calls; picks an answer by what the prompt is for."""
    def respond(prompt, model=""):
        if "Classify this reply" in prompt:
            return answers.get("classify", {"category": "other", "summary": ""})
        if "You qualify sales leads" in prompt:
            return answers.get("qualify", {"fit_score": 80, "summary": "s", "hook": "h", "fit_reason": "r"})
        return answers.get("write", {"subject": "s", "body": "b"})
    return mock.patch("agent.services.llm.ask_json", side_effect=respond)


class FakeResp:
    def __init__(self, text, url="https://shop.example.ng/", status=200):
        self.text, self.url, self.status_code = text, url, status


SITE = """<html><head><title>Ada Fashion</title></head><body>
<h1>Ada Fashion House</h1><p>Ankara and bridal wear in Ikeja.</p>
<a href="mailto:hello@adafashion.ng">Email us</a><footer>© 2019 Ada Fashion</footer></body></html>"""


class LLMTests(TestCase):
    def test_extract_json_handles_fences_and_chatter(self):
        self.assertEqual(llm.extract_json('Sure!\n```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(llm.extract_json('text {"b": [1, 2]} trailing'), {"b": [1, 2]})
        with self.assertRaises(llm.LLMError):
            llm.extract_json("no json here")

    @mock.patch("agent.services.llm.subprocess.run")
    def test_claude_cli_parses_result(self, run):
        run.return_value = mock.Mock(returncode=0, stdout='{"type":"result","is_error":false,"result":"{\\"ok\\": true}"}', stderr="")
        self.assertEqual(llm.ask_json("hi"), {"ok": True})
        args = run.call_args[0][0]
        self.assertIn("-p", args)
        self.assertIn("--output-format", args)

    @mock.patch("agent.services.llm.subprocess.run")
    def test_claude_cli_error_raises(self, run):
        run.return_value = mock.Mock(returncode=1, stdout='{"is_error":true,"result":"not logged in"}', stderr="")
        with self.assertRaises(llm.LLMError):
            llm.ask("hi")


class DiscoveryTests(TestCase):
    def test_parse_element(self):
        el = {"type": "node", "id": 5, "tags": {"name": "Mama Put", "website": "mamaput.ng", "contact:phone": "08031234567;0809"}}
        data = discovery.parse_element(el, "Lagos", "amenity=restaurant")
        self.assertEqual(data["website"], "http://mamaput.ng")
        self.assertEqual(data["phone"], "08031234567")
        self.assertEqual(data["source_id"], "osm:node/5")
        self.assertIsNone(discovery.parse_element({"tags": {}}, "Lagos", "amenity=restaurant"))

    @mock.patch("agent.services.discovery.requests")
    def test_discover_creates_and_dedupes(self, req):
        nominatim = mock.Mock(**{"json.return_value": [
            {"osm_type": "node", "osm_id": 9, "category": "shop", "type": "clothes"},  # a shop named "Lagos": skipped
            {"osm_type": "relation", "osm_id": 7, "category": "boundary", "addresstype": "city", "importance": 0.2},
            {"osm_type": "relation", "osm_id": 123, "category": "boundary", "addresstype": "city", "importance": 0.8},
        ]})
        overpass = mock.Mock(**{"json.return_value": {"elements": [
            {"type": "node", "id": 1, "tags": {"name": "A Shop"}},
            {"type": "node", "id": 2, "tags": {"name": "B Shop", "email": "b@b.ng"}},
        ]}})
        overpass.status_code = 200
        req.get.return_value, req.post.return_value = nominatim, overpass
        self.assertEqual(discovery.discover("Lagos", "shop=clothes"), 2)
        self.assertEqual(discovery.discover("Lagos", "shop=clothes"), 0)  # no duplicates
        self.assertIn("3600000123", req.post.call_args.kwargs["data"]["data"])

    def test_rotation_across_markets(self):
        from .models import Market
        config = AgentConfig.get()
        config.target_categories = "office=lawyer\namenity=dentist"
        config.save()
        Market.objects.update(enabled=False)
        Market.objects.filter(name__in=["United States", "United Kingdom"]).update(enabled=True)
        plan = discovery.search_plan(config)
        first = [(m.name, city.split(",")[0], tag) for m, city, tag in plan[:4]]
        self.assertEqual(first, [  # back-to-back searches differ in country AND sector
            ("United States", "New York", "office=lawyer"), ("United Kingdom", "London", "amenity=dentist"),
            ("United States", "New York", "amenity=dentist"), ("United Kingdom", "London", "office=lawyer"),
        ])
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            discovery.discover_next(config)
            discovery.discover_next(config)
        self.assertEqual([c.kwargs["market"].name for c in d.call_args_list], ["United States", "United Kingdom"])


class ResearchTests(TestCase):
    def test_find_emails_filters_junk(self):
        html = '<a href="mailto:Info@Shop.ng?subject=hi">x</a> sales@shop.ng icon@2x.png user@example.com'
        self.assertEqual(research.find_emails(html, "shop.ng"), ["info@shop.ng", "sales@shop.ng"])

    def test_signals(self):
        signals = research.site_signals(FakeResp(SITE, url="http://ada.ng/"), 6.0, SITE)
        text = " ".join(signals)
        self.assertIn("HTTPS", text)
        self.assertIn("mobile", text)
        self.assertIn("2019", text)
        self.assertIn("6s", text)

    @mock.patch("agent.services.research.llm.ask_json")
    @mock.patch("agent.services.research.fetch")
    def test_research_qualifies_and_finds_email(self, fetch, ask):
        fetch.return_value = (FakeResp(SITE), 1.0)
        ask.return_value = {"fit_score": 82, "fit_reason": "Old site", "summary": "Fashion house.", "hook": "Footer says 2019."}
        lead = Lead.objects.create(name="Ada Fashion", website="https://shop.example.ng")
        research.research_lead(lead)
        lead.refresh_from_db()
        self.assertEqual(lead.status, Lead.Status.QUALIFIED)
        self.assertEqual(lead.email, "hello@adafashion.ng")
        self.assertEqual(lead.fit_score, 82)
        self.assertIn("2019", ask.call_args[0][0])  # signals went into the prompt

    @mock.patch("agent.services.research.llm.ask_json", return_value={"fit_score": 90, "summary": "", "hook": "", "fit_reason": ""})
    def test_no_website_no_email_goes_to_call_list(self, _):
        lead = Lead.objects.create(name="Buka", phone="08031234567")
        research.research_lead(lead)
        self.assertEqual(lead.status, Lead.Status.NO_EMAIL)
        self.assertEqual(lead.whatsapp_link, "https://wa.me/2348031234567")

    @mock.patch("agent.services.research.llm.ask_json", return_value={"fit_score": 20})
    def test_low_score_disqualified(self, _):
        lead = Lead.objects.create(name="Bank", email="x@bank.ng")
        research.research_lead(lead)
        self.assertEqual(lead.status, Lead.Status.DISQUALIFIED)


class WriterTests(TestCase):
    @mock.patch("agent.services.writer.llm.ask_json", return_value={"subject": "your 2019 footer", "body": "Hi Ada team, ..."})
    def test_initial_draft_has_footer_and_is_draft(self, _):
        lead = Lead.objects.create(name="Ada", email="a@a.ng", status=Lead.Status.QUALIFIED)
        msg = writer.draft_initial(lead)
        config = AgentConfig.get()
        self.assertEqual(msg.status, Message.Status.DRAFT)
        self.assertIn(config.opt_out_line, msg.body)
        self.assertIn("Nexora from Nexlab", msg.body)
        self.assertEqual(lead.status, Lead.Status.DRAFTED)

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"body": "Following up"})
    def test_followup_threads(self, _):
        lead = Lead.objects.create(name="Ada", email="a@a.ng", status=Lead.Status.CONTACTED)
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="quick idea", message_id="<1@x>")
        msg = writer.draft_followup(lead)
        self.assertEqual(msg.subject, "Re: quick idea")
        self.assertEqual(msg.in_reply_to, "<1@x>")


@override_settings(**GMAIL)
class MailerTests(TestCase):
    def setUp(self):
        self.lead = Lead.objects.create(name="Ada", email="a@a.ng", status=Lead.Status.DRAFTED)
        config = AgentConfig.get()
        config.send_hour_start, config.send_hour_end, config.send_weekdays_only = 0, 24, False  # always open
        config.save()

    def approved(self, kind="initial"):
        return Message.objects.create(lead=self.lead, direction="out", kind=kind, status="approved", subject="hi", body="b")

    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_only_approved_are_sent(self, smtp_cls):
        Message.objects.create(lead=self.lead, direction="out", kind="initial", status="draft", subject="d", body="d")
        msg = self.approved()
        self.assertEqual(mailer.send_approved(), 1)
        msg.refresh_from_db(); self.lead.refresh_from_db()
        self.assertEqual(msg.status, Message.Status.SENT)
        self.assertTrue(msg.message_id)
        self.assertEqual(self.lead.status, Lead.Status.CONTACTED)
        smtp = smtp_cls.return_value.__enter__.return_value
        self.assertEqual(smtp.send_message.call_count, 1)

    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_daily_limit(self, smtp_cls):
        config = AgentConfig.get(); config.daily_send_limit = 2; config.save()
        for i in range(4):
            lead = Lead.objects.create(name=f"L{i}", email=f"l{i}@x.ng")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b")
        self.assertEqual(mailer.send_approved(), 2)
        self.assertEqual(mailer.send_approved(), 0)  # limit reached for today
        self.assertEqual(Message.objects.filter(status="approved").count(), 2)

    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_suppressed_never_sent(self, smtp_cls):
        Suppression.objects.create(email="A@a.ng")
        msg = self.approved()
        mailer.send_approved()
        msg.refresh_from_db()
        self.assertEqual(msg.status, Message.Status.REJECTED)
        self.assertFalse(smtp_cls.return_value.__enter__.return_value.send_message.called)


def raw_email(sender, body, in_reply_to="", msg_id="<reply1@mail.com>"):
    em = EmailMessage()
    em["From"], em["To"], em["Subject"], em["Message-ID"] = sender, "me@gmail.com", "Re: quick idea", msg_id
    if in_reply_to:
        em["In-Reply-To"] = in_reply_to
    em.set_content(body)
    return em.as_bytes()


class InboxTests(TestCase):
    def setUp(self):
        self.lead = Lead.objects.create(name="Ada", email="a@a.ng", status=Lead.Status.CONTACTED)
        Message.objects.create(lead=self.lead, direction="out", kind="initial", status="sent", subject="quick idea",
                               body="hello", message_id="<orig@gmail.com>", sent_at=timezone.now())

    @fake_claude(classify={"category": "interested", "summary": "Wants a price"}, write={"body": "Great — here's a time."})
    def test_interested_reply_drafts_answer(self, _):
        pending = Message.objects.create(lead=self.lead, direction="out", kind="followup", status="draft", subject="Re", body="x")
        result = inbox.process_raw(raw_email("Ada <a@a.ng>", "How much?\n\nOn Mon, You wrote:\n> hello", "<orig@gmail.com>"))
        self.assertEqual(result, "interested")
        self.lead.refresh_from_db(); pending.refresh_from_db()
        self.assertEqual(self.lead.status, Lead.Status.INTERESTED)
        self.assertEqual(pending.status, Message.Status.REJECTED)  # follow-up cancelled
        inbound = self.lead.messages.get(direction="in")
        self.assertEqual(inbound.body, "How much?")
        reply = self.lead.messages.get(kind="reply")
        self.assertEqual(reply.status, Message.Status.DRAFT)
        self.assertEqual(reply.in_reply_to, "<reply1@mail.com>")
        # Same email again is ignored
        self.assertIsNone(inbox.process_raw(raw_email("Ada <a@a.ng>", "How much?", "<orig@gmail.com>")))

    @mock.patch("agent.services.inbox.llm.ask_json", return_value={"category": "unsubscribe", "summary": "stop"})
    def test_unsubscribe(self, _):
        inbox.process_raw(raw_email("a@a.ng", "no thanks"))
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.status, Lead.Status.UNSUBSCRIBED)
        self.assertTrue(Suppression.blocked("a@a.ng"))

    def test_bounce(self):
        inbox.process_raw(raw_email("mailer-daemon@googlemail.com", "Delivery to a@a.ng failed", msg_id="<b@g>"))
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.status, Lead.Status.BOUNCED)

    def test_unrelated_mail_ignored(self):
        self.assertIsNone(inbox.process_raw(raw_email("friend@x.com", "hey")))


class LoopTests(TestCase):
    @mock.patch("agent.services.loop.discovery.discover_next", return_value=3)
    @mock.patch("agent.services.loop.inbox.check_inbox", side_effect=mailer.MailConfigError("no gmail"))
    @mock.patch("agent.services.loop.mailer.send_approved", return_value=0)
    @fake_claude()
    def test_tick_runs_pipeline_and_survives_errors(self, *_):
        Lead.objects.create(name="New", email="n@n.ng")
        results = loop.tick()
        self.assertEqual(results["researched"], 1)
        self.assertEqual(results["drafted"], 1)
        self.assertEqual(results["discovered"], 18)  # behind the daily email target: 6 searches
        self.assertTrue(Message.objects.filter(status="draft").exists())
        self.assertFalse(Message.objects.filter(status="sent").exists())  # nothing sent without approval

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"body": "f"})
    def test_followups_due(self, _):
        config = AgentConfig.get()
        lead = Lead.objects.create(name="Old", email="o@o.ng", status=Lead.Status.CONTACTED,
                                   last_contacted_at=timezone.now() - timedelta(days=10))
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="hi", message_id="<m>")
        self.assertEqual(loop.queue_followups(config), 1)
        self.assertEqual(loop.queue_followups(config), 0)  # already has a pending draft

    def test_paused(self):
        config = AgentConfig.get(); config.agent_enabled = False; config.save()
        self.assertEqual(loop.tick(), {"paused": True})


class ViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(self.user)
        self.lead = Lead.objects.create(name="Ada", email="a@a.ng", status=Lead.Status.DRAFTED, fit_score=80,
                                        site_signals=["No HTTPS"], researched_at=timezone.now())
        self.msg = Message.objects.create(lead=self.lead, direction="out", kind="initial", status="draft", subject="s", body="b")

    def test_pages_render(self):
        for name in ["dashboard", "outbox", "leads", "call_list", "settings", "activity", "lead_add"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertContains(self.client.get(reverse("lead_detail", args=[self.lead.pk])), "No HTTPS")

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)

    def test_edit_and_approve(self):
        self.client.post(reverse("message_action", args=[self.msg.pk]), {"action": "approve", "subject": "new", "body": "edited"})
        self.msg.refresh_from_db()
        self.assertEqual((self.msg.status, self.msg.subject, self.msg.body), ("approved", "new", "edited"))

    def test_reject(self):
        self.client.post(reverse("message_action", args=[self.msg.pk]), {"action": "reject"})
        self.msg.refresh_from_db(); self.lead.refresh_from_db()
        self.assertEqual(self.msg.status, "rejected")
        self.assertEqual(self.lead.status, Lead.Status.DISQUALIFIED)

    def test_add_lead_and_settings(self):
        r = self.client.post(reverse("lead_add"), {"name": "Foreign Co", "website": "https://foreign.co", "email": "x@foreign.co"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Lead.objects.filter(name="Foreign Co", status="new").exists())
        data = {f.name: getattr(AgentConfig.get(), f.name) for f in AgentConfig._meta.fields if f.name not in ("id", "updated_at", "discovery_cursor", "gigs_checked_at", "remotive_checked_at", "gig_source_pauses", "claude_paused_until", "last_weekly_report")}
        data["daily_send_limit"] = 12
        data["agent_enabled"] = "on"
        self.assertEqual(self.client.post(reverse("settings"), data).status_code, 302)
        self.assertEqual(AgentConfig.get().daily_send_limit, 12)


class PhoneTests(TestCase):
    def test_find_phones(self):
        html = """<a href="https://wa.me/2348031234567">Chat</a> <a href="tel:+44 20 7946 0958">UK</a>
        Call 0803 123 4567 or 0909-876-5432. Ref 2024000123456789 order 12345."""
        phones = research.find_phones(html)
        self.assertEqual(phones[0], "+2348031234567")  # WhatsApp first, duplicate removed
        self.assertIn("+442079460958", phones)
        self.assertIn("+2349098765432", phones)
        self.assertEqual(len(phones), 3)

    @mock.patch("agent.services.research.llm.ask_json", return_value={"fit_score": 80})
    @mock.patch("agent.services.research.fetch")
    def test_research_fills_phone(self, fetch, _):
        fetch.return_value = (FakeResp("<p>Call us: +234 803 123 4567</p>"), 1.0)
        lead = Lead.objects.create(name="Shop", website="https://shop.example.ng")
        research.research_lead(lead)
        self.assertEqual(lead.phone, "+2348031234567")
        self.assertEqual(lead.whatsapp_link, "https://wa.me/2348031234567")
        self.assertEqual(lead.status, Lead.Status.NO_EMAIL)

    @mock.patch("agent.services.research.fetch")
    def test_refresh_contacts_command(self, fetch):
        from django.core.management import call_command
        fetch.return_value = (FakeResp('<a href="mailto:hi@shop.ng">x</a> 08031234567'), 1.0)
        lead = Lead.objects.create(name="Shop", website="https://shop.ng", status=Lead.Status.NO_EMAIL)
        call_command("refresh_contacts")
        lead.refresh_from_db()
        self.assertEqual((lead.email, lead.phone, lead.status), ("hi@shop.ng", "+2348031234567", Lead.Status.QUALIFIED))



@override_settings(**GMAIL)
class GlobalMarketTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")
        self.uk = Market.objects.get(name="United Kingdom")
        self.ng = Market.objects.get(name="Nigeria")

    def test_markets_seeded(self):
        from .models import Market
        self.assertEqual(Market.objects.count(), 29)
        self.assertEqual(Market.objects.filter(enabled=True).count(), 21)
        self.assertFalse(Market.objects.get(name="Nigeria").enabled)
        self.assertTrue(Market.objects.get(name="France").enabled)
        self.assertTrue(self.us.enabled and self.uk.enabled)
        self.assertFalse(self.ng.enabled)
        self.assertTrue(Market.objects.get(name="Canada").enabled)
        self.assertFalse(Market.objects.get(name="Germany").enabled)
        self.assertEqual(Market.objects.get(name="Germany").language, "German")
        self.assertIn("San Francisco, United States", Market.objects.get(name="United States").city_list)
        self.assertIn("London, United Kingdom", self.uk.city_list)

    def test_phones_by_country(self):
        html = '<a href="tel:+1 (713) 555-0142">Call</a> Office: (281) 555-0199.'
        self.assertEqual(research.find_phones(html, "1")[:2], ["+17135550142", "+12815550199"])
        self.assertIn("+442079460958", research.find_phones("Call 020 7946 0958 today", "44"))
        self.assertEqual(research.normalise_phone("0803 123 4567", "234"), "+2348031234567")
        self.assertEqual(research.normalise_phone("+234 0803 123 4567", "234"), "+2348031234567")
        lead = Lead.objects.create(name="Firm", market=self.uk)
        self.assertEqual(lead.calling_code, "44")

    def test_send_window_uses_each_business_time_zone(self):
        import datetime
        config = AgentConfig.get()  # 9:00-16:00 weekdays by default
        utc = datetime.timezone.utc
        # Tuesday 15:00 UTC = 15:00 London (open) and 09:00 Chicago (open)
        # Tuesday 21:00 UTC = 21:00 London (closed) and 15:00 Chicago (open)
        us_lead = Lead.objects.create(name="US", market=self.us)
        uk_lead = Lead.objects.create(name="UK", market=self.uk)
        with mock.patch("django.utils.timezone.now", return_value=datetime.datetime(2026, 11, 3, 21, 0, tzinfo=utc)):
            self.assertTrue(config.within_send_window(config.lead_local_now(us_lead)))
            self.assertFalse(config.within_send_window(config.lead_local_now(uk_lead)))
        with mock.patch("django.utils.timezone.now", return_value=datetime.datetime(2026, 11, 7, 15, 0, tzinfo=utc)):
            self.assertFalse(config.within_send_window(config.lead_local_now(uk_lead)))  # Saturday

    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_mixed_queue(self, smtp_cls):
        import datetime
        config = AgentConfig.get()
        config.postal_address = "12 Example Street, Akure, Nigeria"
        config.save()
        us = Lead.objects.create(name="US Firm", email="a@us.com", market=self.us)
        uk = Lead.objects.create(name="UK Firm", email="b@uk.co.uk", market=self.uk)
        replied = Lead.objects.create(name="UK replied", email="c@uk.co.uk", market=self.uk)
        m_us = Message.objects.create(lead=us, direction="out", kind="initial", status="approved", subject="s", body="b")
        m_uk = Message.objects.create(lead=uk, direction="out", kind="initial", status="approved", subject="s", body="b")
        m_reply = Message.objects.create(lead=replied, direction="out", kind="reply", status="approved", subject="Re", body="b")
        evening = datetime.datetime(2026, 11, 3, 21, 0, tzinfo=datetime.timezone.utc)  # open in US, closed in UK
        with mock.patch("django.utils.timezone.now", return_value=evening):
            self.assertEqual(mailer.send_approved(), 2)
        for m in (m_us, m_uk, m_reply):
            m.refresh_from_db()
        self.assertEqual((m_us.status, m_uk.status, m_reply.status), ("sent", "approved", "sent"))

    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_postal_address_required_for_market(self, smtp_cls):
        config = AgentConfig.get()
        config.send_hour_start, config.send_hour_end, config.send_weekdays_only = 0, 24, False
        config.save()
        lead = Lead.objects.create(name="US Firm", email="a@us.com", market=self.us)
        Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b")
        self.assertEqual(mailer.send_approved(), 0)
        mailer.send_approved()
        self.assertEqual(Activity.objects.filter(text__startswith="Cold emails to some countries are on hold").count(), 1)
        config.postal_address = "12 Example Street, Akure, Nigeria"
        config.save()
        self.assertEqual(mailer.send_approved(), 1)

    def test_footer_and_unsubscribe_header(self):
        config = AgentConfig.get()
        config.postal_address = "12 Example Street, Akure, Nigeria"
        lead = Lead.objects.create(name="Firm", email="c@firm.com", market=self.us)
        self.assertIn("12 Example Street", writer.footer(config))
        em = mailer.build(Message(lead=lead, subject="s", body="b"), config)
        self.assertEqual(em["List-Unsubscribe"], "<mailto:me@gmail.com?subject=unsubscribe>")

    def test_unsubscribe_subject_needs_no_claude(self):
        lead = Lead.objects.create(name="Firm", email="c@firm.com", status=Lead.Status.CONTACTED, market=self.us)
        em = EmailMessage()
        em["From"], em["Subject"], em["Message-ID"] = "c@firm.com", "unsubscribe", "<u1@x>"
        em.set_content("")
        with mock.patch("agent.services.llm.ask_json") as ask:
            inbox.process_raw(em.as_bytes())
            ask.assert_not_called()
        lead.refresh_from_db()
        self.assertEqual(lead.status, Lead.Status.UNSUBSCRIBED)

    def test_presets_switch_markets_and_focus(self):
        from django.core.management import call_command
        ng = Lead.objects.create(name="Lagos shop", source="osm", market=self.ng, email="x@x.ng", status="qualified")
        us = Lead.objects.create(name="NY Law", source="osm", market=self.us, email="s@d.com", status="qualified")
        manual = Lead.objects.create(name="Picked by hand", email="m@t.ca", status="qualified")
        call_command("apply_preset", "global", stdout=mock.Mock())
        config = AgentConfig.get()
        self.assertIn("office=lawyer", config.categories)
        self.assertIn("$", config.offer)
        focus = set(Lead.objects.filter(config.focus_filter()).values_list("name", flat=True))
        self.assertEqual(focus, {"NY Law", "Picked by hand"})
        call_command("apply_preset", "nigeria", stdout=mock.Mock())
        config = AgentConfig.get()
        focus = set(Lead.objects.filter(config.focus_filter()).values_list("name", flat=True))
        self.assertEqual(focus, {"Lagos shop", "Picked by hand"})
        self.assertIn("₦", config.offer)

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"subject": "s", "body": "b"})
    def test_writer_gets_country(self, ask):
        lead = Lead.objects.create(name="Firm", email="c@firm.com", market=self.uk, category="lawyer", city="Leeds, United Kingdom")
        writer.draft_initial(lead)
        prompt = ask.call_args[0][0]
        self.assertIn("United Kingdom", prompt)
        self.assertIn("pick the ONE service", prompt)

    def test_pages(self):
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        r = self.client.get(reverse("markets"))
        self.assertContains(r, "United Kingdom")
        import datetime
        sydney = self.us.__class__.objects.get(name="Australia").local_now().strftime("%a %H:%M")
        self.assertContains(r, f"{sydney} there")
        self.assertLess(r.content.find(b"United States"), r.content.find(b"Australia"))  # enabled first
        self.assertContains(r, "Add your postal address")
        self.client.post(reverse("markets"), {"market": self.ng.pk, "enabled": "1"})
        self.ng.refresh_from_db()
        self.assertTrue(self.ng.enabled)
        r = self.client.get(reverse("settings"))
        self.assertContains(r, "Sending &amp; compliance")
        self.assertContains(r, "Sectors to search")
        data = {f.name: getattr(AgentConfig.get(), f.name) for f in AgentConfig._meta.fields if f.name not in ("id", "updated_at", "discovery_cursor", "gigs_checked_at", "remotive_checked_at", "gig_source_pauses", "claude_paused_until", "last_weekly_report")}
        for key in [k for k, v in data.items() if isinstance(v, bool)]:
            data[key] = "on" if data[key] else ""
        data["home_timezone"] = "Mars/Olympus"
        r = self.client.post(reverse("settings"), data)
        self.assertContains(r, "isn&#x27;t a time zone name")
        self.assertContains(self.client.get(reverse("outbox")), "Cold emails go out")
        self.assertEqual(self.client.get(reverse("lead_add")).status_code, 200)



class OverpassFallbackTests(TestCase):
    @mock.patch("agent.services.discovery.requests.post")
    def test_falls_back_to_next_server(self, post):
        busy = mock.Mock(status_code=502)
        ok = mock.Mock(status_code=200, **{"json.return_value": {"elements": []}})
        post.side_effect = [busy, ok]
        self.assertEqual(discovery.run_overpass("q"), {"elements": []})
        self.assertIn("kumi", post.call_args_list[1].args[0])

    @mock.patch("agent.services.discovery.requests.post", return_value=mock.Mock(status_code=504))
    @mock.patch("agent.services.discovery.city_area_id", return_value=1)
    def test_all_busy_moves_on_to_next_search(self, *_):
        config = AgentConfig.get()
        before = config.discovery_cursor
        with self.assertRaises(discovery.OverpassBusy):
            discovery.discover_next(config)
        config.refresh_from_db()
        self.assertNotEqual(config.discovery_cursor, before)  # moves on instead of repeating the same search
        result = loop._step("Finding businesses", lambda: discovery.discover_next(config))
        self.assertEqual(result, 0)
        self.assertTrue(Activity.objects.filter(level="warning", text__contains="busy").exists())


class WhatsAppTests(TestCase):
    def setUp(self):
        from .models import Market
        self.uk = Market.objects.get(name="United Kingdom")
        self.lead = Lead.objects.create(
            name="Leeds Law", phone="+44 7700 900123", market=self.uk, category="lawyer",
            city="Leeds, United Kingdom", status=Lead.Status.NO_EMAIL, fit_score=85, hook="Site isn't mobile friendly.",
        )

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"message": "Hi Leeds Law, quick idea & question?"})
    def test_draft_and_link(self, ask):
        writer.draft_whatsapp(self.lead)
        prompt = ask.call_args[0][0]
        self.assertIn("United Kingdom", prompt)
        self.assertIn("Never mention prices", prompt)
        self.assertIn("sent on WhatsApp", prompt)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.whatsapp_number, "447700900123")
        self.assertEqual(
            self.lead.whatsapp_send_link,
            "https://wa.me/447700900123?text=Hi%20Leeds%20Law%2C%20quick%20idea%20%26%20question%3F",
        )

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"message": "Hello"})
    def test_loop_writes_once_and_skips_sent(self, _):
        config = AgentConfig.get()
        config.research_dm_leads = True
        sent = Lead.objects.create(name="Already messaged", phone="+441130000001", market=self.uk,
                                   status=Lead.Status.NO_EMAIL, whatsapp_sent_at=timezone.now())
        no_phone = Lead.objects.create(name="No phone", market=self.uk, status=Lead.Status.NO_EMAIL)
        self.assertEqual(loop.whatsapp_batch(config), 1)
        self.assertEqual(loop.whatsapp_batch(config), 0)  # not rewritten every check-in
        sent.refresh_from_db(); no_phone.refresh_from_db()
        self.assertEqual((sent.whatsapp_message, no_phone.whatsapp_message), ("", ""))

    def test_views(self):
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        url = reverse("lead_action", args=[self.lead.pk])
        r = self.client.post(url, {"action": "whatsapp_save", "whatsapp_message": "Edited text"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(r.json(), {"ok": True})
        r = self.client.post(url, {"action": "whatsapp_sent", "next": "call_list"})
        self.assertTrue(r.url.endswith(f"#lead-{self.lead.pk}"))
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.whatsapp_message, "Edited text")
        self.assertIsNotNone(self.lead.whatsapp_sent_at)
        page = self.client.get(reverse("call_list"))
        self.assertContains(page, "Edited text")
        self.assertContains(page, 'data-number="447700900123"')
        self.assertContains(page, "Messaged")
        self.assertContains(self.client.get(reverse("lead_detail", args=[self.lead.pk])), "Direct message")

    def test_remove_leads_command(self):
        from django.core.management import call_command
        Lead.objects.create(name="Laos shop", phone="+856 20 5533 9992", source="osm")
        call_command("remove_leads", "--phone-prefix", "+856", "--yes", stdout=mock.Mock())
        self.assertFalse(Lead.objects.filter(name="Laos shop").exists())
        self.assertTrue(Lead.objects.filter(name="Leeds Law").exists())



class DirectMessageTests(TestCase):
    def setUp(self):
        from .models import Market
        self.uk = Market.objects.get(name="United Kingdom")
        self.us = Market.objects.get(name="United States")

    def test_find_socials(self):
        from .contacts import find_socials
        html = """
        <a href="https://www.facebook.com/sharer/sharer.php?u=x">share</a>
        <a href="https://www.instagram.com/p/AbC123/">a post</a>
        <a href="https://instagram.com/smile.dental/">IG</a>
        <a href="https://www.facebook.com/SmileDentalLeeds">FB</a>
        <a href="https://uk.linkedin.com/company/smile-dental-ltd">in</a>
        <a href="https://twitter.com/intent/tweet?text=hi">tweet this</a>
        <a href="https://x.com/smiledental">X</a>
        <a href="https://www.tiktok.com/@smile.dental">tt</a>"""
        self.assertEqual(find_socials(html), {
            "instagram": "https://www.instagram.com/smile.dental/",
            "facebook": "https://www.facebook.com/SmileDentalLeeds",
            "linkedin": "https://www.linkedin.com/company/smile-dental-ltd",
            "x": "https://x.com/smiledental",
            "tiktok": "https://www.tiktok.com/@smile.dental",
        })

    def test_dm_links_and_handles(self):
        from .contacts import dm_link, social_url
        self.assertEqual(dm_link("instagram", "https://www.instagram.com/smile.dental/"), "https://ig.me/m/smile.dental")
        self.assertEqual(dm_link("facebook", "https://www.facebook.com/SmileDentalLeeds"), "https://m.me/SmileDentalLeeds")
        self.assertEqual(dm_link("facebook", "https://www.facebook.com/profile.php?id=123"), "https://www.facebook.com/profile.php?id=123")
        self.assertEqual(social_url("instagram", "@smile.dental"), "https://www.instagram.com/smile.dental/")
        self.assertEqual(social_url("linkedin", "smile-dental"), "https://www.linkedin.com/company/smile-dental")
        self.assertEqual(social_url("instagram", "not a link at all ///"), "")

    def test_phone_kinds(self):
        from .contacts import phone_kind
        self.assertEqual(phone_kind("+44 7700 900123", "44"), "mobile")
        self.assertEqual(phone_kind("020 7946 0123", "44"), "landline")
        self.assertEqual(phone_kind("0803 123 4567", "234"), "mobile")
        self.assertEqual(phone_kind("(713) 555-0142", "1"), "unknown")
        self.assertEqual(phone_kind("020 7946 0123", "44", whatsapp_confirmed=True), "whatsapp")
        landline = Lead.objects.create(name="Office", phone="020 7946 0123", market=self.uk)
        self.assertEqual((landline.whatsapp_number, landline.whatsapp_link), ("", ""))

    def test_osm_tags(self):
        el = {"type": "node", "id": 7, "tags": {"name": "Smile", "contact:whatsapp": "+447700900123",
                                                "phone": "02079460123", "contact:instagram": "smile.dental",
                                                "contact:facebook": "https://facebook.com/smile"}}
        data = discovery.parse_element(el, "London, United Kingdom", "amenity=dentist")
        self.assertEqual(data["phone"], "+447700900123")
        self.assertTrue(data["whatsapp_confirmed"])
        self.assertEqual(data["socials"]["instagram"], "https://www.instagram.com/smile.dental/")
        self.assertEqual(data["socials"]["facebook"], "https://www.facebook.com/smile")

    @mock.patch("agent.services.research.llm.ask_json", return_value={"fit_score": 80})
    @mock.patch("agent.services.research.fetch")
    def test_research_prefers_whatsapp_number_and_collects_socials(self, fetch, _):
        html = """<p>Office: 020 7946 0123</p><a href="https://wa.me/447700900123">Chat on WhatsApp</a>
                  <a href="https://instagram.com/leedsfirm">IG</a>"""
        fetch.return_value = (FakeResp(html), 1.0)
        lead = Lead.objects.create(name="Firm", website="https://firm.co.uk", market=self.uk, phone="020 7946 0999")
        research.research_lead(lead)
        lead.refresh_from_db()
        self.assertEqual((lead.phone, lead.whatsapp_confirmed, lead.phone_kind), ("+447700900123", True, "whatsapp"))
        self.assertEqual(lead.socials, {"instagram": "https://www.instagram.com/leedsfirm/"})
        self.assertEqual(lead.status, Lead.Status.NO_EMAIL)

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"message": "Hi"})
    def test_social_only_leads_get_messages(self, ask):
        lead = Lead.objects.create(name="IG only", market=self.us, status=Lead.Status.NO_EMAIL,
                                   socials={"instagram": "https://www.instagram.com/igonly/"})
        Lead.objects.create(name="Nothing", market=self.us, status=Lead.Status.NO_EMAIL)
        config = AgentConfig.get()
        self.assertEqual(loop.whatsapp_batch(config), 0)  # emails first: no Claude spent on DMs by default
        config.research_dm_leads = True
        self.assertEqual(loop.whatsapp_batch(config), 1)
        self.assertIn("sent on Instagram", ask.call_args[0][0])
        lead.refresh_from_db()
        self.assertEqual(lead.whatsapp_message, "Hi")

    def test_page_order_buttons_and_saving(self):
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        base = dict(status=Lead.Status.NO_EMAIL, market=self.uk, whatsapp_message="Hello there")
        Lead.objects.create(name="Landline Ltd", phone="020 7946 0123", fit_score=95, **base)
        Lead.objects.create(name="Insta Co", socials={"instagram": "https://www.instagram.com/instaco/"}, fit_score=70, **base)
        Lead.objects.create(name="WA Co", phone="+447700900123", whatsapp_confirmed=True, fit_score=60, **base)
        Lead.objects.create(name="Done Co", phone="+447700900124", whatsapp_confirmed=True, fit_score=99,
                            whatsapp_sent_at=timezone.now(), dm_channel="instagram", **base)
        page = self.client.get(reverse("call_list")).content.decode()
        order = [page.find(n) for n in ["WA Co", "Insta Co", "Landline Ltd", "Done Co"]]
        self.assertEqual(order, sorted(order))  # best channel first, already-messaged last
        self.assertIn('data-url="https://ig.me/m/instaco"', page)
        self.assertIn("Landline — call", page)
        self.assertIn("Messaged on Instagram", page)
        lead = Lead.objects.get(name="Landline Ltd")
        self.client.post(reverse("lead_action", args=[lead.pk]), {
            "action": "socials_save", "social_instagram": "@landline.ltd", "social_facebook": "",
        })
        lead.refresh_from_db()
        self.assertEqual(lead.socials, {"instagram": "https://www.instagram.com/landline.ltd/"})
        self.client.post(reverse("lead_action", args=[lead.pk]), {"action": "whatsapp_sent", "channel": "instagram"})
        lead.refresh_from_db()
        self.assertEqual(lead.dm_channel, "instagram")
        self.assertContains(self.client.get(reverse("lead_detail", args=[lead.pk])), 'id="socials"')

    @mock.patch("agent.services.research.fetch")
    def test_refresh_contacts_finds_socials(self, fetch):
        from django.core.management import call_command
        fetch.return_value = (FakeResp('<a href="https://www.facebook.com/oldfirm">fb</a>'), 1.0)
        lead = Lead.objects.create(name="Old", website="https://old.com", phone="+17135550142", market=self.us,
                                   status=Lead.Status.NO_EMAIL)
        call_command("refresh_contacts", stdout=mock.Mock())
        lead.refresh_from_db()
        self.assertEqual(lead.socials, {"facebook": "https://www.facebook.com/oldfirm"})


class FoursquareTests(TestCase):
    PLACE = {"fsq_place_id": "abc123", "name": "Smile Dental", "location": {"formatted_address": "1 Main St, Houston"},
             "tel": "(713) 555-0142", "website": "smiledental.com", "email": "hi@smiledental.com",
             "social_media": {"instagram": "smile.dental", "facebook_id": "123456789"}}

    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")

    def test_to_lead(self):
        from .services import foursquare
        data = foursquare.to_lead(self.PLACE, "Houston, United States", "amenity=dentist")
        self.assertEqual(data["website"], "http://smiledental.com")
        self.assertEqual(data["email"], "hi@smiledental.com")
        self.assertEqual(data["socials"]["instagram"], "https://www.instagram.com/smile.dental/")
        self.assertEqual(data["socials"]["facebook"], "https://www.facebook.com/123456789")
        self.assertEqual(data["category"], "dentist")

    @override_settings(FOURSQUARE_API_KEY="k")
    @mock.patch("agent.services.foursquare.requests.get")
    def test_discover_counts_usage_dedupes_and_respects_limit(self, get):
        from .models import ApiUsage
        from .services import foursquare
        get.return_value = mock.Mock(status_code=200, **{"json.return_value": {"results": [self.PLACE]}})
        Lead.objects.create(name="SMILE DENTAL", city="Dallas, United States")  # other city: not a duplicate
        self.assertEqual(foursquare.discover("Houston, United States", "amenity=dentist", self.us), 1)
        self.assertEqual(foursquare.discover("Houston, United States", "amenity=dentist", self.us), 0)
        self.assertEqual(ApiUsage.used("foursquare"), 2)
        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer k")
        self.assertIn("X-Places-Api-Version", headers)
        config = AgentConfig.get()
        config.foursquare_monthly_limit = 2
        self.assertFalse(foursquare.available(config))

    @override_settings(FOURSQUARE_API_KEY="k")
    @mock.patch("agent.services.discovery.discover", return_value=3)
    @mock.patch("agent.services.foursquare.discover", side_effect=__import__("agent.services.foursquare", fromlist=["x"]).FoursquareError("bad key"))
    def test_rotation_uses_both_and_survives_foursquare_errors(self, fsq, osm):
        config = AgentConfig.get()
        self.assertEqual(discovery.discover_next(config), 3)
        self.assertTrue(fsq.called and osm.called)
        self.assertTrue(Activity.objects.filter(text__contains="bad key").exists())

    @mock.patch("agent.services.discovery.discover", return_value=1)
    @mock.patch("agent.services.foursquare.discover")
    def test_no_key_skips_foursquare(self, fsq, osm):
        discovery.discover_next(AgentConfig.get())
        fsq.assert_not_called()


REDDIT_JSON = {"data": {"children": [
    {"data": {"id": "a1", "title": "[Hiring] Need a Django developer to build a booking site", "selftext": "Budget $1500. Email me at owner@shop.com",
              "author": "shopowner", "created_utc": 0, "permalink": "/r/forhire/comments/a1/x/", "over_18": False}},
    {"data": {"id": "a2", "title": "[For Hire] I build websites", "selftext": "", "author": "dev", "created_utc": 0,
              "permalink": "/r/forhire/comments/a2/x/", "over_18": False}},
    {"data": {"id": "a3", "title": "[Hiring] Logo designer", "selftext": "Need a logo", "author": "x", "created_utc": 0,
              "permalink": "/r/forhire/comments/a3/x/", "over_18": False}},
]}}


class GigTests(TestCase):
    def setUp(self):
        import time
        for child in REDDIT_JSON["data"]["children"]:
            child["data"]["created_utc"] = time.time() - 3600

    @mock.patch("agent.services.gigs.requests.get")
    def test_reddit_filters_hiring_and_keywords(self, get):
        from .services import gigs
        config = AgentConfig.get()
        config.remotive_enabled = config.mastodon_enabled = False
        config.hn_gigs_enabled = False
        config.gig_subreddits = "forhire"
        get.return_value = mock.Mock(status_code=200, **{"json.return_value": REDDIT_JSON})
        self.assertEqual(gigs.find_gigs(config, force=True), 1)
        gig = Lead.objects.get(kind="gig")
        self.assertEqual((gig.source_id, gig.post_author, gig.email), ("reddit:a1", "shopowner", "owner@shop.com"))
        self.assertEqual(gig.post_url, "https://www.reddit.com/r/forhire/comments/a1/x/")
        self.assertEqual(gigs.find_gigs(config), 0)  # not due again yet
        self.assertEqual(gigs.find_gigs(config, force=True), 0)  # no duplicates

    @mock.patch("agent.services.gigs.requests.get")
    def test_hn_seeking_freelancer(self, get):
        from .services import gigs
        now = timezone.now().isoformat()
        responses = {
            gigs.HN_SEARCH: {"hits": [{"objectID": "999", "title": "Ask HN: Freelancer? Seeking freelancer? (November 2026)"}]},
            gigs.HN_ITEM.format(id="999"): {"children": [
                {"id": 1, "author": "acme", "created_at": now, "text": "SEEKING FREELANCER | Remote | <p>Need a React dashboard. contact@acme.io"},
                {"id": 2, "author": "me", "created_at": now, "text": "SEEKING WORK | Remote | Python developer"},
            ]},
        }
        get.side_effect = lambda url, **kw: mock.Mock(status_code=200, raise_for_status=lambda: None,
                                                    **{"json.return_value": responses[url]})
        config = AgentConfig.get()
        config.remotive_enabled = config.mastodon_enabled = False
        config.gig_subreddits = ""
        self.assertEqual(gigs.find_gigs(config, force=True), 1)
        gig = Lead.objects.get(kind="gig")
        self.assertEqual((gig.source, gig.email), ("hn", "contact@acme.io"))

    @mock.patch("agent.services.gigs.requests.get", return_value=mock.Mock(status_code=403))
    def test_reddit_blocked_is_logged_not_fatal(self, _):
        from .services import gigs
        config = AgentConfig.get()
        config.remotive_enabled = config.mastodon_enabled = False
        config.hn_gigs_enabled = False
        self.assertEqual(gigs.find_gigs(config, force=True), 0)
        self.assertTrue(Activity.objects.filter(text__contains="HTTP 403").exists())

    @fake_claude()
    def test_gig_research_and_isolation_from_cold_email(self, _):
        with mock.patch("agent.services.llm.ask_json", return_value={
            "fit_score": 88, "fit_reason": "Web build", "summary": "A booking site", "budget": "$1500", "reply": "Hi! Happy to help."
        }):
            gig = Lead.objects.create(kind="gig", source="reddit", name="g", post_title="[Hiring] booking site",
                                      post_text="Budget $1500", email="owner@shop.com", post_author="shopowner")
            loop.research_batch(AgentConfig.get())
        gig.refresh_from_db()
        self.assertEqual((gig.status, gig.budget, gig.whatsapp_message), (Lead.Status.QUALIFIED, "$1500", "Hi! Happy to help."))
        self.assertEqual(loop.draft_batch(AgentConfig.get()), 0)  # no cold email for gigs
        self.assertEqual(loop.whatsapp_batch(AgentConfig.get()), 0)

    def test_gigs_page_and_email_action(self):
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        config = AgentConfig.get()
        config.postal_address = "12 Example Street, Akure"
        config.save()
        gig = Lead.objects.create(kind="gig", source="reddit", name="g", post_title="[Hiring] booking site", status="qualified",
                                  fit_score=88, post_author="shopowner", email="owner@shop.com", whatsapp_message="Hi there",
                                  post_url="https://www.reddit.com/r/forhire/comments/a1/x/", budget="$1500")
        Lead.objects.create(kind="gig", source="hn", name="poor", post_title="Logo", status="disqualified", fit_score=10)
        page = self.client.get(reverse("gigs"))
        self.assertContains(page, "Reddit message")
        self.assertContains(page, 'data-author="shopowner"')
        self.assertContains(page, "budget: $1500")
        self.assertNotContains(page, ">Logo<")
        self.assertContains(self.client.get(reverse("gigs") + "?all=1"), "Logo")
        self.assertContains(self.client.get(reverse("dashboard")), 'href="/gigs/"')
        self.client.post(reverse("lead_action", args=[gig.pk]), {"action": "gig_email", "next": "gigs"})
        msg = Message.objects.get(lead=gig)
        self.assertEqual((msg.kind, msg.status, msg.subject), ("reply", "draft", "Re: [Hiring] booking site"))
        self.assertIn("12 Example Street", msg.body)
        self.client.post(reverse("lead_action", args=[gig.pk]), {"action": "whatsapp_sent", "channel": "reddit", "next": "gigs"})
        gig.refresh_from_db()
        self.assertEqual(gig.dm_channel, "reddit")
        self.assertContains(self.client.get(reverse("settings")), "Gig postings")



class MoreSourceTests(TestCase):
    def setUp(self):
        self.config = AgentConfig.get()
        self.config.gig_subreddits = ""
        self.config.hn_gigs_enabled = False

    @mock.patch("agent.services.gigs.requests.get")
    def test_remotive_contract_only_four_times_a_day(self, get):
        from .services import gigs
        today = timezone.now().strftime("%Y-%m-%dT%H:%M:%S")
        get.return_value = mock.Mock(status_code=200, **{"json.return_value": {"jobs": [
            {"id": 1, "url": "https://remotive.com/remote-jobs/software-dev/django-dev-1", "title": "Django developer",
             "company_name": "Acme", "job_type": "contract", "publication_date": today,
             "candidate_required_location": "Worldwide", "salary": "$60/hr", "description": "<p>Build our Django API</p>"},
            {"id": 2, "url": "https://remotive.com/x/2", "title": "Senior Django engineer", "company_name": "Big",
             "job_type": "full_time", "publication_date": today, "description": "Django"},
        ]}})
        self.config.mastodon_enabled = False
        self.assertEqual(gigs.find_gigs(self.config, force=True), 1)
        gig = Lead.objects.get(kind="gig")
        self.assertEqual((gig.source, gig.post_author), ("remotive", "Acme"))
        self.assertIn("$60/hr", gig.post_text)
        self.assertEqual(gigs.remotive_gigs(self.config), 0)  # not again within 6 hours
        self.assertEqual(get.call_count, 1)

    @mock.patch("agent.services.gigs.requests.get")
    def test_mastodon_needs_clear_request(self, get):
        from .services import gigs
        now = timezone.now().isoformat()
        posts = [
            {"id": "1", "uri": "u1", "url": "https://mastodon.social/@bakery/1", "created_at": now,
             "account": {"acct": "bakery@example.org"}, "content": "<p>We're looking for a web developer to rebuild our bakery website #hiring</p>"},
            {"id": "2", "uri": "u2", "url": "https://mastodon.social/@dev/2", "created_at": now,
             "account": {"acct": "dev"}, "content": "<p>I'm a freelance developer, available for projects! Need a website? #hiring</p>"},
            {"id": "3", "uri": "u3", "url": "https://mastodon.social/@co/3", "created_at": now,
             "account": {"acct": "co"}, "content": "<p>We're hiring a barista #hiring</p>"},
        ]
        get.return_value = mock.Mock(status_code=200, **{"json.return_value": posts})
        self.config.remotive_enabled = False
        self.config.mastodon_tags = "hiring"
        self.assertEqual(gigs.find_gigs(self.config, force=True), 1)
        gig = Lead.objects.get(kind="gig")
        self.assertEqual((gig.source, gig.post_author), ("mastodon", "@bakery@example.org"))

    @mock.patch("agent.services.gigs.requests.get", return_value=mock.Mock(status_code=503))
    def test_sources_down_are_logged(self, _):
        from .services import gigs
        self.config.mastodon_tags = "hiring"
        self.assertEqual(gigs.find_gigs(self.config, force=True), 0)
        self.assertTrue(Activity.objects.filter(text__contains="Remotive unavailable").exists())
        self.assertTrue(Activity.objects.filter(text__contains="Mastodon #hiring unavailable").exists())

    @mock.patch("agent.services.writer.llm.ask_json", return_value={"subject": "s", "body": "b"})
    def test_writes_in_country_language(self, ask):
        from .models import Market
        de = Market.objects.get(name="Germany")
        lead = Lead.objects.create(name="Kanzlei", email="a@k.de", market=de)
        writer.draft_initial(lead)
        self.assertIn("Write in German.", ask.call_args[0][0])
        lead2 = Lead.objects.create(name="Firm", email="a@f.com", market=Market.objects.get(name="United States"))
        writer.draft_initial(lead2)
        self.assertIn("Write in English.", ask.call_args[0][0])

    def test_enable_all_and_sectors(self):
        from .models import Market
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        self.client.post(reverse("markets"), {"all": "on"})
        self.assertFalse(Market.objects.filter(enabled=False).exists())
        self.assertContains(self.client.get(reverse("markets")), "29 of 29 countries on")
        self.client.post(reverse("markets"), {"all": "off"})
        self.assertFalse(Market.objects.filter(enabled=True).exists())
        self.assertIn("healthcare=physiotherapist", AgentConfig.get().categories)
        self.assertIn("jobbit", AgentConfig.get().subreddits)
        self.assertContains(self.client.get(reverse("settings")), "Mastodon")


class EmailFinderTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")

    def test_extraction_tricks(self):
        key = 0x42
        cf = format(key, "02x") + "".join(format(ord(c) ^ key, "02x") for c in "hello@acmelaw.com")
        html = f"""<html><body>
          <span class="__cf_email__" data-cfemail="{cf}">[email&#160;protected]</span>
          <p>Write to office [at] acmelaw [dot] com</p>
          <p>noreply@acmelaw.com</p><p>privacy@acmelaw.com</p>
          <script type="application/ld+json">{{"@type":"LegalService","email":"intake@acmelaw.com"}}</script>
          <a href="mailto:partner@gmail.com">x</a>
        </body></html>"""
        emails = research.find_emails(html, "acmelaw.com")
        self.assertIn("hello@acmelaw.com", emails)
        self.assertIn("office@acmelaw.com", emails)
        self.assertIn("intake@acmelaw.com", emails)
        self.assertNotIn("noreply@acmelaw.com", emails)
        self.assertEqual(emails[0], "hello@acmelaw.com")          # own domain + role address first
        self.assertEqual(emails[-1], "partner@gmail.com")         # other domains last
        self.assertLess(emails.index("intake@acmelaw.com"), emails.index("privacy@acmelaw.com"))

    def test_contact_links(self):
        html = '<a href="/about-us">About</a><a href="https://other.com/contact">x</a><a href="/services">Get in touch</a><a href="mailto:a@b.com">contact</a>'
        self.assertEqual(research.contact_links(html, "https://firm.com/"),
                         ["https://firm.com/about-us", "https://firm.com/services"])

    @override_settings(EMAIL_MX_CHECK=True)
    def test_mx_check(self):
        research.has_mx.cache_clear()
        with mock.patch("agent.services.research.has_mx", side_effect=lambda d: d != "dead-domain.com"):
            self.assertTrue(research.usable_email("info@firm.com"))
            self.assertFalse(research.usable_email("info@dead-domain.com"))
            self.assertFalse(research.usable_email("noreply@firm.com"))
            data = {"name": "Dead Co", "email": "info@dead-domain.com", "source": "osm", "source_id": "osm:node/1"}
            lead = discovery._create_lead(data, self.us)
            self.assertEqual((lead.email, lead.email_found_at), ("", None))

    def test_contactable_query(self):
        q = discovery.overpass_query(1, "office=lawyer", 60, contactable_only=True)  # default: proven union format
        for key in ("website", "contact:website", "url", "email", "contact:email"):
            self.assertIn(f'nwr["office"="lawyer"]["name"]["{key}"](area.a);', q)
        self.assertIn("[timeout:90]", q)
        self.assertIn("out center tags 60", q)
        p = discovery.overpass_query(1, "office=lawyer", 60, contactable_only=True, style="pattern")
        self.assertIn('[~"^(website|contact:website|url|email|contact:email)$"~"."]', p)
        self.assertNotIn("website", discovery.overpass_query(1, "office=lawyer", 60))
        self.assertEqual(discovery.QUERY_STYLES[0], "union")

    @mock.patch("agent.services.discovery.run_overpass")
    def test_rejected_format_falls_back(self, run):
        discovery._working_style["style"] = None
        run.side_effect = [discovery.OverpassBadQuery("syntax"), {"elements": []}]
        self.assertEqual(discovery.run_search(1, "office=lawyer", 60, True), {"elements": []})
        self.assertIn('[~"^(', run.call_args_list[1][0][0])  # second try used the pattern format
        discovery._working_style["style"] = None

    def test_scan_finds_emails_sets_aside_dead_ends_and_saves_claude(self):
        a = Lead.objects.create(name="A", website="https://a.com", market=self.us)
        b = Lead.objects.create(name="B", website="https://b.com", market=self.us)
        c = Lead.objects.create(name="C", market=self.us)  # no website, nothing to contact
        facts = {
            "A": {"emails": ["info@a.com"], "phones": [], "whatsapp": [], "socials": {}, "signals": ["No HTTPS"], "text": "law", "title": "A"},
            "B": {"emails": [], "phones": ["+17135550142"], "whatsapp": [], "socials": {}, "signals": [], "text": "", "title": "B"},
            "C": {"emails": [], "phones": [], "whatsapp": [], "socials": {}, "signals": ["No website listed"], "text": "", "title": ""},
        }
        with mock.patch("agent.services.research.gather", side_effect=lambda l, *a, **k: facts[l.name]):
            self.assertEqual(research.scan_contacts(AgentConfig.get()), 1)
        a.refresh_from_db(); b.refresh_from_db(); c.refresh_from_db()
        self.assertEqual((a.email, a.status), ("info@a.com", "new"))
        self.assertIsNotNone(a.email_found_at)
        self.assertEqual(b.phone, "+17135550142")
        self.assertEqual(c.status, Lead.Status.DISQUALIFIED)
        self.assertEqual(research.emails_found_today(), 1)
        # Emailable leads are researched first, and research reuses the scan (no second website visit).
        config = AgentConfig.get()
        self.assertEqual([l.name for l in research.research_queue(config)], ["A"])  # emails only by default
        config.research_dm_leads = True
        self.assertEqual([l.name for l in research.research_queue(config)], ["A", "B"])
        with mock.patch("agent.services.research.gather") as gather, \
             mock.patch("agent.services.research.llm.ask_json", return_value={"fit_score": 80, "summary": "s", "hook": "h", "fit_reason": "r"}):
            research.research_lead(a)
            gather.assert_not_called()
        a.refresh_from_db()
        self.assertEqual((a.status, a.site_signals, a.scan_cache), (Lead.Status.QUALIFIED, ["No HTTPS"], {}))

    @mock.patch("agent.services.loop.discovery.discover_next", return_value=50)
    def test_discovery_keeps_going_until_daily_target(self, discover_next):
        config = AgentConfig.get()
        config.daily_email_target, config.scan_per_tick, config.min_new_leads, config.searches_when_behind = 2, 3, 1, 3
        Lead.objects.create(name="waiting", market=self.us, email="w@w.com", contacts_checked_at=timezone.now())
        self.assertEqual(loop.maybe_discover(config), 150)                      # behind target: 3 searches
        for i in range(2):
            Lead.objects.create(name=f"f{i}", market=self.us, email=f"f{i}@f.com", email_found_at=timezone.now(),
                                status="qualified")
        self.assertEqual(loop.maybe_discover(config), 0)                        # target met, queue not empty
        for i in range(6):
            Lead.objects.create(name=f"u{i}", market=self.us)                   # unscanned queue full (2 x scan size)
        config.daily_email_target = 99
        self.assertEqual(loop.maybe_discover(config), 0)

    def test_dashboard_counter(self):
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        Lead.objects.create(name="x", market=self.us, email="x@x.com", email_found_at=timezone.now())
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "New emails found today")
        self.assertContains(page, "1<span")
        self.assertContains(self.client.get(reverse("settings")), "Daily email target")



class EmailsFirstTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")

    def _scanned(self, category, n, with_email):
        for i in range(n):
            Lead.objects.create(name=f"{category}{i}", category=category, market=self.us,
                                contacts_checked_at=timezone.now(), email=f"a{i}@{category}.com" if i < with_email else "")

    def test_poor_sectors_are_skipped(self):
        config = AgentConfig.get()
        config.target_categories = "craft=plumber\noffice=lawyer"
        from .models import Market
        Market.objects.exclude(pk=self.us.pk).update(enabled=False)
        self.us.cities = "Houston, United States"
        self.us.save()
        self._scanned("plumber", 40, 1)    # 2.5% -> poor
        self._scanned("lawyer", 40, 20)    # 50%
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            discovery.discover_next(config)
            discovery.discover_next(config)
        self.assertEqual([c.args[1] for c in d.call_args_list], ["office=lawyer", "office=lawyer"])
        config.skip_poor_sectors = False
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            discovery.discover_next(config)
            discovery.discover_next(config)
        self.assertEqual(sorted(c.args[1] for c in d.call_args_list), ["craft=plumber", "office=lawyer"])

    @mock.patch("agent.services.gigs.requests.get", return_value=mock.Mock(status_code=403))
    def test_blocked_subreddit_paused_for_a_day(self, get):
        from .services import gigs
        config = AgentConfig.get()
        config.gig_subreddits = "jobbit"
        config.hn_gigs_enabled = config.remotive_enabled = config.mastodon_enabled = False
        gigs.find_gigs(config, force=True)
        calls = get.call_count
        gigs.find_gigs(config, force=True)
        self.assertEqual(get.call_count, calls)  # not retried for 24 hours
        self.assertIn("reddit:jobbit", AgentConfig.get().gig_source_pauses)
        self.assertEqual(Activity.objects.filter(text__contains="r/jobbit").count(), 1)

    @mock.patch("agent.services.research.scan_many")
    def test_refresh_contacts_revives_leads(self, scan_many):
        from django.core.management import call_command
        dm = Lead.objects.create(name="DM", website="https://dm.com", market=self.us, status="no_email", fit_score=80)
        dead = Lead.objects.create(name="Dead", website="https://dead.com", market=self.us, status="disqualified",
                                   fit_reason="No email, phone or social account found.")
        poor = Lead.objects.create(name="Poor", website="https://poor.com", market=self.us, status="disqualified",
                                   fit_score=20, fit_reason="Too big")
        facts = {"emails": ["x@y.com"], "phones": [], "whatsapp": [], "socials": {}}
        scan_many.side_effect = lambda leads, **k: [dict(facts) for _ in leads]
        with mock.patch("agent.management.commands.refresh_contacts.scan_many", scan_many):
            call_command("refresh_contacts", stdout=mock.Mock())
        for lead in (dm, dead, poor):
            lead.refresh_from_db()
        self.assertEqual((dm.status, dead.status, poor.status), ("qualified", "new", "disqualified"))
        self.assertTrue(all(l.email == "x@y.com" for l in (dm, dead, poor)))



class SectorBalanceTests(TestCase):
    def setUp(self):
        from .models import Market
        Market.objects.exclude(name="United States").update(enabled=False)
        us = Market.objects.get(name="United States")
        us.cities = "Houston, United States"
        us.save()
        self.us = us

    def test_crowded_sector_waits_its_turn(self):
        config = AgentConfig.get()
        config.target_categories = "amenity=dentist\noffice=lawyer\noffice=accountant"
        for i in range(60):
            Lead.objects.create(name=f"d{i}", category="dentist", market=self.us)
        for i in range(5):
            Lead.objects.create(name=f"l{i}", category="lawyer", market=self.us)
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            for _ in range(4):
                discovery.discover_next(config)
        tags = [c.args[1] for c in d.call_args_list]
        self.assertNotIn("amenity=dentist", tags)
        self.assertEqual(set(tags), {"office=lawyer", "office=accountant"})

    def test_everything_crowded_still_searches(self):
        config = AgentConfig.get()
        config.target_categories = "amenity=dentist"
        for i in range(60):
            Lead.objects.create(name=f"d{i}", category="dentist", market=self.us)
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            discovery.discover_next(config)
        self.assertEqual(d.call_args.args[1], "amenity=dentist")



class SpreadTests(TestCase):
    def test_burst_covers_many_countries_and_sectors(self):
        from .models import Market
        config = AgentConfig.get()
        plan = discovery.search_plan(config)
        first = plan[:21]
        self.assertEqual(len({m.name for m, _, _ in first}), 21)   # 21 different countries in a row
        self.assertGreater(len({t for _, _, t in first}), 15)      # and many different sectors
        self.assertEqual(config.searches_when_behind, 6)

    @mock.patch("agent.services.discovery.run_overpass", return_value={"elements": []})
    @mock.patch("agent.services.discovery.city_area_id", return_value=3600000123)
    def test_city_lookup_is_cached(self, lookup, _):
        from .models import Market
        us = Market.objects.get(name="United States")
        discovery.discover("Houston, United States", "office=lawyer", market=us, contactable_only=True)
        discovery.discover("Houston, United States", "amenity=dentist", market=us, contactable_only=True)
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(Market.objects.get(pk=us.pk).area_ids["Houston, United States"], 3600000123)


class FinderTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")

    @mock.patch("agent.services.finder.research.scan_contacts", return_value=7)
    @mock.patch("agent.services.finder.discovery.discover_next", return_value=40)
    def test_cycle_searches_when_queue_low_then_scans(self, discover, scan):
        from .services import finder
        result = finder.cycle()
        self.assertEqual(result, {"searched": 40, "emails_found": 7, "emails_today": 7})
        scan.assert_called_once_with(mock.ANY, limit=finder.SCAN_BATCH, workers=finder.SCAN_WORKERS)
        for i in range(finder.SCAN_BATCH):
            Lead.objects.create(name=f"q{i}", market=self.us)  # queue full: no map search this round
        discover.reset_mock()
        finder.cycle()
        discover.assert_not_called()

    @mock.patch("agent.services.finder.research.scan_contacts")
    def test_idle_when_target_met_or_paused(self, scan):
        from .services import finder
        config = AgentConfig.get()
        config.daily_email_target = 1
        config.save()
        Lead.objects.create(name="x", market=self.us, email="x@x.com", email_found_at=timezone.now())
        self.assertTrue(finder.cycle()["idle"])
        config.agent_enabled = False
        config.save()
        self.assertEqual(finder.cycle(), {"paused": True})
        scan.assert_not_called()

    @mock.patch("agent.services.finder.research.scan_contacts", return_value=0)
    @mock.patch("agent.services.finder.discovery.discover_next", side_effect=discovery.OverpassBusy("busy"))
    def test_busy_map_servers_dont_stop_scanning(self, _, scan):
        from .services import finder
        self.assertEqual(finder.cycle()["searched"], 0)
        scan.assert_called_once()
        self.assertTrue(Activity.objects.filter(text__contains="Email finder: busy").exists())

    @fake_claude()
    @mock.patch("agent.services.loop.research.scan_contacts")
    @mock.patch("agent.services.loop.maybe_discover")
    def test_claude_tick_leaves_finding_to_the_finder(self, discover, scan, _):
        with mock.patch("agent.services.loop.inbox.check_inbox", return_value=0), \
             mock.patch("agent.services.loop.mailer.send_approved", return_value=0), \
             mock.patch("agent.services.loop.gigs.find_gigs", return_value=0):
            results = loop.tick(finding=False)
        discover.assert_not_called()
        scan.assert_not_called()
        self.assertNotIn("discovered", results)

    @mock.patch("agent.services.finder.cycle", return_value={"emails_found": 3, "emails_today": 3})
    def test_background_loop_stops_cleanly(self, cycle):
        import threading
        from .services import finder
        stop = threading.Event()
        lines = []
        t = threading.Thread(target=finder.run_forever, args=(stop, 0, lines.append))
        t.start()
        time_limit = __import__("time").time() + 2
        while cycle.call_count < 2 and __import__("time").time() < time_limit:
            pass
        stop.set()
        t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertTrue(any("+3 emails" in l for l in lines))


class PerSearchTests(TestCase):
    def setUp(self):
        from .models import Market
        Market.objects.exclude(name="United States").update(enabled=False)
        self.us = Market.objects.get(name="United States")
        self.us.cities = "Chicago, United States\nTinyville, United States"
        self.us.save()

    def _finished_run(self, city, tag, emails, businesses=20):
        from .models import SearchRun
        run = SearchRun.objects.create(market=self.us, city=city, tag=tag, businesses=businesses, reported=True)
        for i in range(businesses):
            Lead.objects.create(name=f"{city}{tag}{run.pk}-{i}", market=self.us, search_run=run, category=tag,
                                contacts_checked_at=timezone.now(), email=f"e{i}@x{run.pk}.com" if i < emails else "")
        return run

    @mock.patch("agent.services.discovery.run_overpass")
    @mock.patch("agent.services.discovery.cached_area_id", return_value=1)
    def test_search_is_recorded_sized_and_reported(self, _, overpass):
        from .models import SearchRun
        overpass.return_value = {"elements": [
            {"type": "node", "id": i, "tags": {"name": f"Firm {i}", "website": f"https://f{i}.com"}} for i in range(12)
        ]}
        config = AgentConfig.get()
        config.target_categories = "office=lawyer"
        self.assertEqual(discovery.discover_next(config), 12)
        self.assertIn("out center tags 60", overpass.call_args[0][0])  # reliable size, no timeouts
        run = SearchRun.objects.get()
        self.assertEqual((run.businesses, run.leads.count()), (12, 12))
        facts = lambda l, *a, **k: {"emails": [f"info@{l.name.split()[1]}.com"] if int(l.name.split()[1]) < 11 else [],
                                     "phones": [], "whatsapp": [], "socials": {}, "signals": [], "text": "", "title": ""}
        with mock.patch("agent.services.research.gather", side_effect=facts):
            research.scan_contacts(config, limit=50)
        run.refresh_from_db()
        self.assertTrue(run.reported)
        self.assertTrue(Activity.objects.filter(text__contains="12 businesses → 11 emails").exists())
        self.assertEqual(research.average_emails_per_search(), 11.0)

    def test_cities_and_sectors_that_fall_short_are_skipped(self):
        for _ in range(3):
            self._finished_run("Tinyville, United States", "office=lawyer", emails=2)
            self._finished_run("Chicago, United States", "office=lawyer", emails=25, businesses=30)  # sector avg 13.5
        config = AgentConfig.get()
        config.target_categories = "office=lawyer"
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            for _ in range(3):
                discovery.discover_next(config)
        self.assertEqual({c.args[0] for c in d.call_args_list}, {"Chicago, United States"})
        config.min_emails_per_search = 0
        with mock.patch.object(discovery, "discover", return_value=0) as d:
            discovery.discover_next(config)
            discovery.discover_next(config)
        self.assertIn("Tinyville, United States", {c.args[0] for c in d.call_args_list})

    def test_dashboard_shows_average(self):
        self._finished_run("Chicago, United States", "office=lawyer", emails=12)
        self._finished_run("Chicago, United States", "amenity=dentist", emails=8)
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "Avg emails per search")
        self.assertContains(page, "10.0<span")
        self.assertContains(self.client.get(reverse("settings")), "Min emails per search")



class RestoreTests(TestCase):
    def test_migration_restores_reliable_settings(self):
        import importlib
        from django.apps import apps as global_apps
        mig = importlib.import_module("agent.migrations.0013_back_to_reliable_search")
        config = AgentConfig.get()
        config.search_size = 200
        config.target_categories = "\n".join(f"shop=x{i}" for i in range(200))
        config.save()
        mig.forwards(global_apps, None)
        config.refresh_from_db()
        self.assertEqual(config.search_size, 60)
        self.assertEqual(len(config.categories), 29)
        self.assertEqual(config.categories[0], "office=lawyer")
        config.target_categories = "office=lawyer\namenity=dentist"  # a short custom list is left alone
        config.save()
        mig.forwards(global_apps, None)
        config.refresh_from_db()
        self.assertEqual(config.categories, ["office=lawyer", "amenity=dentist"])


class EmailsFoundPageTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")
        user = User.objects.create_superuser("t", "t@t.com", "pw")
        self.client.force_login(user)
        now = timezone.now()
        self.waiting = Lead.objects.create(name="Waiting Law", email="a@w.com", email_found_at=now, market=self.us,
                                           contacts_checked_at=now)
        self.drafted = Lead.objects.create(name="Drafted Dental", email="b@d.com", email_found_at=now, market=self.us,
                                           status="drafted", fit_score=80)
        self.not_fit = Lead.objects.create(name="Big Chain", email="c@c.com", email_found_at=now, market=self.us,
                                           status="disqualified", fit_score=30, fit_reason="Large chain with a modern site")
        Lead.objects.create(name="Old", email="d@o.com", email_found_at=now - timezone.timedelta(days=3), market=self.us)
        Lead.objects.create(name="No email", market=self.us)

    def test_lists_found_emails_with_their_step(self):
        page = self.client.get(reverse("emails_found"))
        for text in ("Waiting Law", "a@w.com", "Waiting for Claude", "Drafted: approve it", "Big Chain",
                     "Large chain with a modern site", "Research &amp; draft now", "All stages · 3"):
            self.assertContains(page, text)
        self.assertNotContains(page, "No email")
        self.assertNotContains(page, ">Old<")
        self.assertContains(self.client.get(reverse("emails_found") + "?day=all"), "All stages · 4")
        only = self.client.get(reverse("emails_found") + "?day=today&stage=not_fit")
        self.assertContains(only, "Big Chain")
        self.assertNotContains(only, "Waiting Law")
        self.assertContains(self.client.get(reverse("dashboard")), "/emails/?day=today")

    def test_research_and_draft_now(self):
        claude = {"fit_score": 82, "fit_reason": "Small firm, old site", "summary": "s", "hook": "h",
                  "subject": "quick idea", "body": "Hi"}
        with mock.patch("agent.services.llm.ask_json", return_value=claude):
            r = self.client.post(reverse("lead_action", args=[self.waiting.pk]),
                                 {"action": "research_and_draft", "next": "/emails/?day=today"})
        self.assertRedirects(r, "/emails/?day=today", fetch_redirect_response=False)
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, Lead.Status.DRAFTED)
        self.assertTrue(Message.objects.filter(lead=self.waiting, status="draft").exists())

    def test_process_next_ten(self):
        claude = {"fit_score": 75, "fit_reason": "r", "summary": "s", "hook": "h", "subject": "s", "body": "b"}
        with mock.patch("agent.services.llm.ask_json", return_value=claude):
            self.client.post(reverse("emails_found"), {"action": "process_next"})
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, Lead.Status.DRAFTED)

    def test_claude_limit_is_shown(self):
        from .services.llm import LLMError
        with mock.patch("agent.services.llm.ask_json", side_effect=LLMError("usage limit reached")):
            r = self.client.post(reverse("emails_found"), {"action": "process_next"}, follow=True)
        self.assertContains(r, "usage limit reached")


class BacklogTests(TestCase):
    def setUp(self):
        from .models import Market
        self.us = Market.objects.get(name="United States")

    def _waiting(self, n, domain="firm{i}.com"):
        now = timezone.now()
        return [Lead.objects.create(name=f"Firm {i}", email=f"info@{domain.format(i=i)}", market=self.us,
                                    contacts_checked_at=now, email_found_at=now,
                                    scan_cache={"signals": ["No HTTPS"], "text": "law", "title": "t"}) for i in range(n)]

    def test_eight_businesses_per_claude_call(self):
        leads = self._waiting(10)
        def answer(prompt, model=""):
            n = prompt.count("--- BUSINESS ")
            return {"results": [{"i": i, "fit_score": 80 if i % 2 else 40, "fit_reason": "r", "summary": "s",
                                 "hook": "h"} for i in range(1, n + 1)]}
        with mock.patch("agent.services.llm.ask_json", side_effect=answer) as ask:
            self.assertEqual(research.research_many(leads), 10)
        self.assertEqual(ask.call_count, 2)  # 8 + 2, not 10 calls
        statuses = [Lead.objects.get(pk=l.pk).status for l in leads]
        self.assertEqual(statuses.count("qualified"), 5)
        self.assertEqual(statuses.count("disqualified"), 5)

    def test_missing_answers_fall_back_to_single_calls(self):
        leads = self._waiting(3)
        replies = [{"results": [{"i": 1, "fit_score": 90, "fit_reason": "r", "summary": "s", "hook": "h"}]},
                   {"fit_score": 70, "fit_reason": "r2", "summary": "s", "hook": "h"},
                   {"fit_score": 30, "fit_reason": "r3", "summary": "s", "hook": "h"}]
        with mock.patch("agent.services.llm.ask_json", side_effect=replies):
            research.research_many(leads)
        self.assertEqual([Lead.objects.get(pk=l.pk).fit_score for l in leads], [90, 70, 30])

    def test_chains_set_aside_without_claude(self):
        for i in range(4):
            Lead.objects.create(name=f"SATS {i}", email=f"branch{i}@sats.no", market=self.us,
                                contacts_checked_at=timezone.now())
        for i in range(4):
            Lead.objects.create(name=f"Solo {i}", email=f"owner{i}@gmail.com", market=self.us,
                                contacts_checked_at=timezone.now())
        indie = Lead.objects.create(name="Indie", email="hi@indie.com", market=self.us, contacts_checked_at=timezone.now())
        self.assertEqual(research.mark_chains(), 4)
        self.assertEqual(Lead.objects.filter(email__endswith="@sats.no", status="disqualified").count(), 4)
        self.assertIn("4 locations share sats.no", Lead.objects.filter(email__endswith="@sats.no").first().fit_reason)
        self.assertFalse(Lead.objects.filter(email__endswith="@gmail.com", status="disqualified").exists())
        indie.refresh_from_db()
        self.assertEqual(indie.status, "new")

    def test_placeholder_emails_ignored(self):
        html = "<p>first.last@metosin.fi</p><p>fornavn.etternavn@firma.no</p><p>hello@metosin.fi</p>"
        self.assertEqual(research.find_emails(html, "metosin.fi"), ["hello@metosin.fi"])

    def test_tick_uses_batches(self):
        self._waiting(5)
        answer = lambda p, model="": {"results": [{"i": i, "fit_score": 75, "fit_reason": "r", "summary": "s", "hook": "h"}
                                        for i in range(1, p.count("--- BUSINESS ") + 1)]} if "--- BUSINESS" in p \
            else {"subject": "s", "body": "b"}
        with mock.patch("agent.services.llm.ask_json", side_effect=answer) as ask:
            self.assertEqual(loop.research_batch(AgentConfig.get()), 5)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(AgentConfig.get().research_per_tick, 16)


class ClaudeLimitTests(TestCase):
    def test_reset_time_parses_midnight_lagos(self):
        from zoneinfo import ZoneInfo
        from agent.services import llm
        when = llm.reset_time("You've hit your weekly limit · resets 12am (Africa/Lagos)")
        local = when.astimezone(ZoneInfo("Africa/Lagos"))
        self.assertEqual((local.hour, local.minute), (0, 2))
        self.assertGreater(when, timezone.now())

    def test_limit_error_pauses_claude_work_but_not_finding(self):
        from unittest import mock
        from agent.services import llm, loop
        AgentConfig.get()
        err = llm.LLMLimit("limit", timezone.now() + timedelta(hours=3))
        with mock.patch.object(loop, "research_batch", side_effect=err) as rb, \
             mock.patch.object(loop, "draft_batch", return_value=0) as db, \
             mock.patch.object(loop.inbox, "check_inbox", return_value=0), \
             mock.patch.object(loop.gigs, "find_gigs", return_value=0):
            loop.tick(finding=False)
            self.assertTrue(rb.called)
            self.assertFalse(db.called)  # stopped straight after the limit
            self.assertIsNotNone(AgentConfig.get().claude_paused_until)
            rb.reset_mock()
            loop.tick(finding=False)
            self.assertFalse(rb.called)  # next check-in doesn't retry Claude

    def test_cli_limit_message_raises_llmlimit(self):
        from unittest import mock
        from agent.services import llm
        fake = mock.Mock(returncode=1, stdout='{"is_error": true, "result": "You\'ve hit your weekly limit · resets 12am (Africa/Lagos)"}', stderr="")
        with mock.patch.object(llm.subprocess, "run", return_value=fake):
            with self.assertRaises(llm.LLMLimit):
                llm._claude_cli("hi")


class LenientJsonTests(TestCase):
    def test_unescaped_quotes_and_newlines_are_rescued(self):
        from agent.services import llm
        raw = '{"subject": "uw website laadt erg traag", "body": "Goedendag,\n\nDe "afspraken" pagina is traag.\n\nGroet"}'
        data = llm.extract_json(raw)
        self.assertEqual(data["subject"], "uw website laadt erg traag")
        self.assertIn('"afspraken"', data["body"])

    def test_cut_off_reply_still_gives_subject_and_body(self):
        from agent.services import llm
        data = llm.extract_json('{"subject": "Snelle vraag", "body": "Goedendag,\\n\\nBij een controle')
        self.assertEqual(data["subject"], "Snelle vraag")
        self.assertTrue(data["body"].startswith("Goedendag"))

    def test_one_bad_draft_does_not_stop_the_rest(self):
        from unittest import mock
        from agent.services import loop, writer
        Lead.objects.create(name="A", email="a@a.nl", status="qualified", fit_score=80)
        Lead.objects.create(name="B", email="b@b.nl", status="qualified", fit_score=70)
        calls = []
        def fake(lead, config):
            calls.append(lead.name)
            if lead.name == "A":
                raise llm.LLMError("bad json")
        with mock.patch.object(writer, "draft_initial", side_effect=fake):
            self.assertEqual(loop.draft_batch(AgentConfig.get()), 1)
        self.assertEqual(calls, ["A", "B"])


class DuplicateTests(TestCase):
    def test_same_email_gets_one_draft(self):
        a = Lead.objects.create(name="Clinic", email="info@clinic.se", status="drafted")
        Message.objects.create(lead=a, direction="out", kind="initial", status="draft", subject="s", body="b")
        b = Lead.objects.create(name="Clinic", email="INFO@clinic.se", status="drafted")
        Message.objects.create(lead=b, direction="out", kind="initial", status="draft", subject="s", body="b")
        c = Lead.objects.create(name="Clinic", email="info@clinic.se", status="new")
        self.assertEqual(research.mark_duplicates(), 2)
        self.assertEqual(Message.objects.filter(status="draft").count(), 1)
        self.assertEqual(Lead.objects.get(pk=a.pk).status, "drafted")
        for lead in (b, c):
            self.assertTrue(Lead.objects.get(pk=lead.pk).fit_reason.startswith("Duplicate"))

    def test_duplicates_are_not_counted_as_a_chain(self):
        for _ in range(3):
            Lead.objects.create(name="Clinic", email="info@clinic.se")
        research.mark_chains()
        reasons = list(Lead.objects.values_list("fit_reason", flat=True))
        self.assertFalse(any(r.startswith("Chain") for r in reasons))
        self.assertEqual(Lead.objects.filter(status="new").count(), 1)


class AgencyTests(TestCase):
    def test_agency_sectors_added_alongside_others(self):
        tags = AgentConfig.get().categories
        self.assertIn("office=advertising_agency", tags)
        self.assertIn("amenity=dentist", tags)
        self.assertLess(sum(t in ("office=advertising_agency", "office=web_design") for t in tags) / len(tags), 0.1)

    def test_agency_gets_white_label_pitch(self):
        from agent.models import is_agency
        self.assertTrue(is_agency("advertising agency"))
        self.assertTrue(is_agency("web design agency"))
        self.assertFalse(is_agency("real estate agency"))
        self.assertFalse(is_agency("travel agency"))
        lead = Lead.objects.create(name="Pixel Co", email="hi@pixel.co", category="marketing agency", status="qualified")
        seen = {}
        def fake(prompt, model=""):
            seen["p"] = prompt
            return {"subject": "s", "body": "b"}
        with mock.patch.object(writer.llm, "ask_json", side_effect=fake):
            writer.draft_initial(lead)
        self.assertIn("white-label", seen["p"])
        other = Lead.objects.create(name="Dent", email="d@d.se", category="dentist", status="qualified")
        with mock.patch.object(writer.llm, "ask_json", side_effect=fake):
            writer.draft_initial(other)
        self.assertNotIn("white-label", seen["p"])


@override_settings(**GMAIL, EXTRA_GMAIL_ACCOUNTS=[("two@gmail.com", "pw2"), ("three@gmail.com", "pw3")],
                   WARMUP_START=10, WARMUP_STEP=3)
class MultiInboxTests(TestCase):
    def _approved(self, n, **lead_kw):
        msgs = []
        for i in range(n):
            lead = Lead.objects.create(name=f"B{i}{lead_kw.get('tag','')}", email=f"b{i}{lead_kw.get('tag','')}@x.com", status="drafted")
            msgs.append(Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b"))
        return msgs

    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_spreads_across_inboxes_with_warmup(self, smtp, _):
        config = AgentConfig.get(); config.daily_send_limit = 25; config.sends_per_tick = 50; config.save()
        self._approved(60)
        self.assertEqual(mailer.capacity(config), 25 + 10 + 10)
        self.assertEqual(mailer.send_approved(config), 45)
        senders = dict(Message.objects.filter(status="sent").values_list("sender").annotate(n=Count("id")))
        self.assertEqual(senders, {"me@gmail.com": 25, "two@gmail.com": 10, "three@gmail.com": 10})

    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_followup_goes_from_same_inbox(self, smtp, _):
        lead = Lead.objects.create(name="T", email="t@x.com", status="contacted")
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", sender="three@gmail.com",
                               sent_at=timezone.now() - timedelta(days=5), subject="s", body="b")
        follow = Message.objects.create(lead=lead, direction="out", kind="followup", status="approved", subject="Re: s", body="f")
        mailer.send_approved(AgentConfig.get())
        follow.refresh_from_db()
        self.assertEqual(follow.sender, "three@gmail.com")

    def test_warmup_grows_daily(self):
        lead = Lead.objects.create(name="W", email="w@x.com")
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", sender="two@gmail.com",
                               sent_at=timezone.now() - timedelta(days=4), subject="s", body="b")
        config = AgentConfig.get(); config.daily_send_limit = 40
        self.assertEqual(mailer.limit_for("two@gmail.com", config), 22)
        self.assertEqual(mailer.limit_for("me@gmail.com", config), 40)


class LeanClaudeTests(TestCase):
    def _run(self, **kw):
        fake = mock.Mock(returncode=0, stdout='{"result": "{}"}', stderr="")
        with mock.patch.object(llm.subprocess, "run", return_value=fake) as run:
            llm._claude_cli("hi")
        return run.call_args[0][0]

    def test_lean_flags_used_by_default(self):
        llm._LEAN["on"] = True
        cmd = self._run()
        self.assertIn("--system-prompt", cmd)
        self.assertIn("--tools", cmd)

    @override_settings(CLAUDE_LEAN=False)
    def test_can_switch_off(self):
        self.assertNotIn("--system-prompt", self._run())

    def test_falls_back_if_cli_rejects_flags(self):
        llm._LEAN["on"] = True
        bad = mock.Mock(returncode=1, stdout="", stderr="error: unknown option '--tools'")
        good = mock.Mock(returncode=0, stdout='{"result": "ok"}', stderr="")
        with mock.patch.object(llm.subprocess, "run", side_effect=[bad, good]) as run:
            self.assertEqual(llm._claude_cli("hi"), "ok")
        self.assertNotIn("--system-prompt", run.call_args_list[1][0][0])
        llm._LEAN["on"] = True


class NullCharacterTests(TestCase):
    def test_control_characters_are_removed_before_calling_claude(self):
        fake = mock.Mock(returncode=0, stdout='{"result": "ok"}', stderr="")
        with mock.patch.object(llm.subprocess, "run", return_value=fake) as run:
            llm._claude_cli("Website text: hello\x00 world\x07!")
        sent = run.call_args[0][0][2]
        self.assertNotIn("\x00", sent)
        self.assertNotIn("\x07", sent)
        self.assertIn("hello", sent)
        self.assertIn("\n", llm.clean("a\nb"))  # normal line breaks are kept


@override_settings(**GMAIL, EXTRA_GMAIL_ACCOUNTS=[("bad@gmail.com", "wrong"), ("good@gmail.com", "ok")], WARMUP_START=10, WARMUP_STEP=3)
class BrokenInboxTests(TestCase):
    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_broken_inbox_does_not_hold_back_the_others(self, smtp_cls, _):
        import smtplib
        def make(*a, **k):
            conn = mock.MagicMock()
            conn.__enter__.return_value = conn
            def login(user, pw):
                if user == "bad@gmail.com":
                    raise smtplib.SMTPAuthenticationError(535, b"bad")
            conn.login.side_effect = login
            return conn
        smtp_cls.side_effect = make
        config = AgentConfig.get(); config.daily_send_limit = 25; config.sends_per_tick = 50; config.save()
        for i in range(30):
            lead = Lead.objects.create(name=f"B{i}", email=f"b{i}@x.com", status="drafted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b")
        self.assertEqual(mailer.send_approved(config), 30)
        senders = set(Message.objects.filter(status="sent").values_list("sender", flat=True))
        self.assertEqual(senders, {"me@gmail.com", "good@gmail.com"})


@override_settings(**GMAIL, EXTRA_GMAIL_ACCOUNTS=[])
class GmailLimitTests(TestCase):
    def setUp(self):
        mailer._blocked_until.clear()
        self.addCleanup(mailer._blocked_until.clear)

    def _approved(self, n):
        out = []
        for i in range(n):
            lead = Lead.objects.create(name=f"L{i}", email=f"l{i}@x.com", status="drafted")
            out.append(Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b"))
        return out

    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_daily_limit_error_keeps_emails_approved_and_stops(self, smtp_cls, _):
        import smtplib
        conn = mock.MagicMock(); conn.__enter__.return_value = conn
        conn.send_message.side_effect = smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded")
        smtp_cls.return_value = conn
        msgs = self._approved(5)
        self.assertEqual(mailer.send_approved(AgentConfig.get()), 0)
        self.assertEqual(conn.send_message.call_count, 1)  # stopped after the first refusal
        self.assertEqual(Message.objects.filter(status="approved").count(), 5)
        self.assertEqual(Message.objects.filter(status="failed").count(), 0)
        # and it doesn't hammer Gmail on the next check-in
        conn.send_message.reset_mock()
        self.assertEqual(mailer.send_approved(AgentConfig.get()), 0)
        self.assertEqual(conn.send_message.call_count, 0)

    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_dropped_connection_is_not_a_failed_email(self, smtp_cls, _):
        import smtplib
        conn = mock.MagicMock(); conn.__enter__.return_value = conn
        conn.send_message.side_effect = smtplib.SMTPServerDisconnected("please run connect() first")
        smtp_cls.return_value = conn
        self._approved(3)
        mailer.send_approved(AgentConfig.get())
        self.assertEqual(Message.objects.filter(status="failed").count(), 0)

    @mock.patch("agent.models.AgentConfig.within_send_window", return_value=True)
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_bad_address_still_marks_that_email_failed(self, smtp_cls, _):
        import smtplib
        conn = mock.MagicMock(); conn.__enter__.return_value = conn
        conn.send_message.side_effect = smtplib.SMTPRecipientsRefused({"l0@x.com": (550, b"5.1.1 user unknown")})
        smtp_cls.return_value = conn
        self._approved(1)
        mailer.send_approved(AgentConfig.get())
        self.assertEqual(Message.objects.filter(status="failed").count(), 1)


class ClosaTests(TestCase):
    def _draft(self, lead):
        seen = {}
        def fake(prompt, model=""):
            seen["p"] = prompt
            return {"subject": "s", "body": "b"}
        with mock.patch.object(writer.llm, "ask_json", side_effect=fake):
            writer.draft_initial(lead)
        return seen["p"]

    def test_share_splits_businesses_and_is_stable(self):
        config = AgentConfig.get(); config.closa_share = 30; config.save()
        leads = [Lead.objects.create(name=f"B{i}", email=f"b{i}@x.com", category="dentist") for i in range(100)]
        flags = [writer.pitches_closa(l, config) for l in leads]
        self.assertTrue(20 <= sum(flags) <= 40)
        self.assertEqual(flags, [writer.pitches_closa(l, config) for l in leads])  # follow-ups match the first email

    def test_closa_pitch_uses_closa_text_and_link(self):
        config = AgentConfig.get(); config.closa_share = 100; config.closa_url = "https://closa.example"; config.save()
        lead = Lead.objects.create(name="Dent", email="d@d.se", category="dentist", status="qualified")
        prompt = self._draft(lead)
        self.assertIn("Closa is an AI sales assistant", prompt)
        self.assertIn("https://closa.example", prompt)
        self.assertIn("NOT A WEBSITE", prompt)
        self.assertNotIn("Nexlab is a software studio", prompt)

    def test_agencies_never_get_closa_and_switch_works(self):
        config = AgentConfig.get(); config.closa_share = 100; config.save()
        agency = Lead.objects.create(name="Pixel", email="p@p.co", category="marketing agency", status="qualified")
        self.assertFalse(writer.pitches_closa(agency, config))
        config.closa_enabled = False; config.save()
        lead = Lead.objects.create(name="Dent", email="d@d.se", category="dentist", status="qualified")
        self.assertFalse(writer.pitches_closa(lead, config))
        self.assertIn("Nexlab is a software studio", self._draft(lead))

    def test_chat_signal(self):
        resp = mock.Mock(url="https://x.com")
        no_chat = research.site_signals(resp, 1, "<html><head><title>t</title></head><body>hi</body></html>")
        self.assertTrue(any("live chat" in s for s in no_chat))
        has = research.site_signals(resp, 1, "<html><head><title>t</title></head><body><a href='https://wa.me/123'>x</a></body></html>")
        self.assertFalse(any("live chat" in s for s in has))


# ---------------------------------------------------------------- campaigns

from .models import Campaign, Market, SearchRun  # noqa: E402
from .services import campaigns as camp, reports  # noqa: E402


def make_campaigns():
    uk, us, ca = (Market.objects.get(name=n) for n in ("United Kingdom", "United States", "Canada"))
    a = Campaign.objects.create(key="A", name="Trades", inbox="me@gmail.com", sender_name="Nexora", company_name="Nexlab",
                                signature="Nexora from Nexlab\nhttps://nexlab.example", niche_tags="craft=roofer",
                                pitch_split=True, pitch_primary="website", pitch_secondary="automation",
                                offer_primary="site offer", offer_secondary="automation offer")
    a.markets.set([uk, us, ca])
    return a, uk, us, ca


class CampaignRulesTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()

    def lead(self, market=None, **kw):
        kw.setdefault("name", "Acme Roofing"); kw.setdefault("email", "info@acme-roofing.com")
        return Lead.objects.create(campaign=self.a, market=market or self.us, **kw)

    def test_weak_site_gets_website_pitch_and_decent_site_gets_automation(self):
        weak = self.lead(); camp.assign(weak, {"has_website": False, "signals": []})
        self.assertEqual(weak.pitch, "website")
        old = self.lead(name="B", email="info@b.com"); camp.assign(old, {"has_website": True, "signals": ["Footer copyright says 2019, so the site may not have been updated in a while."]})
        self.assertEqual(old.pitch, "website")
        good = self.lead(name="C", email="info@c.com"); camp.assign(good, {"has_website": True, "signals": ["Homepage took about 6s to load."]})
        self.assertEqual(good.pitch, "automation")  # slowness is measured from Nigeria, so it is ignored

    def test_uk_skips_webmail_and_unconfirmed_personal_addresses(self):
        ok = {"has_website": True, "signals": []}
        self.assertIn("UK", camp.assign(self.lead(self.uk, email="bob@gmail.com"), ok))
        self.assertIn("UK", camp.assign(self.lead(self.uk, name="X", email="bob.smith@bobroofing.co.uk"), ok))
        self.assertEqual(camp.assign(self.lead(self.uk, name="Y", email="bob.smith@bobroofing.co.uk"), {**ok, "ltd": True}), "")
        self.assertEqual(camp.assign(self.lead(self.uk, name="Z", email="info@bobroofing.co.uk"), ok), "")

    def test_canada_needs_an_email_published_on_their_site(self):
        lead = self.lead(self.ca, email="info@maple.ca")
        self.assertIn("Canada", camp.assign(lead, {"has_website": True, "signals": [], "site_emails": []}))
        self.assertEqual(camp.assign(lead, {"has_website": True, "signals": [], "site_emails": ["info@maple.ca"]}), "")
        self.assertIn("unsolicited", camp.assign(lead, {"has_website": True, "signals": [], "site_emails": ["info@maple.ca"], "no_solicit": True}))

    def test_nigeria_is_excluded(self):
        ng = Market.objects.get(name="Nigeria")
        self.assertIn("Nigeria", camp.assign(self.lead(ng), {"has_website": True, "signals": []}))

    def test_email_checker(self):
        good = "Hi, I saw your roof repair page. We build fast sites. Want a free mockup?"
        self.assertEqual(camp.check_email("quick question", good, 90), [])
        self.assertTrue(camp.check_email("quick question", good + " https://x.com", 90))
        self.assertTrue(camp.check_email("quick question", "We guarantee 30% more calls. Interested?", 90))
        self.assertTrue(camp.check_email("one two three four five six seven eight nine", good, 90))
        self.assertTrue(camp.check_email("quick question", "word " * 100 + "?", 90))
        self.assertTrue(camp.check_email("quick question", "Hi there, great site.", 90))  # no question

    def test_leads_without_a_provable_observation_are_skipped(self):
        lead = self.lead(); lead.pitch = "website"; lead.contacts_checked_at = timezone.now()
        lead.scan_cache = {"signals": [], "text": "We repair roofs in Dallas and offer free estimates.", "title": "Acme", "has_website": True}
        lead.status = "qualified"; lead.save()
        answers = [{"skip": False, "observation": "x", "evidence": "we have been family owned since 1950", "subject": "hello", "body": "Hi, ok?"}] * 2
        with mock.patch("agent.services.llm.ask_json", side_effect=answers):
            self.assertIsNone(writer.draft_initial(lead, AgentConfig.get()))
        lead.refresh_from_db(); self.assertEqual(lead.status, "disqualified")
        self.assertFalse(Message.objects.exists())

    def test_true_observation_makes_a_checked_draft_with_signature_and_opt_out(self):
        lead = self.lead(); lead.pitch = "automation"; lead.contacts_checked_at = timezone.now()
        lead.scan_cache = {"signals": [], "text": "We repair roofs in Dallas and offer free estimates.", "title": "Acme", "has_website": True}
        lead.status = "qualified"; lead.save()
        cfg = AgentConfig.get(); cfg.opt_out_line = "Reply 'no thanks' to stop."; cfg.save()
        ans = {"skip": False, "observation": "free estimates", "evidence": "offer free estimates", "subject": "quick question",
               "body": "Hi, I saw you offer free estimates. Do enquiries ever sit unanswered while you are on a roof?"}
        with mock.patch("agent.services.llm.ask_json", return_value=ans):
            msg = writer.draft_initial(lead, cfg)
        self.assertEqual(msg.error, "")
        self.assertIn("Nexora from Nexlab", msg.body); self.assertIn("no thanks", msg.body)
        lead.refresh_from_db(); self.assertEqual(lead.status, "drafted"); self.assertEqual(lead.scan_cache, {})
        self.assertEqual(lead.evidence, "offer free estimates")

    def test_style_problems_flag_the_draft(self):
        lead = self.lead(); lead.pitch = "automation"; lead.contacts_checked_at = timezone.now()
        lead.scan_cache = {"signals": [], "text": "We repair roofs in Dallas and offer free estimates.", "title": "Acme", "has_website": True}
        lead.status = "qualified"; lead.save()
        ans = {"skip": False, "observation": "o", "evidence": "offer free estimates", "subject": "quick question",
               "body": "Hi, we guarantee 40% more jobs. Interested?"}
        with mock.patch("agent.services.llm.ask_json", return_value=ans):
            msg = writer.draft_initial(lead, AgentConfig.get())
        self.assertTrue(msg.error.startswith("Check:"))
        client_user = User.objects.create_user("u", password="p"); self.client.force_login(client_user)
        self.client.post(reverse("approve_all"))
        msg.refresh_from_db(); self.assertEqual(msg.status, "draft")  # approve-all leaves flagged drafts alone


@override_settings(**GMAIL)
class CampaignSendingTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()
        self.cfg = AgentConfig.get(); self.cfg.sends_per_tick = 100; self.cfg.postal_address = "1 Road"; self.cfg.save()

    def approved(self, market, tz, pitch="website", n=1, kind="initial", name="L"):
        out = []
        for i in range(n):
            lead = Lead.objects.create(name=f"{name}{market.pk}{pitch}{i}{kind}", email=f"{name}{market.pk}{pitch}{i}{kind}@biz.com", campaign=self.a,
                                       market=market, timezone=tz, pitch=pitch, status="drafted")
            out.append(Message.objects.create(lead=lead, direction="out", kind=kind, status="approved", subject="s", body="b"))
        return out

    def at(self, hour_utc, day=11):  # 11 Nov 2026 is a Wednesday
        return mock.patch("django.utils.timezone.now", return_value=timezone.datetime(2026, 11, day, hour_utc, 5, tzinfo=datetime.timezone.utc))

    def test_window_is_9_to_11_in_the_recipients_own_time(self):
        london = self.approved(self.uk, "Europe/London")[0]
        la = self.approved(self.us, "America/Los_Angeles")[0]
        with self.at(10):  # 10:05 London, 02:05 Los Angeles
            self.assertEqual(mailer.cold_hold_reason(london, self.cfg), "")
            self.assertEqual(mailer.cold_hold_reason(la, self.cfg), "outside_hours")
        with self.at(18):  # 18:05 UTC = 10:05 Los Angeles
            self.assertEqual(mailer.cold_hold_reason(la, self.cfg), "")
            self.assertEqual(mailer.cold_hold_reason(london, self.cfg), "outside_hours")
        with self.at(10, day=14):  # a Saturday
            self.assertEqual(mailer.cold_hold_reason(london, self.cfg), "outside_hours")

    def test_old_campaign_is_frozen_while_campaigns_run(self):
        legacy = Lead.objects.create(name="Old", email="o@o.com", market=self.uk, status="drafted")
        msg = Message.objects.create(lead=legacy, direction="out", kind="initial", status="approved", subject="s", body="b")
        with self.at(10):
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "legacy_paused")
            self.cfg.legacy_sending = True; self.cfg.save()
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "")

    def test_paused_campaign_sends_nothing(self):
        m = self.approved(self.uk, "Europe/London")[0]
        self.a.paused = True; self.a.save()
        with self.at(10):
            self.assertEqual(mailer.cold_hold_reason(m, self.cfg), "paused")

    def _plan(self, ready, connections=None):
        return [m for m, _ in mailer.plan_campaign(self.a, ready, connections or {"me@gmail.com": object()}, self.cfg)]

    def test_daily_cap_of_35_includes_follow_ups_and_followups_go_first(self):
        ready = self.approved(self.uk, "Europe/London", "website", 20) + self.approved(self.uk, "Europe/London", "automation", 20)
        fu = self.approved(self.uk, "Europe/London", "website", 3, kind="followup", name="F")
        self.a.region_shares = "35,0,0"; self.a.save()
        chosen = self._plan(ready + fu)
        self.assertEqual(chosen[0].kind, "followup"); self.assertEqual(sum(m.kind == "followup" for m in chosen), 3)
        for m in chosen:  # pretend they were sent
            m.status = "sent"; m.sent_at = timezone.now(); m.sender = "me@gmail.com"; m.save()
        more = self.approved(self.uk, "Europe/London", "website", 40, name="Z")
        self.assertEqual(len(self._plan(more)), 35 - len(chosen))

    def test_each_pitch_gets_at_most_half_the_new_emails(self):
        self.a.region_shares = "35,0,0"; self.a.save()
        ready = self.approved(self.uk, "Europe/London", "website", 30)  # only website leads are ready
        chosen = self._plan(ready)
        self.assertEqual(len(chosen), 18)  # half of 35 rounded up; the automation side is NOT back-filled with website emails

    def test_regions_share_the_day_and_unused_slots_move_down(self):
        uk = self.approved(self.uk, "Europe/London", "website", 20, name="U")
        east = self.approved(self.us, "America/New_York", "automation", 20, name="E")
        chosen = self._plan(uk + east)
        self.assertEqual(sum(m.lead.region == 1 for m in chosen), 15)   # UK gets its 15
        self.assertEqual(sum(m.lead.region == 2 for m in chosen), 10)   # US East gets its 10
        only_east = self._plan(east)  # no UK leads waiting: their slots move down to US East
        self.assertEqual(len(only_east), 18)  # 10 own + 15 spilled = 25, but one pitch is capped at half the day (18)

    def test_nothing_sent_from_a_campaign_without_its_inbox(self):
        ready = self.approved(self.uk, "Europe/London")
        self.assertEqual(mailer.plan_campaign(self.a, ready, {"other@gmail.com": object()}, self.cfg), [])


class CampaignFollowUpTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()

    def sent(self, days_ago, followups=0):
        lead = Lead.objects.create(name="L", email="l@l.com", campaign=self.a, market=self.us, status="contacted",
                                   pitch="website", followups_sent=followups)
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b",
                               sent_at=timezone.now() - timedelta(days=days_ago, hours=1))
        return lead

    def test_followups_fall_on_day_3_and_day_7_from_the_first_email(self):
        cfg = AgentConfig.get()
        self.assertEqual(camp.followups_due(cfg), [])
        lead = self.sent(2); self.assertEqual(camp.followups_due(cfg), [])
        lead.delete(); lead = self.sent(3); self.assertEqual(camp.followups_due(cfg), [lead])
        lead.followups_sent = 1; lead.save(); self.assertEqual(camp.followups_due(cfg), [])   # next one is due on day 7
        Message.objects.filter(lead=lead).update(sent_at=timezone.now() - timedelta(days=7, hours=1))
        self.assertEqual(camp.followups_due(cfg), [lead])
        lead.followups_sent = 2; lead.save(); self.assertEqual(camp.followups_due(cfg), [])  # two at most

    def test_a_reply_stops_follow_ups(self):
        lead = self.sent(4); lead.status = "replied"; lead.save()
        self.assertEqual(camp.followups_due(AgentConfig.get()), [])

    def test_followup_is_short_and_signed(self):
        lead = self.sent(3)
        first = lead.messages.first(); first.body = "word " * 80 + "\n\nsig"; first.save()
        ans = {"subject": "re", "body": "Hi, one more idea: we can send a mockup. Worth a look?"}
        with mock.patch("agent.services.llm.ask_json", return_value=ans) as ask:
            msg = writer.draft_followup(lead, AgentConfig.get())
        self.assertIn("Nexora from Nexlab", msg.body)
        self.assertIn("Under 62 words", ask.call_args[0][0])  # 70% of 80 words: shorter than the first


class CampaignSafetyTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()

    def emailed(self, n, bounced):
        for i in range(n):
            lead = Lead.objects.create(name=f"L{i}", email=f"l{i}@d{i}.com", campaign=self.a, market=self.us, pitch="website",
                                       status="bounced" if i < bounced else "contacted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())

    def test_bounces_above_3_percent_pause_the_campaign(self):
        self.emailed(40, 1); self.assertEqual(camp.health_check(), 0)
        Lead.objects.filter(status="contacted").first().delete()  # keep it simple: 1 of 39 = 2.6%
        self.assertEqual(camp.health_check(), 0)
        Lead.objects.filter(pk=Lead.objects.filter(status="contacted").first().pk).update(status="bounced")  # 2 of 39 = 5.1%
        self.assertEqual(camp.health_check(), 1)
        self.a.refresh_from_db(); self.assertTrue(self.a.paused); self.assertIn("Bounce rate", self.a.paused_reason)

    def test_too_few_emails_to_judge(self):
        self.emailed(10, 5); self.assertEqual(camp.health_check(), 0)

    def test_spam_complaint_pauses_at_once(self):
        lead = Lead.objects.create(name="L", email="l@l.com", campaign=self.a, market=self.us)
        self.assertTrue(camp.flag_complaint("I'm reporting this as spam", [lead]))
        self.a.refresh_from_db(); self.assertTrue(self.a.paused)
        self.assertEqual(Activity.objects.filter(level="error", text__contains="PAUSED").count(), 1)

    def test_normal_reply_does_not_pause(self):
        lead = Lead.objects.create(name="L", email="l@l.com", campaign=self.a, market=self.us)
        self.assertFalse(camp.flag_complaint("Sounds good, can we talk Tuesday?", [lead]))

    def test_interested_reply_is_flagged_and_drafted_for_approval_not_sent(self):
        lead = Lead.objects.create(name="Roofer", email="r@roof.com", campaign=self.a, market=self.us, status="contacted", pitch="website")
        out = Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b",
                                     message_id="<o1@x>", sent_at=timezone.now())
        raw = raw_email("Roofer <r@roof.com>", "Yes please, call me tomorrow", in_reply_to="<o1@x>")
        with fake_claude(classify={"category": "interested", "summary": "wants a call"}):
            self.assertEqual(inbox.process_raw(raw), "interested")
        lead.refresh_from_db(); self.assertEqual(lead.status, "interested")
        self.assertTrue(Activity.objects.filter(text__startswith="INTERESTED").exists())
        reply = Message.objects.get(kind="reply"); self.assertEqual(reply.status, "draft")

    def test_not_now_is_its_own_category_and_stops_follow_ups(self):
        lead = Lead.objects.create(name="R", email="r@roof.com", campaign=self.a, market=self.us, status="contacted", pitch="website")
        Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b",
                               message_id="<o2@x>", sent_at=timezone.now() - timedelta(days=5))
        with fake_claude(classify={"category": "not_now", "summary": "busy till spring"}):
            self.assertEqual(inbox.process_raw(raw_email("R <r@roof.com>", "Not right now, maybe spring", in_reply_to="<o2@x>", msg_id="<r2@x>")), "not_now")
        self.assertEqual(camp.followups_due(AgentConfig.get()), [])
        self.assertFalse(Message.objects.filter(kind="reply").exists())


class CampaignDedupeTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()
        self.b = Campaign.objects.create(key="B", name="Closa", inbox="two@gmail.com", niche_tags="niche=med spa", pitch_primary="closa")

    def test_a_business_already_emailed_is_never_emailed_from_the_other_inbox(self):
        done = Lead.objects.create(name="Glow", email="info@glow.com", campaign=self.a, market=self.us, status="contacted")
        Message.objects.create(lead=done, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())
        same_domain = Lead.objects.create(name="Glow Clinic", email="bookings@glow.com", campaign=self.b, market=self.us, status="qualified")
        other = Lead.objects.create(name="Other", email="info@other.com", campaign=self.b, market=self.us, status="qualified")
        camp.dedupe_against_history()
        same_domain.refresh_from_db(); other.refresh_from_db()
        self.assertEqual(same_domain.status, "disqualified"); self.assertEqual(other.status, "qualified")

    def test_gmail_style_addresses_dedupe_only_on_the_exact_address(self):
        done = Lead.objects.create(name="A", email="bob@gmail.com", campaign=self.a, market=self.us, status="contacted")
        Message.objects.create(lead=done, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())
        other = Lead.objects.create(name="B", email="sue@gmail.com", campaign=self.b, market=self.us, status="qualified")
        camp.dedupe_against_history(); other.refresh_from_db(); self.assertEqual(other.status, "qualified")


class CampaignReportTests(TestCase):
    def test_report_counts_and_verdict(self):
        a, uk, us, ca = make_campaigns()
        for i in range(6):
            lead = Lead.objects.create(name=f"L{i}", email=f"l{i}@d{i}.com", campaign=a, market=us if i % 2 else uk, pitch="website" if i < 3 else "automation", status="contacted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="quick question" if i < 3 else "hello", body="b", sent_at=timezone.now())
        interested = Lead.objects.get(name="L0")
        Message.objects.create(lead=interested, direction="in", kind="inbound", status="received", subject="re", body="yes", classification="interested")
        interested.call_booked_at = timezone.now(); interested.save()
        r = reports.build(a)
        self.assertEqual((r["total"]["first"], r["total"]["replies"], r["total"]["positive"], r["total"]["calls"]), (6, 1, 1, 1))
        self.assertEqual(r["pitches"]["website"]["positive"], 1); self.assertEqual(r["countries"]["United Kingdom"]["first"], 3)
        self.assertFalse(r["verdict"]["ready"])
        self.assertIn("quick question", r["best"][0][0])
        self.assertIn("Campaign A", reports.as_text([r]))

    def test_verdict_after_300_emails(self):
        a, uk, us, ca = make_campaigns()
        for i in range(300):
            lead = Lead.objects.create(name=f"L{i}", email=f"l{i}@d{i}.com", campaign=a, market=us, pitch="website", status="contacted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())
        self.assertEqual(reports.verdict(a)["call"], "CHANGE THE NICHE")
        for lead in Lead.objects.all()[:9]:
            Message.objects.create(lead=lead, direction="in", kind="inbound", status="received", subject="re", body="yes", classification="interested")
        self.assertEqual(reports.verdict(a)["call"], "KEEP")

    def test_weekly_report_runs_once_on_sunday(self):
        make_campaigns(); cfg = AgentConfig.get()
        sunday = datetime.datetime(2026, 11, 15, 9, 0, tzinfo=datetime.timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=sunday), mock.patch("django.utils.timezone.localtime", return_value=sunday):
            self.assertTrue(reports.weekly(cfg)); cfg.refresh_from_db(); self.assertFalse(reports.weekly(cfg))
        self.assertFalse(reports.weekly(AgentConfig.get()) if timezone.localtime().weekday() != 6 else False)


class SetupCampaignsTests(TestCase):
    @override_settings(GMAIL_ADDRESS="main@gmail.com", GMAIL_APP_PASSWORD="x", EXTRA_GMAIL_ACCOUNTS=[("second@gmail.com", "y")])
    def test_creates_both_campaigns_once_and_keeps_edits(self):
        from django.core.management import call_command
        from io import StringIO
        call_command("setup_campaigns", stdout=StringIO())
        a, b = Campaign.objects.get(key="A"), Campaign.objects.get(key="B")
        self.assertEqual((a.inbox, b.inbox), ("main@gmail.com", "second@gmail.com"))
        self.assertTrue(a.pitch_split); self.assertFalse(b.pitch_split)
        self.assertNotIn("Nigeria", [m.name for m in a.markets.all()] + [m.name for m in b.markets.all()])
        self.assertIn("United Arab Emirates", [m.name for m in b.markets.all()])
        a.daily_cap = 20; a.save()
        call_command("setup_campaigns", stdout=StringIO())
        self.assertEqual(Campaign.objects.count(), 2); a.refresh_from_db(); self.assertEqual(a.daily_cap, 20)

    def test_closa_offer_does_not_claim_customers(self):
        from agent.management.commands.setup_campaigns import CLOSA_OFFER
        self.assertIn("no customers", CLOSA_OFFER)


class CampaignPagesTests(TestCase):
    def test_pages_load(self):
        make_campaigns()
        user = User.objects.create_user("u", password="p"); self.client.force_login(user)
        for name in ("campaigns", "reports", "dashboard", "outbox"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        c = Campaign.objects.get()
        self.assertEqual(self.client.get(reverse("campaign_edit", args=[c.pk])).status_code, 200)
        self.client.post(reverse("campaign_toggle", args=[c.pk])); c.refresh_from_db(); self.assertTrue(c.paused)
        self.assertContains(self.client.get(reverse("dashboard")), "is paused")


class CampaignDiscoveryTests(TestCase):
    def test_campaign_searches_only_its_countries_and_niche_and_tags_the_leads(self):
        a, uk, us, ca = make_campaigns()
        plan = discovery.search_plan(AgentConfig.get(), a)
        self.assertEqual({m.name for m, _, _ in plan}, {"United Kingdom", "United States", "Canada"})
        self.assertEqual({t for _, _, t in plan}, {"craft=roofer"})
        run = SearchRun.objects.create(market=us, campaign=a, city="Houston, United States", tag="craft=roofer")
        lead = discovery._create_lead({"name": "Gulf Roofing", "category": "roofer", "city": "Houston, United States",
                                       "source": "osm", "source_id": "osm:node/1"}, us, run)
        self.assertEqual(lead.campaign, a); self.assertEqual(lead.timezone, "America/Chicago")
        self.assertEqual(lead.region, 2)
        la = discovery._create_lead({"name": "LA Roofing", "category": "roofer", "city": "Los Angeles, United States",
                                     "source": "osm", "source_id": "osm:node/2"}, us, run)
        self.assertEqual((la.timezone, la.region), ("America/Los_Angeles", 3))

    def test_name_pattern_query_for_clinics_has_no_osm_tag(self):
        q = discovery.overpass_query(3600000001, "name~aesthetic|med ?spa", 50, contactable_only=False)
        self.assertIn('["name"~"aesthetic|med ?spa",i]', q)

    def test_idle_when_every_campaign_has_enough_leads(self):
        a, *_ = make_campaigns()
        self.assertEqual(camp.next_to_search(), a)
        for i in range(70):
            Lead.objects.create(name=f"R{i}", email=f"r{i}@d{i}.com", campaign=a, pitch="website" if i % 2 else "automation", status="qualified")
        self.assertIsNone(camp.next_to_search())
        self.assertEqual(discovery.discover_next(AgentConfig.get()), 0)


@override_settings(GMAIL_ADDRESS="one@gmail.com", GMAIL_APP_PASSWORD="x",
                   EXTRA_GMAIL_ACCOUNTS=[("two@gmail.com", "y"), ("three@gmail.com", "z")],
                   INBOX_SAFE_CAP=35, CAMPAIGN_WARMUP_START=10, CAMPAIGN_WARMUP_STEP=3)
class MultiInboxCampaignTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()
        old = Lead.objects.create(name="Old", email="old@old.com", campaign=self.a, market=self.uk)  # one@ has sent for months
        Message.objects.create(lead=old, direction="out", kind="initial", status="sent", sender="one@gmail.com", subject="s",
                               body="b", sent_at=timezone.now() - timedelta(days=90))
        self.a.inbox = "one@gmail.com"; self.a.extra_inboxes = "two@gmail.com\nthree@gmail.com"
        self.a.region_shares = "35,0,0"; self.a.save()
        self.cfg = AgentConfig.get(); self.cfg.sends_per_tick = 100; self.cfg.save()
        self.conns = {"one@gmail.com": 1, "two@gmail.com": 1, "three@gmail.com": 1}

    def ready(self, n, pitch="website", kind="initial", name="L"):
        out = []
        for i in range(n):
            lead = Lead.objects.create(name=f"{name}{pitch}{i}{kind}", email=f"{name}{pitch}{i}{kind}@biz.com", campaign=self.a,
                                       market=self.uk, timezone="Europe/London", pitch=pitch, status="drafted")
            out.append(Message.objects.create(lead=lead, direction="out", kind=kind, status="approved", subject="s", body="b"))
        return out

    def test_an_inbox_waits_its_gap_between_cold_emails(self):
        self.cfg.send_gap_minutes = 10; self.cfg.save()
        sent = Lead.objects.create(name="Prev", email="prev@biz.com", campaign=self.a, market=self.uk)
        Message.objects.create(lead=sent, direction="out", kind="initial", status="sent", sender="two@gmail.com", subject="s",
                               body="b", sent_at=timezone.now() - timedelta(minutes=4))
        Message.objects.create(lead=sent, direction="out", kind="initial", status="sent", sender="three@gmail.com", subject="s",
                               body="b", sent_at=timezone.now() - timedelta(minutes=12))
        Message.objects.create(lead=sent, direction="out", kind="initial", status="sent", sender="one@gmail.com", subject="s",
                               body="b", sent_at=timezone.now() - timedelta(minutes=1))
        plan = mailer.plan_campaign(self.a, self.ready(10), self.conns, self.cfg)
        self.assertEqual([inbox for _, inbox in plan], ["three@gmail.com"])   # only the inbox that has rested; one email each

    def test_with_no_gap_the_old_per_tick_limit_applies(self):
        self.cfg.send_gap_minutes = 0; self.cfg.save()
        plan = mailer.plan_campaign(self.a, self.ready(3), self.conns, self.cfg)
        self.assertEqual(len(plan), 3)

    def test_cap_grows_with_each_inbox_and_new_inboxes_warm_up(self):
        # one@ is the main inbox (no warm-up); two@ and three@ are brand new: 10 each on day one
        self.assertEqual(mailer.campaign_cap(self.a, self.cfg), 35 + 10 + 10)

    def test_emails_are_spread_across_the_inboxes_within_each_cap(self):
        plan = mailer.plan_campaign(self.a, self.ready(40) + self.ready(40, "automation"), self.conns, self.cfg)
        per = {}
        for _, inbox in plan:
            per[inbox] = per.get(inbox, 0) + 1
        self.assertEqual(sum(per.values()), 55)
        self.assertEqual(per, {"one@gmail.com": 35, "two@gmail.com": 10, "three@gmail.com": 10})

    def test_each_pitch_still_gets_half_of_the_combined_cap(self):
        plan = mailer.plan_campaign(self.a, self.ready(60), self.conns, self.cfg)
        self.assertEqual(len(plan), 28)  # half of 55, rounded up

    def test_follow_ups_go_out_from_the_inbox_that_sent_the_first_email(self):
        fu = self.ready(1, kind="followup", name="F")[0]
        Message.objects.create(lead=fu.lead, direction="out", kind="initial", status="sent", subject="s", body="b",
                               sent_at=timezone.now() - timedelta(days=3), sender="three@gmail.com")
        plan = mailer.plan_campaign(self.a, [fu], self.conns, self.cfg)
        self.assertEqual([(m.pk, i) for m, i in plan], [(fu.pk, "three@gmail.com")])

    def test_a_dead_inbox_is_skipped_and_the_rest_carry_on(self):
        plan = mailer.plan_campaign(self.a, self.ready(60), {"one@gmail.com": 1}, self.cfg)
        self.assertEqual({i for _, i in plan}, {"one@gmail.com"})

    def test_setup_campaigns_shares_out_unused_inboxes(self):
        from django.core.management import call_command
        from io import StringIO
        Campaign.objects.all().delete()
        call_command("setup_campaigns", stdout=StringIO())
        a, b = Campaign.objects.get(key="A"), Campaign.objects.get(key="B")
        self.assertEqual(a.inbox_list[0], "one@gmail.com"); self.assertEqual(b.inbox_list[0], "two@gmail.com")
        self.assertEqual(sorted(a.inbox_list + b.inbox_list), ["one@gmail.com", "three@gmail.com", "two@gmail.com"])
        call_command("setup_campaigns", stdout=StringIO())  # running again changes nothing
        a.refresh_from_db(); b.refresh_from_db(); self.assertEqual(len(a.inbox_list) + len(b.inbox_list), 3)


@override_settings(GMAIL_ADDRESS="one@gmail.com", GMAIL_APP_PASSWORD="x", EXTRA_GMAIL_ACCOUNTS=[("two@gmail.com", "y")])
class CampaignEndToEndSendTests(TestCase):
    @mock.patch("agent.services.mailer.smtplib.SMTP_SSL")
    def test_send_approved_uses_the_campaign_inbox_and_signs_with_its_name(self, smtp_cls):
        a, uk, us, ca = make_campaigns()
        a.inbox = "one@gmail.com"; a.extra_inboxes = "two@gmail.com"; a.save()
        cfg = AgentConfig.get(); cfg.postal_address = "1 Road"; cfg.save()
        lead = Lead.objects.create(name="Roof", email="info@roof.co.uk", campaign=a, market=uk, timezone="Europe/London",
                                   pitch="website", status="drafted")
        Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="hi", body="b")
        now = datetime.datetime(2026, 11, 11, 10, 5, tzinfo=datetime.timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(mailer.send_approved(cfg), 1)
        m = Message.objects.get(); self.assertEqual(m.status, "sent"); self.assertIn(m.sender, ("one@gmail.com", "two@gmail.com"))
        a.refresh_from_db(); self.assertIsNotNone(a.started_at)
        sent = smtp_cls.return_value.__enter__.return_value.send_message.call_args[0][0]
        self.assertIn("Nexora from Nexlab", sent["From"])


# ---------------------------------------------------------------- response test

from .models import ResponseTest  # noqa: E402
from .services import response_test as rtest  # noqa: E402

UTC = datetime.timezone.utc


def make_b():
    b = Campaign.objects.create(key="B", name="Closa", inbox="me@gmail.com", sender_name="Timothy", company_name="Closa",
                                signature="Timothy from Closa\nhttps://closa.example", niche_tags="niche=med spa",
                                pitch_primary="closa", offer_primary="Closa answers DMs within a minute. Early-access pilot.")
    b.markets.set(Market.objects.filter(name__in=["United Arab Emirates", "United Kingdom", "United States"]))
    return b


def clinic(campaign, market_name, name, email="", channels=None, status="qualified", fit=70, **kw):
    market = Market.objects.get(name=market_name)
    return Lead.objects.create(name=name, email=email, campaign=campaign, market=market, timezone=market.timezone,
                               website=f"https://{name.lower().replace(' ', '')}.example", status=status, fit_score=fit,
                               site_channels={"instagram": f"https://www.instagram.com/{name.lower().replace(' ', '')}/"} if channels is None else channels,
                               site_channels_checked_at=timezone.now(), pitch="closa", **kw)


class ResponseGapTests(TestCase):
    def test_gap_in_minutes_and_words(self):
        sent = datetime.datetime(2026, 11, 13, 16, 40, tzinfo=UTC)
        self.assertEqual(rtest.gap_minutes(sent, sent + timedelta(hours=3, minutes=10, seconds=59)), 190)
        self.assertEqual(rtest.format_gap(190), "3 hours 10 minutes")
        self.assertEqual(rtest.format_gap(45), "45 minutes"); self.assertEqual(rtest.format_gap(120), "2 hours")
        self.assertEqual(rtest.format_gap(61), "1 hour 1 minute"); self.assertEqual(rtest.format_gap(0), "0 minutes")

    def test_reply_before_sending_is_refused(self):
        sent = datetime.datetime(2026, 11, 13, 16, 40, tzinfo=UTC)
        with self.assertRaises(ValueError):
            rtest.gap_minutes(sent, sent - timedelta(minutes=1))

    def test_gap_is_right_across_a_clock_change(self):
        london = rtest.ZoneInfo("Europe/London")  # clocks go forward on 28 March 2027 at 01:00
        sent = datetime.datetime(2027, 3, 27, 23, 30, tzinfo=london)
        reply = datetime.datetime(2027, 3, 28, 2, 30, tzinfo=london)
        self.assertEqual(rtest.gap_minutes(sent, reply), 120)  # two real hours, not three

    def test_typed_times_are_lagos_time(self):
        typed = rtest.parse_typed("2026-11-13T19:40")
        self.assertEqual(typed.astimezone(UTC), datetime.datetime(2026, 11, 13, 18, 40, tzinfo=UTC))
        self.assertIsNone(rtest.parse_typed(""))
        with self.assertRaises(ValueError):
            rtest.parse_typed("yesterday evening")

    def test_evening_window_shown_in_lagos_time(self):
        day = datetime.date(2026, 11, 13)
        self.assertEqual(rtest.evening_in_lagos("Asia/Dubai", day), ("7pm–9pm", "4pm–6pm"))
        self.assertEqual(rtest.evening_in_lagos("Europe/London", day), ("7pm–9pm", "8pm–10pm"))      # winter
        self.assertEqual(rtest.evening_in_lagos("Europe/London", datetime.date(2026, 7, 1)), ("7pm–9pm", "7pm–9pm"))  # summer


class ResponseTestListTests(TestCase):
    def setUp(self):
        self.b = make_b()

    def test_list_is_uae_then_uk_email_first_and_only_site_channels(self):
        uk_email = clinic(self.b, "United Kingdom", "London Glow", "info@londonglow.co.uk")
        uae_no_email = clinic(self.b, "United Arab Emirates", "Dubai Skin", status="no_email")
        uae_email = clinic(self.b, "United Arab Emirates", "Dubai Glow", "info@dubaiglow.ae")
        clinic(self.b, "United States", "Miami Glow", "info@miamiglow.com")                      # US left out for now
        clinic(self.b, "United Kingdom", "No Links", "info@nolinks.co.uk", channels={})          # nothing on its own site
        got = rtest.candidates()
        self.assertEqual(got, [uae_email, uk_email, uae_no_email])
        self.assertEqual(rtest.build_today(), 3)
        self.assertEqual(rtest.build_today(), 0)   # running again adds nothing
        self.assertEqual(ResponseTest.objects.get(lead=uae_email).channel, "instagram")

    def test_whatsapp_link_from_their_site_is_used(self):
        lead = clinic(self.b, "United Arab Emirates", "Wa Clinic", channels={"whatsapp": "+971501234567"})
        rtest.build_today()
        test = ResponseTest.objects.get(lead=lead); test.message = "Hi, how much is a facial?"; test.save()
        self.assertEqual(test.channel, "whatsapp")
        self.assertTrue(rtest.link_for(test).startswith("https://wa.me/971501234567?text=Hi"))

    def test_at_most_twenty_a_day(self):
        for i in range(25):
            clinic(self.b, "United Kingdom", f"Clinic {i}", f"info@clinic{i}.co.uk")
        self.assertEqual(rtest.build_today(), 20)
        self.assertEqual(ResponseTest.objects.count(), 20)

    def test_contacted_businesses_are_never_listed(self):
        emailed = clinic(self.b, "United Kingdom", "Emailed", "info@emailed.co.uk", status="contacted")
        Message.objects.create(lead=emailed, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())
        drafted = clinic(self.b, "United Kingdom", "Drafted", "info@drafted.co.uk")
        Message.objects.create(lead=drafted, direction="out", kind="initial", status="draft", subject="s", body="b")
        clinic(self.b, "United Kingdom", "Same Domain", "bookings@emailed.co.uk")   # same business as one already emailed
        blocked = clinic(self.b, "United Kingdom", "Blocked", "info@blocked.co.uk"); Suppression.objects.create(email="info@blocked.co.uk")
        dmd = clinic(self.b, "United Kingdom", "Dmd", status="no_email", whatsapp_sent_at=timezone.now())
        fresh = clinic(self.b, "United Kingdom", "Fresh", "info@fresh.co.uk")
        self.assertEqual(rtest.candidates(), [fresh])

    def test_unsent_listed_tests_expire_back_to_the_pool(self):
        lead = clinic(self.b, "United Kingdom", "Old", "info@old.co.uk")
        test = ResponseTest.objects.create(lead=lead, list_date=timezone.now().date() - timedelta(days=5), channel="instagram")
        rtest.build_today(); test.refresh_from_db()
        self.assertEqual(test.state, "expired")
        self.assertFalse(Lead.objects.filter(rtest.in_test_q(), pk=lead.pk).exists())

    def test_switch_in_settings_turns_the_list_off(self):
        clinic(self.b, "United Kingdom", "One", "info@one.co.uk")
        cfg = AgentConfig.get(); cfg.response_test_enabled = False; cfg.save()
        self.assertEqual(rtest.build_today(cfg), 0)


class ResponseTestMessageTests(TestCase):
    def setUp(self):
        self.b = make_b()
        self.lead = clinic(self.b, "United Arab Emirates", "Dubai Glow", "info@dubaiglow.ae")
        self.test = ResponseTest.objects.create(lead=self.lead, list_date=timezone.now().date(), channel="instagram")
        self.site = {"title": "Dubai Glow", "text": "We offer HydraFacial treatments, laser hair removal and lip fillers in Jumeirah."}

    def test_checker(self):
        self.assertEqual(rtest.check_enquiry("Hi, how much is a HydraFacial and do you have anything this week?"), [])
        self.assertTrue(rtest.check_enquiry("word " * 26))
        self.assertTrue(rtest.check_enquiry("Hi, my name is Sarah, how much is a facial?"))
        self.assertTrue(rtest.check_enquiry("Please book me in for a facial on Friday"))
        self.assertTrue(rtest.check_enquiry("I'd like to book lip fillers, my number is 08012345678"))
        self.assertTrue(rtest.check_enquiry("Is this ok with my diabetes medication?"))
        self.assertTrue(rtest.check_enquiry("See https://x.com for what I want"))

    def test_message_must_be_about_a_treatment_on_their_site(self):
        good = {"skip": False, "treatment": "HydraFacial", "evidence": "We offer HydraFacial treatments",
                "message": "Hi, how much is a HydraFacial please?"}
        with mock.patch("agent.services.research.gather", return_value=self.site), mock.patch("agent.services.llm.ask_json", return_value=good):
            self.assertTrue(rtest.write_enquiry(self.test))
        self.test.refresh_from_db(); self.assertEqual(self.test.treatment, "HydraFacial")

    def test_invented_treatment_is_skipped_and_lead_returns_to_pool(self):
        bad = {"skip": False, "treatment": "Botox", "evidence": "we do botox for everyone", "message": "Hi, how much is Botox?"}
        with mock.patch("agent.services.research.gather", return_value=self.site), mock.patch("agent.services.llm.ask_json", return_value=bad):
            self.assertFalse(rtest.write_enquiry(self.test))
        self.test.refresh_from_db(); self.assertEqual(self.test.state, "skipped")
        self.assertFalse(Lead.objects.filter(rtest.in_test_q(), pk=self.lead.pk).exists())


class ResponseTestOutcomeTests(TestCase):
    def setUp(self):
        self.b = make_b()
        self.cfg = AgentConfig.get(); self.cfg.postal_address = "1 Road"; self.cfg.opt_out_line = "Reply 'no thanks' to stop."; self.cfg.save()
        self.sent = timezone.now() - timedelta(hours=5)

    def tested(self, name="Dubai Glow", email="info@dubaiglow.ae", market="United Arab Emirates", **kw):
        lead = clinic(self.b, market, name, email, **kw)
        test = ResponseTest.objects.create(lead=lead, list_date=timezone.now().date(), channel="instagram", message="Hi, how much is a facial?")
        rtest.mark_sent(test, self.sent)
        return lead, test

    def answer(self, **kw):
        base = {"subject": "your instagram enquiries", "pitch": "Closa answers messages like that within a minute, even after hours.",
                "question": "Would an early-access pilot be worth a look?"}
        return mock.patch("agent.services.llm.ask_json", return_value={**base, **kw})

    def test_under_an_hour_is_a_fast_responder_with_no_pitch(self):
        lead, test = self.tested()
        rtest.mark_replied(test, self.sent + timedelta(minutes=59))
        self.assertEqual(test.state, "fast"); self.assertEqual(test.gap_minutes, 59)
        with self.answer() as ask:
            self.assertEqual(rtest.draft_followups(self.cfg), 0)
        self.assertFalse(ask.called); self.assertFalse(Message.objects.exists())
        self.assertTrue(test.closing_message)                                      # still a polite closing to send by hand
        self.assertFalse(Lead.objects.filter(rtest.in_test_q(), pk=lead.pk).exists())  # back in the normal pool

    def test_exactly_one_hour_is_slow(self):
        lead, test = self.tested()
        rtest.mark_replied(test, self.sent + timedelta(minutes=60))
        self.assertEqual(test.state, "slow")

    def test_no_reply_after_24_hours_is_recorded_and_a_late_reply_does_not_change_it(self):
        lead, test = self.tested()
        self.assertEqual(rtest.expire_no_replies(self.sent + timedelta(hours=23, minutes=59)), 0)
        self.assertEqual(rtest.expire_no_replies(self.sent + timedelta(hours=24)), 1)
        test.refresh_from_db(); self.assertEqual(test.state, "no_reply")
        with mock.patch("django.utils.timezone.now", return_value=self.sent + timedelta(hours=30)):
            rtest.mark_replied(test, self.sent + timedelta(hours=26))
        self.assertEqual(test.state, "no_reply"); self.assertEqual(test.gap_minutes, 26 * 60)

    def test_closing_message_never_books_or_gives_details(self):
        for text in rtest.CLOSINGS:
            self.assertEqual(rtest.check_enquiry(text), [], text)

    def test_slow_reply_followup_is_the_first_campaign_email_and_uses_only_logged_figures(self):
        lead, test = self.tested()
        rtest.mark_replied(test, self.sent + timedelta(hours=3, minutes=10))
        with self.answer():
            self.assertEqual(rtest.draft_followups(self.cfg), 1)
        msg = Message.objects.get()
        local = self.sent.astimezone(rtest.ZoneInfo("Asia/Dubai"))
        self.assertEqual((msg.kind, msg.status, msg.error), ("initial", "draft", ""))
        self.assertIn(f"on Instagram at {rtest._clock(local)} your time to test response time", msg.body)
        self.assertIn("the reply took 3 hours 10 minutes.", msg.body)
        self.assertIn("Timothy from Closa", msg.body); self.assertIn("1 Road", msg.body); self.assertIn("no thanks", msg.body)
        self.assertLessEqual(camp.words(msg.body.split("\n\nTimothy from Closa")[0]), 90)
        lead.refresh_from_db(); test.refresh_from_db()
        self.assertEqual(lead.status, "drafted"); self.assertEqual(test.followup_message, msg)
        with self.answer():
            self.assertEqual(rtest.draft_followups(self.cfg), 0)   # never drafted twice

    def test_no_reply_followup_says_so_honestly(self):
        lead, test = self.tested()
        rtest.expire_no_replies(self.sent + timedelta(hours=24)); test.refresh_from_db()
        self.assertIn("I hadn't had a reply 24 hours later.", rtest.fact_sentence(test))

    def test_extra_numbers_from_claude_flag_the_draft(self):
        lead, test = self.tested()
        rtest.mark_replied(test, self.sent + timedelta(hours=2))
        with self.answer(pitch="Most clinics lose 40 enquiries a month this way."):
            rtest.draft_followups(self.cfg)
        self.assertTrue(Message.objects.get().error.startswith("Check:"))

    def test_no_email_followup_waits_on_the_page_for_me_to_send_by_hand(self):
        lead, test = self.tested("No Mail", "", status="no_email")
        rtest.mark_replied(test, self.sent + timedelta(hours=2))
        with self.answer():
            rtest.draft_followups(self.cfg)
        test.refresh_from_db()
        self.assertFalse(Message.objects.exists())
        self.assertIn("the reply took 2 hours.", test.followup_text); self.assertIn("Timothy from Closa", test.followup_text)

    def test_followup_obeys_the_normal_email_rules(self):
        lead, test = self.tested()
        rtest.mark_replied(test, self.sent + timedelta(hours=2))
        with self.answer():
            rtest.draft_followups(self.cfg)
        msg = Message.objects.get(); msg.status = "approved"; msg.save()
        evening = datetime.datetime(2026, 11, 11, 16, 0, tzinfo=UTC)   # 8pm in Dubai, a Wednesday
        morning = datetime.datetime(2026, 11, 11, 6, 5, tzinfo=UTC)    # 10:05am in Dubai
        with mock.patch("django.utils.timezone.now", return_value=evening):
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "outside_hours")
        with mock.patch("django.utils.timezone.now", return_value=morning):
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "")
        # day 3 / day 7 follow-ups then run off this first email like any other
        msg.status = "sent"; msg.sent_at = timezone.now() - timedelta(days=3, hours=1); msg.save()
        lead.refresh_from_db(); lead.status = "contacted"; lead.save()
        self.assertEqual(camp.followups_due(self.cfg), [lead])


class ResponseTestExclusionTests(TestCase):
    def setUp(self):
        self.b = make_b()
        self.cfg = AgentConfig.get(); self.cfg.postal_address = "1 Road"; self.cfg.save()

    def listed(self, name="Dubai Glow", email="info@dubaiglow.ae", **kw):
        lead = clinic(self.b, "United Arab Emirates", name, email, **kw)
        return lead, ResponseTest.objects.create(lead=lead, list_date=timezone.now().date(), channel="instagram", message="Hi?")

    def test_in_test_leads_get_no_normal_first_email(self):
        lead, test = self.listed()
        other = clinic(self.b, "United Arab Emirates", "Other Clinic", "info@other.ae")
        drafted = []
        with mock.patch("agent.services.writer.draft_initial", side_effect=lambda l, c=None: drafted.append(l.pk)):
            loop.draft_batch(self.cfg)
        self.assertEqual(drafted, [other.pk])
        with mock.patch("agent.services.llm.ask_json") as ask:   # even asked directly, the writer refuses
            self.assertIsNone(writer.draft_initial(lead, self.cfg))
        self.assertFalse(ask.called)

    def test_an_already_approved_normal_email_is_held_while_in_test(self):
        lead, test = self.listed()
        msg = Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b")
        morning = datetime.datetime(2026, 11, 11, 6, 5, tzinfo=UTC)
        with mock.patch("django.utils.timezone.now", return_value=morning):
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "in_response_test")
            test.state = "fast"; test.save()
            self.assertEqual(mailer.cold_hold_reason(msg, self.cfg), "")

    def test_generic_dm_list_and_writer_leave_test_leads_alone(self):
        lead, test = self.listed("No Mail", "", status="no_email", phone="+971501234567")
        cfg = self.cfg; cfg.research_dm_leads = True; cfg.save()
        with mock.patch("agent.services.writer.draft_whatsapp") as draft:
            loop.whatsapp_batch(cfg)
        self.assertFalse(draft.called)
        user = User.objects.create_user("u", password="p"); self.client.force_login(user)
        self.assertNotContains(self.client.get(reverse("call_list")), "No Mail")

    def test_never_contacted_twice_across_both_paths(self):
        lead, test = self.listed()
        rtest.mark_sent(test, timezone.now() - timedelta(hours=4))
        rtest.mark_replied(test, timezone.now() - timedelta(hours=1))
        ans = {"subject": "your enquiries", "pitch": "Closa replies within a minute.", "question": "Worth a look?"}
        with mock.patch("agent.services.llm.ask_json", return_value=ans):
            rtest.draft_followups(self.cfg)
            first = Message.objects.get()
            # the normal pipeline never adds a second first email: asking again only rewrites the same follow-up
            loop.draft_batch(self.cfg)
            camp.dedupe_against_history()
        lead.refresh_from_db()
        self.assertEqual(lead.status, "drafted")                                   # not thrown out as its own duplicate
        self.assertEqual(Message.objects.filter(kind="initial").exclude(status="rejected").count(), 1)
        self.assertEqual(Message.objects.filter(kind="initial").exclude(status="rejected").get(), first)
        # another record of the same business (same domain) can't be emailed or tested either
        twin = clinic(self.b, "United Arab Emirates", "Dubai Glow Branch", "bookings@dubaiglow.ae")
        self.assertNotIn(twin, rtest.candidates())
        camp.dedupe_against_history(); twin.refresh_from_db()
        self.assertEqual(twin.status, "disqualified")
        # and once emailed, it is never listed for another test
        self.assertNotIn(lead, rtest.candidates())

    def test_fast_responder_gets_one_normal_first_email_and_no_second_test(self):
        lead, test = self.listed()
        rtest.mark_sent(test, timezone.now() - timedelta(minutes=30)); rtest.mark_replied(test)
        self.assertEqual(test.state, "fast")
        drafted = []
        with mock.patch("agent.services.campaigns.draft_first", side_effect=lambda l, c: drafted.append(l.pk)):
            loop.draft_batch(self.cfg)
        self.assertEqual(drafted, [lead.pk])
        self.assertNotIn(lead, rtest.candidates())


class ResponseTestPageAndReportTests(TestCase):
    def setUp(self):
        self.b = make_b()
        self.user = User.objects.create_user("u", password="p"); self.client.force_login(self.user)

    def test_page_buttons_record_times_and_never_send_anything(self):
        lead = clinic(self.b, "United Arab Emirates", "Dubai Glow", "info@dubaiglow.ae")
        test = ResponseTest.objects.create(lead=lead, list_date=timezone.now().date(), channel="instagram", message="Hi, how much is a facial?")
        page = self.client.get(reverse("response_test"))
        self.assertContains(page, "https://ig.me/m/dubaiglow"); self.assertContains(page, "4pm–6pm Lagos time")
        with mock.patch("requests.get") as get, mock.patch("requests.post") as post, mock.patch("agent.services.mailer.smtplib.SMTP_SSL") as smtp:
            self.client.post(reverse("response_test_action", args=[test.pk]), {"action": "sent"})
            test.refresh_from_db(); self.assertEqual(test.state, "sent"); self.assertIsNotNone(test.sent_at)
            ResponseTest.objects.filter(pk=test.pk).update(sent_at=timezone.now() - timedelta(hours=2))
            self.client.post(reverse("response_test_action", args=[test.pk]), {"action": "replied"})
        self.assertFalse(get.called or post.called or smtp.called)
        test.refresh_from_db(); self.assertEqual(test.state, "slow"); self.assertEqual(test.gap_minutes, 120)
        self.assertContains(self.client.get(reverse("response_test")), "Closing message")

    def test_typed_reply_time_and_bad_times(self):
        lead = clinic(self.b, "United Arab Emirates", "Dubai Glow", "info@dubaiglow.ae")
        sent = timezone.now() - timedelta(hours=3)
        test = ResponseTest.objects.create(lead=lead, list_date=timezone.now().date(), channel="instagram", message="Hi?", state="sent", sent_at=sent)
        typed = (sent + timedelta(minutes=40)).astimezone(rtest.LAGOS).strftime("%Y-%m-%dT%H:%M")
        self.client.post(reverse("response_test_action", args=[test.pk]), {"action": "replied", "at": typed})
        test.refresh_from_db()
        self.assertEqual(test.state, "fast"); self.assertTrue(test.reply_time_typed); self.assertIn(test.gap_minutes, (39, 40))
        other = clinic(self.b, "United Arab Emirates", "Two", "info@two.ae")
        t2 = ResponseTest.objects.create(lead=other, list_date=timezone.now().date(), channel="instagram", message="Hi?", state="sent", sent_at=sent)
        before = (sent - timedelta(hours=1)).astimezone(rtest.LAGOS).strftime("%Y-%m-%dT%H:%M")
        self.client.post(reverse("response_test_action", args=[t2.pk]), {"action": "replied", "at": before})
        t2.refresh_from_db(); self.assertEqual(t2.state, "sent")   # refused: reply before the message

    def test_report_line_and_comparison_with_cold_email(self):
        now = timezone.now()
        def done(name, gap, state, positive=False):
            lead = clinic(self.b, "United Arab Emirates", name, f"info@{name.lower()}.ae", status="contacted")
            msg = Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=now)
            ResponseTest.objects.create(lead=lead, list_date=now.date(), channel="instagram", state=state, sent_at=now - timedelta(days=1),
                                        reply_at=now if gap else None, gap_minutes=gap, followup_message=msg)
            if positive:
                Message.objects.create(lead=lead, direction="in", kind="inbound", status="received", subject="re", body="yes", classification="interested")
        done("Aaa", 120, "slow", positive=True); done("Bbb", 240, "slow"); done("Ccc", None, "no_reply")
        fast = clinic(self.b, "United Arab Emirates", "Ddd", "info@ddd.ae")
        ResponseTest.objects.create(lead=fast, list_date=now.date(), channel="instagram", state="fast", sent_at=now - timedelta(hours=2), reply_at=now, gap_minutes=20)
        for i in range(4):   # normal cold email, no test
            lead = clinic(self.b, "United Kingdom", f"Cold{i}", f"info@cold{i}.co.uk", status="contacted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=now)
        r = reports.response_test()
        self.assertEqual((r["tests"], r["followups"], r["replies"], r["positive"]), (4, 3, 1, 1))
        self.assertEqual(r["avg_gap"], round((120 + 240 + 20) / 3)); self.assertEqual(r["no_reply_share"], 25.0)
        row = r["compare"][0]
        self.assertEqual((row["test_followups"], row["test_positive"], row["cold_first"], row["cold_positive"]), (3, 1, 4, 0))
        self.assertIn("Response test", reports.response_test_text(r))
        self.assertContains(self.client.get(reverse("reports")), "Response test")


class RepliesPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", password="p"); self.client.force_login(self.user)
        self.lead = Lead.objects.create(name="Roof Co", email="info@roofco.com", status="interested")
        Message.objects.create(lead=self.lead, direction="out", kind="initial", status="sent", subject="quick question", body="our email", sent_at=timezone.now() - timedelta(days=1))
        self.inbound = Message.objects.create(lead=self.lead, direction="in", kind="inbound", status="received", subject="Re: quick question",
                                              body="Yes, call me tomorrow", classification="interested", summary="wants a call", received_at=timezone.now())
        self.answer = Message.objects.create(lead=self.lead, direction="out", kind="reply", status="draft", subject="Re: quick question", body="Great")
        other = Lead.objects.create(name="Nope Ltd", email="a@nope.com", status="not_interested")
        Message.objects.create(lead=other, direction="in", kind="inbound", status="received", subject="re", body="No thanks", classification="not_interested", received_at=timezone.now())

    def test_page_shows_replies_with_label_summary_and_drafted_answer(self):
        page = self.client.get(reverse("replies"))
        for text in ("Roof Co", "Yes, call me tomorrow", "wants a call", "Answer drafted: approve it", "our email", "Nope Ltd"):
            self.assertContains(page, text)
        self.assertContains(page, "Interested (1)")
        only = self.client.get(reverse("replies") + "?tab=not_interested")
        self.assertContains(only, "Nope Ltd"); self.assertNotContains(only, "Roof Co")
        self.assertContains(self.client.get(reverse("dashboard")), 'Replies <span class="badge">1</span>')

    def test_changing_the_label_updates_the_lead_and_an_opt_out_is_honoured(self):
        self.client.post(reverse("reply_reclassify", args=[self.inbound.pk]), {"category": "not_now"})
        self.inbound.refresh_from_db(); self.lead.refresh_from_db()
        self.assertEqual((self.inbound.classification, self.lead.status), ("not_now", "replied"))
        self.client.post(reverse("reply_reclassify", args=[self.inbound.pk]), {"category": "unsubscribe"})
        self.lead.refresh_from_db(); self.answer.refresh_from_db()
        self.assertEqual(self.lead.status, "unsubscribed"); self.assertEqual(self.answer.status, "rejected")
        self.assertTrue(Suppression.objects.filter(email="info@roofco.com").exists())

    def test_call_booked_from_the_replies_page(self):
        self.client.post(reverse("lead_action", args=[self.lead.pk]), {"action": "call_booked", "next": "replies"})
        self.lead.refresh_from_db(); self.assertIsNotNone(self.lead.call_booked_at)


class BounceDiagnosticsTests(TestCase):
    def setUp(self):
        self.a, self.uk, self.us, self.ca = make_campaigns()

    def test_bounce_reasons_are_told_apart(self):
        self.assertEqual(inbox.bounce_kind("Address not found. The response was: 550 5.1.1 The email account does not exist")[0], "address")
        self.assertEqual(inbox.bounce_kind("DNS Error: NXDOMAIN Domain name not found")[0], "address")
        self.assertEqual(inbox.bounce_kind("Message blocked. Your message appears suspicious. The response was: Message rejected")[0], "blocked")
        self.assertEqual(inbox.bounce_kind("552 5.2.2 mailbox full")[0], "full")
        self.assertEqual(inbox.bounce_kind("something odd")[0], "other")

    def emailed(self, n, bounced_reason=None, bounced=0, prefix="x"):
        for i in range(n):
            bad = i < bounced
            lead = Lead.objects.create(name=f"{prefix}{i}", email=f"{prefix}{i}@d{prefix}{i}.com", campaign=self.a, market=self.us, pitch="website",
                                       status="bounced" if bad else "contacted")
            Message.objects.create(lead=lead, direction="out", kind="initial", status="sent", subject="s", body="b", sent_at=timezone.now())
            if bad:
                Suppression.objects.create(email=lead.email, reason=bounced_reason)

    def test_pause_message_says_why_and_resuming_starts_a_fresh_count(self):
        self.emailed(34, "bounced (address): 550 5.1.1 no such user", bounced=14)
        self.assertEqual(camp.health_check(), 1)
        self.a.refresh_from_db()
        self.assertIn("14 address", self.a.paused_reason); self.assertIn("bounce_report", self.a.paused_reason)
        user = User.objects.create_user("u", password="p"); self.client.force_login(user)
        self.client.post(reverse("campaign_toggle", args=[self.a.pk]))
        self.a.refresh_from_db(); self.assertFalse(self.a.paused); self.assertIsNotNone(self.a.health_from)
        self.assertEqual(camp.bounce_rate(self.a), (0, 0))
        self.assertEqual(camp.health_check(), 0)            # the old bounces no longer re-pause it at once
        self.emailed(35, "bounced (address): x", bounced=3, prefix="n")  # 3 of 35 = 8.6%: new emails are judged on their own
        self.assertEqual(camp.health_check(), 1)

    def test_bounce_is_recorded_with_its_reason(self):
        lead = Lead.objects.create(name="Gone", email="info@gone.com", campaign=self.a, market=self.us, status="contacted")
        inbox.handle_bounce("Address not found. Your message wasn't delivered to info@gone.com. The response was: 550 5.1.1 user unknown")
        self.assertIn("bounced (address)", Suppression.objects.get(email="info@gone.com").reason)

    def test_bounce_report_command_runs(self):
        from django.core.management import call_command
        from io import StringIO
        self.emailed(3, "bounced (address): 550 5.1.1", bounced=1)
        out = StringIO()
        with mock.patch("agent.services.research.has_mx", return_value=False):
            call_command("bounce_report", stdout=out)
        self.assertIn("x0@dx0.com", out.getvalue()); self.assertIn("NO MAIL SERVER", out.getvalue())


class BounceBackfillTests(TestCase):
    def test_old_unexplained_bounces_get_their_real_reason_from_the_inbox(self):
        Suppression.objects.create(email="info@gone.com", reason="bounced")
        notice = (b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\nSubject: Delivery Status Notification\r\n\r\n"
                  b"Address not found. Your message wasn't delivered to info@gone.com. The response was: 550 5.1.1 user unknown\r\n")
        imap = mock.MagicMock()
        imap.search.return_value = ("OK", [b"1"]); imap.fetch.return_value = ("OK", [(b"1", notice)])
        with mock.patch("agent.services.inbox.imaplib.IMAP4_SSL", return_value=imap), \
                override_settings(GMAIL_ADDRESS="me@gmail.com", GMAIL_APP_PASSWORD="x", EXTRA_GMAIL_ACCOUNTS=[]):
            self.assertEqual(inbox.backfill_bounce_reasons(), 1)
        self.assertIn("bounced (address)", Suppression.objects.get().reason)
        imap.fetch.assert_called_with(b"1", "(BODY.PEEK[])")   # read-only: never marks mail as read


@override_settings(**GMAIL, EXTRA_GMAIL_ACCOUNTS=[], INBOX_SAFE_CAP=15, CAMPAIGN_WARMUP_START=5, CAMPAIGN_WARMUP_STEP=2,
                   BLOCK_REST_AFTER=3, BLOCK_REST_HOURS=72)
class GentleSendingTests(TestCase):
    def setUp(self):
        self.config = AgentConfig.get()
        self.campaign = Campaign.objects.create(key="Z", name="Z", inbox="me@gmail.com", daily_cap=35, active=True, paused=False)
        self.market = Market.objects.get_or_create(name="United States", defaults=dict(calling_code="1", timezone="America/New_York", cities="Austin, United States"))[0]

    def _blocked(self, n, sender="me@gmail.com"):
        for i in range(n):
            lead = Lead.objects.create(name=f"B{i}", email=f"b{i}@x{i}.com", market=self.market, campaign=self.campaign,
                                       status=Lead.Status.BOUNCED)
            Message.objects.create(lead=lead, direction=Message.Direction.OUT, status=Message.Status.SENT,
                                   kind=Message.Kind.INITIAL, sender=sender, subject="s", body="b", sent_at=timezone.now())
            Suppression.objects.create(email=lead.email, reason="bounced (blocked): x")

    def test_fresh_inbox_starts_small_and_never_passes_the_safe_ceiling(self):
        self.assertEqual(mailer.campaign_limit("me@gmail.com", self.config, self.campaign), 5)
        lead = Lead.objects.create(name="Old", email="o@o.com", market=self.market, campaign=self.campaign)
        Message.objects.create(lead=lead, direction=Message.Direction.OUT, status=Message.Status.SENT, kind=Message.Kind.INITIAL,
                               sender="me@gmail.com", subject="s", body="b", sent_at=timezone.now() - timedelta(days=60))
        self.assertEqual(mailer.campaign_limit("me@gmail.com", self.config, self.campaign), 15)   # not 35

    def test_an_inbox_gmail_keeps_blocking_rests_then_restarts_small(self):
        self._blocked(3)
        self.assertTrue(mailer.inbox_resting("me@gmail.com"))
        self.assertEqual(mailer.campaign_limit("me@gmail.com", self.config, self.campaign), 0)
        Suppression.objects.update(created_at=timezone.now() - timedelta(days=5))
        Message.objects.update(sent_at=timezone.now() - timedelta(days=60))
        self.assertFalse(mailer.inbox_resting("me@gmail.com"))
        self.assertEqual(mailer.campaign_limit("me@gmail.com", self.config, self.campaign), 15)  # 5 + 2*5 -> capped at 15

    def test_blocks_from_another_inbox_do_not_rest_this_one(self):
        self._blocked(3, sender="other@gmail.com")
        self.assertFalse(mailer.inbox_resting("me@gmail.com"))

    def test_gmail_blocks_do_not_pause_the_whole_campaign(self):
        self._blocked(3)
        for i in range(40):
            lead = Lead.objects.create(name=f"G{i}", email=f"g{i}@y{i}.com", market=self.market, campaign=self.campaign)
            Message.objects.create(lead=lead, direction=Message.Direction.OUT, status=Message.Status.SENT, kind=Message.Kind.INITIAL,
                                   sender="me@gmail.com", subject="s", body="b", sent_at=timezone.now())
        from agent.services import campaigns as campaigns_service
        self.assertEqual(campaigns_service.health_check(), 0)

    def test_bounce_notes_keep_the_full_code_and_their_own_policy_blocks_are_separate(self):
        kind, note = inbox.bounce_kind("Message rejected. For more information, go to https://support.google.com/mail/?p=BlockedSender "
                                       "The response was: 550 5.7.1 Our system has detected unsolicited mail")
        self.assertEqual(kind, "blocked")
        self.assertIn("550 5.7.1", note); self.assertIn("p=BlockedSender", note)
        self.assertEqual(inbox.bounce_kind("** Message blocked ** Your message to a@b.com has been blocked.")[0], "refused")


class RefusedVsBlockedTests(TestCase):
    def test_a_google_message_rejected_notice_is_a_block_even_if_it_says_has_been_blocked_elsewhere(self):
        text = ("Message rejected. For more information, go to https://support.google.com/mail/answer/69585 "
                "Your message to a@b.com has been blocked because of the sending account's reputation.")
        self.assertEqual(inbox.bounce_kind(text)[0], "blocked")

    def test_old_wrong_refused_labels_get_corrected_from_the_inbox(self):
        Suppression.objects.create(email="info@gone.com", reason="bounced (refused): [code: none] Message rejected.")
        notice = (b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\nSubject: Delivery Status Notification\r\n\r\n"
                  b"Message rejected. For more information, go to https://support.google.com/mail/answer/69585 "
                  b"Your message to info@gone.com was not delivered.\r\n")
        imap = mock.MagicMock()
        imap.search.return_value = ("OK", [b"1"]); imap.fetch.return_value = ("OK", [(b"1", notice)])
        with mock.patch("agent.services.inbox.imaplib.IMAP4_SSL", return_value=imap), \
                override_settings(GMAIL_ADDRESS="me@gmail.com", GMAIL_APP_PASSWORD="x", EXTRA_GMAIL_ACCOUNTS=[]):
            inbox.backfill_bounce_reasons()
        self.assertIn("bounced (blocked)", Suppression.objects.get().reason)


class GoogleOutboundRejectTests(TestCase):
    def test_gmail_refusing_to_send_is_our_reputation_even_if_the_notice_has_the_blocked_header(self):
        text = ("** Message blocked ** Your message to a@yahoo.com has been blocked. See technical details below for more information. "
                "The response was: Message rejected. For more information, go to https://support.google.com/mail/answer/69585")
        self.assertEqual(inbox.bounce_kind(text)[0], "blocked")
        recipient = "** Message blocked ** Your message to a@b.com has been blocked. The response was: 550 5.4.1 Recipient address rejected: Access denied"
        self.assertEqual(inbox.bounce_kind(recipient)[0], "refused")


@override_settings(LLM_BACKEND="openai", LLM_PROVIDER="gemini", LLM_API_KEY="k", LLM_MODEL="big-model", LLM_CHEAP_MODEL="small-model",
                   LLM_BASE_URL="")
class OtherProviderTests(TestCase):
    def _resp(self, status=200, payload=None, headers=None):
        r = mock.MagicMock(); r.status_code = status; r.headers = headers or {}
        r.json.return_value = payload or {}; r.text = "body"
        return r

    def test_asks_the_provider_and_reads_the_json_without_any_claude_login(self):
        ok = self._resp(payload={"choices": [{"message": {"content": '```json\n{"ok": true}\n```'}}]})
        with mock.patch("requests.post", return_value=ok) as post:
            self.assertEqual(llm.ask_json("hi"), {"ok": True})
        url = post.call_args.args[0]
        self.assertIn("generativelanguage.googleapis.com", url)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "big-model")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer k")

    def test_cheap_work_uses_the_cheap_model_and_claude_names_are_ignored(self):
        self.assertEqual(llm.cheap(), "small-model")
        ok = self._resp(payload={"choices": [{"message": {"content": "{}"}}]})
        with mock.patch("requests.post", return_value=ok) as post:
            llm.ask("x", "haiku")
        self.assertEqual(post.call_args.kwargs["json"]["model"], "big-model")   # 'haiku' means nothing to Gemini
        with mock.patch("requests.post", return_value=ok) as post:
            llm.ask("x", llm.cheap())
        self.assertEqual(post.call_args.kwargs["json"]["model"], "small-model")

    def test_rate_limit_pauses_ai_work_instead_of_failing(self):
        with mock.patch("requests.post", return_value=self._resp(429, headers={"Retry-After": "120"})):
            with self.assertRaises(llm.LLMLimit) as ctx:
                llm.ask("x")
        self.assertIsNotNone(ctx.exception.resets_at)

    def test_a_bad_key_and_missing_settings_give_plain_messages(self):
        with mock.patch("requests.post", return_value=self._resp(401)):
            with self.assertRaisesMessage(llm.LLMError, "LLM_API_KEY"):
                llm.ask("x")
        with override_settings(LLM_API_KEY=""), self.assertRaisesMessage(llm.LLMError, "LLM_API_KEY"):
            llm.ask("x")
        with override_settings(LLM_MODEL=""), self.assertRaisesMessage(llm.LLMError, "LLM_MODEL"):
            llm.ask("x")

    def test_a_server_hiccup_is_retried_once(self):
        ok = self._resp(payload={"choices": [{"message": {"content": "fine"}}]})
        with mock.patch("requests.post", side_effect=[self._resp(503), ok]):
            self.assertEqual(llm.ask("x"), "fine")


class AiSettingsPageTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        get_user_model().objects.create_user("me", password="pw")
        self.client.login(username="me", password="pw")

    def _form(self, **extra):
        from agent.forms import ConfigForm
        base = {f: (getattr(AgentConfig.get(), f) if not isinstance(getattr(AgentConfig.get(), f), bool) else getattr(AgentConfig.get(), f))
                for f in ConfigForm().fields}
        base = {k: ("on" if v is True else ("" if (v is None or v is False) else v)) for k, v in base.items()}
        base.update(extra)
        return base

    def test_choosing_a_provider_on_the_page_switches_the_ai_without_touching_env(self):
        cfg = AgentConfig.get(); cfg.ai_provider = "gemini"; cfg.ai_model = "m1"; cfg.ai_api_key = "secret-key"; cfg.save()
        ok = mock.MagicMock(); ok.status_code = 200; ok.headers = {}; ok.text = ""
        ok.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        with mock.patch("requests.post", return_value=ok) as post:
            self.assertEqual(llm.ask_json("hi"), {"ok": True})
        self.assertEqual(post.call_args.kwargs["json"]["model"], "m1")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer secret-key")

    def test_the_saved_key_is_never_shown_and_blank_keeps_it(self):
        cfg = AgentConfig.get(); cfg.ai_api_key = "secret-key"; cfg.ai_provider = "gemini"; cfg.save()
        page = self.client.get("/settings/")
        self.assertNotContains(page, "secret-key")
        self.assertContains(page, "A key is saved")
        resp = self.client.post("/settings/", self._form(ai_api_key="", ai_model="new-model"))
        self.assertEqual(resp.status_code, 302)
        cfg.refresh_from_db()
        self.assertEqual(cfg.ai_api_key, "secret-key"); self.assertEqual(cfg.ai_model, "new-model")
        self.client.post("/settings/", self._form(ai_api_key=" new key "))
        cfg.refresh_from_db()
        self.assertEqual(cfg.ai_api_key, "newkey")

    def test_test_ai_button_reports_success_and_plain_failures(self):
        cfg = AgentConfig.get(); cfg.ai_provider = "gemini"; cfg.ai_model = "m"; cfg.ai_api_key = "k"; cfg.save()
        ok = mock.MagicMock(); ok.status_code = 200; ok.headers = {}; ok.text = ""
        ok.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        with mock.patch("requests.post", return_value=ok):
            page = self.client.post("/settings/test-ai/", follow=True)
        self.assertContains(page, "The AI answered")
        bad = mock.MagicMock(); bad.status_code = 401; bad.headers = {}; bad.text = ""
        with mock.patch("requests.post", return_value=bad):
            page = self.client.post("/settings/test-ai/", follow=True)
        self.assertContains(page, "refused the key")


class BadAddressGuardTests(TestCase):
    def setUp(self):
        self.market = Market.objects.get_or_create(name="United States", defaults=dict(calling_code="1", timezone="America/New_York", cities="Austin, United States"))[0]

    def _queued(self, email):
        lead = Lead.objects.create(name="Biz", email=email, market=self.market, status="drafted")
        return Message.objects.create(lead=lead, direction="out", kind="initial", status="approved", subject="s", body="b")

    @override_settings(EMAIL_MX_CHECK=True)
    def test_a_domain_with_no_mail_server_is_caught_before_sending(self):
        with mock.patch("agent.services.research.has_mx", return_value=False):
            self.assertIn("no mail server", research.address_problem("hello@centeraesethetic.com"))
        with mock.patch("agent.services.research.has_mx", return_value=True):
            self.assertEqual(research.address_problem("info@fine.com"), "")

    def test_junk_and_malformed_addresses_are_refused(self):
        self.assertTrue(research.address_problem("not-an-email"))
        self.assertTrue(research.address_problem(""))

    def test_one_failed_domain_blocks_its_other_addresses(self):
        Suppression.objects.create(email="info@gone.com", reason="bounced (other): [code: none] The recipient server did not accept our requests to connect.")
        self.assertIn("gone.com", research.address_problem("sales@gone.com"))
        self.assertEqual(research.address_problem("sales@other.com"), "")

    def test_send_skips_a_bad_address_and_marks_it_instead_of_bouncing(self):
        Suppression.objects.create(email="info@gone.com", reason="bounced (address): [code: p=BadRcptDomain] DNS Error NXDOMAIN")
        bad = self._queued("sales@gone.com")
        good = self._queued("sales@fine.com")
        self.assertTrue(mailer._drop_bad_address(bad))
        self.assertFalse(mailer._drop_bad_address(good))
        bad.refresh_from_db(); bad.lead.refresh_from_db(); good.refresh_from_db()
        self.assertEqual(good.status, "approved")
        self.assertEqual(bad.status, "failed"); self.assertIn("Not sent", bad.error)
        self.assertEqual(bad.lead.status, "no_email")
        self.assertTrue(Suppression.objects.filter(email="sales@gone.com").exists())

    def test_the_send_step_runs_the_guard(self):
        Suppression.objects.create(email="info@gone.com", reason="bounced (other): The recipient server did not accept our requests to connect")
        bad = self._queued("sales@gone.com")
        with mock.patch("agent.services.mailer.cold_hold_reason", return_value=""):
            self.assertEqual(mailer.send_approved(), 0)     # nothing left to send, no login attempted
        bad.refresh_from_db()
        self.assertEqual(bad.status, "failed")


class ProviderRateLimitTests(TestCase):
    def test_the_providers_own_wait_time_is_used_and_its_message_is_kept(self):
        self.assertEqual(llm._retry_seconds('{"error": {"message": "Quota exceeded. Please retry in 34.5s."}}'), 36)
        self.assertEqual(llm._retry_seconds('"retryDelay": "17s"'), 19)
        self.assertEqual(llm._retry_seconds("no hint"), 600)

    @override_settings(LLM_BACKEND="openai", LLM_PROVIDER="gemini", LLM_API_KEY="k", LLM_MODEL="m")
    def test_limit_message_shows_what_the_provider_said(self):
        r = mock.MagicMock(); r.status_code = 429; r.headers = {}; r.text = "Quota exceeded for free tier. Please retry in 20s."
        with mock.patch("requests.post", return_value=r):
            with self.assertRaises(llm.LLMLimit) as ctx:
                llm.ask("x")
        self.assertIn("Quota exceeded", str(ctx.exception))
        self.assertLess((ctx.exception.resets_at - timezone.now()).total_seconds(), 60)


class PaidVerifierTests(TestCase):
    def setUp(self):
        self.market = Market.objects.get_or_create(name="United States", defaults=dict(calling_code="1", timezone="America/New_York", cities="Austin, United States"))[0]

    def _queued(self, email, kind="initial"):
        lead = Lead.objects.create(name="Biz", email=email, market=self.market, status="drafted")
        return Message.objects.create(lead=lead, direction="out", kind=kind, status="approved", subject="s", body="b")

    def _resp(self, data):
        r = mock.MagicMock(); r.json.return_value = data
        return r

    def test_off_by_default_never_calls_anything(self):
        with mock.patch("requests.get") as g:
            self.assertEqual(verifier.problem("a@b.com"), "")
        g.assert_not_called()

    @override_settings(EMAIL_VERIFIER="millionverifier", EMAIL_VERIFIER_KEY="k")
    def test_millionverifier_answers_and_is_paid_for_only_once(self):
        with mock.patch("requests.get", return_value=self._resp({"result": "invalid"})) as g:
            self.assertIn("does not exist", verifier.problem("dead@b.com"))
            self.assertIn("does not exist", verifier.problem("dead@b.com"))
        self.assertEqual(g.call_count, 1)
        with mock.patch("requests.get", return_value=self._resp({"result": "ok"})):
            self.assertEqual(verifier.problem("live@b.com"), "")

    @override_settings(EMAIL_VERIFIER="zerobounce", EMAIL_VERIFIER_KEY="k")
    def test_zerobounce_statuses(self):
        with mock.patch("requests.get", return_value=self._resp({"status": "do_not_mail", "sub_status": "role_based"})):
            self.assertTrue(verifier.problem("x@b.com"))
        with mock.patch("requests.get", return_value=self._resp({"status": "valid"})):
            self.assertEqual(verifier.problem("y@b.com"), "")

    @override_settings(EMAIL_VERIFIER="millionverifier", EMAIL_VERIFIER_KEY="k")
    def test_catch_all_is_sent_unless_you_say_skip(self):
        with mock.patch("requests.get", return_value=self._resp({"result": "catch_all"})):
            self.assertEqual(verifier.problem("c@b.com"), "")
            with override_settings(EMAIL_VERIFIER_SKIP_RISKY=True):
                self.assertTrue(verifier.problem("c@b.com"))

    @override_settings(EMAIL_VERIFIER="millionverifier", EMAIL_VERIFIER_KEY="bad")
    def test_service_errors_never_block_sending_and_are_not_remembered(self):
        with mock.patch("requests.get", return_value=self._resp({"error": "Invalid API key"})):
            self.assertEqual(verifier.problem("a@b.com"), "")
        with mock.patch("requests.get", side_effect=requests.ConnectionError("down")):
            self.assertEqual(verifier.problem("a@b.com"), "")
        self.assertEqual(EmailCheck.objects.count(), 0)

    @override_settings(EMAIL_VERIFIER="millionverifier", EMAIL_VERIFIER_KEY="k")
    def test_dead_mailbox_is_dropped_before_sending_but_followups_are_not_rechecked(self):
        dead = self._queued("dead@fine.com")
        with mock.patch("agent.services.research.address_problem", return_value=""), \
             mock.patch("requests.get", return_value=self._resp({"result": "invalid"})):
            self.assertTrue(mailer._drop_bad_address(dead))
        dead.refresh_from_db()
        self.assertEqual(dead.status, "failed")
        self.assertTrue(Suppression.objects.filter(email="dead@fine.com").exists())
        follow = self._queued("other@fine.com", kind="followup")
        with mock.patch("agent.services.research.address_problem", return_value=""), \
             mock.patch("requests.get") as g:
            self.assertFalse(mailer._drop_bad_address(follow))
        g.assert_not_called()


class BuiltinVerifierTests(TestCase):
    def setUp(self):
        verifier._port25_blocked_until["at"] = None

    def _server(self, answers):
        """answers: list of (code, message) given to successive RCPT questions."""
        it = iter(answers)
        return mock.patch("agent.services.verifier._rcpt", side_effect=lambda h, a: next(it))

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_unknown_user_is_bad(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=["mx.x.com"]), \
             self._server([(550, "5.1.1 The email account that you tried to reach does not exist")]):
            self.assertEqual(verifier.check("nobody@x.com")[0], "bad")

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_accepted_and_random_address_refused_means_ok(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=["mx.x.com"]), \
             self._server([(250, "ok"), (550, "5.1.1 user unknown")]):
            self.assertEqual(verifier.check("real@x.com")[0], "ok")

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_server_that_accepts_everything_is_catch_all(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=["mx.x.com"]), \
             self._server([(250, "ok"), (250, "ok")]):
            self.assertEqual(verifier.check("any@x.com")[0], "risky")

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_policy_rejections_are_not_treated_as_dead_mailboxes(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=["mx.x.com"]), \
             self._server([(550, "5.7.1 blocked by spam policy, your IP has a bad reputation")]):
            self.assertEqual(verifier.check("who@x.com")[0], "risky")
        self.assertEqual(EmailCheck.objects.get(email="who@x.com").verdict, "risky")

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_blocked_port_25_fails_open_and_stops_trying(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=["mx.x.com"]), \
             mock.patch("agent.services.verifier._rcpt", side_effect=OSError("timed out")) as r:
            self.assertEqual(verifier.problem("a@x.com"), "")
            self.assertEqual(verifier.problem("b@y.com"), "")
        self.assertEqual(r.call_count, 1)
        self.assertEqual(EmailCheck.objects.count(), 0)

    @override_settings(EMAIL_VERIFIER="builtin")
    def test_domain_without_mail_server_is_bad(self):
        with mock.patch("agent.services.verifier._mx_hosts", return_value=[]):
            self.assertEqual(verifier.check("a@nowhere.invalid")[0], "bad")
