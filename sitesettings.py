"""
Site settings: what the admin can change on the admin page (Site tab) without editing .env or redeploying.

Each setting has a default, and many replace an environment variable that older installs set in .env. The value used
is the first of: the value saved on the admin page, the environment variable, the default. So an existing .env keeps
working, and "Reset" on the admin page goes back to it.

Not here, on purpose: passwords and keys (Razorpay, email, Google and GitHub sign-in, Turnstile, CRON_SECRET,
SECRET_KEY, DATABASE_URL) and the settings that could lock the admin out if mistyped (SITE_URL, ADMIN_EMAILS,
REQUIRE_EMAIL_VERIFICATION, TRUST_PROXY). They stay in the server's environment; the admin page only shows whether
they're set, never their values.

Also kept here:
  - uploaded images (logo, app icon and the sizes made from it, social share image), in the site_assets table so they
    survive redeploys and work the same on SQLite and PostgreSQL;
  - three lists the admin edits item by item (social links, footer links, announcements), as JSON in the settings table.
Values are cached in the worker and read again at most every 30 seconds, and at once after a change made here.
"""
import base64
import colorsys
import hashlib
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date

import db

logger = logging.getLogger(__name__)

PREFIX = 'site.'
LIST_PREFIX = 'site.list.'
ASSETS_VERSION_KEY = 'site.assets_version'
REFRESH_SECONDS = 30

GROUPS = [
    ('brand', 'Brand', 'The name, colours and images people see.'),
    ('contact', 'Contact and legal', 'Shown on the contact page, in the footer and in the legal pages.'),
    ('business', 'Business and invoices', 'Printed on invoices and receipts.'),
    ('content', 'Page text', 'Leave a field empty to use the built-in text.'),
    ('seo', 'Search engines and AI', 'Verification codes, and whether search engines and AI assistants may read the site.'),
    ('limits', 'Limits', 'Free words, referral bonuses, the API trial and the checkers. Changes apply at once.'),
    ('features', 'Features', 'Turn parts of the site on or off.'),
    ('ads', 'Ads (Google AdSense)', 'Ads for visitors, free accounts and students. Pro and the old paid plans never see '
                                    'ads; admins see test ads that never count.'),
]

SINGLE_LINE = re.compile(r'^[^\x00-\x1f\x7f]*$')
MULTI_LINE = re.compile(r'^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]*$')
EMAIL = re.compile(r'^[^@\s<>"]{1,64}@[^@\s<>"]+\.[^@\s<>"]{2,}$')
PHONE = re.compile(r'^\+?[0-9 ()-]{6,24}$')
COLOR = re.compile(r'^#[0-9A-Fa-f]{6}$')
HTTP_URL = re.compile(r'^https?://[^\s<>"\'`]+$')
LINK = re.compile(r'^(https?://[^\s<>"\'`]+|/[^\s<>"\'`]*|mailto:[^\s<>"\'`]+)$')
TOKEN = re.compile(r'^[A-Za-z0-9_.:=-]*$')
DAY = re.compile(r'^\d{4}-\d{2}-\d{2}$')


class Setting:
    __slots__ = ('key', 'label', 'group', 'kind', 'default', 'env', 'help', 'max_len', 'choices', 'minimum', 'maximum',
                 'pattern', 'pattern_error', 'placeholder')

    def __init__(self, key, label, group, kind='text', default='', env=None, help='', max_len=200, choices=None,
                 minimum=0, maximum=None, pattern=None, pattern_error=None, placeholder=''):
        self.key, self.label, self.group, self.kind, self.default, self.env = key, label, group, kind, default, env
        self.help, self.max_len, self.choices, self.minimum, self.maximum = help, max_len, choices, minimum, maximum
        self.pattern, self.pattern_error, self.placeholder = pattern, pattern_error, placeholder

    def default_value(self):
        return self.default() if callable(self.default) else self.default


def _checker_limits():
    """The checkers' limits: (key, label, env, default)."""
    rows = []
    for kind, name, levels in [
        ('detect', 'AI detector', [('words', 'guest', 'DETECTOR_WORDS_GUEST', 500), ('words', 'free', 'DETECTOR_WORDS_FREE', 2000),
                                   ('words', 'pro', 'DETECTOR_WORDS_PRO', 10000), ('daily', 'guest', 'DETECTOR_DAILY_GUEST', 10),
                                   ('daily', 'free', 'DETECTOR_DAILY_FREE', 20), ('daily', 'pro', 'DETECTOR_DAILY_PRO', 200)]),
        ('grammar', 'Grammar checker', [('words', 'guest', 'GRAMMAR_WORDS_GUEST', 1000), ('words', 'free', 'GRAMMAR_WORDS_FREE', 5000),
                                        ('words', 'pro', 'GRAMMAR_WORDS_PRO', 20000)]),
        ('plagiarism', 'Plagiarism checker', [('words', 'free', 'PLAGIARISM_WORDS_FREE', 1500), ('words', 'pro', 'PLAGIARISM_WORDS_PRO', 5000),
                                              ('daily', 'free', 'PLAGIARISM_DAILY_FREE', 3), ('daily', 'pro', 'PLAGIARISM_DAILY_PRO', 30)]),
    ]:
        for what, level, env, default in levels:
            who = {'guest': 'not signed in', 'free': 'free accounts',
                   'pro': 'students' if what == 'daily' else 'Pro, students and API'}[level]
            label = f"{name}: {'words per check' if what == 'words' else 'checks a day'}, {who}"
            rows.append((f'{kind}_{level}_{what}', label, env, default))
    return rows


