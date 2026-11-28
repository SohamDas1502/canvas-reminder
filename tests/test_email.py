from canvas_reminder.models import Message
from canvas_reminder.notifiers.email import EmailNotifier, render


class Ses:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_email(self, **kwargs: object) -> None:
        self.sent.append(kwargs)


def test_reminder_email_has_badge_bold_date_button_and_footer() -> None:
    message = Message(
        "Due in 2 days: Essay (Models of Computation)",
        "Due Sat 24 Oct, 11:59 pm AEDT (in 2 days)",
        ("alarm_clock",),
        click="https://canvas.example.edu/a/1",
    )
    text, html = render(message, "https://app.example.edu")
    assert (
        "Due soon" in html and ">Sat 24 Oct, 11:59 pm AEDT</div>" in html and ">in 2 days<" in html
    )
    assert 'href="https://canvas.example.edu/a/1"' in html and "Open in Canvas" in html
    assert "Change or stop these reminders" in html
    assert text.startswith("Due in 2 days: Essay") and "Open in Canvas: https://canvas" in text


def test_summary_bullets_render_as_rows_and_text_is_escaped() -> None:
    message = Message("Your summary", "• A <b>tricky</b> one\n• Second", ("spiral_calendar",))
    _, html = render(message)
    assert "&lt;b&gt;tricky&lt;/b&gt;" in html and "<b>tricky" not in html
    assert html.count("border-bottom:1px solid #d8e0dc") == 2
    assert "Open in Canvas" not in html and "Change or stop" not in html


def test_sends_both_parts_with_a_friendly_sender_name() -> None:
    ses = Ses()
    EmailNotifier(ses, "me@example.edu", "you@example.edu").send(Message("Hi", "Body"))
    [sent] = ses.sent
    assert sent["FromEmailAddress"] == "Duely <me@example.edu>"
    body = sent["Content"]["Simple"]["Body"]  # type: ignore[index]
    assert "Body" in body["Text"]["Data"] and "<!doctype html>" in body["Html"]["Data"]


def test_logo_is_the_rendered_website_image_with_text_fallback() -> None:
    message = Message("Hi", "Body")
    _, with_site = render(message, site_url="https://duely.example/")
    assert 'src="https://duely.example/email-logo.png"' in with_site
    assert 'src="https://duely.example/email-logo-dark.png"' in with_site
    assert 'alt="Duely"' in with_site
    _, without = render(message)
    assert "email-logo" not in without and ">Duely</td>" in without
