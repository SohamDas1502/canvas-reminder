"""Email reminders through Amazon SES (web app). Same interface as ntfy: one message, now.

Every email has a plain-text part and an HTML part styled like the Duely website: the
same green, soft grey background, rounded cards, chip badges and fonts (Bricolage
Grotesque headings, Source Sans body, with system fallbacks where mail apps don't load
web fonts). Layout is table-based with inline styles, the only approach that renders the
same in Gmail, Outlook and Apple Mail; a small <style> block adds dark mode where the mail
app supports it.
"""

from __future__ import annotations

from html import escape
from typing import Any

from ..models import Message
from .base import PushNotifier

APP_NAME = "Duely"

# The website's colour tokens (web/site/style.css).
BG, PANEL, INK, MUTED, LINE = "#f5f7f6", "#ffffff", "#15241f", "#5c6b66", "#d8e0dc"
ACCENT, ACCENT_SOFT = "#1d6b52", "#e3f1ec"
WARN, WARN_SOFT, BAD, BAD_SOFT = "#9a5b00", "#fbf0dc", "#b3261e", "#fbe9e7"
DISPLAY = "'Bricolage Grotesque','Avenir Next',-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
BODY = (
    "'Source Sans 3',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
)
MONO = "'JetBrains Mono',ui-monospace,Menlo,Consolas,monospace"

# Badge (label, ink, background) chosen from the message's tags.
BADGES = {
    "new": ("New assignment", ACCENT, ACCENT_SOFT),
    "calendar": ("Due date changed", WARN, WARN_SOFT),
    "pencil": ("Assignment updated", MUTED, "#eef2f0"),
    "alarm_clock": ("Due soon", BAD, BAD_SOFT),
    "wastebasket": ("Removed from Canvas", MUTED, "#eef2f0"),
    "spiral_calendar": ("Your summary", ACCENT, ACCENT_SOFT),
    "white_check_mark": ("You're all set", ACCENT, ACCENT_SOFT),
}

_DARK_MODE = """
@media (prefers-color-scheme: dark) {
  .d-bg { background:#0f1614 !important; }
  .d-panel { background:#17201d !important; border-color:#2b3834 !important; }
  .d-ink { color:#e4ece8 !important; }
  .d-muted { color:#9aaba4 !important; }
  .d-line { border-color:#2b3834 !important; }
  .d-soft { background:#173229 !important; }
  .d-accent { color:#5cc49f !important; }
  .d-button { background:#5cc49f !important; }
  .d-button a { color:#0b1411 !important; }
  .d-logo-light { display:none !important; }
  .d-logo-dark { display:inline-block !important; max-height:none !important; }
}"""
_FONTS = (
    "https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,700"
    "&family=JetBrains+Mono:wght@500&family=Source+Sans+3:wght@400;600;700&display=swap"
)