TOOLS = [
    # id (the page's active_page), name, short name for the phone bar, icon, path, one-line description
    {'id': 'ai-detector', 'name': 'AI detector', 'short': 'Detector', 'icon': 'bot', 'href': '/ai-detector',
     'desc': 'How likely a text is to be AI-written'},
    {'id': 'grammar', 'name': 'Grammar checker', 'short': 'Grammar', 'icon': 'spell-check', 'href': '/grammar-checker',
     'desc': 'Spelling, grammar and punctuation, with fixes'},
    {'id': 'plagiarism', 'name': 'Plagiarism checker', 'short': 'Plagiarism', 'icon': 'file-search', 'href': '/plagiarism-checker',
     'desc': 'Compare with your sources and 3M+ papers'},
    {'id': 'ai-phrases', 'name': 'AI phrase checker', 'short': 'Phrases', 'icon': 'highlighter', 'href': '/ai-phrase-checker',
     'desc': 'Highlights phrases that sound machine-written'},
    {'id': 'word-counter', 'name': 'Word counter', 'short': 'Counter', 'icon': 'type', 'href': '/word-counter',
     'desc': 'Words, characters, reading and speaking time'},
]
TOOL_IDS = [t['id'] for t in TOOLS]


def _settings():
    S = Setting
    items = [
        # Brand
        S('site_name', 'Site name', 'brand', max_len=40, default='AI Humanizer', env='SITE_NAME',
          help='In page titles, the top bar, emails, the installed app and PDFs.'),
        S('short_name', 'Short name', 'brand', max_len=20, default='Humanizer',
          help='Under the icon of the installed app on phones.'),
        S('brand_tag', 'Pro badge after the name', 'brand', max_len=8, default='PRO',
          help='Shown only to signed-in accounts with Pro, with a soft glow. Leave empty for no badge.'),
        S('tagline', 'Tagline', 'brand', max_len=120, default='Make AI drafts sound like you wrote them',
          help='Describes the social share image and the installed app.'),
        S('meta_description', 'Default page description', 'brand', kind='textarea', max_len=300,
          default='Rewrite AI-generated drafts in a natural, human voice. Choose a tone, review every highlighted change, '
                  'and use the developer API.',
          help='For search results, on pages without their own description.'),
        S('accent_color', 'Accent colour', 'brand', kind='color', default='#F0542C',
          help='Buttons, links and highlights. Hover and light shades are worked out from it.'),
        S('theme_color', 'Browser bar colour', 'brand', kind='color', default='#FAF9F6',
          help='The browser bar on phones and the installed app; also behind app icons with transparent corners.'),
        # Contact and legal
        S('contact_email', 'Contact email', 'contact', kind='email', env='CONTACT_EMAIL', max_len=120),
        S('contact_phone', 'Phone', 'contact', kind='phone', env='CONTACT_PHONE', max_len=24),
        S('business_address', 'Address', 'contact', kind='textarea', env='BUSINESS_ADDRESS', max_len=300,
          help='Shown on the contact page and invoices; empty shows "Operating online".'),
        S('reply_time', 'Reply time', 'contact', max_len=80, default='usually within a working day',
          help='Completes "We reply by email, …" on the contact page.'),
        S('grievance_officer', 'Grievance officer', 'contact', env='GRIEVANCE_OFFICER', max_len=80,
          help='Named on the contact page and the privacy policy (Indian IT rules).'),
        S('jurisdiction_city', 'Courts of', 'contact', env='JURISDICTION_CITY', max_len=60,
          help='The city whose courts the terms name, e.g. Kolkata.'),
        # Business and invoices
        S('business_name', 'Legal business name', 'business', env='BUSINESS_NAME', max_len=120,
          default=lambda: get('site_name'), help='In the footer, the legal pages and on invoices. Empty uses the site name.'),
        S('business_gstin', 'GSTIN', 'business', env='BUSINESS_GSTIN', max_len=15, pattern=re.compile(r'^([0-9]{2}[A-Z0-9]{13})?$'),
          pattern_error='A GSTIN has 15 characters: 2 digits, then letters and digits.',
          help='Leave empty if you are not registered for GST; invoices then show no tax.'),
        S('invoice_prefix', 'Invoice number prefix', 'business', env='INVOICE_PREFIX', default='INV', max_len=5,
          pattern=re.compile(r'^[A-Z0-9]{1,5}$'), pattern_error='Use 1 to 5 capital letters or digits.'),
        S('gst_sac_code', 'SAC code', 'business', env='GST_SAC_CODE', default='998314', max_len=8,
          pattern=re.compile(r'^[0-9]{4,8}$'), pattern_error='Use 4 to 8 digits.'),
        S('gst_lut_arn', 'LUT ARN (exports without IGST)', 'business', env='GST_LUT_ARN', max_len=40,
          pattern=re.compile(r'^[A-Za-z0-9/-]*$'), pattern_error='Letters, digits, / and - only.'),
        # Page text
        S('landing_headline', 'Home page headline', 'content', max_len=120, placeholder='Make AI drafts sound like you wrote them.'),
        S('landing_subheadline', 'Home page text under the headline', 'content', kind='textarea', max_len=300),
        S('pricing_intro', 'Pricing page introduction', 'content', kind='textarea', max_len=300),
        S('footer_note', 'Footer note', 'content', max_len=160, help='A short line in the footer, e.g. a registration number.'),
        # Search engines
        S('google_site_verification', 'Google Search Console code', 'seo', max_len=100, pattern=TOKEN,
          pattern_error='Paste only the content="…" value.', help='The content value of the google-site-verification tag.'),
        S('bing_site_verification', 'Bing Webmaster code', 'seo', max_len=100, pattern=TOKEN,
          pattern_error='Paste only the content="…" value.', help='The content value of the msvalidate.01 tag.'),
        S('allow_indexing', 'Let search engines list the site', 'seo', kind='bool', default=True,
          help='Off adds "noindex" to every page and blocks everything in robots.txt.'),
        S('allow_ai_crawlers', 'Let AI assistants read the site', 'seo', kind='bool', default=True,
          help='ChatGPT, Claude, Perplexity, Gemini and other AI assistants and AI search can read the public pages '
               '(robots.txt and /llms.txt), so they can recommend and quote the site. Off turns their crawlers away.'),
        # Limits
        S('free_daily_words', 'Free AI Humanizer words a day', 'limits', kind='number', env='FREE_DAILY_WORDS', default=5000,
          maximum=10_000_000, help='0 means no limit.'),
        S('referrer_bonus_words', 'Bonus words for inviting a friend', 'limits', kind='number', env='REFERRER_BONUS_WORDS',
          default=5000, maximum=10_000_000),
        S('referred_bonus_words', 'Bonus words for the invited friend', 'limits', kind='number', env='REFERRED_BONUS_WORDS',
          default=2000, maximum=10_000_000),
        S('referral_words_limit', 'Rewarded friends per account', 'limits', kind='number', env='REFERRAL_WORDS_LIMIT',
          default=50, maximum=100_000),
        S('api_trial_requests', 'Free API requests for new accounts', 'limits', kind='number', env='API_TRIAL_REQUESTS',
          default=50, maximum=100_000),
    ]
    for key, label, env, default in _checker_limits():
        items.append(S(key, label, 'limits', kind='number', env=env, default=default, maximum=1_000_000,
                       help='0 turns the checker off for this group.' if key.endswith('_words') else '0 means no daily limit.'))
    items += [
        # Features
        S('signups_open', 'New sign-ups', 'features', kind='bool', default=True,
          help='Off: nobody can create an account (with a password or Google/GitHub); existing accounts still sign in.'),
        S('oauth_buttons', 'Google and GitHub sign-in buttons', 'features', kind='bool', default=True,
          help='Off hides them on the sign-in and sign-up pages (they also need their keys on the server).'),
        S('student_plan', 'Free student plan', 'features', kind='bool', default=True,
          help='Off: no new student verifications; current student plans run until they end.'),
        S('invites', 'Invite friends (referrals)', 'features', kind='bool', default=True),
        S('contact_form', 'Contact form for visitors', 'features', kind='bool', default=True,
          help='Signed-in users can always write to support.'),
    ]
    for tool in TOOLS:
        items.append(S(f"tool_{tool['id'].replace('-', '_')}", tool['name'], 'features', kind='bool', default=True,
                       help='Off: removed from the menus and the sitemap; its page and API answer "unavailable".'))
    slot = re.compile(r'^(\d{6,20})?$')
    items += [
        # Ads (ads.py)
        S('ads_enabled', 'Show ads', 'ads', kind='bool', default=False,
          help='Turn on once AdSense has approved the site. Needs the publisher ID below.'),
        S('adsense_client', 'AdSense publisher ID', 'ads', env='ADSENSE_CLIENT', max_len=23, placeholder='ca-pub-0000000000000000',
          pattern=re.compile(r'^(ca-pub-\d{16})?$'), pattern_error='It looks like ca-pub- followed by 16 digits.',
          help='From AdSense (Account -> Account information). Adds the verification tag to every page and makes /ads.txt.'),
        S('ads_slot_in_page', 'Ad unit: in page', 'ads', max_len=20, pattern=slot, pattern_error='Use the digits of data-ad-slot.',
          help='The data-ad-slot number of a responsive display ad unit. Empty: only Auto ads.'),
        S('ads_slot_end', 'Ad unit: end of page', 'ads', max_len=20, pattern=slot, pattern_error='Use the digits of data-ad-slot.',
          help='For the spots near the end of a page (before the questions). Empty uses the in-page unit.'),
        S('ads_home', 'Home page (2 spots)', 'ads', kind='bool', default=True),
        S('ads_humanizer', 'AI Humanizer (1 spot, below the editor)', 'ads', kind='bool', default=True),
        S('ads_tools', 'Tool pages (2 spots: below the tool, before the questions)', 'ads', kind='bool', default=True),
        S('ads_docs', 'API docs (2 spots)', 'ads', kind='bool', default=True),
        S('ads_dashboard', 'Dashboard (1 spot, at the bottom)', 'ads', kind='bool', default=True),
        S('ads_students', 'Show ads to students', 'ads', kind='bool', default=True,
          help='Off: the free student plan has no ads either.'),
        S('ads_txt_extra', 'More ads.txt lines', 'ads', kind='textarea', max_len=2000,
          help='Only if another ad network asks for its own line. Google\'s line is added for you.'),
    ]
    return items


