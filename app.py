import os
import math
import re
import hmac
import time
import json
import logging
import secrets
import hashlib
import gzip
import threading
import traceback
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlparse, quote
from xml.sax.saxutils import escape as xml_escape
import requests
from flask import (Flask, render_template, request, jsonify, session, redirect, url_for, flash, g,
                   Response, abort, send_from_directory, has_app_context, has_request_context)
from flask import Request as FlaskRequest
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv
import db
import billing
import invoices
import mailer
import admin
import api_spec
import engage
import accounts
import checks
import students
import support
import sitesettings
import seo
import ads
import humanizer
import paraphraser
from humanizer import TONES, perform_nuclear_chaos, calculate_diff_metrics

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# --- SETUP: LOAD SECRETS FROM .env (on Render, set them as environment variables instead) ---
load_dotenv(os.path.join(BASE_DIR, '.env'))

# --- SETUP: LOGGING (stdout/stderr, collected by Render's log viewer) ---
logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'),
                    format='%(asctime)s %(levelname)s %(name)s: %(message)s')
logger = logging.getLogger('ai_humanizer')

app = Flask(__name__)

# Behind Render's proxy, trust its X-Forwarded-* headers so external URLs use https
ON_RENDER = bool(os.environ.get("RENDER"))
if ON_RENDER or os.environ.get("TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# --- CRITICAL CONFIGURATION ---
# 1. Static Secret Key (from .env): Prevents logouts on server restart
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    logger.warning("SECRET_KEY is not set; using a temporary key (users will be logged out on restart)")
    app.secret_key = secrets.token_hex(32)

# 2. Strict Slashes False: Makes /dashboard and /dashboard/ work the same (canonical links pick one)
app.url_map.strict_slashes = False

# 3. Template Folder: Ensure it looks in current directory/templates
app.template_folder = 'templates'

# 4. Request Size & Cookies: Reject oversized bodies (1 MB; more for the uploads below), keep the session cookie same-site
app.config['MAX_CONTENT_LENGTH'] = 1024 * 1024
# Paths that take files: the plagiarism checker (10 MB of documents), site images and a settings import (admin page)
LARGE_UPLOADS = (('/api/checks/plagiarism', 11 * 1024 * 1024), ('/admin/api/site/images/', 3 * 1024 * 1024),
                 ('/admin/api/site/import', 12 * 1024 * 1024))

class AppRequest(FlaskRequest):
    @property
    def max_content_length(self):
        for prefix, limit in LARGE_UPLOADS:
            if self.path.startswith(prefix):
                return limit
        return super().max_content_length

app.request_class = AppRequest
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Secure cookies need HTTPS: on by default on Render; set SECURE_COOKIES=1 on any other HTTPS host (e.g. Botkeep)
app.config['SESSION_COOKIE_SECURE'] = os.environ.get("SECURE_COOKIES", "1" if ON_RENDER else "0") == "1"

# 5. Static files are fingerprinted (?v=hash), so browsers may cache them for a year
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = timedelta(days=365)

# 6. Public address used in canonical links, the sitemap and social previews (e.g. https://example.com).
#    Falls back to the address the request came in on.
SITE_URL = os.environ.get("SITE_URL", "").rstrip('/')

# 7. The site's name, contact and business details, colours, images, limits and feature switches are set on the
#    admin page (Site tab, sitesettings.py); the older .env names (CONTACT_EMAIL, BUSINESS_NAME, ...) still work
#    until a value is saved there.
def site_name():
    return sitesettings.get('site_name')

SIGNUPS_CLOSED = "New sign-ups are closed for now. If you already have an account, sign in."

# 8. Country used for pricing when the visitor's IP can't be located (e.g. "IN" for local testing)
GEO_DEFAULT_COUNTRY = os.environ.get("GEO_DEFAULT_COUNTRY", "").upper() or None

# 9. Bot protection on sign-up with Cloudflare Turnstile (free). Enabled when both keys are set.
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")
TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'

# 10. Shared secret for the daily scheduled tasks (POST /internal/tasks, called by GitHub Actions)
CRON_SECRET = os.environ.get("CRON_SECRET", "")

# --- LIMITS ---
MAX_TEXT_LENGTH = 20000
MAX_BATCH_ITEMS = 25
MAX_BATCH_CHARS = 50000
# The editor's Deep Rewrite of a longer text runs in the background (JobStore); the models take a text this much at a
# time, and a finished job's result waits this many seconds to be fetched
BACKGROUND_MIN_CHARS = 2500
JOB_LIFETIME = 600
MIN_PASSWORD_LENGTH = 8
VERIFY_LINK_LIFETIME = timedelta(days=3)
OTP_LIFETIME = timedelta(minutes=10)
OTP_RESEND_COOLDOWN = timedelta(seconds=60)
MAX_OTP_ATTEMPTS = 5
EMAIL_CODE_LIFETIME = timedelta(minutes=15)   # the sign-up verification code
EMAIL_CODE_COOLDOWN = timedelta(seconds=60)
MAX_EMAIL_CODE_ATTEMPTS = 5
MAX_LOGIN_FAILURES = 5
LOGIN_LOCKOUT_WINDOW = timedelta(minutes=15)

# Retention promised in the privacy policy; enforced by housekeeping() below
ABANDONED_ORDER_RETENTION = timedelta(days=30)
HOUSEKEEPING_INTERVAL = 600  # seconds between clean-up runs

# Requests allowed per window (seconds), per client IP, or per user/API key for /humanize
RATE_LIMITS = {
    'login': (20, 600),
    'signup': (5, 3600),
    'send_otp': (5, 3600),
    'reset_password': (20, 3600),
    'humanize': (30, 60),
    'deep_rewrite': (10, 60),
    'job_status': (120, 60),        # GET /humanize/jobs/<id> per API key
    'account_api': (60, 60),        # /api/quota per key or user
    'billing': (20, 3600),
    'coupon': (30, 3600),
    'verify_email': (5, 3600),
    'verify_code': (20, 3600),
}

# --- EMAIL ---
# Sent over SMTP with SENDER_EMAIL / SENDER_PASSWORD from .env (for Gmail, an app password:
# Google Account -> Security -> 2-Step Verification -> App passwords). See mailer.py.

# --- SOCIAL LOGIN (GOOGLE & GITHUB) ---
# Each provider is enabled only when its client ID and secret are set in .env
oauth = OAuth(app)
OAUTH_NAMES = {'google': 'Google', 'github': 'GitHub'}
OAUTH_PROVIDERS = set()
OAUTH_TIMEOUT = 10

# Accounts created through social login get this marker instead of a password hash, so
# password login never matches. The owner can still set a password via "Forgot password".
OAUTH_ONLY_PASSWORD = '!oauth'

if os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"):
    oauth.register(
        name='google',
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={'scope': 'openid email profile', 'default_timeout': OAUTH_TIMEOUT},
    )
    OAUTH_PROVIDERS.add('google')

if os.environ.get("GITHUB_CLIENT_ID") and os.environ.get("GITHUB_CLIENT_SECRET"):
    oauth.register(
        name='github',
        client_id=os.environ["GITHUB_CLIENT_ID"],
        client_secret=os.environ["GITHUB_CLIENT_SECRET"],
        authorize_url='https://github.com/login/oauth/authorize',
        access_token_url='https://github.com/login/oauth/access_token',
        api_base_url='https://api.github.com/',
        client_kwargs={'scope': 'read:user user:email', 'default_timeout': OAUTH_TIMEOUT},
    )
    OAUTH_PROVIDERS.add('github')

# --- DATABASE SETUP ---
# SQLite locally; set DATABASE_URL for PostgreSQL in production (see db.py)

def hash_api_key(api_key):
    # API keys are long random tokens, so a plain SHA-256 is enough for lookups
    return hashlib.sha256(api_key.encode()).hexdigest()

def init_db():
    conn = db.connect()
    c = conn

    # Users table. email_verified defaults to 1 so accounts from before verification existed keep
    # working; sign-ups insert 0 until the emailed code is entered (or the link opened).
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  username TEXT UNIQUE NOT NULL,
                  email TEXT UNIQUE NOT NULL,
                  password TEXT NOT NULL,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  email_verified INTEGER NOT NULL DEFAULT 1,
                  referral_code TEXT,
                  referred_by INTEGER,
                  avatar_url TEXT)'''))

    # API Keys table (api_key holds a SHA-256 hash; the raw key is only shown once at creation)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS api_keys
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  user_id INTEGER NOT NULL,
                  key_name TEXT NOT NULL,
                  api_key TEXT UNIQUE NOT NULL,
                  key_prefix TEXT,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  is_active INTEGER DEFAULT 1,
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))

    # API Usage table
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS api_usage
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  api_key_id INTEGER NOT NULL,
                  endpoint TEXT NOT NULL,
                  status TEXT NOT NULL,
                  response_time REAL,
                  error_message TEXT,
                  timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  FOREIGN KEY (api_key_id) REFERENCES api_keys (id))'''))

    # Password Resets (OTP) Table
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS password_resets
                 (email TEXT PRIMARY KEY,
                  otp TEXT NOT NULL,
                  expires_at TIMESTAMP NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0)'''))

    # Failed Logins Table (for locking an account after repeated wrong passwords)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS login_failures
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  email TEXT NOT NULL,
                  failed_at TIMESTAMP NOT NULL)'''))
    c.execute('CREATE INDEX IF NOT EXISTS idx_login_failures_email ON login_failures (email)')

    # Social Login Table (links a Google/GitHub identity to a user)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS oauth_accounts
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  user_id INTEGER NOT NULL,
                  provider TEXT NOT NULL,
                  provider_user_id TEXT NOT NULL,
                  email TEXT,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE (provider, provider_user_id),
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))

    c.execute('CREATE INDEX IF NOT EXISTS idx_api_usage_key ON api_usage (api_key_id)')

    # API plan per user: requests allowed and used in the current period, plus top-up credits
    # that never expire (see billing.py)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS api_subscriptions
                 (user_id INTEGER PRIMARY KEY,
                  plan_id TEXT NOT NULL,
                  requests_limit INTEGER NOT NULL,
                  requests_used INTEGER NOT NULL DEFAULT 0,
                  period_start TIMESTAMP NOT NULL,
                  period_end TIMESTAMP NOT NULL,
                  cycle TEXT NOT NULL DEFAULT 'monthly',
                  credits INTEGER NOT NULL DEFAULT 0,
                  warned_80 INTEGER NOT NULL DEFAULT 0,
                  reminder_sent INTEGER NOT NULL DEFAULT 0,
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))

    # Razorpay orders, auto-renewal charges and their outcome (amounts in paise / cents).
    # plan_id holds the product bought: 'pro', 'pro_yearly', 'topup', ...
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS payments
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  user_id INTEGER NOT NULL,
                  plan_id TEXT NOT NULL,
                  country TEXT,
                  currency TEXT NOT NULL,
                  amount INTEGER NOT NULL,
                  razorpay_order_id TEXT UNIQUE NOT NULL,
                  razorpay_payment_id TEXT,
                  status TEXT NOT NULL DEFAULT 'created',
                  created_at TIMESTAMP NOT NULL,
                  paid_at TIMESTAMP,
                  coupon_code TEXT,
                  discount INTEGER NOT NULL DEFAULT 0,
                  refunded_amount INTEGER NOT NULL DEFAULT 0,
                  refund_id TEXT,
                  razorpay_subscription_id TEXT,
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))
    c.execute('CREATE INDEX IF NOT EXISTS idx_payments_user ON payments (user_id)')

    # Columns added since the first release (databases created by older versions get them here)
    for table, column, definition in [
        ('api_keys', 'key_prefix', 'TEXT'),
        ('password_resets', 'attempts', 'INTEGER NOT NULL DEFAULT 0'),
        ('users', 'email_verified', 'INTEGER NOT NULL DEFAULT 1'),
        ('users', 'referral_code', 'TEXT'),
        ('users', 'referred_by', 'INTEGER'),
        ('users', 'avatar_url', 'TEXT'),
        ('users', 'banned_at', 'TIMESTAMP'),
        ('users', 'banned_reason', 'TEXT'),
        ('api_subscriptions', 'cycle', "TEXT NOT NULL DEFAULT 'monthly'"),
        ('api_subscriptions', 'credits', 'INTEGER NOT NULL DEFAULT 0'),
        ('api_subscriptions', 'warned_80', 'INTEGER NOT NULL DEFAULT 0'),
        ('api_subscriptions', 'reminder_sent', 'INTEGER NOT NULL DEFAULT 0'),
        ('payments', 'coupon_code', 'TEXT'),
        ('payments', 'discount', 'INTEGER NOT NULL DEFAULT 0'),
        ('payments', 'refunded_amount', 'INTEGER NOT NULL DEFAULT 0'),
        ('payments', 'refund_id', 'TEXT'),
        ('payments', 'razorpay_subscription_id', 'TEXT'),
    ]:
        db.ensure_column(c, table, column, definition)
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users (referral_code)')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_payment_id ON payments (razorpay_payment_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_api_usage_time ON api_usage (timestamp)')

    # Discount codes created in the admin panel (percent off; applies_to empty = everything)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS coupons
                 (code TEXT PRIMARY KEY,
                  percent_off INTEGER NOT NULL,
                  max_redemptions INTEGER,
                  redeemed_count INTEGER NOT NULL DEFAULT 0,
                  expires_at TIMESTAMP,
                  active INTEGER NOT NULL DEFAULT 1,
                  applies_to TEXT,
                  created_at TIMESTAMP NOT NULL)'''))

    # Who referred whom; rewarded on the referred account's first purchase
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS referrals
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  referrer_id INTEGER NOT NULL,
                  referred_id INTEGER UNIQUE NOT NULL,
                  status TEXT NOT NULL DEFAULT 'pending',
                  referrer_credits INTEGER NOT NULL DEFAULT 0,
                  referred_credits INTEGER NOT NULL DEFAULT 0,
                  created_at TIMESTAMP NOT NULL,
                  rewarded_at TIMESTAMP,
                  FOREIGN KEY (referrer_id) REFERENCES users (id),
                  FOREIGN KEY (referred_id) REFERENCES users (id))'''))
    c.execute('CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals (referrer_id)')

    # Invoices: one per paid purchase, with the seller's and buyer's details as they were when issued
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS invoices
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  payment_id INTEGER UNIQUE NOT NULL,
                  user_id INTEGER NOT NULL,
                  number TEXT UNIQUE NOT NULL,
                  fy TEXT NOT NULL,
                  seq INTEGER NOT NULL,
                  kind TEXT NOT NULL,
                  issued_at TIMESTAMP NOT NULL,
                  currency TEXT NOT NULL,
                  total INTEGER NOT NULL,
                  taxable INTEGER NOT NULL,
                  cgst INTEGER NOT NULL DEFAULT 0,
                  sgst INTEGER NOT NULL DEFAULT 0,
                  igst INTEGER NOT NULL DEFAULT 0,
                  place_of_supply TEXT,
                  sac TEXT,
                  description TEXT NOT NULL,
                  seller_name TEXT,
                  seller_address TEXT,
                  seller_gstin TEXT,
                  buyer_name TEXT,
                  buyer_email TEXT,
                  buyer_business TEXT,
                  buyer_gstin TEXT,
                  buyer_state TEXT,
                  buyer_address TEXT,
                  UNIQUE (fy, seq),
                  FOREIGN KEY (payment_id) REFERENCES payments (id),
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))
    c.execute('CREATE INDEX IF NOT EXISTS idx_invoices_user ON invoices (user_id)')
    # Last invoice number used in each financial year (see invoices.create_invoice)
    c.execute('''CREATE TABLE IF NOT EXISTS invoice_counters
                 (fy TEXT PRIMARY KEY,
                  last_seq INTEGER NOT NULL)''')

    # Details printed on invoices (business name, GSTIN, state for the place of supply)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS billing_profiles
                 (user_id INTEGER PRIMARY KEY,
                  business_name TEXT,
                  gstin TEXT,
                  state_code TEXT,
                  address TEXT,
                  updated_at TIMESTAMP,
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))

    # Audit trail of everything done in the admin panel
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS admin_actions
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  admin_id INTEGER NOT NULL,
                  action TEXT NOT NULL,
                  target_user_id INTEGER,
                  details TEXT,
                  created_at TIMESTAMP NOT NULL)'''))

    # Auto-renewal: Razorpay plan objects (one per product and price) and customers' subscriptions
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS razorpay_plans
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  product_id TEXT NOT NULL,
                  currency TEXT NOT NULL,
                  amount INTEGER NOT NULL,
                  razorpay_plan_id TEXT NOT NULL,
                  UNIQUE (product_id, currency, amount))'''))
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS autopay_subscriptions
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  user_id INTEGER NOT NULL,
                  product_id TEXT NOT NULL,
                  country TEXT,
                  currency TEXT NOT NULL,
                  amount INTEGER NOT NULL,
                  razorpay_subscription_id TEXT UNIQUE NOT NULL,
                  razorpay_plan_id TEXT NOT NULL,
                  status TEXT NOT NULL,
                  created_at TIMESTAMP NOT NULL,
                  updated_at TIMESTAMP NOT NULL,
                  FOREIGN KEY (user_id) REFERENCES users (id))'''))
    c.execute('CREATE INDEX IF NOT EXISTS idx_autopay_user ON autopay_subscriptions (user_id)')

    # Email verification codes (6 digits, kept only as a keyed hash): one live code per account
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS email_codes
                 (user_id INTEGER PRIMARY KEY,
                  code_hash TEXT NOT NULL,
                  expires_at TIMESTAMP NOT NULL,
                  sent_at TIMESTAMP NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0)'''))
    # Sign-in matches the address whatever its capitals
    c.execute('CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users (lower(email))')
    # Values set on the admin page (Pro and old Editor Pro prices, student email domains)
    c.execute(db.ddl('''CREATE TABLE IF NOT EXISTS settings
                 (key TEXT PRIMARY KEY,
                  value TEXT NOT NULL,
                  updated_at TIMESTAMP)'''))
    # Daily free words, usage counts, ratings and share links (engage.py)
    engage.init_tables(c)
    # Emailed codes for account actions, the Editor Pro / student plans, support conversations, check history
    accounts.init_tables(c)
    billing.init_tables(c)
    support.init_tables(c)
    checks.init_tables(c)
    sitesettings.init_tables(c)

    # Replace any plaintext API keys with their hashes
    for row in c.execute('SELECT id, api_key FROM api_keys').fetchall():
        if row['api_key'].startswith('hmnz_'):
            c.execute('UPDATE api_keys SET api_key = ?, key_prefix = ? WHERE id = ?',
                      (hash_api_key(row['api_key']), row['api_key'][:12], row['id']))

    conn.commit()
    conn.close()