def render(message: Message, manage_url: str = "", site_url: str = "") -> tuple[str, str]:
    """(plain text, HTML) for one message. `site_url` hosts the logo images."""
    lines = [line.strip() for line in message.body.splitlines() if line.strip()]

    text = "\n".join([message.title, "", *lines])
    if message.click:
        text += f"\n\nOpen in Canvas: {message.click}"
    if manage_url:
        text += f"\n\nChange or stop these reminders: {manage_url}"
    text += f"\n\n{APP_NAME} · Not affiliated with Instructure (Canvas) or any university."

    badge = next((BADGES[tag] for tag in message.tags if tag in BADGES), None)
    urgent = "alarm_clock" in message.tags
    due = next((line for line in lines if line.startswith("Due ")), None)
    was = next((line for line in lines if line.startswith("Was ")), None)
    bullets = [line[1:].strip() for line in lines if line.startswith("•")]
    paragraphs = [line for line in lines if line not in (due, was) and not line.startswith("•")]

    parts = [_badge(badge) if badge else ""]
    parts.append(
        f'<h1 class="d-ink" style="margin:{"14px" if badge else "0"} 0 6px;'
        f"font-family:{DISPLAY};font-size:24px;line-height:1.25;font-weight:700;"
        f'color:{INK};">{escape(message.title)}</h1>'
    )
    parts += [
        f'<p class="d-ink" style="margin:10px 0 0;font-family:{BODY};font-size:16px;'
        f'line-height:1.55;color:{INK};">{escape(p)}</p>'
        for p in paragraphs
    ]
    if due:
        parts.append(_due_block(due, was, urgent))
    if bullets:
        parts.append(_rows(bullets))
    if message.click:
        parts.append(_button("Open in Canvas", message.click))

    footer = (
        f'<a class="d-accent" href="{escape(manage_url, quote=True)}" style="color:{ACCENT};'
        'font-weight:600;text-decoration:none;">Change or stop these reminders</a><br>'
        if manage_url
        else ""
    )
    preheader = escape(due or (paragraphs[0] if paragraphs else message.title))

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>{escape(message.title)}</title>
<link rel="stylesheet" href="{_FONTS}">
<style>{_DARK_MODE}</style></head>
<body class="d-bg" style="margin:0;padding:0;background:{BG};">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{preheader}</div>
<table role="presentation" class="d-bg" width="100%" cellpadding="0" cellspacing="0"
  style="background:{BG};">
<tr><td align="center" style="padding:28px 14px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
    style="max-width:580px;">
    <tr><td style="padding:0 6px 16px;">{_brand(site_url)}</td></tr>
    <tr><td class="d-panel" style="background:{PANEL};border:1px solid {LINE};
      border-radius:16px;padding:28px 26px;">
      {"".join(parts)}
    </td></tr>
    <tr><td class="d-muted" style="padding:18px 6px 0;font-family:{BODY};font-size:13px;
      line-height:1.6;color:{MUTED};">
      {footer}You're getting this because you turned on email reminders in {APP_NAME}.<br>
      An independent student project, not affiliated with Instructure (Canvas) or any
      university.
    </td></tr>
  </table>
</td></tr>
</table>
</body></html>"""
    return text, html


def _brand(site_url: str) -> str:
    """The website's logo as images (rendered by scripts/build_email_logo.py) so it looks
    identical in every mail app; the text version is the fallback when there's no site."""
    if site_url:
        base = site_url.rstrip("/")
        return (
            f'<img class="d-logo-light" src="{escape(base)}/email-logo.png" width="108" height="36"'
            f' alt="{APP_NAME}" style="display:inline-block;border:0;width:108px;height:36px;'
            f'font-family:{DISPLAY};font-size:20px;font-weight:700;color:{INK};">'
            f'<img class="d-logo-dark" src="{escape(base)}/email-logo-dark.png" width="108"'
            ' height="36" alt="" style="display:none;max-height:0;border:0;width:108px;'
            'height:36px;mso-hide:all;">'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        f'<td style="width:28px;height:28px;border-radius:8px;background:{ACCENT};'
        f"text-align:center;vertical-align:middle;color:#ffffff;font-family:{BODY};"
        'font-size:16px;font-weight:700;line-height:28px;">&#10003;</td>'
        f'<td class="d-ink" style="padding-left:10px;font-family:{DISPLAY};font-size:20px;'
        f'font-weight:700;color:{INK};letter-spacing:-0.01em;">{APP_NAME}</td>'
        "</tr></table>"
    )


def _badge(badge: tuple[str, str, str]) -> str:
    label, ink, background = badge
    return (
        '<span style="display:inline-block;padding:5px 12px;border-radius:999px;'
        f"background:{background};color:{ink};font-family:{BODY};font-size:13px;"
        f'font-weight:700;letter-spacing:.01em;">{escape(label)}</span>'
    )


