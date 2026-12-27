import logging
import os
import threading

logger = logging.getLogger(__name__)


def send_confirmation_email(
    recipient_email: str,
    name: str,
    confirm_url: str,
) -> bool:
    """
    Send a confirmation email via Resend HTTP API.

    Uses Resend instead of SMTP because Render's free-tier web service
    blocks outgoing SMTP (ports 465/587). Resend uses HTTPS (port 443)
    which is not restricted.

    Sends in a background thread so the API responds instantly.
    Returns True immediately (fire-and-forget).
    """
    import httpx

    resend_api_key = os.getenv("RESEND_API_KEY")
    if not resend_api_key:
        logger.error("RESEND_API_KEY not set — cannot send confirmation email.")
        return False

    FONT = (
        "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, "
        "Helvetica, Arial, sans-serif"
    )

    html_body = f"""\
<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0; padding:0; background-color:#f4f4f5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f4f4f5;">
<tr><td align="center" style="padding:40px 16px;">
<table role="presentation" width="520" cellpadding="0" cellspacing="0" border="0" style="max-width:520px; width:100%;">

  <!-- Header -->
  <tr><td style="background-color:#09090b; border-radius:12px 12px 0 0; padding:28px 32px;">
    <span style="font-family:{FONT}; font-size:11px; font-weight:600; letter-spacing:1.6px; color:#a1a1aa; text-transform:uppercase;">LUMIN</span>
  </td></tr>

  <!-- Body -->
  <tr><td style="background-color:#ffffff; padding:36px 32px; border-left:1px solid #e4e4e7; border-right:1px solid #e4e4e7;">
    <h1 style="font-family:{FONT}; font-size:22px; font-weight:600; color:#18181b; margin:0 0 16px; letter-spacing:-0.3px;">Confirm your subscription</h1>
    <p style="font-family:{FONT}; font-size:15px; line-height:24px; color:#52525b; margin:0 0 24px;">
      Hey {name}, thanks for signing up for Lumin. Please confirm your email address so we can start sending your personalized AI digest.
    </p>
    <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
      <td style="border-radius:8px; background-color:#18181b;">
        <a href="{confirm_url}" style="display:inline-block; padding:14px 32px; font-family:{FONT}; font-size:15px; font-weight:600; color:#fafafa; text-decoration:none; border-radius:8px;">Confirm my email</a>
      </td>
    </tr></table>
    <p style="font-family:{FONT}; font-size:13px; line-height:20px; color:#a1a1aa; margin:24px 0 0;">
      If the button doesn't work, copy and paste this URL into your browser:<br>
      <a href="{confirm_url}" style="color:#71717a; word-break:break-all;">{confirm_url}</a>
    </p>
  </td></tr>

  <!-- Footer -->
  <tr><td style="background-color:#09090b; border-radius:0 0 12px 12px; padding:20px 32px;">
    <p style="font-family:{FONT}; font-size:12px; color:#a1a1aa; margin:0;">
      If you didn't sign up for Lumin, you can safely ignore this email.
    </p>
  </td></tr>

</table>
</td></tr></table>
</body>
</html>"""

    plain_text = (
        f"Hey {name},\n\n"
        f"Thanks for signing up for Lumin. Please confirm your email by visiting:\n"
        f"{confirm_url}\n\n"
        f"If you didn't sign up, you can safely ignore this email.\n"
    )

    def _send_via_resend():
        try:
            response = httpx.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": "Lumin <onboarding@resend.dev>",
                    "to": [recipient_email],
                    "subject": "Confirm your Lumin subscription",
                    "html": html_body,
                    "text": plain_text,
                },
                timeout=15,
            )
            if response.status_code == 200:
                logger.info("Confirmation email sent via Resend to %s (id: %s)", recipient_email, response.json().get("id"))
            else:
                logger.error("Resend API error for %s: %s %s", recipient_email, response.status_code, response.text)
        except Exception as exc:
            logger.error("Resend request failed for %s: %s", recipient_email, exc)

    thread = threading.Thread(target=_send_via_resend, daemon=True)
    thread.start()
    logger.info("Confirmation email queued for %s (Resend, background thread)", recipient_email)
    return True
