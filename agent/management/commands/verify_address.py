from django.core.management.base import BaseCommand

from agent.services import verifier


class Command(BaseCommand):
    help = "Check whether an email address really exists, using the checker set in .env (EMAIL_VERIFIER)."

    def add_arguments(self, parser):
        parser.add_argument("emails", nargs="+")

    def handle(self, *args, **opts):
        from django.conf import settings
        if not verifier.enabled():
            self.stdout.write("The checker is off. Add EMAIL_VERIFIER=builtin to .env to use the free one.")
            return
        self.stdout.write(f"Checker: {settings.EMAIL_VERIFIER}")
        for email in opts["emails"]:
            verdict, detail = verifier.check(email)
            self.stdout.write(f"  {email}: {verdict.upper()} - {detail}")
