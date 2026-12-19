"""
Transactional email: verification codes, password-reset codes, receipts, plan reminders.

Messages are rendered from templates/emails/<name>.html and .txt and sent one of two ways:
- SMTP (Gmail by default): SENDER_EMAIL and SENDER_PASSWORD (for Gmail, an app password). Port 587 uses STARTTLS;
  set SMTP_PORT=465 for SSL from the start (some hosts block 587 but not 465).
- Brevo's HTTPS API: set BREVO_API_KEY (and SENDER_EMAIL, a sender verified in Brevo). Use it when the host blocks
  outgoing SMTP altogether, a common reason why no email arrives. It takes precedence over SMTP when set.
Sending happens on a background thread so requests don't wait on the mail server; set MAIL_SYNC=1 to send inline
(useful in tests and scripts). status() reports the last success and failure for the admin panel.

Landing in spam is mostly decided by the sender address: mail from your own domain, with SPF, DKIM and DMARC records
for the service that sends it, reaches the inbox far more often than mail from a free address (gmail.com ...), and a
free address sent through Brevo fails its domain's DMARC check outright. deliverability() checks this (admin page,
Email tab). Every message also gets the Date and Message-ID headers that spam filters expect.
"""
import base64
import logging
import os
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

import requests
from flask import render_template

import sitesettings

logger = logging.getLogger(__name__)

SMTP_SERVER = os.environ.get('SMTP_SERVER', 'smtp.gmail.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', 587))
SMTP_TIMEOUT = 10
BREVO_URL = 'https://api.brevo.com/v3/smtp/email'
DNS_URL = 'https://cloudflare-dns.com/dns-query'      # DNS over HTTPS, for the admin's sender-domain check only
FREE_MAIL = {'gmail.com', 'googlemail.com', 'yahoo.com', 'yahoo.co.in', 'yahoo.co.uk', 'ymail.com', 'outlook.com',
             'hotmail.com', 'live.com', 'msn.com', 'icloud.com', 'me.com', 'aol.com', 'proton.me', 'protonmail.com',
             'zoho.com', 'zohomail.in', 'yandex.com', 'gmx.com', 'mail.com', 'rediffmail.com'}
# Messages people write themselves (support replies) are not marked as automatic
HUMAN_TEMPLATES = {'support_reply', 'support_new'}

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


def sender_domain():
    sender = os.environ.get('SENDER_EMAIL', '')
    return sender.rsplit('@', 1)[1].strip().lower() if '@' in sender else ''


def build(to, subject, template, attachments=(), reply_to=None, **context):
    """Render a template pair into an EmailMessage. `attachments`: (filename, bytes, mime type); `reply_to`: where
    a reply should go, when that isn't the sender."""
    message = EmailMessage()
    message['From'] = formataddr((sitesettings.get('business_name'), os.environ.get('SENDER_EMAIL', '')))
    message['To'] = to
    message['Subject'] = subject
    # Headers spam filters expect from a real mail program (SMTP servers don't always add them)
    message['Date'] = formatdate(usegmt=True)
    message['Message-ID'] = make_msgid(domain=sender_domain() or None)
    if template not in HUMAN_TEMPLATES:
        message['Auto-Submitted'] = 'auto-generated'      # RFC 3834: no out-of-office replies to codes and receipts
    if reply_to:
        message['Reply-To'] = reply_to
    context.setdefault('subject', subject)
    context.setdefault('business_name', sitesettings.get('business_name'))
    context.setdefault('site_name', sitesettings.get('site_name'))
    context.setdefault('business_address', sitesettings.get('business_address'))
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


# ==========================================
#   WILL IT LAND IN THE INBOX?
# ==========================================

def _txt(name):
    """TXT records at a DNS name (following CNAMEs), through DNS over HTTPS. None when the lookup itself failed."""
    try:
        response = requests.get(DNS_URL, params={'name': name, 'type': 'TXT'}, timeout=5,
                                headers={'accept': 'application/dns-json'})
        data = response.json()
    except Exception:
        return None
    if data.get('Status') not in (0, 3):          # 3: the name doesn't exist
        return None
    return [''.join(part for part in a.get('data', '').split('"') if part.strip())
            for a in data.get('Answer') or [] if a.get('type') == 16]


def _check(name, status, detail, fix=''):
    return {'name': name, 'status': status, 'detail': detail, 'fix': fix}