REGISTRY = {s.key: s for s in _settings()}

NETWORKS = {'x': 'X', 'linkedin': 'LinkedIn', 'github': 'GitHub', 'instagram': 'Instagram', 'youtube': 'YouTube',
            'facebook': 'Facebook', 'discord': 'Discord', 'telegram': 'Telegram', 'whatsapp': 'WhatsApp', 'other': 'Other'}
STYLES = {'info': 'Information', 'warning': 'Warning', 'success': 'Good news'}
LISTS = {
    'social': {'label': 'Social links', 'max': 12, 'fields': {
        'network': {'kind': 'choice', 'choices': NETWORKS, 'required': True},
        'url': {'kind': 'http_url', 'required': True, 'max_len': 300},
        'label': {'kind': 'text', 'max_len': 40}}},
    'footer': {'label': 'Footer links', 'max': 12, 'fields': {
        'label': {'kind': 'text', 'required': True, 'max_len': 40},
        'url': {'kind': 'link', 'required': True, 'max_len': 300},
        'new_tab': {'kind': 'bool'}}},
    'announcements': {'label': 'Announcements', 'max': 20, 'fields': {
        'message': {'kind': 'text', 'required': True, 'max_len': 240},
        'link_url': {'kind': 'link', 'max_len': 300},
        'link_label': {'kind': 'text', 'max_len': 40},
        'style': {'kind': 'choice', 'choices': STYLES, 'required': True},
        'starts_on': {'kind': 'date'},
        'ends_on': {'kind': 'date'},
        'enabled': {'kind': 'bool'}}},
}