def _due_block(due: str, was: str | None, urgent: bool) -> str:
    """The due date as a highlighted panel: a "DUE" label, the date large, the countdown."""
    rest = due[len("Due ") :]
    date, _, countdown = rest.partition(" (")
    countdown = countdown.rstrip(")")
    ink, soft = (BAD, BAD_SOFT) if urgent else (ACCENT, ACCENT_SOFT)
    pill = (
        '<span style="display:inline-block;margin-top:8px;padding:3px 10px;'
        f"border-radius:999px;background:{PANEL};color:{ink};font-family:{BODY};"
        f'font-size:13px;font-weight:700;">{escape(countdown)}</span>'
        if countdown
        else ""
    )
    previous = (
        f'<div class="d-muted" style="margin-top:8px;font-family:{BODY};font-size:14px;'
        f'color:{MUTED};">Was <span style="text-decoration:line-through;">'
        f"{escape(was[len('Was ') :])}</span></div>"
        if was
        else ""
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="margin-top:18px;"><tr>'
        f'<td class="d-soft" style="background:{soft};border-radius:12px;padding:16px 18px;">'
        f'<div style="font-family:{MONO};font-size:11px;font-weight:500;'
        f'letter-spacing:.12em;text-transform:uppercase;color:{ink};">Due</div>'
        f'<div class="d-ink" style="margin-top:4px;font-family:{DISPLAY};font-size:22px;'
        f'font-weight:700;line-height:1.25;color:{INK};">{escape(date)}</div>'
        f"{pill}{previous}</td></tr></table>"
    )


def _rows(bullets: list[str]) -> str:
    """Summary lines like "Essay (IT Project): Fri 23 Oct, 11:59 pm AEDT (in 2 days)"."""
    rows = []
    for item in bullets:
        label, sep, when = item.rpartition(": ")
        if not sep:
            label, when = item, ""
        title, _, course = label.rpartition(" (")
        if not title:
            title, course = label, ""
        course = course.rstrip(")")
        course_html = (
            f'<div class="d-muted" style="margin-top:2px;font-family:{BODY};'
            f'font-size:14px;color:{MUTED};">{escape(course)}</div>'
            if course
            else ""
        )
        when_html = (
            f'<div class="d-accent" style="margin-top:4px;font-family:{BODY};'
            f'font-size:14px;font-weight:600;color:{ACCENT};">{escape(when)}</div>'
            if when
            else ""
        )
        rows.append(
            f'<tr><td class="d-line" style="padding:14px 0;border-bottom:1px solid {LINE};">'
            f'<div class="d-ink" style="font-family:{BODY};font-size:16px;font-weight:700;'
            f'line-height:1.35;color:{INK};">{escape(title)}</div>'
            f"{course_html}{when_html}</td></tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'class="d-line" style="margin-top:14px;border-top:1px solid {LINE};">'
        + "".join(rows)
        + "</table>"
    )


def _button(label: str, url: str) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:22px;">'
        f'<tr><td class="d-button" style="border-radius:10px;background:{ACCENT};">'
        f'<a href="{escape(url, quote=True)}" style="display:inline-block;padding:13px 22px;'
        f"font-family:{BODY};font-size:16px;font-weight:700;color:#ffffff;"
        f'text-decoration:none;border-radius:10px;">{escape(label)} &rarr;</a></td></tr></table>'
    )


class EmailNotifier(PushNotifier):
    name = "email"

    def __init__(self, ses: Any, from_address: str, to_address: str, manage_url: str = "") -> None:
        """`ses` is a boto3 `sesv2` client."""
        self._ses = ses
        self._from = from_address
        self._to = to_address
        self._manage_url = manage_url

    def send(self, message: Message) -> None:
        text, html = render(message, self._manage_url, site_url=self._manage_url)
        self._ses.send_email(
            FromEmailAddress=f"{APP_NAME} <{self._from}>",
            Destination={"ToAddresses": [self._to]},
            Content={
                "Simple": {
                    "Subject": {"Data": message.title, "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": text, "Charset": "UTF-8"},
                        "Html": {"Data": html, "Charset": "UTF-8"},
                    },
                }
            },
        )
