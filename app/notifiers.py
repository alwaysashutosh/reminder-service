"""Notification implementations and a console fallback."""
import os
import smtplib
from email.message import EmailMessage
from typing import Protocol


class Notifier(Protocol):
    def send(self, reminder, due_date) -> None: ...


class ConsoleNotifier:
    def __init__(self):
        self.outbox = []

    def send(self, reminder, due_date) -> None:
        self.outbox.append((reminder.user_id, reminder.title, due_date))
        print(f"[notify] user={reminder.user_id} '{reminder.title}' due {due_date}")


class EmailNotifier:
    def send(self, reminder, due_date) -> None:
        recipient = reminder.notification_email
        if not recipient:
            raise ValueError("notification_email is required for email delivery")
        message = EmailMessage()
        message["From"] = os.getenv("SMTP_FROM", "reminders@localhost")
        message["To"] = recipient
        message["Subject"] = f"Payment reminder: {reminder.title}"
        message.set_content(f"{reminder.title} is due on {due_date}.")
        with smtplib.SMTP(os.getenv("SMTP_HOST", "mailhog"), int(os.getenv("SMTP_PORT", "1025")), timeout=5) as smtp:
            smtp.send_message(message)


class PushStubNotifier:
    def send(self, reminder, due_date) -> None:
        print(f"[push-stub] user={reminder.user_id} '{reminder.title}' due {due_date}")


class FallbackNotifier:
    def __init__(self, primary: Notifier, fallback: Notifier):
        self.primary, self.fallback = primary, fallback
        self.outbox = getattr(primary, "outbox", getattr(fallback, "outbox", []))

    def send(self, reminder, due_date) -> None:
        try:
            self.primary.send(reminder, due_date)
        except Exception as exc:
            print(f"[notify] primary channel failed, using console fallback: {exc}")
            self.fallback.send(reminder, due_date)


def configured_notifier() -> Notifier:
    channel = os.getenv("NOTIFICATION_CHANNEL", "console").lower()
    if channel == "email":
        primary = EmailNotifier()
    elif channel == "push":
        primary = PushStubNotifier()
    else:
        primary = ConsoleNotifier()
    return FallbackNotifier(primary, ConsoleNotifier())
