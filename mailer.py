"""
Transactional email: verification codes, password-reset codes, receipts, plan reminders.

Messages are rendered from templates/emails/<name>.html and .txt and sent one of two ways:
- SMTP (Gmail by default): SENDER_EMAIL and SENDER_PASSWORD (for Gmail, an app password). Port 587 uses STARTTLS;
  set SMTP_PORT=465 for SSL from the start (some hosts block 587 but not 465).
- Brevo's HTTPS API: set BREVO_API_KEY (and SENDER_EMAIL, a sender verified in Brevo). Use it when the host blocks
  outgoing SMTP altogether, a common reason why no email arrives. It takes precedence over SMTP when set.
Sending happens on a background thread so requests don't wait on the mail server; set MAIL_SYNC=1 to send inline
(useful in tests and scripts). status() reports the last success and failure for the admin panel.
"""
import base64
import logging
import os
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

import requests
from flask import render_template

import sitesettings

logger = logging.getLogger(__name__)

SMTP_SERVER = os.environ.get('SMTP_SERVER', 'smtp.gmail.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', 587))
SMTP_TIMEOUT = 10
BREVO_URL = 'https://api.brevo.com/v3/smtp/email'

_status = {'last_sent_at': None, 'last_error': None, 'last_error_at': None}


def provider():
    """'brevo', 'smtp' or None (not configured)."""
    if not os.environ.get('SENDER_EMAIL'):
        return None
    if os.environ.get('BREVO_API_KEY'):
        return 'brevo'
    if os.environ.get('SENDER_PASSWORD'):
        return 'smtp'
    return None


def is_configured():
    return provider() is not None


def describe():
    """One line for the startup log and the admin panel (no secrets)."""
    kind = provider()
    if kind == 'brevo':
        return f"Brevo API, from {os.environ.get('SENDER_EMAIL')}"
    if kind == 'smtp':
        return f"SMTP {SMTP_SERVER}:{SMTP_PORT}{' (SSL)' if SMTP_PORT == 465 else ''}, from {os.environ.get('SENDER_EMAIL')}"
    return 'not configured (set SENDER_EMAIL with SENDER_PASSWORD or BREVO_API_KEY)'


def status():
    return dict(_status, configured=is_configured(), provider=provider(), description=describe())


def _note(error=None):
    now = time.time()
    if error:
        _status.update(last_error=error, last_error_at=now)
    else:
        _status.update(last_sent_at=now)


def _send_brevo(message):
    html = message.get_body(('html',))
    text = message.get_body(('plain',))
    payload = {
        'sender': {'name': sitesettings.get('business_name'), 'email': os.environ['SENDER_EMAIL']},
        'to': [{'email': message['To']}],
        'subject': str(message['Subject']),
    }
    if message['Reply-To']:
        payload['replyTo'] = {'email': str(message['Reply-To'])}
    if html is not None:
        payload['htmlContent'] = html.get_content()
    if text is not None:
        payload['textContent'] = text.get_content()
    attachments = [{'name': part.get_filename(), 'content': base64.b64encode(part.get_content()).decode('ascii')}
                   for part in message.iter_attachments()]
    if attachments:
        payload['attachment'] = attachments
    response = requests.post(BREVO_URL, json=payload, timeout=SMTP_TIMEOUT,
                             headers={'api-key': os.environ['BREVO_API_KEY'], 'accept': 'application/json'})
    if response.status_code >= 300:
        raise RuntimeError(f'Brevo answered {response.status_code}')


def _send_smtp(message):
    if SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=SMTP_TIMEOUT)
    else:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=SMTP_TIMEOUT)
    with server:
        if SMTP_PORT != 465:
            server.starttls()
        server.login(os.environ['SENDER_EMAIL'], os.environ['SENDER_PASSWORD'])
        server.send_message(message)


def deliver(message):
    """Send a prepared EmailMessage now. Returns True on success."""
    kind = provider()
    if kind is None:
        logger.error('Email not sent (%s): %s', message['Subject'], describe())
        _note('not configured')
        return False
    try:
        (_send_brevo if kind == 'brevo' else _send_smtp)(message)
    except Exception as e:
        # The type is enough to diagnose (a timeout usually means the host blocks outgoing SMTP); messages can
        # quote addresses
        logger.error('Email not sent (%s): %s via %s', message['Subject'], type(e).__name__, kind)
        _note(f'{type(e).__name__} via {kind}')
        return False
    _note()
    return True


def build(to, subject, template, attachments=(), reply_to=None, **context):
    """Render a template pair into an EmailMessage. `attachments`: (filename, bytes, mime type); `reply_to`: where
    a reply should go, when that isn't the sender."""
    message = EmailMessage()
    message['From'] = formataddr((sitesettings.get('business_name'), os.environ.get('SENDER_EMAIL', '')))
    message['To'] = to
    message['Subject'] = subject
    if reply_to:
        message['Reply-To'] = reply_to
    context.setdefault('subject', subject)
    context.setdefault('business_name', sitesettings.get('business_name'))
    context.setdefault('site_name', sitesettings.get('site_name'))
    message.set_content(render_template(f'emails/{template}.txt', **context))
    message.add_alternative(render_template(f'emails/{template}.html', **context), subtype='html')
    for filename, data, mime in attachments:
        maintype, subtype = mime.split('/')
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return message


def send(to, subject, template, attachments=(), reply_to=None, **context):
    """Render and send. Returns True if sent (inline) or queued (background)."""
    message = build(to, subject, template, attachments, reply_to, **context)
    if os.environ.get('MAIL_SYNC') == '1':
        return deliver(message)
    if not is_configured():
        return deliver(message)   # logs the configuration problem
    threading.Thread(target=deliver, args=(message,), daemon=True).start()
    return True
