from __future__ import annotations

import logging
import mimetypes
import smtplib
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Any, Optional

from config.settings import get_settings

logger = logging.getLogger(__name__)


class EmailService:
    """Dedicated SMTP TLS email reporting service (no AI agent needed)."""

    def __init__(self):
        self.settings = get_settings()

    def is_configured(self) -> bool:
        return bool(
            self.settings.SMTP_HOST
            and self.settings.active_smtp_username
            and self.settings.active_smtp_password
            and (self.settings.SMTP_FROM or self.settings.active_smtp_username)
            and self.settings.active_smtp_to
        )

    def send_report(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        image_path: Optional[str] = None,
        recipient: Optional[str] = None,
        max_attempts: int = 2,
    ) -> dict[str, Any]:
        to_addr = (recipient or self.settings.active_smtp_to or "").strip()
        from_addr = (self.settings.SMTP_FROM or self.settings.active_smtp_username or "").strip()

        if not self.is_configured():
            return {
                "delivery_status": "SKIPPED_NOT_CONFIGURED",
                "recipient": to_addr or "unconfigured",
                "attempt_count": 0,
                "error_message": "SMTP credentials are not configured in .env.",
            }

        from_domain = from_addr.split("@", 1)[1] if "@" in from_addr else "localhost"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = formataddr(("Sanjay AI Digest", from_addr))
        msg["To"] = to_addr
        msg["Reply-To"] = from_addr
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=from_domain)
        msg.set_content(text_body, charset="utf-8")
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

        if image_path:
            img_file = Path(image_path)
            if img_file.is_file() and img_file.stat().st_size <= 4_500_000:
                mime_type, _ = mimetypes.guess_type(img_file.name)
                maintype, subtype = (mime_type.split("/", 1) if mime_type and "/" in mime_type else ("image", "png"))
                msg.add_attachment(
                    img_file.read_bytes(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=img_file.name,
                )

        last_error: Optional[str] = None
        for attempt in range(1, max_attempts + 1):
            try:
                with smtplib.SMTP(self.settings.SMTP_HOST, self.settings.SMTP_PORT, timeout=20) as server:
                    server.ehlo()
                    if self.settings.SMTP_USE_TLS:
                        server.starttls()
                        server.ehlo()
                    server.login(self.settings.active_smtp_username, self.settings.active_smtp_password)
                    server.send_message(msg)
                return {
                    "delivery_status": "SENT",
                    "recipient": to_addr,
                    "attempt_count": attempt,
                    "error_message": None,
                }
            except Exception as exc:
                last_error = self.settings.redact_secrets(str(exc))
                logger.warning("SMTP attempt %s/%s failed: %s", attempt, max_attempts, last_error)
                if attempt < max_attempts:
                    time.sleep(2.0)

        return {
            "delivery_status": "FAILED",
            "recipient": to_addr,
            "attempt_count": max_attempts,
            "error_message": last_error,
        }