# Images: the upload rules, and the files made from each upload: (stored name, size, kind)
ASSETS = {
    'logo': {'label': 'Logo mark', 'min': 64, 'help': 'Shown next to the site name. A square image of at least 64 px; '
                                                     'transparent corners look best.'},
    'icon': {'label': 'App icon', 'min': 256, 'help': 'A square image of at least 512 × 512 px. It makes the favicon, the '
                                                     'home-screen icon and the installed app\'s icons.'},
    'og-image': {'label': 'Social share image', 'min_w': 600, 'min_h': 315,
                 'help': 'Shown when a link to the site is shared. 1200 × 630 px is ideal; other sizes are cropped to fit.'},
}
ICON_SIZES = [('favicon-48', 48, 'plain'), ('apple-touch-icon', 180, 'filled'), ('icon-192', 192, 'plain'),
              ('icon-512', 512, 'plain'), ('icon-maskable-192', 192, 'maskable'), ('icon-maskable-512', 512, 'maskable')]
UPLOAD_MAX_BYTES = 2 * 1024 * 1024
UPLOAD_MAX_SIDE = 6000
UPLOAD_FORMATS = {'PNG', 'JPEG', 'WEBP'}

_cache = {'at': float('-inf'), 'values': {}}
_assets = {'version': None, 'files': {}}
_lock = threading.Lock()


class SettingsError(ValueError):
    """A value that can't be saved; the message is safe to show to the admin."""


