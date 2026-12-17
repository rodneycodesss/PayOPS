import asyncio
from email.message import EmailMessage
import logging
import smtplib
from typing import List, Optional, Tuple
from fastapi import Request

from app.core.config import settings

logger = logging.getLogger(__name__)


def get_client_base_url(request: Optional[Request] = None) -> str:
    """
    Extracts the origin / referer base URL from the incoming request or falls back to FRONTEND_URL.
    Ensures verification links automatically match the user's host/port (e.g. localhost, preview, or production).
    """
    if request:
        origin = request.headers.get("origin")
        if origin and origin != "null":
            return origin.rstrip("/")
        referer = request.headers.get("referer")
        if referer:
            parts = referer.split("/")
            if len(parts) >= 3:
                return f"{parts[0]}//{parts[2]}"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        proto = request.headers.get("x-forwarded-proto") or ("https" if request.url.is_secure else "http")
        if host:
            return f"{proto}://{host}"
    return getattr(settings, "FRONTEND_URL", "http://localhost:5173").rstrip("/")


class EmailService:
    @staticmethod
    def _send_sync(
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
        attachments: Optional[List[Tuple[str, bytes, str]]] = None,
    ) -> bool:
        """Sends an email synchronously using Python's standard smtplib with Brevo / TLS and optional attachments."""
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = f"{settings.EMAIL_FROM_NAME} <{settings.EMAIL_FROM}>"
            msg["To"] = to_email
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
            for filename, content, mime_type in attachments or []:
                maintype, subtype = (mime_type.split("/", 1) + ["octet-stream"])[:2]
                msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)

            smtp_host = str(settings.SMTP_HOST).strip()
            smtp_port = int(settings.SMTP_PORT)
            smtp_user = str(settings.SMTP_USER).strip() if settings.SMTP_USER else None
            smtp_pass = str(settings.SMTP_PASSWORD).strip() if settings.SMTP_PASSWORD else None

            if smtp_port == 465:
                server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10)
            else:
                server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
                if settings.SMTP_TLS or smtp_port == 587:
                    server.starttls()

            with server:
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
                logger.info(f"[EMAIL DISPATCHED VIA {smtp_host}] Subject: '{subject}' to {to_email}")
                return True
        except Exception as e:
            logger.warning(f"[EMAIL SEND ERROR] Subject: '{subject}' to {to_email} via {settings.SMTP_HOST}:{settings.SMTP_PORT}: {e}")
            return False

    @classmethod
    async def send_email(
        cls,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
        attachments: Optional[List[Tuple[str, bytes, str]]] = None,
    ) -> bool:
        """Asynchronously dispatches an email via a threadpool without blocking the asyncio loop."""
        if settings.APP_ENV == "test":
            logger.info(f"[EMAIL TEST MODE] Skipping external SMTP send for '{subject}' to {to_email}")
            return True
        return await asyncio.to_thread(cls._send_sync, to_email, subject, html_body, text_body, attachments)

    @classmethod
    async def send_transactional_email(
        cls,
        to_email: str,
        subject: str,
        badge: str,
        title: str,
        description: str,
        body_html: str,
        text_body: str,
        footer_html: Optional[str] = None,
        attachments: Optional[List[Tuple[str, bytes, str]]] = None,
    ) -> bool:
        """Renders and delivers a branded Rodstar PayOps transactional email via SMTP."""
        rendered_html = cls._render_branded_email(
            subject=subject,
            badge=badge,
            title=title,
            description=description,
            body_html=body_html,
            footer_html=footer_html or "<p style='margin: 0;'>Automated notification from Rodstar PayOps.</p>",
        )
        return await cls.send_email(to_email, subject, rendered_html, text_body, attachments=attachments)

    @staticmethod
    def _render_branded_email(
        subject: str,
        badge: str,
        title: str,
        description: str,
        body_html: str,
        footer_html: str,
    ) -> str:
        """Renders the standard Rodstar PayOps transactional HTML email shell."""
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
          <meta charset="utf-8">
          <meta name="viewport" content="width=device-width, initial-scale=1.0">
          <title>{subject}</title>
        </head>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #080D18; margin: 0; padding: 32px 16px; color: #0f172a;">
          <div style="max-width: 520px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 10px 25px rgba(0,0,0,0.2);">
            <div style="background-color: #080D18; padding: 24px 32px; border-bottom: 2px solid #16A6D9;">
              <h1 style="margin: 0; font-size: 20px; color: #ffffff; font-weight: 800; letter-spacing: -0.02em;">
                RODSTAR <span style="color: #16A6D9;">PAYOPS</span>
              </h1>
              <p style="margin: 4px 0 0 0; font-size: 12px; color: #94a3b8;">
                Intelligent Payment Operations & Ledger Automation
              </p>
            </div>
            <div style="padding: 32px;">
              <div style="display: inline-block; padding: 4px 10px; border-radius: 9999px; background-color: #e0f2fe; color: #0284c7; font-size: 11px; font-weight: 700; margin-bottom: 16px;">
                {badge}
              </div>
              <h2 style="margin: 0 0 12px 0; font-size: 22px; font-weight: 800; color: #080D18;">{title}</h2>
              <p style="margin: 0 0 24px 0; font-size: 14px; line-height: 1.6; color: #475569;">
                {description}
              </p>
              {body_html}
              <div style="margin-top: 24px; padding-top: 20px; border-top: 1px solid #f1f5f9; font-size: 12px; line-height: 1.5; color: #64748b;">
                {footer_html}
              </div>
            </div>
          </div>
        </body>
        </html>
        """

    @classmethod
    async def send_registration_otp(
        cls,
        to_email: str,
        otp_code: str,
        full_name: Optional[str] = None,
        business_name: Optional[str] = None,
    ) -> bool:
        """Dispatches the 6-digit email verification code for new workspace onboarding."""
        subject = "Rodstar PayOps - Verify Your Email Address"
        greeting = f"Hi {full_name}, welcome to Rodstar PayOps." if full_name else "Welcome to Rodstar PayOps."
        org_note = f" for <strong>{business_name}</strong>" if business_name else ""
        description = (
            f"{greeting} Enter this 6-digit verification code to complete workspace registration{org_note}:"
        )
        body_html = f"""
        <div style="background-color: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 12px; padding: 20px; margin: 24px 0; text-align: center;">
            <p style="margin: 0 0 6px 0; font-size: 12px; color: #64748b; text-transform: uppercase; letter-spacing: 0.08em; font-weight: 700;">Verification Code</p>
            <span style="font-family: Menlo, Consolas, Monaco, monospace; font-size: 34px; letter-spacing: 0.25em; font-weight: 800; color: #080D18;">{otp_code}</span>
        </div>
        """
        footer_html = """
        <p style="margin: 0;">
          This verification code expires in <strong>10 minutes</strong>. If you did not create a Rodstar PayOps account, you can safely ignore this email.
        </p>
        """
        html_body = cls._render_branded_email(
            subject=subject,
            badge="Account Verification",
            title="Verify your email address",
            description=description,
            body_html=body_html,
            footer_html=footer_html,
        )
        text_body = (
            f"RODSTAR PAYOPS\n"
            f"Verify your email address\n\n"
            f"Your 6-digit verification code is: {otp_code}\n\n"
            f"This code expires in 10 minutes.\n"
        )
        return await cls.send_email(to_email, subject, html_body, text_body)

    @classmethod
    async def send_login_verification_link(
        cls,
        to_email: str,
        verification_link: str,
        otp_code: Optional[str] = None,
        is_2fa: bool = False,
    ) -> bool:
        """Dispatches an email containing the one-click login link and optional 6-digit 2FA code."""
        subject = "Rodstar PayOps - Two-Factor Authentication Login Link" if is_2fa else "Rodstar PayOps - Secure Sign-In Link"
        action_title = "Approve Login & Sign In" if is_2fa else "Sign In to Rodstar PayOps"
        description = (
            "We detected a sign-in attempt requiring two-factor authentication. Click the button below to approve this login session instantly:"
            if is_2fa else
            "Click the button below to sign in to your Rodstar PayOps account without entering a password:"
        )

        code_html = ""
        if otp_code:
            code_html = f"""
            <div style="background-color: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 12px; padding: 18px; margin: 24px 0; text-align: center;">
                <p style="margin: 0 0 6px 0; font-size: 12px; color: #64748b; text-transform: uppercase; letter-spacing: 0.08em; font-weight: 700;">Or enter this 6-digit security code</p>
                <span style="font-family: Menlo, Consolas, Monaco, monospace; font-size: 32px; letter-spacing: 0.25em; font-weight: 800; color: #080D18;">{otp_code}</span>
            </div>
            """

        body_html = f"""
        <div style="text-align: center; margin: 28px 0;">
          <a href="{verification_link}" style="display: inline-block; background-color: #080D18; color: #ffffff; font-size: 15px; font-weight: 700; padding: 14px 32px; border-radius: 12px; text-decoration: none; box-shadow: 0 4px 12px rgba(8, 13, 24, 0.25);">
            {action_title} &rarr;
          </a>
        </div>
        {code_html}
        """

        footer_html = f"""
        <p style="margin: 0 0 8px 0;">
          This link expires in <strong>15 minutes</strong> and can only be used once. If you did not initiate this login request, please disregard this email.
        </p>
        <p style="margin: 0; word-break: break-all; color: #94a3b8; font-size: 11px;">
          Button not working? Copy & paste this URL into your browser: <br/>
          <a href="{verification_link}" style="color: #16A6D9; text-decoration: underline;">{verification_link}</a>
        </p>
        """

        html_body = cls._render_branded_email(
            subject=subject,
            badge="Secure Email Verification",
            title=action_title,
            description=description,
            body_html=body_html,
            footer_html=footer_html,
        )

        text_body = f"""
RODSTAR PAYOPS
{action_title}

{description}

Click the following link to authenticate:
{verification_link}

{f"Or enter your 6-digit code: {otp_code}" if otp_code else ""}

This link expires in 15 minutes and can only be used once.
If you did not initiate this request, you can safely ignore this email.
        """

        return await cls.send_email(to_email, subject, html_body, text_body)