# Initialize DB on startup
init_db()
logger.info('Humanizer engine: %s', 'spaCy' if humanizer.NLP is not None else 'basic fallback (spaCy not installed)')
logger.info('Deep Rewrite: %s', 'available' if humanizer.deep_rewrite_available() else 'not installed (no model in data/paraphraser)')
if humanizer.deep_rewrite_available():
    logger.info('Deep Rewrite meaning check: %s', 'available' if paraphraser.entailment_available()
                else 'not installed (no model in data/entailment; the steered and fresh rewrites stay off)')
_index_info = checks.plagiarism.index_info()
logger.info('Checkers: AI detector %s; grammar deep check %s; plagiarism index %s',
            'available' if checks.toolmodels.detector.available() else 'not installed (no model in data/detector)',
            'available' if checks.toolmodels.grammar.available() else 'not installed (no model in data/grammar)',
            f"{_index_info['docs']:,} papers" if _index_info else 'not installed (no data/plagiarism)')
logger.info('Email: %s', mailer.describe())
if not mailer.is_configured():
    logger.warning('Email is not configured, so no verification code or password reset can be sent and new accounts '
                   'are not verified. Set SENDER_EMAIL with SENDER_PASSWORD (SMTP) or BREVO_API_KEY.')
paraphraser.preload()

# --- HELPER FUNCTIONS ---
utcnow = db.utcnow   # naive UTC, matching how the database stores timestamps

def hash_password(password):
    return generate_password_hash(password)

def is_legacy_password_hash(stored_hash):
    # Accounts created before the upgrade use unsalted SHA-256, which has no '$' separator
    return '$' not in stored_hash

def verify_password(stored_hash, password):
    if not stored_hash or stored_hash == OAUTH_ONLY_PASSWORD:
        return False
    if is_legacy_password_hash(stored_hash):
        return hmac.compare_digest(stored_hash, hashlib.sha256(password.encode()).hexdigest())
    return check_password_hash(stored_hash, password)

def generate_api_key():
    return 'hmnz_' + secrets.token_hex(24)

def get_json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}

def get_str(data, key, strip=True):
    value = data.get(key)
    if not isinstance(value, str):
        return ''
    return value.strip() if strip else value

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            # If accessing via API, return 401 JSON
            if request.path.startswith('/api/'):
                return jsonify({"error": "Unauthorized"}), 401
            # If accessing via Browser, redirect to login
            return redirect('/login')
        return f(*args, **kwargs)
    return decorated_function

def get_db():
    return db.connect()

def verify_api_key(api_key):
    conn = get_db()
    try:
        return conn.execute('''SELECT k.*, u.email_verified FROM api_keys k JOIN users u ON u.id = k.user_id
                               WHERE k.api_key = ? AND k.is_active = 1 AND u.banned_at IS NULL''',
                            (hash_api_key(api_key),)).fetchone()
    finally:
        conn.close()

def api_key_account(api_key):
    """(key row, None) for a working key; otherwise (None, error response): 401 for a wrong or revoked key, or one of
    a suspended account, and 403 while the account's email address isn't verified."""
    key_data = verify_api_key(api_key)
    if not key_data:
        return None, (jsonify({"error": "Invalid or inactive API key", "code": "invalid_api_key"}), 401)
    if needs_verification(key_data):
        return None, unverified_response()
    return key_data, None

def request_account():
    """Who is asking: an API key in X-API-Key (which decides when present, even with a session) or a signed-in
    session. Returns (user_id, api_key_id or None, None), or (None, None, error response)."""
    api_key = request.headers.get('X-API-Key')
    if api_key:
        key_data, error = api_key_account(api_key)
        if error:
            return None, None, error
        return key_data['user_id'], key_data['id'], None
    if 'user_id' in session:
        return session['user_id'], None, None
    return None, None, (jsonify({"error": "Sign in, or send an API key in the X-API-Key header",
                                 "code": "unauthenticated"}), 401)

def log_api_usage(api_key_id, endpoint, status, response_time, error_message=None):
    log_api_usage_many([(api_key_id, endpoint, status, response_time, error_message)])

def log_api_usage_many(rows):
    """rows: (api_key_id, endpoint, status, response_time, error_message)"""
    conn = get_db()
    try:
        for row in rows:
            conn.execute('''INSERT INTO api_usage (api_key_id, endpoint, status, response_time, error_message)
                            VALUES (?, ?, ?, ?, ?)''', row)
        conn.commit()
    except Exception as e:
        logger.error('Usage logging failed: %s', type(e).__name__)
    finally:
        conn.close()

def error_location(e):
    """Where an exception happened, without its message (messages can quote user text)."""
    frames = traceback.extract_tb(e.__traceback__)
    return ' <- '.join(f'{os.path.basename(f.filename)}:{f.lineno} {f.name}' for f in reversed(frames[-4:]))

def send_otp_email(to_email, otp):
    # Sent inline (not queued) so the caller can tell the user if it failed
    return mailer.deliver(mailer.build(to_email, f'Your {site_name()} reset code', 'reset_code', otp=otp))

def get_user(user_id):
    conn = get_db()
    try:
        return conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    finally:
        conn.close()

# --- EMAIL VERIFICATION ---
# A new account gets a 6-digit code by email and has to enter it (on /verify) before it can use the editor, the
# dashboard or the API (account_gate); the email also has a signed link that does the same. Google and GitHub
# accounts arrive verified. Password resets verify too: the code reached the inbox.

def verification_required():
    """REQUIRE_EMAIL_VERIFICATION=1/0; by default on whenever email sending is configured (without it no code could
    arrive, and every new account would be locked out)."""
    setting = os.environ.get('REQUIRE_EMAIL_VERIFICATION', '')
    return setting == '1' if setting in ('0', '1') else mailer.is_configured()

def needs_verification(user):
    return verification_required() and user is not None and not user['email_verified']

def verify_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt='verify-email')

def code_digest(user_id, code):
    return hmac.new(app.secret_key.encode(), f'{user_id}:{code}'.encode(), hashlib.sha256).hexdigest()

def send_verification_code(user, force=True):
    """Email a new 6-digit code (replacing any earlier one), with the confirmation link. With force=False nothing is
    sent while an earlier code is still live. Returns 'sent', 'live' or 'failed'."""
    now = utcnow()
    conn = get_db()
    try:
        row = conn.execute('SELECT expires_at FROM email_codes WHERE user_id = ?', (user['id'],)).fetchone()
        if row and not force and db.to_datetime(row['expires_at']) > now:
            return 'live'
        code = f"{secrets.randbelow(1000000):06d}"
        conn.execute('''INSERT INTO email_codes (user_id, code_hash, expires_at, sent_at, attempts) VALUES (?, ?, ?, ?, 0)
                        ON CONFLICT (user_id) DO UPDATE SET code_hash = excluded.code_hash, expires_at = excluded.expires_at,
                        sent_at = excluded.sent_at, attempts = 0''',
                     (user['id'], code_digest(user['id'], code), now + EMAIL_CODE_LIFETIME, now))
        conn.commit()
    finally:
        conn.close()
    token = verify_serializer().dumps({'uid': user['id'], 'email': user['email']})
    # Sent inline (not queued), so the page can say if it failed
    message = mailer.build(user['email'], f'Confirm your email for {site_name()}: your code is {code}', 'verify_email',
                           username=user['username'], code=code, minutes=int(EMAIL_CODE_LIFETIME.total_seconds() // 60),
                           verify_url=f'{public_base_url()}/verify-email?token={token}')
    return 'sent' if mailer.deliver(message) else 'failed'

def mark_verified(conn, user_id):
    """Mark the account's address as verified (the caller commits) and give any referral bonus words. Returns the
    referrer's reward, for engage.thank_referrer() once committed."""
    conn.execute('UPDATE users SET email_verified = 1 WHERE id = ?', (user_id,))
    conn.execute('DELETE FROM email_codes WHERE user_id = ?', (user_id,))
    return engage.reward_referral_words(conn, user_id, utcnow())

def suspended_message():
    contact = sitesettings.get('contact_email')
    return 'This account has been suspended.' + (f' Contact {contact} if you think this is a mistake.' if contact else '')

def unverified_response():
    return jsonify({"error": "Verify your email address first: enter the 6-digit code we emailed you "
                             "(you can ask for a new one on the verification page).", "code": "email_unverified"}), 403

# --- BOT PROTECTION (CLOUDFLARE TURNSTILE) ---

def turnstile_enabled():
    return bool(TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY)

def turnstile_passed(token):
    """Check a Turnstile token with Cloudflare. Fails closed: no answer means no sign-up."""
    if not turnstile_enabled():
        return True
    if not token or len(token) > 2048:
        return False
    try:
        response = requests.post(TURNSTILE_VERIFY_URL, timeout=10, data={
            'secret': TURNSTILE_SECRET_KEY, 'response': token, 'remoteip': client_ip()})
        return bool(response.json().get('success'))
    except (requests.RequestException, ValueError) as e:
        logger.error('Turnstile check failed: %s', type(e).__name__)
        return False

# ==========================================
#   PRODUCTION SAFEGUARDS
# ==========================================

class RateLimiter:
    """In-memory sliding-window limiter. Exact with one gunicorn worker (the default config);
    with several workers each one keeps its own counts."""

    def __init__(self):
        self.enabled = os.environ.get('RATE_LIMITS', 'on') != 'off'
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, bucket, limit, window, cost=1):
        """Count a request (as `cost` requests); return the seconds to wait if the limit is exceeded, otherwise 0."""
        if not self.enabled:
            return 0
        now = time.monotonic()
        with self._lock:
            hits = self._hits[bucket]
            while hits and hits[0] <= now - window:
                hits.popleft()
            if len(hits) + cost > limit:
                # Wait until enough earlier requests have left the window
                index = min(len(hits) - 1, max(0, len(hits) + cost - limit - 1))
                return max(1, math.ceil(hits[index] + window - now)) if hits else window
            hits.extend([now] * cost)
            if len(self._hits) > 10000:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= now - 86400]
                for k in stale:
                    del self._hits[k]
            return 0