def init_tables(conn):
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS site_assets
                    (name TEXT PRIMARY KEY,
                     mime TEXT NOT NULL,
                     data TEXT NOT NULL,
                     width INTEGER,
                     height INTEGER,
                     updated_at TIMESTAMP)'''))

# ==========================================
#   READING
# ==========================================

def _values():
    """Everything saved on the admin page ({settings key: raw text}), from the cache."""
    if time.monotonic() - _cache['at'] > REFRESH_SECONDS:
        with _lock:
            if time.monotonic() - _cache['at'] > REFRESH_SECONDS:
                try:
                    conn = db.connect()
                    try:
                        rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'site.%'").fetchall()
                    finally:
                        conn.close()
                    _cache.update(values={r['key']: r['value'] for r in rows}, at=time.monotonic())
                except Exception as e:      # before the tables exist (first start), or the database is down
                    logger.warning('Site settings unavailable: %s', type(e).__name__)
                    _cache['at'] = time.monotonic() - REFRESH_SECONDS + 2
    return _cache['values']


def invalidate():
    _cache['at'] = float('-inf')


def source(key):
    """Where the value comes from: 'admin', 'env' or 'default'."""
    spec = REGISTRY[key]
    if PREFIX + key in _values():
        return 'admin'
    if spec.env and os.environ.get(spec.env, '').strip() != '':
        return 'env'
    return 'default'


def get(key):
    spec = REGISTRY[key]
    raw = _values().get(PREFIX + key)
    if raw is not None:
        try:
            return validate(key, raw)
        except SettingsError:
            logger.warning('Saved site setting %s is not valid; ignoring it', key)
    if spec.env:
        raw = os.environ.get(spec.env, '').strip()
        if raw != '':
            value = _env_value(spec, raw)
            if value is not None:
                return value
    return spec.default_value()


_env_warned = set()


def _env_value(spec, raw):
    """An environment value, read as leniently as before these settings moved to the admin page: text as given (on
    one line), numbers that parse even outside the admin page's range, the invoice prefix cut to letters and digits.
    None (with one warning, naming the variable but not its value) for one that can't be used."""
    try:
        return validate(spec.key, raw)
    except SettingsError:
        pass
    value = None
    if spec.kind == 'number':
        try:
            value = max(int(raw.replace(',', '').replace('_', '')), spec.minimum or 0)
        except ValueError:
            pass
    elif spec.key == 'invoice_prefix':
        value = re.sub(r'[^A-Z0-9]', '', raw.upper())[:5] or None
    elif spec.kind in ('text', 'textarea', 'email', 'phone') and len(raw) <= 1000 and \
            (MULTI_LINE if spec.kind == 'textarea' else SINGLE_LINE).match(raw):
        value = raw.upper() if spec.key == 'business_gstin' else raw
    if value is None and spec.env not in _env_warned:
        _env_warned.add(spec.env)
        logger.warning('%s is not a valid value; using the default', spec.env)
    return value


def flag(key):
    return bool(get(key))


def tool_enabled(tool_id):
    return flag(f"tool_{tool_id.replace('-', '_')}")


def tools():
    """The tools that are switched on, in menu order."""
    return [t for t in TOOLS if tool_enabled(t['id'])]


def tool_off(tool_id):
    """None while the tool is switched on; otherwise the answer for its page (404) or its API (503 tool_disabled)."""
    if tool_enabled(tool_id):
        return None
    from flask import jsonify, render_template, request
    name = next(t['name'] for t in TOOLS if t['id'] == tool_id)
    message = f"The {name if name.startswith('AI') else name[0].lower() + name[1:]} is switched off on this site."
    if request.path.startswith('/api/'):
        response = jsonify({'error': message, 'code': 'tool_disabled'})
        response.status_code = 503
        return response
    return render_template('error.html', code=404, message=message), 404


class View:
    """Settings for templates: {{ site.contact_email }}, {{ site.social }}, {{ site.asset_url('logo') }}."""

    def __getattr__(self, key):
        if key in REGISTRY:
            return get(key)
        raise AttributeError(key)

    social = property(lambda self: [dict(item, name=item.get('label') or NETWORKS.get(item['network'], 'Link'))
                                    for item in list_items('social')])
    footer_links = property(lambda self: list_items('footer'))
    x_handle = property(lambda self: x_handle())
    announcement = property(lambda self: active_announcement())
    accent_css = property(lambda self: accent_css())

    @staticmethod
    def asset_url(name):
        return asset_url(name)


view = View()


def x_handle():
    """The @handle of the X (Twitter) link in the social links, for the twitter:site tag, or ''."""
    for item in list_items('social'):
        if item.get('network') != 'x':
            continue
        m = re.match(r'https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/@?([A-Za-z0-9_]{1,15})/?(?:[?#].*)?$', item.get('url') or '')
        if m and m.group(1).lower() not in ('home', 'intent', 'share', 'i', 'search', 'explore'):
            return m.group(1)
    return ''

# ==========================================
#   VALIDATION AND SAVING
# ==========================================

def validate(key, raw):
    """`raw` (text from a form, JSON or the environment) as the setting's value, or SettingsError."""
    spec = REGISTRY[key]
    if spec.kind == 'bool':
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ('1', 'true', 'on', 'yes'):
            return True
        if text in ('0', 'false', 'off', 'no', ''):
            return False
        raise SettingsError(f'{spec.label}: choose on or off.')
    if spec.kind == 'number':
        try:
            value = int(str(raw).strip().replace(',', '').replace('_', ''))
        except ValueError:
            raise SettingsError(f'{spec.label}: enter a whole number.')
        if value < spec.minimum or (spec.maximum is not None and value > spec.maximum):
            raise SettingsError(f'{spec.label}: enter a number from {spec.minimum:,} to {spec.maximum:,}.')
        return value
    text = str(raw if raw is not None else '').strip()
    if len(text) > spec.max_len:
        raise SettingsError(f'{spec.label}: at most {spec.max_len} characters.')
    if not (MULTI_LINE if spec.kind == 'textarea' else SINGLE_LINE).match(text):
        raise SettingsError(f'{spec.label}: remove the line breaks or control characters.')
    if spec.kind == 'textarea':
        text = text.replace('\r\n', '\n')
    if not text:
        if key == 'site_name':
            raise SettingsError('The site needs a name.')
        return text
    if spec.kind == 'email' and not EMAIL.match(text):
        raise SettingsError(f'{spec.label}: enter an email address like help@example.com.')
    if spec.kind == 'phone' and not PHONE.match(text):
        raise SettingsError(f'{spec.label}: digits, spaces, brackets, dashes and a leading + only.')
    if spec.kind == 'color':
        if not COLOR.match(text):
            raise SettingsError(f'{spec.label}: use a colour like #F0542C.')
        text = text.upper()
    if spec.kind == 'choice' and text not in (spec.choices or {}):
        raise SettingsError(f'{spec.label}: choose one of the options.')
    if spec.pattern is not None:
        candidate = text.upper() if key in ('business_gstin', 'invoice_prefix') else text
        if not spec.pattern.match(candidate):
            raise SettingsError(f'{spec.label}: {spec.pattern_error or "not a valid value."}')
        text = candidate
    return text


def _store(value):
    if isinstance(value, bool):
        return '1' if value else '0'
    return str(value)


def save(conn, changes):
    """Validate and save {key: value}; all or nothing. Returns {key: (old, new)} for the ones that changed.
    The caller commits (then call invalidate())."""
    errors, clean = {}, {}
    for key, raw in changes.items():
        if key not in REGISTRY:
            errors[key] = 'Unknown setting.'
            continue
        try:
            clean[key] = validate(key, raw)
        except SettingsError as e:
            errors[key] = str(e)
    if errors:
        raise SettingsErrors(errors)
    changed = {}
    for key, value in clean.items():
        old = get(key)
        db.set_setting(conn, PREFIX + key, _store(value))
        if old != value or source(key) != 'admin':
            changed[key] = (old, value)
    return changed


class SettingsErrors(SettingsError):
    def __init__(self, errors):
        super().__init__('; '.join(errors.values()))
        self.errors = errors


def reset(conn, key):
    """Forget the admin page's value, back to the environment or the default; the caller commits."""
    if key not in REGISTRY:
        raise SettingsError('Unknown setting.')
    db.set_setting(conn, PREFIX + key, None)


def describe():
    """Every setting for the admin page: value, where it comes from, default, and its rules."""
    groups = []
    for group_id, title, desc in GROUPS:
        fields = []
        for spec in REGISTRY.values():
            if spec.group != group_id:
                continue
            fields.append({'key': spec.key, 'label': spec.label, 'kind': spec.kind, 'help': spec.help,
                           'value': get(spec.key), 'source': source(spec.key), 'default': spec.default_value(),
                           'env': spec.env, 'max_len': spec.max_len, 'minimum': spec.minimum, 'maximum': spec.maximum,
                           'placeholder': spec.placeholder, 'choices': spec.choices})
        groups.append({'id': group_id, 'title': title, 'desc': desc, 'fields': fields})
    return groups

# ==========================================
#   LISTS: SOCIAL LINKS, FOOTER LINKS, ANNOUNCEMENTS
# ==========================================

def list_items(name):
    raw = _values().get(LIST_PREFIX + name)
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    return [i for i in items if isinstance(i, dict) and i.get('id')] if isinstance(items, list) else []


def _clean_item(name, data):
    spec = LISTS[name]
    item, errors = {}, {}
    for field, rule in spec['fields'].items():
        value = data.get(field)
        kind = rule['kind']
        if kind == 'bool':
            item[field] = value in (True, 1, '1', 'true', 'on', 'yes')
            continue
        text = str(value if value is not None else '').strip()
        if not text:
            if rule.get('required'):
                errors[field] = 'Required.'
            item[field] = ''
            continue
        if len(text) > rule.get('max_len', 200) or not SINGLE_LINE.match(text):
            errors[field] = f"At most {rule.get('max_len', 200)} characters, on one line."
        elif kind == 'choice' and text not in rule['choices']:
            errors[field] = 'Choose one of the options.'
        elif kind == 'http_url' and not HTTP_URL.match(text):
            errors[field] = 'Use a full address starting with https://.'
        elif kind == 'link' and not LINK.match(text):
            errors[field] = 'Use a full address (https://…) or a path on this site (/pricing).'
        elif kind == 'date' and not _is_day(text):
            errors[field] = 'Use a date like 2027-01-31.'
        item[field] = text
    if name == 'announcements' and not errors and item['starts_on'] and item['ends_on'] and item['ends_on'] < item['starts_on']:
        errors['ends_on'] = 'The end date is before the start date.'
    if name == 'announcements' and not errors and item['link_label'] and not item['link_url']:
        errors['link_url'] = 'Add the address the link opens.'
    return item, errors


def _is_day(text):
    if not DAY.match(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _write_list(conn, name, items):
    db.set_setting(conn, LIST_PREFIX + name, json.dumps(items, ensure_ascii=False) if items else None)


def save_item(conn, name, item_id, data):
    """Add (item_id None) or change an item; returns the saved item. The caller commits and invalidates."""
    if name not in LISTS:
        raise SettingsError('Unknown list.')
    item, errors = _clean_item(name, data if isinstance(data, dict) else {})
    if errors:
        raise SettingsErrors(errors)
    items = list_items(name)
    if item_id is None:
        if len(items) >= LISTS[name]['max']:
            raise SettingsError(f"Up to {LISTS[name]['max']} {LISTS[name]['label'].lower()}.")
        item['id'] = secrets.token_hex(4)
        # newest first: a new announcement is the one shown
        items = [item] + items if name == 'announcements' else items + [item]
    else:
        for i, existing in enumerate(items):
            if existing['id'] == item_id:
                item['id'] = item_id
                items[i] = item
                break
        else:
            raise LookupError('Not found.')
    _write_list(conn, name, items)
    return item


def delete_item(conn, name, item_id):
    if name not in LISTS:
        raise SettingsError('Unknown list.')
    items = list_items(name)
    kept = [i for i in items if i['id'] != item_id]
    if len(kept) == len(items):
        raise LookupError('Not found.')
    _write_list(conn, name, kept)


def reorder(conn, name, ids):
    if name not in LISTS:
        raise SettingsError('Unknown list.')
    items = {i['id']: i for i in list_items(name)}
    if not isinstance(ids, list) or sorted(map(str, ids)) != sorted(items):
        raise SettingsError('Send every item once, in the new order.')
    _write_list(conn, name, [items[i] for i in ids])


def active_announcement(today=None):
    """The announcement to show now: the first switched-on one whose dates include today."""
    today = (today or db.utcnow().date()).isoformat()
    for item in list_items('announcements'):
        if item.get('enabled') and (not item.get('starts_on') or item['starts_on'] <= today) \
                and (not item.get('ends_on') or item['ends_on'] >= today):
            return dict(item, key=hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()[:10])
    return None

# ==========================================
#   COLOURS
# ==========================================

def _shade(hex_color, lightness_factor=1.0, mix_white=0.0):
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    if lightness_factor != 1.0:
        h, l, s = colorsys.rgb_to_hls(r, g, b)
        r, g, b = colorsys.hls_to_rgb(h, max(0.0, min(1.0, l * lightness_factor)), s)
    if mix_white:
        r, g, b = (c + (1 - c) * mix_white for c in (r, g, b))
    return '#{:02X}{:02X}{:02X}'.format(*(round(c * 255) for c in (r, g, b)))


def accent_css():
    """CSS overriding the accent colours, or '' for the built-in one."""
    accent = get('accent_color')
    if accent.upper() == REGISTRY['accent_color'].default:
        return ''
    return (f':root{{--accent:{accent};--accent-hover:{_shade(accent, 0.9)};--accent-ink:{_shade(accent, 0.76)};'
            f'--accent-soft:{_shade(accent, mix_white=0.89)};--change-new:{_shade(accent, 0.76)}}}')

# ==========================================
#   IMAGES
# ==========================================

def _load_assets():
    version = _values().get(ASSETS_VERSION_KEY, '')
    if _assets['version'] == version:
        return _assets['files']
    try:
        conn = db.connect()
        try:
            rows = conn.execute('SELECT name, mime, data, width, height FROM site_assets').fetchall()
        finally:
            conn.close()
    except Exception as e:
        logger.warning('Site images unavailable: %s', type(e).__name__)
        return _assets['files']
    files = {}
    for r in rows:
        data = base64.b64decode(r['data'])
        files[r['name']] = {'mime': r['mime'], 'data': data, 'width': r['width'], 'height': r['height'],
                            'hash': hashlib.sha256(data).hexdigest()[:10]}
    _assets.update(version=version, files=files)
    return files


EXTENSIONS = {'image/png': 'png', 'image/x-icon': 'ico'}


def asset(name):
    """An uploaded image {mime, data, width, height, hash}, or None."""
    return _load_assets().get(name)


def asset_url(name):
    """Where an uploaded image is served (with a version, so it can be cached for a year), or None."""
    file = asset(name)
    if file is None:
        return None
    return f"/site-assets/{name}.{EXTENSIONS.get(file['mime'], 'png')}?v={file['hash']}"


def _open_image(data, rule):
    from PIL import Image, UnidentifiedImageError
    if not data:
        raise SettingsError('Choose an image file.')
    if len(data) > UPLOAD_MAX_BYTES:
        raise SettingsError('Images are limited to 2 MB.')
    if data.lstrip()[:5].lower() in (b'<?xml', b'<svg ') or b'<svg' in data[:512].lower():
        raise SettingsError('SVG files can carry scripts, so they are not accepted. Upload a PNG, JPEG or WebP image.')
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in UPLOAD_FORMATS:
            raise SettingsError('Upload a PNG, JPEG or WebP image.')
        width, height = image.size
        if max(width, height) > UPLOAD_MAX_SIDE:
            raise SettingsError(f'That image is too large ({width} × {height} px); keep it under {UPLOAD_MAX_SIDE} px a side.')
        image.load()
    except SettingsError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise SettingsError("That file isn't an image we can read. Upload a PNG, JPEG or WebP image.")
    if 'min' in rule and min(width, height) < rule['min']:
        raise SettingsError(f"Use an image of at least {rule['min']} × {rule['min']} px (this one is {width} × {height}).")
    if 'min_w' in rule and (width < rule['min_w'] or height < rule['min_h']):
        raise SettingsError(f"Use an image of at least {rule['min_w']} × {rule['min_h']} px (this one is {width} × {height}).")
    return image.convert('RGBA')


def _png(image):
    buffer = io.BytesIO()
    image.save(buffer, format='PNG', optimize=True)
    return buffer.getvalue()


def _square(image):
    width, height = image.size
    side = min(width, height)
    left, top = (width - side) // 2, (height - side) // 2
    return image.crop((left, top, left + side, top + side))


def _cover(image, width, height):
    """Crop to the width:height shape around the centre, then resize."""
    from PIL import Image
    w, h = image.size
    if w * height > h * width:
        new_w = h * width // height
        image = image.crop(((w - new_w) // 2, 0, (w - new_w) // 2 + new_w, h))
    else:
        new_h = w * height // width
        image = image.crop((0, (h - new_h) // 2, w, (h - new_h) // 2 + new_h))
    return image.resize((width, height), Image.LANCZOS)


def _icon_files(source):
    """The favicon, Apple touch icon and app icons made from one square image."""
    from PIL import Image
    background = tuple(int(get('theme_color')[i:i + 2], 16) for i in (1, 3, 5)) + (255,)
    files = {}
    for name, size, kind in ICON_SIZES:
        if kind == 'plain':
            image = source.resize((size, size), Image.LANCZOS)
        else:
            # maskable icons are cropped to a circle by some phones: keep the image inside the middle 76%
            inner = size if kind == 'filled' else round(size * 0.76)
            image = Image.new('RGBA', (size, size), background)
            icon = source.resize((inner, inner), Image.LANCZOS)
            image.alpha_composite(icon, ((size - inner) // 2, (size - inner) // 2))
            image = image.convert('RGB').convert('RGBA')
        files[name] = ('image/png', _png(image), size, size)
    buffer = io.BytesIO()
    source.resize((48, 48), Image.LANCZOS).save(buffer, format='ICO', sizes=[(16, 16), (32, 32), (48, 48)])
    files['favicon-ico'] = ('image/x-icon', buffer.getvalue(), 48, 48)
    return files


def process_upload(name, data):
    """{stored name: (mime, bytes, width, height)} for an uploaded image, re-encoded as PNG (which also drops any
    metadata such as location), or SettingsError."""
    from PIL import Image
    if name not in ASSETS:
        raise SettingsError('Unknown image.')
    image = _open_image(data, ASSETS[name])
    if name == 'logo':
        image = _square(image) if abs(image.size[0] - image.size[1]) <= max(image.size) * 0.1 else image
        image.thumbnail((256, 256), Image.LANCZOS)
        return {'logo': ('image/png', _png(image), image.size[0], image.size[1])}
    if name == 'og-image':
        image = _cover(image, 1200, 630).convert('RGB').convert('RGBA')
        return {'og-image': ('image/png', _png(image), 1200, 630)}
    source = _square(image).resize((512, 512), Image.LANCZOS)
    files = {'icon': ('image/png', _png(source), 512, 512)}
    files.update(_icon_files(source))
    return files


DERIVED = {'icon': [n for n, _, _ in ICON_SIZES] + ['favicon-ico']}


def save_asset(conn, name, data, now):
    """Process and store an upload (and the files made from it); the caller commits, then invalidate()."""
    files = process_upload(name, data)
    for stored, (mime, payload, width, height) in files.items():
        conn.execute('''INSERT INTO site_assets (name, mime, data, width, height, updated_at) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT (name) DO UPDATE SET mime = excluded.mime, data = excluded.data, width = excluded.width,
                                                         height = excluded.height, updated_at = excluded.updated_at''',
                     (stored, mime, base64.b64encode(payload).decode(), width, height, now))
    db.set_setting(conn, ASSETS_VERSION_KEY, secrets.token_hex(6))
    return files


def delete_asset(conn, name):
    if name not in ASSETS:
        raise SettingsError('Unknown image.')
    for stored in [name] + DERIVED.get(name, []):
        conn.execute('DELETE FROM site_assets WHERE name = ?', (stored,))
    db.set_setting(conn, ASSETS_VERSION_KEY, secrets.token_hex(6))


def regenerate_icons(conn, now):
    """Make the icon sizes again from the stored app icon (after the browser bar colour changes)."""
    file = asset('icon')
    if file is None:
        return
    save_asset(conn, 'icon', file['data'], now)


def assets_summary():
    return {name: ({'url': asset_url(name), 'width': asset(name)['width'], 'height': asset(name)['height']}
                   if asset(name) else None) for name in ASSETS}

# ==========================================
#   EXPORT AND IMPORT
# ==========================================

def export():
    """Everything saved on the admin page (no environment values, no secrets), as JSON-ready data."""
    values = _values()
    return {
        'format': 'site-settings', 'version': 1,
        'settings': {key: _store(get(key)) for key in REGISTRY if PREFIX + key in values},
        'lists': {name: list_items(name) for name in LISTS},
        'images': {name: base64.b64encode(asset(name)['data']).decode() for name in ASSETS if asset(name)},
    }


def plan_import(data):
    """What importing `data` would change: {'settings': [{key, label, old, new}], 'lists': {name: count},
    'images': [names], 'errors': {...}}. Raises SettingsError if it isn't an export from this page."""
    if not isinstance(data, dict) or data.get('format') != 'site-settings':
        raise SettingsError("That file isn't a settings export from this page.")
    settings, errors = [], {}
    for key, raw in (data.get('settings') or {}).items():
        if key not in REGISTRY:
            errors[key] = 'Unknown setting (skipped).'
            continue
        try:
            value = validate(key, raw)
        except SettingsError as e:
            errors[key] = str(e)
            continue
        if value != get(key) or source(key) != 'admin':
            settings.append({'key': key, 'label': REGISTRY[key].label, 'old': get(key), 'new': value})
    lists = {}
    for name, items in (data.get('lists') or {}).items():
        if name not in LISTS or not isinstance(items, list):
            errors[f'list:{name}'] = 'Unknown list (skipped).'
            continue
        for item in items[:LISTS[name]['max']]:
            _, item_errors = _clean_item(name, item if isinstance(item, dict) else {})
            if item_errors:
                errors[f'list:{name}'] = 'Some items are not valid: ' + '; '.join(f'{k}: {v}' for k, v in item_errors.items())
                break
        else:
            lists[name] = min(len(items), LISTS[name]['max'])
    images = []
    for name, encoded in (data.get('images') or {}).items():
        try:
            process_upload(name, base64.b64decode(encoded, validate=True))
            images.append(name)
        except (SettingsError, ValueError) as e:
            errors[f'image:{name}'] = str(e) or 'Not a valid image.'
    return {'settings': settings, 'lists': lists, 'images': images, 'errors': errors}


def apply_import(conn, data, now):
    """Import what plan_import accepted; the caller commits and invalidates."""
    plan = plan_import(data)
    for change in plan['settings']:
        db.set_setting(conn, PREFIX + change['key'], _store(change['new']))
    for name in plan['lists']:
        items = []
        for item in data['lists'][name][:LISTS[name]['max']]:
            clean, _ = _clean_item(name, item)
            clean['id'] = str(item.get('id') or secrets.token_hex(4))[:16]
            items.append(clean)
        _write_list(conn, name, items)
    for name in plan['images']:
        save_asset(conn, name, base64.b64decode(data['images'][name]), now)
    return plan
