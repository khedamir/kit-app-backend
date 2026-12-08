"""SMTP transport for verification mail; no database or account state."""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


class EmailDeliveryError(Exception):
    """Safe diagnostics without SMTP response text, credentials or addresses."""
    def __init__(self, stage, cause):
        super().__init__("Email delivery failed")
        self.stage = stage
        self.kind = type(cause).__name__
        self.smtp_status = getattr(cause, "smtp_code", None)



def send_code_email(email, code, ttl_minutes=10):
    host = os.getenv("SMTP_HOST", "").strip()
    username = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    port = int(os.getenv("SMTP_PORT", "465"))

    if not host or not username or not password:
        raise RuntimeError("SMTP is not configured")

    message = EmailMessage()
    message["Subject"] = "Код подтверждения почты — KIT Platform"
    message["From"] = username
    message["To"] = email
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=username.rsplit("@", 1)[-1])

    message.set_content(
        f"Код подтверждения почты в KIT Platform: {code}\n\n"
        f"Код действует {ttl_minutes} минут.\n"
        "Никому не сообщайте этот код.\n\n"
        "Если вы не запрашивали код, проигнорируйте письмо."
    )

    context = ssl.create_default_context()

    stage = "connection"
    try:
        connection = (smtplib.SMTP_SSL(host, port, timeout=15, context=context)
                      if port == 465 else smtplib.SMTP(host, port, timeout=15))
        with connection as smtp:
            if port != 465:
                stage = "starttls"
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            stage = "authentication"
            smtp.login(username, password)
            stage = "message"
            smtp.send_message(message)
            stage = "disconnect"
    except Exception as error:
        raise EmailDeliveryError(stage, error) from None