limiter = RateLimiter()

def client_ip():
    return request.remote_addr or 'unknown'

JSON_PATHS = ('/api/', '/humanize', '/auth/', '/admin/api/', '/internal/')

def wants_json():
    return request.path.startswith(JSON_PATHS) or request.method != 'GET'

def error_response(status, message, code=None):
    if wants_json():
        body = {"success": False, "error": message, "message": message}
        if code:
            body["code"] = code
        response = jsonify(body)
        response.status_code = status
        return response
    return render_template('error.html', code=status, message=message), status

def too_many_requests(retry_after):
    wait = f'{math.ceil(retry_after / 60)} minute(s)' if retry_after >= 60 else f'{retry_after} seconds'
    response = error_response(429, f'Too many requests. Please try again in {wait}.', 'rate_limited')
    response = response if isinstance(response, Response) else app.make_response(response)
    response.headers['Retry-After'] = str(retry_after)
    return response

def rate_limited(name):
    """Limit POST requests to a route per client IP."""
    limit, window = RATE_LIMITS[name]

    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if request.method == 'POST':
                retry_after = limiter.hit(f'{name}:{client_ip()}', limit, window)
                if retry_after:
                    return too_many_requests(retry_after)
            return f(*args, **kwargs)
        return wrapped
    return decorator

@app.before_request
def reject_cross_site_writes():
    # Browsers always send Origin on cross-site POSTs; API clients authenticate with X-API-Key instead
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and not request.headers.get('X-API-Key'):
        origin = request.headers.get('Origin')
        if origin and urlparse(origin).netloc != request.host:
            return error_response(403, 'Cross-site request blocked.')

# Razorpay Checkout loads scripts from several of its subdomains (checkout, cdn for fraud checks),
# opens its payment window in a frame, and reports back to its API
_last_housekeeping = float('-inf')
_housekeeping_lock = threading.Lock()

@app.before_request
def housekeeping():
    """Delete short-lived records on the schedule the privacy policy promises (at most every 10 minutes)."""
    global _last_housekeeping
    if time.monotonic() - _last_housekeeping < HOUSEKEEPING_INTERVAL or not _housekeeping_lock.acquire(blocking=False):
        return
    try:
        _last_housekeeping = time.monotonic()
        now = utcnow()
        conn = get_db()
        try:
            conn.execute('DELETE FROM login_failures WHERE failed_at <= ?', (now - LOGIN_LOCKOUT_WINDOW,))
            conn.execute('DELETE FROM password_resets WHERE expires_at <= ?', (now,))
            conn.execute("DELETE FROM payments WHERE status = 'created' AND created_at <= ?",
                         (now - ABANDONED_ORDER_RETENTION,))
            conn.execute('DELETE FROM email_codes WHERE expires_at <= ?', (now,))
            engage.housekeeping(conn, now)
            accounts.housekeeping(conn, now)
            support.housekeeping(conn, now)
            checks.housekeeping(conn, now)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.error('Housekeeping failed: %s at %s', type(e).__name__, error_location(e))
    finally:
        _housekeeping_lock.release()

# Profile pictures from Google and GitHub sign-in are loaded straight from their image servers
AVATAR_HOSTS = ('*.googleusercontent.com', 'avatars.githubusercontent.com')

# Cloudflare Turnstile (sign-up bot check) loads its script and widget frame from challenges.cloudflare.com
CONTENT_SECURITY_POLICY = '; '.join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://*.razorpay.com https://challenges.cloudflare.com",
    "style-src 'self' 'unsafe-inline'",
    "font-src 'self'",
    "img-src 'self' data: https://*.razorpay.com " + ' '.join(f'https://{host}' for host in AVATAR_HOSTS),
    "frame-src https://*.razorpay.com https://challenges.cloudflare.com",
    "connect-src 'self' https://*.razorpay.com",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
])
# Pages that show ads (ads.py): AdSense, its Auto ads and Google's consent message load scripts, frames, images and
# fonts from many Google domains that change over time, so these pages allow any https source for them. Inline
# scripts were already allowed, so this adds little risk; every other page keeps the list above.
ADS_CONTENT_SECURITY_POLICY = '; '.join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https:",
    "style-src 'self' 'unsafe-inline' https:",
    "font-src 'self' data: https:",
    "img-src 'self' data: https:",
    "frame-src https:",
    "connect-src 'self' https:",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
])

@app.after_request
def add_security_headers(response):
    headers = response.headers
    headers.setdefault('Content-Security-Policy', ADS_CONTENT_SECURITY_POLICY if ads.shown() else CONTENT_SECURITY_POLICY)
    headers.setdefault('X-Content-Type-Options', 'nosniff')
    headers.setdefault('X-Frame-Options', 'DENY')
    headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), '
                                             'payment=(self "https://api.razorpay.com" "https://checkout.razorpay.com")')
    # Netbanking and wallet payments open in a popup that must be able to report back
    headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin-allow-popups')
    if request.is_secure:
        headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')

    # Pages are revalidated on every visit (they can show account details); API answers are never cached
    if request.path.startswith(JSON_PATHS) or request.path.startswith('/admin'):
        headers['Cache-Control'] = 'no-store'
    elif response.mimetype == 'text/html' and 'Cache-Control' not in headers:
        headers['Cache-Control'] = 'no-cache'
    return response

# Text answers (pages, CSS, JS, JSON, SVG) are sent gzipped when the browser accepts it: a page is about 5 times
# smaller, which matters most on phones. Static files are compressed once and kept in memory (they change only on a
# deploy, and are small); anything streamed, partial (Range) or already compressed is left alone.
GZIP_TYPES = ('text/html', 'text/css', 'text/plain', 'text/xml', 'text/markdown', 'text/javascript',
              'application/javascript', 'application/json', 'application/xml', 'application/manifest+json',
              'application/schema+json', 'image/svg+xml', 'image/x-icon')
GZIP_MIN_BYTES = 600
_gzip_static = {}
_gzip_static_lock = threading.Lock()


@app.after_request
def compress_response(response):
    if (request.method == 'HEAD' or response.status_code != 200 or response.mimetype not in GZIP_TYPES
            or 'Content-Encoding' in response.headers or 'Content-Range' in response.headers):
        return response
    response.vary.add('Accept-Encoding')
    if 'gzip' not in request.headers.get('Accept-Encoding', '').lower():
        return response
    if response.direct_passthrough:
        # send_file: compress the file once, keyed by path and ETag (the ETag changes with the file)
        key = (request.path, response.headers.get('ETag'))
        data = _gzip_static.get(key)
        response.direct_passthrough = False
        if data is None:
            data = gzip.compress(response.get_data(), 6)
            with _gzip_static_lock:
                if len(_gzip_static) > 500:
                    _gzip_static.clear()
                _gzip_static[key] = data
        else:
            close = getattr(response.response, 'close', None)
            if close:
                close()           # the file send_file opened
    elif response.is_streamed:
        return response
    else:
        raw = response.get_data()
        if len(raw) < GZIP_MIN_BYTES:
            return response
        data = gzip.compress(raw, 6)
    response.set_data(data)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers['Content-Length'] = str(len(data))
    etag = response.headers.get('ETag')
    if etag and not etag.startswith('W/'):
        response.headers['ETag'] = 'W/' + etag       # a different encoding is a different representation
    return response


@app.errorhandler(404)
def not_found(e):
    return error_response(404, "We couldn't find that page.")

@app.errorhandler(405)
def method_not_allowed(e):
    return error_response(405, "That method isn't allowed here.")

@app.errorhandler(413)
def request_too_large(e):
    limit = request.max_content_length or 0
    return error_response(413, f'Request too large (max {limit // (1024 * 1024)} MB).')

@app.errorhandler(500)
def server_error(e):
    # Flask has already logged the traceback
    return error_response(500, 'Something went wrong on our side. Please try again.')

# ==========================================
#   SEO & TEMPLATE HELPERS
# ==========================================

def pro_badge():
    """Whether the badge after the site name shows: only for a signed-in account with Pro running (once a request)."""
    if not has_request_context():
        return False
    if 'pro_badge' not in g:
        g.pro_badge = False
        user_id = session.get('user_id')
        if user_id and sitesettings.get('brand_tag'):
            conn = db.connect()
            try:
                g.pro_badge = billing.is_pro(conn, user_id, db.utcnow())
            finally:
                conn.close()
    return g.pro_badge

_asset_versions = {}

def asset(filename):
    """URL of a static file with a content hash, so it can be cached for a year and still update."""
    version = _asset_versions.get(filename)
    if version is None:
        with open(os.path.join(app.static_folder, filename), 'rb') as f:
            version = hashlib.sha256(f.read()).hexdigest()[:10]
        _asset_versions[filename] = version
    return url_for('static', filename=filename, v=version)

def public_base_url():
    return SITE_URL or request.url_root.rstrip('/')

# Imported macros (the logo) can't see the request context, so these are global
app.jinja_env.globals.update(site=sitesettings.view, site_image=sitesettings.asset_url, seo=seo)

# Pages with the sidebar (desktop) of the editor and tools; the phone's bottom bar is on every page with the nav
SIDEBAR_PAGES = ('editor', 'dashboard', 'support') + tuple(sitesettings.TOOL_IDS)

def joined(names):
    return ', '.join(names[:-1]) + ' and ' + names[-1] if len(names) > 1 else ''.join(names)

@app.context_processor
def template_globals():
    # Emails can be rendered outside a request (scripts, tests), where there's no URL to work from
    base = public_base_url() if has_request_context() else SITE_URL
    path = (request.path.rstrip('/') or '/') if has_request_context() else '/'
    get = sitesettings.get
    return {
        'asset': asset,
        'site_url': base,
        'canonical_url': base + path,
        'turnstile_site_key': TURNSTILE_SITE_KEY if turnstile_enabled() else '',
        'is_admin': lambda: has_request_context() and admin.current_admin() is not None,
        'site': sitesettings.view,
        'ads': ads.ADS,
        'pro_badge': pro_badge,
        'pro_plan_id': billing.PRO_PLAN, 'pro_requests': billing.PLANS[billing.PRO_PLAN]['requests'],
        'site_name': get('site_name'),
        'site_flag': sitesettings.flag,
        'site_image': sitesettings.asset_url,
        'tool_enabled': sitesettings.tool_enabled,
        'nav_tools': sitesettings.tools(),
        'sidebar_pages': SIDEBAR_PAGES,
        'contact_email': get('contact_email'),
        'contact_phone': get('contact_phone'),
        'business_name': get('business_name'),
        'business_address': get('business_address'),
        'grievance_officer': get('grievance_officer'),
        'jurisdiction_city': get('jurisdiction_city'),
        'api_trial_requests': billing.trial_requests(),
        'api_plans': {plan_id: billing.PLANS[plan_id] for plan_id in (billing.PRO_PLAN, *billing.sale_plans())},
        'api_check_tools': joined(checks.api_tools()),
        'deep_rewrite_available': humanizer.deep_rewrite_available(),
        'deep_rewrite_max_chars': paraphraser.MAX_CHARS,
        'free_daily_words': engage.free_daily_words(),
        'referrer_bonus_words': engage.referrer_bonus_words(),
        'referred_bonus_words': engage.referred_bonus_words(),
        'check_limits': checks.LIMITS,
        'support_unread': lambda: support.unread_count(session.get('user_id')) if has_request_context() and session.get('user_id') else 0,
        'current_year': utcnow().year,
    }

def visitor_country():
    """(ISO code, name) of the visitor's country from their IP, for regional pricing."""
    code, name = billing.lookup_country(client_ip())
    if not code and GEO_DEFAULT_COUNTRY:
        code = GEO_DEFAULT_COUNTRY
    return code, name

def visitor_pricing():
    return billing.pricing_for(*visitor_country())

def safe_next(target):
    """Only allow redirects to paths on this site."""
    return target if target and target.startswith('/') and not target.startswith('//') else None

@app.before_request
def remember_referral():
    # A referral link (?ref=CODE) is remembered until the visitor signs up
    code = billing.normalize_code(request.args.get('ref'))
    if (request.method == 'GET' and code and 'user_id' not in session and re.fullmatch(r'[A-Z0-9]{4,16}', code)
            and sitesettings.flag('invites')):
        session['ref'] = code

# What a signed-in account needs to be verified (where verification is required) and not suspended to use
GATED_PREFIXES = ('/editor', '/dashboard', '/api/', '/humanize')
# ...and what an unverified one may still do (verify, ask for a code, reset its password, use the free tools)
UNVERIFIED_ALLOWED = ('/api/account/verify', '/api/account/resend-verification', '/api/send-otp', '/api/reset-password',
                      '/api/tools/', '/api/account/delete', '/api/account/export', '/api/support/')

@app.before_request
def account_gate():
    """Every request of a signed-in session: a suspended account is signed out, and an unverified one (where
    verification is required) is sent to /verify until it enters its code."""
    user_id = session.get('user_id')
    if not user_id or request.endpoint == 'static':
        return None
    user = get_user(user_id)
    if user is None:
        session.clear()
        return None
    g.user = user
    path = request.path
    if user['banned_at']:
        session.clear()
        if path.startswith(GATED_PREFIXES) or path.startswith('/admin'):
            if wants_json():
                return jsonify({"error": suspended_message(), "code": "account_suspended"}), 403
            flash(suspended_message(), 'error')
            return redirect('/login')
        return None
    if (needs_verification(user) and path.startswith(GATED_PREFIXES) and not path.startswith(UNVERIFIED_ALLOWED)
            and path != '/api/account'):
        if wants_json():
            return unverified_response()
        return redirect('/verify?next=' + quote(request.full_path.rstrip('?'), safe='/'))
    return None