def deliverability():
    """Why mail may land in spam: the sender address and its domain's SPF, DKIM and DMARC records for the service
    that sends it. Each check: {name, status: ok | warn | bad | unknown, detail, fix}."""
    kind = provider()
    domain = sender_domain()
    out = {'provider': kind, 'domain': domain, 'checks': []}
    checks = out['checks']
    if kind is None or not domain:
        checks.append(_check('Sender', 'bad', 'Email is not set up.', 'Set SENDER_EMAIL and SENDER_PASSWORD or BREVO_API_KEY.'))
        return out
    gmail_smtp = kind == 'smtp' and SMTP_SERVER.lower().endswith('gmail.com')
    if domain in FREE_MAIL:
        if kind == 'brevo':
            checks.append(_check(
                'Sender address', 'bad',
                f'Mail "from" a {domain} address is sent by Brevo\'s servers, not {domain}\'s, so it fails {domain}\'s '
                'DMARC check: mailboxes put it in spam or refuse it.',
                'In Brevo, add and authenticate your own domain (Senders, Domains & Dedicated IPs → Domains: it gives the '
                'DNS records to add), then set SENDER_EMAIL to an address at that domain, such as no-reply@yourdomain, '
                'and restart.'))
        elif gmail_smtp and domain in ('gmail.com', 'googlemail.com'):
            checks.append(_check(
                'Sender address', 'warn',
                'Google sends and signs this mail itself, so it passes SPF, DKIM and DMARC. But sign-up codes from a '
                'personal Gmail address to many strangers often go to spam, and Gmail limits how many you can send a day.',
                'Best: send from an address at your own domain, either Google Workspace (same SMTP settings) or Brevo '
                'with your domain authenticated. Until then, ask people to mark the first email "Not spam".'))
        else:
            checks.append(_check(
                'Sender address', 'bad',
                f'A {domain} address sent through {SMTP_SERVER if kind == "smtp" else "Brevo"} fails {domain}\'s DMARC '
                'check, so it lands in spam or is refused.',
                'Send from an address at your own domain, through a service authenticated for it.'))
        return out
    # Your own domain: its DNS records decide
    spf = _txt(domain)
    if spf is None:
        checks.append(_check('SPF', 'unknown', 'The DNS lookup failed; try again later.'))
    else:
        record = next((r for r in spf if r.lower().startswith('v=spf1')), None)
        need = '_spf.google.com' if gmail_smtp else 'spf.brevo.com' if kind == 'brevo' else None
        brevo_old = record and kind == 'brevo' and 'sendinblue.com' in record.lower()
        if record is None:
            checks.append(_check('SPF', 'bad', f'{domain} has no SPF record, so receivers can\'t tell this server may send '
                                 'for it.', f'Add a TXT record at {domain}: v=spf1 include:{need or "<your mail service>"} ~all'))
        elif need and need not in record.lower() and not brevo_old:
            checks.append(_check('SPF', 'bad', f'The SPF record doesn\'t include {need}: {record}',
                                 f'Add include:{need} to it (one SPF record per domain).'))
        else:
            checks.append(_check('SPF', 'ok', record))
    selectors = ['google'] if gmail_smtp else ['brevo1', 'brevo2', 'mail'] if kind == 'brevo' else []
    if selectors:
        found = None
        failed = False
        for selector in selectors:
            records = _txt(f'{selector}._domainkey.{domain}')
            failed |= records is None
            if records and any('p=' in r for r in records):
                found = selector
                break
        if found:
            checks.append(_check('DKIM', 'ok', f'Signing key found ({found}._domainkey.{domain}).'))
        elif failed:
            checks.append(_check('DKIM', 'unknown', 'The DNS lookup failed; try again later.'))
        else:
            checks.append(_check('DKIM', 'bad', 'No DKIM key found, so messages aren\'t signed for your domain.',
                                 'Google Workspace: Admin console → Gmail → Authenticate email, then add the TXT record it '
                                 'shows and click Start authentication.' if gmail_smtp else
                                 'Brevo: Senders, Domains & Dedicated IPs → Domains → Authenticate, and add the DKIM '
                                 'records it shows.'))
    else:
        checks.append(_check('DKIM', 'unknown', f'Can\'t check: the DKIM name depends on {SMTP_SERVER}.',
                             'Your mail service\'s setup page shows the DKIM record to add.'))
    dmarc = _txt(f'_dmarc.{domain}')
    if dmarc is None:
        checks.append(_check('DMARC', 'unknown', 'The DNS lookup failed; try again later.'))
    else:
        record = next((r for r in dmarc if r.lower().startswith('v=dmarc1')), None)
        if record:
            checks.append(_check('DMARC', 'ok', record))
        else:
            checks.append(_check('DMARC', 'bad', 'No DMARC record. Gmail and Yahoo expect one, and mail without it is '
                                 'more often filtered.', f'Add a TXT record at _dmarc.{domain}: v=DMARC1; p=none; '
                                 f'rua=mailto:postmaster@{domain} (start with p=none, move to quarantine once all is ok).'))
    return out
