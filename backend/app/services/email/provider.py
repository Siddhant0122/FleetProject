"""Email delivery abstraction (Open/Closed + Dependency Inversion).

The application depends on ``EmailProvider``.  Nothing above this module knows
that SMTP exists.  Adding SES, SendGrid or Postmark later means adding a class
here and one line in the factory — no change to ``AlertService``, the worker, or
any test.

Three implementations ship:

* ``SmtpEmailProvider``    — real delivery.  The production path.
* ``ConsoleEmailProvider`` — logs the rendered message.  The local-development
  default, so a developer with no SMTP credentials still sees exactly what would
  have been sent.
* ``MockEmailProvider``    — records messages in memory for assertions.  Used by
  the integration tests, which is why "an alert sends an email" is testable
  without a mail server.

``ConsoleEmailProvider`` and ``MockEmailProvider`` are not the same thing and
collapsing them would be a mistake: one is an operator affordance, the other is
a test double with an assertion API.
"""

from __future__ import annotations

import smtplib
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from app.core.config import Settings
from app.core.exceptions import EmailDeliveryError
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class EmailAddress:
    address: str
    name: str | None = None

    def format(self) -> str:
        return formataddr((self.name or "", self.address))


@dataclass(slots=True)
class OutboundEmail:
    """A rendered message, ready to hand to a provider.

    Rendering happens *before* the provider is chosen, so every provider
    receives identical content and the console/mock providers show exactly what
    SMTP would have sent.  A provider that did its own templating would let the
    development preview drift from production output.
    """

    to: list[EmailAddress]
    subject: str
    text_body: str
    html_body: str | None = None
    reply_to: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def recipient_addresses(self) -> list[str]:
        return [r.address for r in self.to]


class EmailProvider(ABC):
    """The seam.  One method, because that is all the application needs."""

    @abstractmethod
    async def send(self, message: OutboundEmail, sender: EmailAddress) -> None:
        """Deliver the message.

        Raise ``EmailDeliveryError`` for a *transient* failure the caller should
        retry (connection refused, greylisting, 4xx SMTP).  Return normally on
        success.  A permanent failure (5xx, invalid recipient) should also raise
        ``EmailDeliveryError`` but with ``permanent=True`` in its details so the
        worker stops retrying instead of burning attempts on a dead address.
        """

    async def healthy(self) -> bool:
        """Cheap readiness signal.  Default: assume yes; override where possible."""
        return True


class ConsoleEmailProvider(EmailProvider):
    """Logs the message instead of sending it.  Local-development default."""

    async def send(self, message: OutboundEmail, sender: EmailAddress) -> None:
        logger.info(
            "EMAIL (console provider — not delivered)",
            extra={
                "email_to": ",".join(message.recipient_addresses()),
                "email_from": sender.address,
                "email_subject": message.subject,
                "email_body_preview": message.text_body[:500],
            },
        )


class MockEmailProvider(EmailProvider):
    """Captures messages for test assertions."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.sent: list[tuple[OutboundEmail, EmailAddress]] = []
        #: Fail the first N sends, to exercise the worker's retry path.
        self._fail_times = fail_times
        self.attempts = 0

    async def send(self, message: OutboundEmail, sender: EmailAddress) -> None:
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise EmailDeliveryError("simulated transient failure")
        self.sent.append((message, sender))

    def subjects(self) -> list[str]:
        return [m.subject for m, _ in self.sent]

    def clear(self) -> None:
        self.sent.clear()
        self.attempts = 0


class SmtpEmailProvider(EmailProvider):
    """Real SMTP delivery.

    Runs the blocking ``smtplib`` call in a worker thread (see
    ``EmailService``), because there is no mature stdlib async SMTP client and
    adding one for a call that happens a few times an hour is not a trade worth
    making. The email worker is a background task, so a thread blocking for the
    15 s timeout costs nothing on the request path.

    Both STARTTLS (port 587) and implicit TLS (port 465) are supported, with
    certificate verification on by default — an alert email carrying vehicle
    positions is customer data and should not cross the network in the clear.
    """

    def __init__(self, settings: Settings) -> None:
        if not settings.SMTP_HOST:
            raise ValueError("SMTP_HOST is required for the smtp email provider")
        self._host = settings.SMTP_HOST
        self._port = settings.SMTP_PORT
        self._username = settings.SMTP_USERNAME
        self._password = settings.SMTP_PASSWORD
        self._use_tls = settings.SMTP_USE_TLS
        self._use_ssl = settings.SMTP_USE_SSL
        self._timeout = settings.SMTP_TIMEOUT_SECONDS

    async def send(self, message: OutboundEmail, sender: EmailAddress) -> None:
        import asyncio

        try:
            await asyncio.to_thread(self._send_blocking, message, sender)
        except EmailDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalise to our error type
            raise EmailDeliveryError(f"SMTP delivery failed: {exc}") from exc

    def _build_message(
        self, message: OutboundEmail, sender: EmailAddress
    ) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = sender.format()
        msg["To"] = ", ".join(r.format() for r in message.to)
        msg["Subject"] = message.subject
        # A stable Message-ID and an Auto-Submitted header keep alert mail out
        # of vacation-responder loops and improve deliverability.
        msg["Message-ID"] = make_msgid(domain=sender.address.split("@")[-1])
        msg["Auto-Submitted"] = "auto-generated"
        if message.reply_to:
            msg["Reply-To"] = message.reply_to
        for header, value in message.headers.items():
            msg[header] = value

        msg.set_content(message.text_body)
        if message.html_body:
            msg.add_alternative(message.html_body, subtype="html")
        return msg

    def _send_blocking(self, message: OutboundEmail, sender: EmailAddress) -> None:
        msg = self._build_message(message, sender)
        context = ssl.create_default_context()

        try:
            if self._use_ssl:
                client = smtplib.SMTP_SSL(
                    self._host, self._port, timeout=self._timeout, context=context
                )
            else:
                client = smtplib.SMTP(self._host, self._port, timeout=self._timeout)
            with client:
                client.ehlo()
                if self._use_tls and not self._use_ssl:
                    client.starttls(context=context)
                    client.ehlo()
                if self._username and self._password:
                    client.login(self._username, self._password)
                client.send_message(msg)

        except smtplib.SMTPRecipientsRefused as exc:
            # Permanent: the address is wrong.  Retrying cannot help, and
            # retrying forever would block the queue behind a bad address.
            raise EmailDeliveryError(
                "recipient refused", details={"permanent": True, "detail": str(exc)}
            ) from exc
        except smtplib.SMTPAuthenticationError as exc:
            # Permanent from the queue's perspective: a human must fix the
            # credentials, so retries only produce noise.
            raise EmailDeliveryError(
                "SMTP authentication failed", details={"permanent": True}
            ) from exc
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise EmailDeliveryError(f"transient SMTP failure: {exc}") from exc

    async def healthy(self) -> bool:
        import asyncio

        def probe() -> bool:
            try:
                with smtplib.SMTP(self._host, self._port, timeout=5) as client:
                    client.ehlo()
                return True
            except Exception:  # noqa: BLE001
                return False

        return await asyncio.to_thread(probe)


def build_email_provider(settings: Settings) -> EmailProvider:
    """Factory: the *only* place a provider is chosen.

    Every caller receives an ``EmailProvider``, so swapping implementations is a
    configuration change rather than a code change (Open/Closed, concretely).
    """
    provider = settings.EMAIL_PROVIDER
    if provider == "smtp":
        return SmtpEmailProvider(settings)
    if provider == "mock":
        return MockEmailProvider()
    return ConsoleEmailProvider()