# Pages listed in the sitemap: (path, template whose change date is used as lastmod); switched-off tools are left out
SITEMAP_PAGES = [('/', 'landing.html'), ('/pricing', 'pricing.html'), ('/docs', 'docs.html'), ('/signup', 'signup.html'),
                 ('/ai-detector', 'ai_detector.html'), ('/grammar-checker', 'grammar_checker.html'),
                 ('/plagiarism-checker', 'plagiarism.html'),
                 ('/ai-phrase-checker', 'tools_ai_phrases.html'), ('/word-counter', 'tools_word_counter.html'),
                 ('/privacy', 'privacy.html'), ('/terms', 'terms.html'), ('/refunds', 'refunds.html'),
                 ('/contact', 'contact.html')]
# Paths search engines shouldn't crawl (account pages, API endpoints, auth flows)
PRIVATE_PATHS = ['/editor', '/dashboard', '/api/', '/humanize', '/auth/', '/login/', '/logout', '/forgot-password',
                 '/verify-email', '/verify', '/admin', '/internal/', '/s/', '/offline']

TOOL_PATHS = {tool['href']: tool['id'] for tool in sitesettings.TOOLS}

@app.route('/robots.txt')
def robots_txt():
    # AdSense's crawler reads the pages that show ads to choose relevant ones, even when search engines may not
    adsense = ['', 'User-agent: Mediapartners-Google', 'Allow: /'] if ads.client() else []
    if not sitesettings.flag('allow_indexing'):
        # Site settings: search engines may not list the site
        return Response('\n'.join(['User-agent: *', 'Disallow: /'] + adsense) + '\n', mimetype='text/plain')
    lines = ['User-agent: *', 'Allow: /'] + [f'Disallow: {path}' for path in PRIVATE_PATHS]
    lines += seo.robots_lines(PRIVATE_PATHS, sitesettings.flag('allow_ai_crawlers'))
    lines += adsense + ['', f'Sitemap: {public_base_url()}/sitemap.xml']
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')

@app.route('/ads.txt')
def ads_txt():
    """Who may sell ads on this site (IAB ads.txt): Google AdSense with the publisher ID from the admin page."""
    text = ads.ads_txt()
    if text is None:
        return Response('Not found\n', status=404, mimetype='text/plain')
    response = Response(text, mimetype='text/plain')
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response

@app.route('/llms.txt')
def llms_txt():
    """A plain map of the site for AI assistants (llmstxt.org), from the same settings and numbers as the pages."""
    if not (sitesettings.flag('allow_indexing') and sitesettings.flag('allow_ai_crawlers')):
        abort(404)
    get = sitesettings.get
    base = public_base_url()
    free_words = engage.free_daily_words()
    facts = [
        f"{get('site_name')} rewrites AI-generated drafts in a natural voice (five tones, every change highlighted), "
        "and has free checkers: an AI detector, a grammar checker, a plagiarism checker, an AI phrase checker and a "
        "word counter. Everything runs on its own server, with no outside AI service, and text sent for rewriting is "
        "not stored.",
        '',
        '- The AI Humanizer is free with an account' + (f', up to {free_words:,} words a day' if free_words else '') +
        '; the Pro plan makes it and the checkers unlimited and includes the REST API, and students with a school '
        'email get a free year.',
        '- It does not promise that text will pass AI detectors: it rewrites wording and shows every change for review.',
        '- The AI detector gives a probability, not proof; each tool page shows the accuracy we measured for it.',
        '- Developers can use the REST API (POST /humanize and the checker endpoints) with an API key; see the docs.',
    ]
    pages = [
        ('Plans and API', [('Pricing', '/pricing', 'Free, Pro, the student plan and pay-as-you-go API requests, priced by region'),
                           ('API documentation', '/docs', 'Endpoints, parameters, limits, errors and code examples'),
                           ('OpenAPI specification', '/openapi.json', 'Machine-readable API description')]),
        ('Policies', [('Privacy policy', '/privacy', 'What is collected and what is never stored'),
                      ('Terms', '/terms', 'Terms of use'), ('Refunds', '/refunds', 'Refunds, cancellation and delivery')]),
    ]
    text = seo.llms_txt(site_url=base, name=get('site_name'), summary=get('meta_description') or get('tagline'),
                        tools=sitesettings.tools(), pages=pages, facts=facts, contact_email=get('contact_email'))
    response = Response(text, mimetype='text/plain')
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response

@app.route('/sitemap.xml')
def sitemap_xml():
    entries = []
    for path, template in SITEMAP_PAGES:
        if path in TOOL_PATHS and not sitesettings.tool_enabled(TOOL_PATHS[path]):
            continue
        modified = datetime.fromtimestamp(os.path.getmtime(os.path.join(BASE_DIR, 'templates', template)), timezone.utc)
        entries.append(f'  <url>\n    <loc>{xml_escape(public_base_url() + path)}</loc>\n'
                       f'    <lastmod>{modified:%Y-%m-%d}</lastmod>\n  </url>')
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + '\n'.join(entries) + '\n</urlset>\n')
    return Response(xml, mimetype='application/xml')

@app.route('/favicon.ico')
def favicon():
    uploaded = sitesettings.asset('favicon-ico')
    if uploaded:
        response = Response(uploaded['data'], mimetype=uploaded['mime'])
        response.headers['Cache-Control'] = 'public, max-age=86400'
        return response
    return send_from_directory(os.path.join(app.static_folder, 'img'), 'favicon.ico', max_age=7 * 86400)

@app.route('/site-assets/<name>.<any(png, ico):ext>')
def site_asset(name, ext):
    """An image uploaded on the admin page (Site tab). With the current ?v= it can be cached for a year."""
    file = sitesettings.asset(name)
    if file is None:
        abort(404)
    response = Response(file['data'], mimetype=file['mime'])
    response.headers['Cache-Control'] = ('public, max-age=31536000, immutable' if request.args.get('v') == file['hash']
                                         else 'public, max-age=300')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

def icon_src(name):
    """An app icon: the one made from the uploaded image, or the built-in one."""
    return sitesettings.asset_url(name) or asset(f'img/{name}.png')

