"""The short emails that the website sends when someone signs up."""

from html import escape

from lumin.delivery.mailer import Email
from lumin.delivery.render import FONT, frame, paragraph


def confirmation(to: str, link: str, has_room: bool = True) -> Email:
    """Doesn't repeat the name from the form. Otherwise, anyone could use that field to send a
    message of their own to somebody else's address."""
    if has_room:
        then = "Confirm it, and your first issue arrives the next morning at 8."
    else:
        then = (
            "Confirm it to join the waiting list. Lumin is full right now, and your first issue "
            "comes as soon as there's room."
        )
    return _letter(
        to,
        "",
        subject="Confirm your address for Lumin",
        title="Is this your address?",
        message=f"Someone, hopefully you, signed up for Lumin with it. {then}",
        button="Confirm my address",
        link=link,
        footer="The link works for 48 hours. If you didn't sign up, ignore this email and Lumin "
        "won't write to you.",
    )


def already_signed_up(to: str, name: str, link: str) -> Email:
    return _letter(
        to,
        name,
        subject="You're already signed up for Lumin",
        title="You're already signed up",
        message="Someone, probably you, signed up for Lumin with this address again. Nothing has "
        "changed. To change what you get or when it arrives, open your settings.",
        button="Open my settings",
        link=link,
        footer="If it wasn't you, there's nothing to do.",
    )


def _letter(
    to: str,
    name: str,
    *,
    subject: str,
    title: str,
    message: str,
    button: str,
    link: str,
    footer: str,
) -> Email:
    greeting = f"Hi {name}," if name else "Hi,"
    strong = f'<strong class="title" style="color:#18181b">{escape(greeting)}</strong>'
    body = (
        paragraph(f"{strong} {escape(message)}", "padding:28px 32px 4px")
        + '<tr><td class="card" style="background:#ffffff;padding:20px 32px 32px">'
        + f'<a href="{escape(link)}" class="button" style="display:inline-block;padding:14px 26px;'
        + f"border-radius:8px;background:#18181b;font-family:{FONT};font-size:16px;"
        + f'font-weight:600;color:#fafafa;text-decoration:none">{escape(button)}</a></td></tr>'
    )
    return Email(
        to=to,
        subject=subject,
        html=frame(title, "", message, body, escape(footer)),
        text=f"{greeting}\n\n{message}\n\n{button}: {link}\n\n{footer}\n",
    )
