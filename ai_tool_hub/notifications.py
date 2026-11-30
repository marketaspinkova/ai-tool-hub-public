"""Plain-text email over implicit TLS. Returns the delivery status: sent, failed or disabled."""
from email.message import EmailMessage
import smtplib
import ssl


def send_email(settings, recipient, subject, body):
    if not settings or not recipient:
        return "disabled"
    try:
        mail = EmailMessage()
        mail["From"] = settings["sender"]
        mail["To"] = recipient
        mail["Subject"] = "AI Tool Hub · " + subject
        mail.set_content(body)
        with smtplib.SMTP_SSL(settings["host"], int(settings.get("port", 465)),
                              timeout=5, context=ssl.create_default_context()) as client:
            client.login(settings["username"], settings["password"])
            client.send_message(mail)
        return "sent"
    except (OSError, ValueError, KeyError, smtplib.SMTPException):
        return "failed"