@app.route('/site.webmanifest')
def web_manifest():
    """What lets browsers install the site as an app (with the service worker, engage.service_worker)."""
    get = sitesettings.get
    small = {'src': icon_src('icon-192'), 'sizes': '192x192', 'type': 'image/png'}
    shortcuts = [{'name': 'AI Humanizer', 'short_name': 'Humanizer', 'description': 'Humanize a text', 'url': '/editor',
                  'icons': [small]}]
    shortcuts += [{'name': tool['name'], 'short_name': tool['short'] if len(tool['name']) > 12 else tool['name'],
                   'url': tool['href'], 'icons': [small]} for tool in sitesettings.tools()]
    shortcuts.append({'name': 'Dashboard', 'short_name': 'Dashboard', 'url': '/dashboard', 'icons': [small]})
    manifest = {
        'id': '/',
        'name': get('site_name'),
        'short_name': get('short_name') or get('site_name'),
        'description': get('tagline') or get('meta_description'),
        'lang': 'en',
        'dir': 'ltr',
        'start_url': '/editor',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'any',
        'background_color': get('theme_color'),
        'theme_color': get('theme_color'),
        'categories': ['productivity', 'utilities', 'education'],
        'prefer_related_applications': False,
        'icons': [
            {'src': icon_src('icon-192'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': icon_src('icon-512'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': icon_src('icon-maskable-192'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'maskable'},
            {'src': icon_src('icon-maskable-512'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
        'shortcuts': shortcuts,
    }
    response = Response(json.dumps(manifest), mimetype='application/manifest+json')
    response.headers['Cache-Control'] = 'no-cache'
    return response

# ==========================================
#   PAGE ROUTES
# ==========================================

@app.route('/')
def landing():
    return render_template('landing.html', pricing=visitor_pricing())

@app.route('/pricing')
def pricing_page():
    return render_template('pricing.html', pricing=visitor_pricing())

@app.route('/terms')
def terms():
    return render_template('terms.html')

@app.route('/refunds')
def refunds():
    return render_template('refunds.html')

@app.route('/contact')
def contact():
    return render_template('contact.html')

@app.route('/editor')
@login_required
def home():
    return render_template('index.html')

@app.route('/login', methods=['GET', 'POST'])
@rate_limited('login')
def login():
    if request.method == 'POST':
        data = get_json_body()
        email = get_str(data, 'email')
        password = get_str(data, 'password', strip=False)

        if not email or not password:
            return jsonify({"success": False, "message": "Email and password are required"}), 400

        throttle_key = email.lower()
        now = utcnow()
        window_start = now - LOGIN_LOCKOUT_WINDOW

        conn = get_db()
        try:
            # Slow down password guessing: lock the account for a while after repeated failures
            recent_failures = conn.execute(
                'SELECT failed_at FROM login_failures WHERE email = ? AND failed_at > ? ORDER BY failed_at',
                (throttle_key, window_start)).fetchall()
            if len(recent_failures) >= MAX_LOGIN_FAILURES:
                unlock_at = db.to_datetime(recent_failures[-MAX_LOGIN_FAILURES]['failed_at']) + LOGIN_LOCKOUT_WINDOW
                minutes = max(1, math.ceil((unlock_at - now).total_seconds() / 60))
                return jsonify({"success": False, "message": f"Too many failed attempts. Try again in {minutes} minute(s)."}), 429

            # Any capitals: "Jane@Example.com" signs in as "jane@example.com" (an exact match first)
            user = conn.execute('SELECT * FROM users WHERE lower(email) = lower(?) ORDER BY (email = ?) DESC',
                                (email, email)).fetchone()
            if not user or not verify_password(user['password'], password):
                conn.execute('INSERT INTO login_failures (email, failed_at) VALUES (?, ?)', (throttle_key, now))
                conn.execute('DELETE FROM login_failures WHERE failed_at <= ?', (window_start,))
                conn.commit()
                return jsonify({"success": False, "message": "Invalid credentials"}), 401

            conn.execute('DELETE FROM login_failures WHERE email = ?', (throttle_key,))

            # Upgrade old SHA-256 hashes now that we have the plaintext password
            if is_legacy_password_hash(user['password']):
                conn.execute('UPDATE users SET password = ? WHERE id = ?', (hash_password(password), user['id']))
            conn.commit()
        finally:
            conn.close()

        if user['banned_at']:
            return jsonify({"success": False, "message": suspended_message()}), 403

        session.clear()
        session['user_id'] = user['id']
        session['username'] = user['username']
        session['avatar'] = user['avatar_url']   # set if the account was ever used with Google/GitHub
        if needs_verification(user):
            send_verification_code(user, force=False)
            return jsonify({"success": True, "message": "Enter the code we emailed you to finish signing in.",
                            "verify": True, "next": "/verify"})
        return jsonify({"success": True, "message": "Login successful"})

    return render_template('login.html')

@app.route('/signup', methods=['GET', 'POST'])
@rate_limited('signup')
def signup():
    if request.method == 'POST':
        data = get_json_body()
        username = get_str(data, 'username')
        email = get_str(data, 'email').lower()
        raw_password = get_str(data, 'password', strip=False)

        if not sitesettings.flag('signups_open'):
            return jsonify({"success": False, "message": SIGNUPS_CLOSED, "code": "signups_closed"}), 403
        if not username or not email or not raw_password:
            return jsonify({"success": False, "message": "All fields are required"}), 400
        if len(username) > 50:
            return jsonify({"success": False, "message": "Username must be 50 characters or fewer"}), 400
        if '@' not in email or len(email) > 254:
            return jsonify({"success": False, "message": "Please enter a valid email address"}), 400
        if len(raw_password) < MIN_PASSWORD_LENGTH:
            return jsonify({"success": False, "message": f"Password must be at least {MIN_PASSWORD_LENGTH} characters"}), 400
        if not turnstile_passed(get_str(data, 'turnstile_token')):
            return jsonify({"success": False, "message": "We couldn't confirm you're human. Please complete the check and try again.",
                            "turnstile_failed": True}), 400

        password = hash_password(raw_password)
        conn = get_db()
        try:
            if conn.execute('SELECT 1 FROM users WHERE lower(email) = ?', (email,)).fetchone():
                return jsonify({"success": False, "message": "Username or email already exists"}), 400
            user_id = conn.execute('INSERT INTO users (username, email, password, email_verified) VALUES (?, ?, ?, 0) RETURNING id',
                                   (username, email, password)).fetchone()['id']
            billing.record_referral(conn, user_id, session.get('ref'), utcnow())
            conn.commit()
        except db.IntegrityError:
            return jsonify({"success": False, "message": "Username or email already exists"}), 400
        finally:
            conn.close()

        # Signed in straight away; where verification is required, the account goes to /verify for its code
        session.clear()
        session['user_id'] = user_id
        session['username'] = username
        if verification_required():
            verify_sent = send_verification_code({'id': user_id, 'email': email, 'username': username}) == 'sent'
            message = (f"Account created. We sent a 6-digit code to {email}." if verify_sent else
                       "Account created, but we couldn't send the code. Ask for a new one on the next page.")
            return jsonify({"success": True, "message": message, "verify_sent": verify_sent, "next": "/verify"})
        return jsonify({"success": True, "message": "Account created successfully", "verify_sent": False, "next": "/editor"})

    return render_template('signup.html')

@app.route('/verify-email')
def verify_email():
    """Open the link from the confirmation email."""
    try:
        data = verify_serializer().loads(request.args.get('token', ''), max_age=int(VERIFY_LINK_LIFETIME.total_seconds()))
    except SignatureExpired:
        return render_template('verify_email.html', state='expired'), 400
    except BadSignature:
        return render_template('verify_email.html', state='invalid'), 400

    conn = get_db()
    reward = None
    try:
        # The link only counts for the address it was sent to
        user = conn.execute('SELECT id, email_verified FROM users WHERE id = ? AND lower(email) = lower(?)',
                            (data.get('uid'), data.get('email', ''))).fetchone()
        if user and not user['email_verified']:
            reward = mark_verified(conn, user['id'])
        conn.commit()
    finally:
        conn.close()
    engage.thank_referrer(reward)
    if not user:
        return render_template('verify_email.html', state='invalid'), 400
    return render_template('verify_email.html', state='verified', signed_in='user_id' in session)

@app.route('/api/account', methods=['GET'])
@login_required
def account_info():
    user = get_user(session['user_id'])
    if user is None:
        session.clear()
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    try:
        referral = billing.referral_summary(conn, user['id'])
        referral['words'] = engage.referral_words_summary(conn, user['id'])
        quota = engage.allowance(conn, user, utcnow())
    finally:
        conn.close()
    referral['url'] = f"{public_base_url()}/signup?ref={referral['code']}" if referral['code'] else None
    return jsonify({
        "username": user['username'], "email": user['email'],
        "email_verified": bool(user['email_verified']), "verification_required": verification_required(),
        "has_password": accounts.signs_in_with_password(user), "referral": referral, "quota": quota,
    })

@app.route('/api/account/resend-verification', methods=['POST'])
@login_required
def resend_verification():
    retry_after = limiter.hit(f"verify_email:{session['user_id']}", *RATE_LIMITS['verify_email'])
    if retry_after:
        return too_many_requests(retry_after)
    user = get_user(session['user_id'])
    if user is None or user['email_verified']:
        return jsonify({"success": True, "message": "Your email address is already verified."})
    if send_verification_code(user) != 'sent':
        return jsonify({"success": False, "error": "We couldn't send the email. Please try again later."}), 503
    return jsonify({"success": True, "message": f"We sent a new code to {user['email']}."})

@app.route('/verify')
@login_required
def verify_page():
    """Enter the emailed code. A code is sent on the way in if the account has no live one."""
    user = get_user(session['user_id'])
    next_page = safe_next(request.args.get('next')) or '/editor'
    if next_page.startswith('/verify'):
        next_page = '/editor'
    if user is None:
        return redirect('/login')
    if not needs_verification(user):
        return redirect(next_page)
    outcome = send_verification_code(user, force=False)
    return render_template('verify_code.html', email=user['email'], next_page=next_page, send_failed=outcome == 'failed',
                           minutes=int(EMAIL_CODE_LIFETIME.total_seconds() // 60))

@app.route('/api/account/verify', methods=['POST'])
@login_required
def verify_code():
    retry_after = limiter.hit(f"verify_code:{session['user_id']}", *RATE_LIMITS['verify_code'])
    if retry_after:
        return too_many_requests(retry_after)
    code = re.sub(r'\D', '', get_str(get_json_body(), 'code'))
    user = get_user(session['user_id'])
    if user is None:
        return jsonify({"error": "Unauthorized"}), 401
    if user['email_verified']:
        return jsonify({"success": True, "message": "Your email address is already verified."})
    if len(code) != 6:
        return jsonify({"success": False, "message": "Enter the 6-digit code from the email."}), 400
    conn = get_db()
    try:
        row = conn.execute('SELECT * FROM email_codes WHERE user_id = ?', (user['id'],)).fetchone()
        if row is None or db.to_datetime(row['expires_at']) <= utcnow():
            return jsonify({"success": False, "message": "This code has expired. Send a new one."}), 400
        if not hmac.compare_digest(row['code_hash'], code_digest(user['id'], code)):
            # A few guesses only, so the 6-digit code can't be brute-forced
            attempts = row['attempts'] + 1
            if attempts >= MAX_EMAIL_CODE_ATTEMPTS:
                conn.execute('DELETE FROM email_codes WHERE user_id = ?', (user['id'],))
                conn.commit()
                return jsonify({"success": False, "message": "Too many wrong codes. Send a new one."}), 400
            conn.execute('UPDATE email_codes SET attempts = ? WHERE user_id = ?', (attempts, user['id']))
            conn.commit()
            return jsonify({"success": False, "message": "That code isn't right. Check the email and try again."}), 400
        reward = mark_verified(conn, user['id'])
        conn.commit()
    finally:
        conn.close()
    engage.thank_referrer(reward)
    return jsonify({"success": True, "message": "Email verified. Welcome aboard!"})

@app.route('/forgot-password')
def forgot_password_page():
    return render_template('forgot_password.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

@app.route('/auth/logout', methods=['POST'])
def auth_logout():
    session.clear()
    return jsonify({"success": True})

@app.route('/auth/check')
def check_auth():
    if 'user_id' in session:
        return jsonify({"authenticated": True, "username": session.get('username')})
    else:
        return jsonify({"authenticated": False}), 401

@app.route('/healthz')
def healthz():
    return 'ok'

@app.route('/docs')
def docs():
    return render_template('docs.html', limits=RATE_LIMITS, job_minutes=JOB_LIFETIME // 60,
                           share_days=engage.SHARE_LIFETIME.days, max_shares=engage.MAX_SHARES,
                           tools_max=engage.MAX_TEXT, stats_max=engage.MAX_STATS_TEXT,
                           feedback_reasons=engage.FEEDBACK_REASONS, max_batch_items=MAX_BATCH_ITEMS,
                           max_batch_chars=MAX_BATCH_CHARS, max_text=MAX_TEXT_LENGTH, checks=checks.api_info(),
                           check_per_minute=checks.API_PER_MINUTE,
                           checks_thresholds={'ai': checks.AI_AT, 'human': checks.HUMAN_BELOW,
                                              'short_words': checks.SHORT_WORDS, 'short_ai': checks.SHORT_AI_AT,
                                              'short_human': checks.SHORT_HUMAN_BELOW},
                           meaning_check=paraphraser.entailment_available())

@app.route('/privacy')
def privacy():
    return render_template('privacy.html')

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html')

# ==========================================
#   AUTH ROUTES: SOCIAL LOGIN (GOOGLE & GITHUB)
# ==========================================

class OAuthProfileError(Exception):
    """A provider answered, but the account can't be used (message is shown to the user)."""

def safe_avatar_url(url):
    """A profile picture address from Google or GitHub, if it's https on their image servers (the only
    hosts the CSP allows); anything else is ignored and the initial is shown instead."""
    if not isinstance(url, str) or len(url) > 500:
        return None
    parsed = urlparse(url)
    host = parsed.hostname or ''
    if parsed.scheme != 'https' or not any(host == h or (h.startswith('*.') and host.endswith(h[1:])) for h in AVATAR_HOSTS):
        return None
    return url

def get_oauth_profile(provider):
    """Finish the OAuth exchange and return (provider_user_id, verified_email, display_name, avatar_url)."""
    client = oauth.create_client(provider)
    token = client.authorize_access_token()

    if provider == 'google':
        info = token.get('userinfo') or client.userinfo(token=token)
        if not info.get('email') or not info.get('email_verified'):
            raise OAuthProfileError("Your Google account's email address isn't verified.")
        return (str(info['sub']), info['email'], info.get('name') or info['email'].split('@')[0],
                safe_avatar_url(info.get('picture')))

    user_resp = client.get('user', token=token)
    user_resp.raise_for_status()
    profile = user_resp.json()
    emails_resp = client.get('user/emails', token=token)
    emails_resp.raise_for_status()
    email = next((e['email'] for e in emails_resp.json() if e.get('primary') and e.get('verified')), None)
    if not email:
        raise OAuthProfileError('Add a verified primary email to your GitHub account, then try again.')
    return str(profile['id']), email, profile.get('login') or email.split('@')[0], safe_avatar_url(profile.get('avatar_url'))

def unique_username(conn, name):
    base = re.sub(r'[^A-Za-z0-9_.-]+', '_', name).strip('_.-')[:40] or 'user'
    candidate, n = base, 1
    while conn.execute('SELECT 1 FROM users WHERE username = ?', (candidate,)).fetchone():
        n += 1
        candidate = f'{base}{n}'
    return candidate

def find_or_create_oauth_user(provider, provider_user_id, email, display_name, referral_code=None, avatar_url=None):
    conn = get_db()

    def with_avatar(user):
        # Keep the picture from the latest Google/GitHub sign-in (people change them)
        if avatar_url and user['avatar_url'] != avatar_url:
            conn.execute('UPDATE users SET avatar_url = ? WHERE id = ?', (avatar_url, user['id']))
            conn.commit()
            user = conn.execute('SELECT * FROM users WHERE id = ?', (user['id'],)).fetchone()
        return user

    reward = None
    try:
        user = conn.execute('''SELECT u.* FROM oauth_accounts o JOIN users u ON u.id = o.user_id
                               WHERE o.provider = ? AND o.provider_user_id = ?''',
                            (provider, provider_user_id)).fetchone()
        if user:
            return with_avatar(user)

        # Providers only give us verified emails, so it's safe to link to a matching account
        user = conn.execute('SELECT * FROM users WHERE lower(email) = lower(?)', (email,)).fetchone()
        if user and not user['email_verified']:
            # Someone may have signed up with this address without owning it; their password stops working
            conn.execute('UPDATE users SET password = ? WHERE id = ?', (OAUTH_ONLY_PASSWORD, user['id']))
            reward = mark_verified(conn, user['id'])
            user = conn.execute('SELECT * FROM users WHERE id = ?', (user['id'],)).fetchone()
        if not user and not sitesettings.flag('signups_open'):
            return None
        if not user:
            new_id = conn.execute('INSERT INTO users (username, email, password, email_verified) VALUES (?, ?, ?, 1) RETURNING id',
                                  (unique_username(conn, display_name), email.lower(), OAUTH_ONLY_PASSWORD)).fetchone()['id']
            billing.record_referral(conn, new_id, referral_code, utcnow())
            reward = engage.reward_referral_words(conn, new_id, utcnow())
            user = conn.execute('SELECT * FROM users WHERE id = ?', (new_id,)).fetchone()

        conn.execute('INSERT INTO oauth_accounts (user_id, provider, provider_user_id, email) VALUES (?, ?, ?, ?)',
                     (user['id'], provider, provider_user_id, email))
        conn.commit()
        with app.app_context():
            engage.thank_referrer(reward)
        return with_avatar(user)
    finally:
        conn.close()

@app.route('/login/<any(google, github):provider>')
def oauth_login(provider):
    if provider not in OAUTH_PROVIDERS:
        logger.warning('%s sign-in is not configured: set %s_CLIENT_ID and %s_CLIENT_SECRET',
                       OAUTH_NAMES[provider], provider.upper(), provider.upper())
        flash(f"Sign in with {OAUTH_NAMES[provider]} isn't set up yet. Use your email and password for now.", 'error')
        return redirect('/login')

    session['login_next'] = safe_next(request.args.get('next'))
    # From SITE_URL when set, so it stays https:// even if the host's proxy doesn't say the visit was HTTPS
    redirect_uri = public_base_url() + url_for('oauth_callback', provider=provider)
    return oauth.create_client(provider).authorize_redirect(redirect_uri)

@app.route('/login/<any(google, github):provider>/callback')
def oauth_callback(provider):
    name = OAUTH_NAMES[provider]
    if provider not in OAUTH_PROVIDERS:
        return redirect('/login')
    if request.args.get('error'):
        flash(f'{name} sign-in was cancelled.', 'error')
        return redirect('/login')

    try:
        provider_user_id, email, display_name, avatar_url = get_oauth_profile(provider)
    except OAuthProfileError as e:
        flash(str(e), 'error')
        return redirect('/login')
    except Exception as e:
        logger.error('%s sign-in failed: %s at %s', name, type(e).__name__, error_location(e))
        flash(f"{name} sign-in didn't complete. Please try again.", 'error')
        return redirect('/login')

    user = find_or_create_oauth_user(provider, provider_user_id, email, display_name, session.get('ref'), avatar_url)
    if user is None:
        flash(SIGNUPS_CLOSED, 'error')
        return redirect('/login')
    if user['banned_at']:
        session.clear()
        flash(suspended_message(), 'error')
        return redirect('/login')
    next_page = safe_next(session.get('login_next'))
    session.clear()
    session['user_id'] = user['id']
    session['username'] = user['username']
    session['avatar'] = user['avatar_url']
    return redirect(next_page or '/editor')

# ==========================================
#   API ROUTES: FORGOT PASSWORD (OTP)
# ==========================================

@app.route('/api/send-otp', methods=['POST'])
@rate_limited('send_otp')
def send_otp():
    email = get_str(get_json_body(), 'email').lower()
    if not email:
        return jsonify({"success": False, "message": "Email is required."}), 400

    # Same reply whether or not the account exists, so emails can't be probed
    generic_reply = {"success": True, "message": "If this email exists, an OTP has been sent."}

    conn = get_db()
    try:
        # 1. Check if user exists
        user = conn.execute('SELECT * FROM users WHERE lower(email) = ?', (email,)).fetchone()

        if not user:
            return jsonify(generic_reply)

        # 2. Don't resend within the cooldown (stops email flooding and attempt resets)
        now = utcnow()
        record = conn.execute('SELECT expires_at FROM password_resets WHERE email = ?', (email,)).fetchone()
        if record and now - (db.to_datetime(record['expires_at']) - OTP_LIFETIME) < OTP_RESEND_COOLDOWN:
            return jsonify(generic_reply)

        # 3. Generate OTP with a cryptographically secure generator
        otp = f"{secrets.randbelow(1000000):06d}"

        # 4. Save OTP (replacing any earlier code for this email)
        conn.execute('''INSERT INTO password_resets (email, otp, expires_at, attempts) VALUES (?, ?, ?, 0)
                        ON CONFLICT (email) DO UPDATE
                        SET otp = excluded.otp, expires_at = excluded.expires_at, attempts = 0''',
                     (email, otp, now + OTP_LIFETIME))
        conn.commit()

        # 5. Send Email
        if send_otp_email(user['email'], otp):
            return jsonify(generic_reply)

        conn.execute('DELETE FROM password_resets WHERE email = ?', (email,))
        conn.commit()
        return jsonify({"success": False, "message": "Failed to send email. Please try again later."}), 500
    finally:
        conn.close()

@app.route('/api/reset-password', methods=['POST'])
@rate_limited('reset_password')
def reset_password_logic():
    data = get_json_body()
    email = get_str(data, 'email').lower()
    otp = get_str(data, 'otp')
    new_password = get_str(data, 'new_password', strip=False)

    if not email or not otp or not new_password:
        return jsonify({"success": False, "message": "All fields are required."}), 400
    if len(new_password) < MIN_PASSWORD_LENGTH:
        return jsonify({"success": False, "message": f"Password must be at least {MIN_PASSWORD_LENGTH} characters."}), 400

    conn = get_db()

    try:
        # 1. Verify OTP
        record = conn.execute('SELECT * FROM password_resets WHERE email = ?', (email,)).fetchone()

        if not record:
            return jsonify({"success": False, "message": "Invalid or expired code. Request a new one."}), 400

        if utcnow() > db.to_datetime(record['expires_at']):
            conn.execute('DELETE FROM password_resets WHERE email = ?', (email,))
            conn.commit()
            return jsonify({"success": False, "message": "OTP has expired."}), 400

        if not hmac.compare_digest(otp, record['otp']):
            # Limit guesses so the 6-digit code can't be brute-forced
            attempts = record['attempts'] + 1
            if attempts >= MAX_OTP_ATTEMPTS:
                conn.execute('DELETE FROM password_resets WHERE email = ?', (email,))
                conn.commit()
                return jsonify({"success": False, "message": "Too many wrong attempts. Request a new code."}), 400
            conn.execute('UPDATE password_resets SET attempts = ? WHERE email = ?', (attempts, email))
            conn.commit()
            return jsonify({"success": False, "message": "Invalid OTP."}), 400

        # 2. Update Password (the code reached this inbox, so the address is verified too)
        conn.execute('UPDATE users SET password = ? WHERE lower(email) = ?', (hash_password(new_password), email))
        reward = None
        for user in conn.execute('SELECT id, email_verified FROM users WHERE lower(email) = ?', (email,)).fetchall():
            if not user['email_verified']:
                reward = mark_verified(conn, user['id']) or reward

        # 3. Delete OTP (Prevents reuse)
        conn.execute('DELETE FROM password_resets WHERE email = ?', (email,))

        # 4. Lift any login lockout so the owner can sign in right away
        conn.execute('DELETE FROM login_failures WHERE email = ?', (email.lower(),))

        # Commit everything
        conn.commit()
        engage.thank_referrer(reward)

        return jsonify({"success": True, "message": "Password reset successfully!"})

    except Exception as e:
        logger.error('Password reset failed: %s at %s', type(e).__name__, error_location(e))
        return jsonify({"success": False, "message": "Server error."}), 500

    finally:
        conn.close()

# ==========================================
#   API ROUTES: DASHBOARD & USAGE
# ==========================================

@app.route('/api/keys', methods=['GET'])
@login_required
def get_api_keys():
    user_id = session['user_id']
    conn = get_db()
    try:
        keys = conn.execute('SELECT * FROM api_keys WHERE user_id = ? AND is_active = 1 ORDER BY created_at DESC',
                            (user_id,)).fetchall()
    finally:
        conn.close()

    keys_list = []
    for key in keys:
        keys_list.append({
            "id": key['id'],
            "name": key['key_name'],
            "key_preview": (key['key_prefix'] or 'hmnz_') + '…',
            "created_at": db.timestamp_str(key['created_at'])
        })
    return jsonify({"keys": keys_list})

@app.route('/api/keys', methods=['POST'])
@login_required
def create_api_key_endpoint():
    key_name = get_str(get_json_body(), 'name')[:50] or 'My API Key'
    user_id = session['user_id']
    if needs_verification(get_user(user_id)):
        return unverified_response()
    api_key = generate_api_key()

    conn = get_db()
    try:
        conn.execute('INSERT INTO api_keys (user_id, key_name, api_key, key_prefix) VALUES (?, ?, ?, ?)',
                     (user_id, key_name, hash_api_key(api_key), api_key[:12]))
        conn.commit()
    finally:
        conn.close()

    # The raw key is returned only here; the database keeps just its hash
    return jsonify({
        "success": True,
        "key": {
            "name": key_name,
            "api_key": api_key,
            "created_at": utcnow().strftime("%Y-%m-%d")
        }
    })

@app.route('/api/keys/<int:key_id>', methods=['DELETE'])
@login_required
def delete_api_key_endpoint(key_id):
    user_id = session['user_id']
    conn = get_db()
    try:
        # Deactivate rather than delete, so past usage still counts in the dashboard stats
        cursor = conn.execute('UPDATE api_keys SET is_active = 0 WHERE id = ? AND user_id = ? AND is_active = 1',
                              (key_id, user_id))
        conn.commit()
    finally:
        conn.close()
    if cursor.rowcount == 0:
        return jsonify({"success": False, "error": "Key not found"}), 404
    return jsonify({"success": True})

@app.route('/api/usage', methods=['GET'])
@login_required
def get_dashboard_stats():
    user_id = session['user_id']
    conn = get_db()
    try:
        stats = conn.execute('''
            SELECT
                COUNT(*) as total_requests,
                SUM(CASE WHEN u.status = 'success' THEN 1 ELSE 0 END) as successful_requests,
                AVG(u.response_time) as avg_latency
            FROM api_usage u
            JOIN api_keys k ON u.api_key_id = k.id
            WHERE k.user_id = ?
        ''', (user_id,)).fetchone()

        logs_data = conn.execute('''
            SELECT u.timestamp, u.endpoint, u.status, u.response_time
            FROM api_usage u
            JOIN api_keys k ON u.api_key_id = k.id
            WHERE k.user_id = ?
            ORDER BY u.timestamp DESC LIMIT 10
        ''', (user_id,)).fetchall()
    finally:
        conn.close()

    total_req = stats['total_requests'] or 0
    avg_lat = round(float(stats['avg_latency']), 2) if stats['avg_latency'] else 0
    success_rate = f"{round(stats['successful_requests'] / total_req * 100, 1):g}%" if total_req else "N/A"

    return jsonify({
        "stats": {
            "total_requests": total_req,
            "success_rate": success_rate,
            "avg_latency_ms": avg_lat
        },
        "logs": [
            {
                "timestamp": db.timestamp_str(log['timestamp']),
                "endpoint": log['endpoint'],
                "status_code": 200 if log['status'] == 'success' else 500,
                "latency_ms": round(log['response_time'] or 0, 2)
            } for log in logs_data
        ]
    })

@app.route('/api/usage/daily', methods=['GET'])
@login_required
def daily_usage():
    """API requests per day (UTC) and per key, for the dashboard chart."""
    try:
        days = min(90, max(7, int(request.args.get('days', 30))))
    except ValueError:
        days = 30
    today = utcnow().date()
    first_day = today - timedelta(days=days - 1)
    conn = get_db()
    try:
        rows = conn.execute('''
            SELECT DATE(u.timestamp) AS day, k.id AS key_id, k.key_name, k.is_active, COUNT(*) AS requests,
                   SUM(CASE WHEN u.status = 'success' THEN 0 ELSE 1 END) AS errors
            FROM api_usage u JOIN api_keys k ON u.api_key_id = k.id
            WHERE k.user_id = ? AND u.timestamp >= ?
            GROUP BY DATE(u.timestamp), k.id, k.key_name, k.is_active
        ''', (session['user_id'], datetime.combine(first_day, datetime.min.time()))).fetchall()
    finally:
        conn.close()

    labels = [(first_day + timedelta(days=i)).isoformat() for i in range(days)]
    position = {day: i for i, day in enumerate(labels)}
    totals, errors, keys = [0] * days, [0] * days, {}
    for row in rows:
        i = position.get(str(row['day'])[:10])
        if i is None:
            continue
        key = keys.setdefault(row['key_id'], {"id": row['key_id'], "name": row['key_name'],
                                               "active": bool(row['is_active']), "counts": [0] * days, "total": 0})
        key['counts'][i] += row['requests']
        key['total'] += row['requests']
        totals[i] += row['requests']
        errors[i] += row['errors'] or 0
    return jsonify({"days": labels, "totals": totals, "errors": errors,
                    "keys": sorted(keys.values(), key=lambda k: -k['total'])})

@app.route('/api/quota', methods=['GET'])
def api_quota():
    """What the account has left, without using any of it: API plan requests and top-up requests, and the editor's
    free and bonus words. With an API key or a signed-in session."""
    user_id, api_key_id, error = request_account()
    if error:
        return error
    retry_after = limiter.hit(f"quota:{f'key:{api_key_id}' if api_key_id else f'user:{user_id}'}", *RATE_LIMITS['account_api'])
    if retry_after:
        return too_many_requests(retry_after)
    status = billing.account_status(user_id, utcnow())
    plan = status['plan']
    fields = ('id', 'name', 'cycle', 'requests_limit', 'requests_used', 'requests_remaining', 'period_end', 'active')
    return jsonify({
        "api": {
            "plan": {k: plan[k] for k in fields} if plan else None,
            "credits": status['credits'],
            "requests_available": (plan['requests_remaining'] if plan and plan['active'] else 0) + status['credits'],
        },
        "editor": engage.quota_for(user_id),
    })

@app.route('/openapi.json', methods=['GET'])
def openapi_spec():
    """The API as an OpenAPI 3.1 document, for Postman, Insomnia or client generators."""
    response = jsonify(api_spec.build(
        public_base_url(), tones=list(TONES), max_text=MAX_TEXT_LENGTH, max_batch_items=MAX_BATCH_ITEMS,
        max_batch_chars=MAX_BATCH_CHARS, deep_rewrite_max=paraphraser.MAX_CHARS,
        deep_rewrite_available=humanizer.deep_rewrite_available(), rate_limits=RATE_LIMITS,
        job_lifetime=JOB_LIFETIME, tools_max=engage.MAX_TEXT, stats_max=engage.MAX_STATS_TEXT,
        share_days=engage.SHARE_LIFETIME.days, feedback_reasons=list(engage.FEEDBACK_REASONS),
        site_name=site_name(), checks=checks.api_info()))
    response.headers['Cache-Control'] = 'public, max-age=600'
    return response

# ==========================================
#   API ROUTES: BILLING (RAZORPAY)
# ==========================================

@app.route('/api/billing/status', methods=['GET'])
@login_required
def billing_status():
    return jsonify(billing.account_status(session['user_id'], utcnow()))

def requested_product(data):
    # 'product' since yearly plans and top-ups; older pages sent 'plan'
    return get_str(data, 'product') or get_str(data, 'plan')

@app.route('/api/billing/quote', methods=['POST'])
@login_required
@rate_limited('coupon')
def billing_quote():
    """Price after a coupon, so the pricing page can show the discount before checkout."""
    data = get_json_body()
    country, _ = visitor_country()
    try:
        quote = billing.quote(requested_product(data), country, get_str(data, 'coupon'), session['user_id'], utcnow())
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(quote)

@app.route('/api/billing/coupon', methods=['POST'])
@login_required
@rate_limited('coupon')
def billing_coupon():
    """Check a coupon code; the pricing page shows the discount on the products it applies to."""
    try:
        return jsonify(billing.coupon_info(get_str(get_json_body(), 'coupon'), session['user_id'], utcnow()))
    except billing.CouponError as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/billing/order', methods=['POST'])
@login_required
@rate_limited('billing')
def create_billing_order():
    if not billing.is_enabled():
        return jsonify({"error": "Payments aren't available yet. Please check back soon."}), 503
    data = get_json_body()
    product_id = requested_product(data)
    if product_id not in billing.PRODUCTS:
        return jsonify({"error": "Unknown plan."}), 400
    user = get_user(session['user_id'])
    if needs_verification(user):
        return unverified_response()

    country, _ = visitor_country()
    try:
        order = billing.create_order(session['user_id'], product_id, country, utcnow(), get_str(data, 'coupon'))
    except (billing.CouponError, billing.NotOnSale) as e:
        return jsonify({"error": str(e)}), 400
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 502

    if order.get('free'):
        return jsonify({**order, "success": True, **billing.account_status(session['user_id'], utcnow())})
    order['description'] = billing.PRODUCTS[product_id]['description']
    order['prefill'] = {'name': user['username'], 'email': user['email']} if user else {}
    return jsonify(order)

@app.route('/api/billing/subscribe', methods=['POST'])
@login_required
@rate_limited('billing')
def create_billing_subscription():
    """Start auto-renewal for a plan (Razorpay Subscriptions: card or UPI AutoPay)."""
    if not billing.autopay_enabled():
        return jsonify({"error": "Auto-renewal isn't available yet. You can still buy a plan for 30 days or a year."}), 503
    data = get_json_body()
    if get_str(data, 'coupon'):
        return jsonify({"error": "Coupons can't be combined with auto-renewal. Turn off auto-renew to use one."}), 400
    user = get_user(session['user_id'])
    if needs_verification(user):
        return unverified_response()

    country, _ = visitor_country()
    try:
        subscription = billing.create_autopay(session['user_id'], requested_product(data), country, utcnow())
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 400
    subscription['description'] = billing.PRODUCTS[subscription['product']]['description'] + ', renews automatically'
    subscription['prefill'] = {'name': user['username'], 'email': user['email']}
    return jsonify(subscription)

@app.route('/api/billing/verify-subscription', methods=['POST'])
@login_required
def verify_billing_subscription():
    data = get_json_body()
    payment_id = get_str(data, 'razorpay_payment_id')
    subscription_id = get_str(data, 'razorpay_subscription_id')
    signature = get_str(data, 'razorpay_signature')
    if not (payment_id and subscription_id and signature) or \
            not billing.verify_subscription_signature(payment_id, subscription_id, signature):
        return jsonify({"error": "We couldn't verify this payment."}), 400

    conn = get_db()
    try:
        sub = conn.execute('SELECT user_id FROM autopay_subscriptions WHERE razorpay_subscription_id = ?',
                           (subscription_id,)).fetchone()
    finally:
        conn.close()
    if not sub or sub['user_id'] != session['user_id']:
        return jsonify({"error": "Subscription not found."}), 404

    try:
        payment = billing.razorpay_request('GET', f'/payments/{payment_id}')
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 502
    if payment.get('status') != 'captured':
        # The subscription.charged webhook grants the plan once the first charge settles
        return jsonify({"error": "Auto-renewal is set up. Your plan will activate as soon as the first payment completes."}), 409
    billing.record_subscription_charge(subscription_id, payment, utcnow())
    return jsonify({"success": True, **billing.account_status(session['user_id'], utcnow())})

@app.route('/api/billing/autopay/cancel', methods=['POST'])
@login_required
def cancel_billing_autopay():
    data = request.get_json(silent=True)
    family = data.get('family', 'api') if isinstance(data, dict) else 'api'
    if family not in billing.FAMILIES:
        return jsonify({"error": "Unknown plan."}), 400
    try:
        billing.cancel_autopay(session['user_id'], utcnow(), family)
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"success": True, **billing.account_status(session['user_id'], utcnow())})

@app.route('/api/billing/profile', methods=['GET', 'POST'])
@login_required
def billing_profile():
    """Business name, GSTIN and state printed on invoices."""
    conn = get_db()
    try:
        if request.method == 'POST':
            data = get_json_body()
            error = invoices.save_profile(conn, session['user_id'], get_str(data, 'business_name'), get_str(data, 'gstin'),
                                          get_str(data, 'state_code'), get_str(data, 'address'), utcnow())
            if error:
                return jsonify({"error": error}), 400
            conn.commit()
        profile = invoices.get_profile(conn, session['user_id'])
    finally:
        conn.close()
    return jsonify({"profile": profile, "states": invoices.STATES, "gst_invoices": bool(invoices.seller_gstin())})

@app.route('/api/billing/invoices/<int:invoice_id>.pdf', methods=['GET'])
@login_required
def download_invoice(invoice_id):
    owner = None if admin.current_admin() else session['user_id']
    result = invoices.pdf_for(invoice_id, owner)
    if result is None:
        return jsonify({"error": "Invoice not found."}), 404
    filename, pdf = result
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'inline; filename="{filename}"'})

def after_payment(payment_id, extras):
    """Runs once per completed purchase: issue the invoice, email the receipt, thank the referrer."""
    if not has_app_context():
        # Payments fulfilled from a script or worker still render their emails
        with app.app_context():
            return after_payment(payment_id, extras)
    conn = get_db()
    try:
        payment = conn.execute('''SELECT p.*, u.username, u.email FROM payments p JOIN users u ON u.id = p.user_id
                                  WHERE p.id = ?''', (payment_id,)).fetchone()
    finally:
        conn.close()
    product = billing.PRODUCTS.get(payment['plan_id'], {'name': payment['plan_id'], 'description': payment['plan_id']})
    invoice = invoices.create_invoice(payment_id, product['description'])
    attachments = []
    if invoice is not None:
        try:
            attachments.append(invoices.pdf_for(invoice['id']) + ('application/pdf',))
        except Exception as e:
            logger.error('Invoice PDF for payment %s failed: %s at %s', payment_id, type(e).__name__, error_location(e))
    mailer.send(payment['email'], f'Your {site_name()} receipt', 'receipt', attachments=attachments,
                username=payment['username'], product_name=product['name'],
                amount=billing.format_price(payment['amount'], payment['currency']),
                paid_date=db.to_datetime(payment['paid_at']).strftime('%d %b %Y'),
                invoice_number=invoice['number'] if invoice else None, dashboard_url=f'{public_base_url()}/dashboard')

    reward = extras.get('referral_reward')
    if reward:
        referrer = get_user(reward['referrer_id'])
        if referrer:
            mailer.send(referrer['email'], f"You earned {reward['credits']:,} free API requests", 'referral_reward',
                        username=referrer['username'], credits=f"{reward['credits']:,}", dashboard_url=f'{public_base_url()}/dashboard')

billing.on_paid.append(after_payment)

@app.route('/api/billing/verify', methods=['POST'])
@login_required
def verify_billing_payment():
    data = get_json_body()
    order_id = get_str(data, 'razorpay_order_id')
    payment_id = get_str(data, 'razorpay_payment_id')
    signature = get_str(data, 'razorpay_signature')
    if not (order_id and payment_id and signature) or not billing.verify_payment_signature(order_id, payment_id, signature):
        return jsonify({"error": "We couldn't verify this payment."}), 400

    conn = get_db()
    try:
        order = conn.execute('SELECT user_id, amount, currency FROM payments WHERE razorpay_order_id = ?',
                             (order_id,)).fetchone()
    finally:
        conn.close()
    if not order or order['user_id'] != session['user_id']:
        return jsonify({"error": "Order not found."}), 404

    try:
        payment = billing.capture_if_needed(payment_id, order['amount'], order['currency'])
    except billing.PaymentError as e:
        return jsonify({"error": str(e)}), 502
    if payment.get('status') != 'captured' or payment.get('order_id') != order_id:
        return jsonify({"error": "The payment hasn't completed yet. If you were charged, your plan will activate shortly."}), 409

    billing.fulfil_payment(order_id, payment_id, utcnow(), payment.get('amount'), payment.get('currency'))
    return jsonify({"success": True, **billing.account_status(session['user_id'], utcnow())})

@app.route('/api/billing/webhook', methods=['POST'])
def razorpay_webhook():
    # Razorpay confirms paid orders here too, in case the browser closed before /verify ran
    body = request.get_data()
    if not billing.verify_webhook_signature(body, request.headers.get('X-Razorpay-Signature')):
        return jsonify({"error": "Invalid signature"}), 400
    try:
        event = json.loads(body or b'{}')
    except ValueError:
        return jsonify({"error": "Invalid JSON"}), 400
    name = event.get('event', '')
    payload = event.get('payload', {})
    payment = payload.get('payment', {}).get('entity', {})
    subscription = payload.get('subscription', {}).get('entity', {})

    if name in ('order.paid', 'payment.captured'):
        # Auto-renewal charges also fire these, for orders Razorpay created itself; subscription.charged handles them
        if payment.get('order_id') and payment.get('id') and payment.get('status') == 'captured' and not payment.get('invoice_id'):
            billing.fulfil_payment(payment['order_id'], payment['id'], utcnow(), payment.get('amount'), payment.get('currency'))
    elif name == 'subscription.charged':
        if subscription.get('id') and payment.get('id') and payment.get('status') == 'captured':
            billing.record_subscription_charge(subscription['id'], payment, utcnow())
    elif name.startswith('subscription.') and subscription.get('id') and subscription.get('status'):
        # activated, authenticated, pending (charge failing, retrying), halted (retries exhausted), cancelled, completed
        billing.update_autopay_status(subscription['id'], subscription['status'], utcnow())
    return jsonify({"status": "ok"})

def plan_required_response(subscription):
    """402 telling an API client why the request wasn't allowed and where to fix it."""
    pricing_url = f'{public_base_url()}/pricing#pro'
    if subscription is None or subscription['plan_id'] in (billing.TRIAL_PLAN, billing.NO_PLAN):
        message = f'The REST API needs a paid plan (Pro) or pay-as-you-go requests. Choose one at {pricing_url}'
    elif db.to_datetime(subscription['period_end']) <= utcnow():
        message = f'Your plan has expired. Renew Pro or buy pay-as-you-go requests at {pricing_url}'
    else:
        message = f'Your plan has used all its API requests for now. Buy pay-as-you-go requests at {pricing_url}'
    return jsonify({"error": message, "code": "plan_required"}), 402

def send_quota_warning(user_id, row):
    user = get_user(user_id)
    if user is None:
        return
    mailer.send(user['email'], f"You've used 80% of your {site_name()} API requests", 'quota_warning',
                username=user['username'], plan_name=billing.plan_label(row['plan_id']),
                used=f"{row['requests_used']:,}", limit=f"{row['requests_limit']:,}", pricing_url=f'{public_base_url()}/pricing#api')

def quota_headers(response, charge):
    row = charge.row
    plan_left = max(0, row['requests_limit'] - row['requests_used']) if db.to_datetime(row['period_end']) > utcnow() else 0
    response.headers['X-Quota-Limit'] = str(row['requests_limit'])
    response.headers['X-Quota-Remaining'] = str(plan_left)
    response.headers['X-Credits-Remaining'] = str(row['credits'])
    return response

# ==========================================
#   SCHEDULED TASKS
# ==========================================

@app.route('/internal/tasks', methods=['POST'])
def scheduled_tasks():
    """Daily jobs, called by .github/workflows/daily-tasks.yml with the CRON_SECRET bearer token."""
    supplied = request.headers.get('Authorization', '').removeprefix('Bearer ').strip()
    if not CRON_SECRET or not hmac.compare_digest(supplied, CRON_SECRET):
        return error_response(404, "We couldn't find that page.")

    sent = 0
    for row in billing.claim_expiry_reminders(utcnow()):
        pro = row['plan_id'] == billing.PRO_PLAN
        sent += bool(mailer.send(row['email'], f"Your {site_name()} {'Pro' if pro else 'API'} plan ends soon", 'plan_expiring',
                                 username=row['username'], plan_name=billing.plan_label(row['plan_id']), pro=pro,
                                 end_date=db.to_datetime(row['period_end']).strftime('%d %b %Y'),
                                 remaining=f"{max(0, row['requests_limit'] - row['requests_used']):,}",
                                 pro_requests=f"{billing.PLANS[billing.PRO_PLAN]['requests']:,}",
                                 pricing_url=f'{public_base_url()}/pricing#pro'))
    for row in billing.claim_editor_reminders(utcnow()):
        student = row['source'] == 'student'
        sent += bool(mailer.send(row['email'], f"Your {site_name()} {'student plan' if student else billing.EDITOR_NAME} ends soon",
                                 'editor_expiring', username=row['username'], student=student,
                                 end_date=db.to_datetime(row['period_end']).strftime('%d %b %Y'),
                                 school_email=row['school_email'], dashboard_url=f'{public_base_url()}/dashboard',
                                 pricing_url=f'{public_base_url()}/pricing#pro'))
    logger.info('Scheduled tasks: %s expiry reminder(s) sent', sent)
    nudges = engage.send_get_started_emails(utcnow())
    logger.info('Scheduled tasks: %s get-started email(s) sent', nudges)
    return jsonify({"success": True, "reminders_sent": sent, "get_started_sent": nudges})

# ==========================================
#   CORE HUMANIZER ENDPOINT
# ==========================================

def humanize_result(text, humanized_text, report=None):
    """The JSON fields of a rewrite: the text, the change map and its figures. `report` is the engine's
    (perform_nuclear_chaos): the change map compares the rewrite with the text as rewritten, without the chat
    assistant's lines the engine took off it, which are listed as removed_lines."""
    report = report or {}
    metrics = calculate_diff_metrics(report.get('source', text), humanized_text)
    return {
        "original": text,
        "humanized": humanized_text,
        "removed_lines": report.get('removed', []),
        "diff_html": metrics['diff_html'],
        "longest_unchanged": metrics['longest_unchanged'],
        "structural_changes": f"{metrics['structural_score']}%",
        "changed_words": metrics['changed_words_count'],
        "new_words": metrics['new_words_count'],
        "moved_words": metrics['moved_words_count'],
        "restructured_sentences": metrics['restructured_sentences'],
    }

class JobStore:
    """The editor's long Deep Rewrites, run in the background so no web request waits minutes for one: kept in memory
    only (a text and its rewrite are never written anywhere), one running job per user, a result handed out once and
    dropped unfetched after JOB_LIFETIME seconds. Exact with one gunicorn worker (the default config), like the rate
    limiter; with several, a job is only found by the worker that runs it."""

    def __init__(self):
        self._jobs, self._lock = {}, threading.Lock()

    def _expire(self, now):
        for key in [k for k, job in self._jobs.items() if job['finished'] and now - job['finished'] > JOB_LIFETIME]:
            del self._jobs[key]

    def start(self, user_id):
        """A new job's id, or None while the user has one running."""
        now = time.monotonic()
        with self._lock:
            self._expire(now)
            if any(job['user'] == user_id and not job['finished'] for job in self._jobs.values()):
                return None
            key = secrets.token_urlsafe(16)
            self._jobs[key] = {'user': user_id, 'progress': 0.0, 'finished': None, 'result': None, 'error': None}
            return key

    def drop(self, key):
        with self._lock:
            self._jobs.pop(key, None)

    def progress(self, key, share):
        with self._lock:
            if key in self._jobs:
                self._jobs[key]['progress'] = max(self._jobs[key]['progress'], min(1.0, share))

    def finish(self, key, result=None, error=None):
        with self._lock:
            if key in self._jobs:
                self._jobs[key].update(result=result, error=error, finished=time.monotonic(), progress=1.0)

    def fetch(self, key, user_id):
        """The user's job as it stands (a copy), or None; a finished one is handed out once."""
        with self._lock:
            self._expire(time.monotonic())
            job = self._jobs.get(key)
            if job is None or job['user'] != user_id:
                return None
            if job['finished']:
                del self._jobs[key]
            return dict(job)

jobs = JobStore()

def editor_done(user_id, result, text, tone, ultimate, started, reservation):
    """After an editor rewrite: count it (numbers only) and report the words left."""
    if reservation is None:
        return result
    changed = float(str(result.get('structural_changes', '0')).rstrip('%') or 0)
    engage.record_activity(user_id, engage.count_words(text), tone, ultimate, changed, time.perf_counter() - started)
    result['quota'] = engage.quota_for(user_id)
    return result

def run_job(key, text, tone, deep_mode, max_change=False, user_id=None, reservation=None, deep_rewrite=True,
            api_user_id=None, charge=None, api_key_id=None):
    """A background rewrite (see JobStore): the editor's long Deep Rewrites, and API requests sent with
    "background": true. It holds the Deep Rewrite slot the request took (if any) until it ends; if it fails, the
    editor's words or the API request are given back."""
    started = time.perf_counter()
    try:
        report = {}
        humanized_text = perform_nuclear_chaos(text, tone, deep_mode, deep_rewrite,
                                               progress=lambda share: jobs.progress(key, share), report=report,
                                               max_change=max_change)
        result = humanize_result(text, humanized_text, report)
        if api_key_id:
            log_api_usage(api_key_id, '/humanize', 'success', (time.perf_counter() - started) * 1000)
        jobs.finish(key, result=editor_done(user_id, result, text, tone, deep_mode and max_change, started, reservation))
    except Exception as e:
        # Log only the error type and location: messages can quote the user's text, which is never stored
        logger.error('Humanize job failed: %s at %s', type(e).__name__, error_location(e))
        engage.refund_words(reservation)
        if charge:
            billing.refund_request(api_user_id, charge)
        if api_key_id:
            log_api_usage(api_key_id, '/humanize', 'error', (time.perf_counter() - started) * 1000, type(e).__name__)
        jobs.finish(key, error="Processing failed.")
    finally:
        if deep_rewrite:
            paraphraser.release()

@app.route('/humanize/jobs/<key>', methods=['GET'])
def humanize_job(key):
    """How a background rewrite is getting on: {"status": "running", "progress": 0.42}, or its result once. For the
    signed-in editor, or with an API key of the account that started it."""
    api_key = request.headers.get('X-API-Key')
    if api_key:
        key_data, error = api_key_account(api_key)
        if error:
            return error
        owner = key_data['user_id']
        # generous: a client polling every second or two stays well inside it
        retry_after = limiter.hit(f"jobs:key:{key_data['id']}", *RATE_LIMITS['job_status'])
        if retry_after:
            return too_many_requests(retry_after)
    elif 'user_id' in session:
        owner = session['user_id']
    else:
        return jsonify({"error": "Authentication required", "code": "unauthenticated"}), 401
    job = jobs.fetch(key, owner)
    if job is None:
        return jsonify({"error": "This rewrite has expired or doesn't exist. Please run it again.",
                        "code": "job_not_found"}), 404
    if not job['finished']:
        return jsonify({"status": "running", "progress": round(job['progress'], 2)})
    if job['error']:
        return jsonify({"error": job['error'], "status": "failed"}), 500
    return jsonify(dict(job['result'], status='done'))

@app.route('/humanize', methods=['POST'])
def humanize():
    api_key = request.headers.get('X-API-Key')
    start_time = time.perf_counter()
    api_key_id = None
    api_user_id = None

    if api_key:
        key_data, error = api_key_account(api_key)
        if error:
            return error
        api_key_id = key_data['id']
        api_user_id = key_data['user_id']
    else:
        if 'user_id' not in session:
            return jsonify({"error": "Authentication required", "code": "unauthenticated"}), 401
    owner = api_user_id or session['user_id']

    # Rewriting is CPU-heavy, so each key / signed-in user gets a fair share
    identity = f'key:{api_key_id}' if api_key_id else f'user:{session["user_id"]}'
    retry_after = limiter.hit(f'humanize:{identity}', *RATE_LIMITS['humanize'])
    if retry_after:
        return too_many_requests(retry_after)

    data = get_json_body()
    text = data.get('text', '')
    tone = data.get('tone', 'standard')
    deep_mode = data.get('deep_mode', False)
    deep_rewrite = data.get('deep_rewrite', False)
    max_change = data.get('max_change', False)
    ultimate = data.get('ultimate', False)
    background = data.get('background', False)

    if not isinstance(text, str) or not text.strip():
        return jsonify({"error": "No text provided"}), 400
    if len(text) > MAX_TEXT_LENGTH:
        return jsonify({"error": f"Text too long (max {MAX_TEXT_LENGTH} characters)"}), 400
    if tone not in TONES:
        return jsonify({"error": f"Invalid tone. Use one of: {', '.join(TONES)}"}), 400
    if not isinstance(deep_mode, bool):
        return jsonify({"error": "deep_mode must be true or false"}), 400
    if not isinstance(deep_rewrite, bool):
        return jsonify({"error": "deep_rewrite must be true or false"}), 400
    if not isinstance(max_change, bool):
        return jsonify({"error": "max_change must be true or false"}), 400
    if not isinstance(ultimate, bool):
        return jsonify({"error": "ultimate must be true or false"}), 400
    if not isinstance(background, bool):
        return jsonify({"error": "background must be true or false"}), 400
    if ultimate:
        # Ultimate Humanized Mode, as in the editor: Chaos Mode and Maximum change, with Deep Rewrite where installed
        deep_mode = max_change = True
        deep_rewrite = humanizer.deep_rewrite_available()
    if not api_key:
        # The editor asks for the background with every Deep Rewrite; it gets it for a long one, or any with Maximum
        # change (Ultimate Humanized Mode), which is slower, so a proxy's time limit doesn't cut it off. Shorter
        # texts without it don't need it. An API client that asks always gets a job (see run_job)
        background = background and deep_rewrite and (len(text) > BACKGROUND_MIN_CHARS or max_change)
    if deep_rewrite:
        if not humanizer.deep_rewrite_available():
            return jsonify({"error": "Deep Rewrite isn't available on this server"}), 400
        if len(text) > paraphraser.MAX_CHARS:
            return jsonify({"error": f"Deep Rewrite handles up to {paraphraser.MAX_CHARS:,} characters at a time"}), 400
        # The model is far heavier than the rule-based layers, so it has its own, lower limit; a long text counts
        # once for each part of up to BACKGROUND_MIN_CHARS the models take at a time
        retry_after = limiter.hit(f'deep_rewrite:{identity}', *RATE_LIMITS['deep_rewrite'],
                                  cost=max(1, math.ceil(len(text) / BACKGROUND_MIN_CHARS)))
        if retry_after:
            return too_many_requests(retry_after)

    # The REST API is paid: each valid API request uses one request from the account's plan
    # (then its top-up credits). The web editor (signed-in session, no API key) has free words every day, then the
    # account's bonus words (engage.py); a paid plan makes it unlimited. Both are given back if the rewrite fails.
    charge = None
    if api_user_id:
        charge = billing.consume_request(api_user_id, utcnow())
        if not charge.allowed:
            return plan_required_response(charge.row)
        if charge.warn:
            send_quota_warning(api_user_id, charge.row)
    reservation = None
    if not api_key:
        words = engage.count_words(text)
        reservation, quota = engage.reserve_words(session['user_id'], words, utcnow())
        if reservation is None:
            if quota is None:
                return jsonify({"error": "Authentication required"}), 401
            return jsonify({"error": engage.out_of_words_message(words, quota), "code": "daily_words", "quota": quota}), 429

    # A long Deep Rewrite from the editor, or an API request that asks for it, runs in the background (see JobStore):
    # one at a time per account
    job = None
    if background:
        job = jobs.start(owner)
        if job is None:
            if charge:
                billing.refund_request(api_user_id, charge)
            engage.refund_words(reservation)
            return jsonify({"error": "A rewrite of yours is still running. Please wait for it to finish.",
                            "code": "job_running"}), 409

    if deep_rewrite and not paraphraser.reserve():
        if charge:
            billing.refund_request(api_user_id, charge)
        engage.refund_words(reservation)
        if job:
            jobs.drop(job)
        response = jsonify({"error": "The rewriting models are busy with other texts. Please try again in a minute.",
                            "code": "models_busy"})
        response.status_code = 503
        response.headers['Retry-After'] = '30'
        return response

    if job:
        threading.Thread(target=run_job, args=(job, text, tone, deep_mode, max_change, None if api_key else owner,
                                               reservation, deep_rewrite, api_user_id, charge, api_key_id),
                         daemon=True).start()
        status_url = f'{public_base_url()}/humanize/jobs/{job}'
        response = jsonify({"job": job, "status": "running", "status_url": status_url})
        response.status_code = 202
        response.headers['Location'] = status_url
        return quota_headers(response, charge) if charge else response

    try:
        report = {}
        humanized_text = perform_nuclear_chaos(text, tone, deep_mode, deep_rewrite, report=report, max_change=max_change)
        result = humanize_result(text, humanized_text, report)
        if reservation is not None:
            result = editor_done(session['user_id'], result, text, tone, deep_mode and max_change, start_time, reservation)

        response_time = (time.perf_counter() - start_time) * 1000

        if api_key_id:
            log_api_usage(api_key_id, '/humanize', 'success', response_time)

        response = jsonify(result)
        return quota_headers(response, charge) if charge else response

    except Exception as e:
        # Log only the error type and location: messages can quote the user's text, which is never stored
        logger.error('Humanize failed: %s at %s', type(e).__name__, error_location(e))
        if charge:
            billing.refund_request(api_user_id, charge)
        engage.refund_words(reservation)
        if api_key_id:
            response_time = (time.perf_counter() - start_time) * 1000
            log_api_usage(api_key_id, '/humanize', 'error', response_time, type(e).__name__)
        return jsonify({"error": "Processing failed."}), 500
    finally:
        if deep_rewrite:
            paraphraser.release()

@app.route('/humanize/batch', methods=['POST'])
def humanize_batch():
    """Rewrite up to MAX_BATCH_ITEMS texts in one call (API keys only). Each item costs one request;
    items that fail on our side are given back."""
    start_time = time.perf_counter()
    api_key = request.headers.get('X-API-Key')
    if not api_key:
        return jsonify({"error": "The batch endpoint needs an API key in the X-API-Key header", "code": "unauthenticated"}), 401
    key_data, error = api_key_account(api_key)
    if error:
        return error

    data = get_json_body()
    default_tone = data.get('tone', 'standard')
    default_deep = data.get('deep_mode', False)
    default_max = data.get('max_change', False)
    raw_items = data.get('items')
    if data.get('deep_rewrite') or (isinstance(raw_items, list) and any(isinstance(i, dict) and i.get('deep_rewrite') for i in raw_items)):
        return jsonify({"error": "Deep Rewrite isn't available for batch requests; send those texts to /humanize one at a time"}), 400
    if data.get('ultimate') or (isinstance(raw_items, list) and any(isinstance(i, dict) and i.get('ultimate') for i in raw_items)):
        return jsonify({"error": "Ultimate Humanized Mode uses Deep Rewrite, which batches don't run: send those texts to "
                                 "/humanize one at a time, or use deep_mode and max_change"}), 400
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"error": 'Send "items": a list of texts, or of objects with "text" (and optional "tone", "deep_mode", "max_change", "id")'}), 400
    if len(raw_items) > MAX_BATCH_ITEMS:
        return jsonify({"error": f"Too many items (max {MAX_BATCH_ITEMS} per request)"}), 400

    items = []
    for i, item in enumerate(raw_items):
        if isinstance(item, str):
            item = {'text': item}
        if not isinstance(item, dict):
            return jsonify({"error": f"Item {i}: must be a string or an object with \"text\""}), 400
        text, tone, deep_mode = item.get('text', ''), item.get('tone', default_tone), item.get('deep_mode', default_deep)
        max_change = item.get('max_change', default_max)
        item_id = item.get('id')
        if not isinstance(text, str) or not text.strip():
            return jsonify({"error": f"Item {i}: no text provided"}), 400
        if len(text) > MAX_TEXT_LENGTH:
            return jsonify({"error": f"Item {i}: text too long (max {MAX_TEXT_LENGTH} characters)"}), 400
        if tone not in TONES:
            return jsonify({"error": f"Item {i}: invalid tone. Use one of: {', '.join(TONES)}"}), 400
        if not isinstance(deep_mode, bool):
            return jsonify({"error": f"Item {i}: deep_mode must be true or false"}), 400
        if not isinstance(max_change, bool):
            return jsonify({"error": f"Item {i}: max_change must be true or false"}), 400
        if item_id is not None and not (isinstance(item_id, (str, int)) and not isinstance(item_id, bool) and len(str(item_id)) <= 100):
            return jsonify({"error": f"Item {i}: id must be a string or number (max 100 characters)"}), 400
        items.append({'text': text, 'tone': tone, 'deep_mode': deep_mode, 'max_change': max_change, 'id': item_id})
    if sum(len(item['text']) for item in items) > MAX_BATCH_CHARS:
        return jsonify({"error": f"Batch too large (max {MAX_BATCH_CHARS} characters in total)"}), 400

    # Each item counts against the key's rate limit, like a separate request
    retry_after = limiter.hit(f"humanize:key:{key_data['id']}", *RATE_LIMITS['humanize'], cost=len(items))
    if retry_after:
        return too_many_requests(retry_after)

    charge = billing.consume_request(key_data['user_id'], utcnow(), len(items))
    if not charge.allowed:
        return plan_required_response(charge.row)
    if charge.warn:
        send_quota_warning(key_data['user_id'], charge.row)

    results, usage_rows, failed = [], [], 0
    for i, item in enumerate(items):
        item_start = time.perf_counter()
        result = {"index": i} if item['id'] is None else {"index": i, "id": item['id']}
        try:
            # no Deep Rewrite, and no model checks of word swaps either (deep_rewrite, model_checks): a batch is many texts
            report = {}
            humanized_text = perform_nuclear_chaos(item['text'], item['tone'], item['deep_mode'], False, False,
                                                   report=report, max_change=item['max_change'])
            metrics = calculate_diff_metrics(report.get('source', item['text']), humanized_text)
            result.update({"humanized": humanized_text, "removed_lines": report.get('removed', []),
                           "longest_unchanged": metrics['longest_unchanged'],
                           "structural_changes": f"{metrics['structural_score']}%", "changed_words": metrics['changed_words_count'],
                           "new_words": metrics['new_words_count'], "moved_words": metrics['moved_words_count'],
                           "restructured_sentences": metrics['restructured_sentences']})
            usage_rows.append((key_data['id'], '/humanize/batch', 'success', (time.perf_counter() - item_start) * 1000, None))
        except Exception as e:
            logger.error('Batch item failed: %s at %s', type(e).__name__, error_location(e))
            result["error"] = "Processing failed."
            failed += 1
            usage_rows.append((key_data['id'], '/humanize/batch', 'error', (time.perf_counter() - item_start) * 1000, type(e).__name__))
        results.append(result)

    log_api_usage_many(usage_rows)
    if failed:
        billing.refund_request(key_data['user_id'], charge, failed)
    response = jsonify({"results": results, "count": len(items), "succeeded": len(items) - failed,
                        "processing_ms": round((time.perf_counter() - start_time) * 1000, 2)})
    return quota_headers(response, charge)

# Admin panel at /admin (only for verified accounts listed in ADMIN_EMAILS)
app.register_blueprint(admin.bp)
# Daily words, stats, ratings, share links, the free tools and the installable app
app.register_blueprint(engage.bp)
engage.setup(limiter, too_many_requests, public_base_url, request_account)
# Account deletion and data download, students, the support inbox and the checkers (AI detector, grammar, plagiarism)
app.register_blueprint(accounts.bp)
accounts.setup(limiter, too_many_requests, verify_password, app.secret_key, public_base_url, admin.admin_emails)
app.register_blueprint(students.bp)
app.register_blueprint(support.bp)
support.setup(turnstile_passed, public_base_url, client_ip)
app.register_blueprint(checks.bp)
checks.setup(jobs, limiter, too_many_requests, client_ip,
             api={'key_account': api_key_account, 'plan_required': plan_required_response,
                  'quota_warning': send_quota_warning, 'quota_headers': quota_headers,
                  'log_usage': log_api_usage, 'base_url': public_base_url})

if __name__ == '__main__':
    # Running on 5001 to avoid conflicts. Debug mode only when FLASK_DEBUG=1 (never in production)
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5001)
