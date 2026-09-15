"""Transactional email.

Password reset previously printed the link to stdout with no transport at all,
so reset was unusable in production and reset URLs landed in log aggregation.

When SMTP is configured, mail is sent. When it is not, the attempt is recorded
as an explicit warning naming the setting that is missing — and in local
development only, the link is printed so a developer can complete the flow.
The API's response to the user never differs either way, so the endpoint stays
unusable for account enumeration.
"""
from __future__ import annotations

import logging
from email.message import EmailMessage
from typing import Optional

import aiosmtplib

from app.core.config import settings

logger = logging.getLogger(__name__)


class EmailNotConfigured(RuntimeError):
    pass


async def send(
    *, to: str, subject: str, text_body: str, html_body: Optional[str] = None
) -> bool:
    """Send one message. Returns False when no transport is configured."""
    if not settings.email_configured:
        logger.warning(
            "email_not_sent subject=%r reason=smtp_not_configured "
            "fix=set SMTP_HOST and EMAIL_FROM",
            subject,
        )
        return False

    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text_body)
    if html_body:
        message.add_alternative(html_body, subtype="html")

    try:
        await aiosmtplib.send(
            message,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username or None,
            password=settings.smtp_password.get_secret_value() or None,
            start_tls=settings.smtp_use_tls,
            timeout=15,
        )
    except Exception as exc:
        # A mail failure must not fail the request that triggered it; the user
        # is told the same thing regardless, and this is the operator's signal.
        logger.error("email_send_failed subject=%r error=%s", subject, exc)
        return False

    logger.info("email_sent subject=%r", subject)
    return True


async def send_password_reset(*, to: str, link: str, display_name: str) -> bool:
    text = (
        f"Hello {display_name},\n\n"
        "Someone asked to reset the password for your account. "
        "Open the link below within the next hour to choose a new one:\n\n"
        f"{link}\n\n"
        "If this wasn't you, you can ignore this message — your password has "
        "not changed.\n"
    )
    html = (
        f"<p>Hello {display_name},</p>"
        "<p>Someone asked to reset the password for your account. "
        "Open the link below within the next hour to choose a new one:</p>"
        f'<p><a href="{link}">Choose a new password</a></p>'
        "<p>If this wasn't you, you can ignore this message — your password has "
        "not changed.</p>"
    )

    sent = await send(
        to=to, subject="Reset your password", text_body=text, html_body=html
    )

    if not sent and settings.environment == "local":
        # Local development only: never in staging or production, where a log
        # aggregator would retain a working credential-reset URL.
        logger.warning("PASSWORD RESET LINK (local development only): %s", link)
    return sent


async def send_low_balance_warning(*, to: str, balance: str, display_name: str) -> bool:
    text = (
        f"Hello {display_name},\n\n"
        f"Your calling balance is down to {balance}. Campaigns will pause when "
        "it runs out.\n\nTop up from the Billing page to keep calling.\n"
    )
    return await send(to=to, subject="Your calling balance is low", text_body=text)
