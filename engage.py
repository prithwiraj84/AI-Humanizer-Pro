"""
Engagement features: the editor's daily free words and bonus words (from referrals), usage stats, ratings of results,
share links, the free tools (AI-phrase checker, word counter), the installable app (service worker) and the one-time
"get started" email.

Privacy: the editor's texts are still never stored, with two exceptions the user chooses: a share link keeps the
text and its rewrite until it expires or its owner deletes it, and a rating keeps them only if "include my text" is
ticked. Usage records hold counts (words, tone, mode), never text.
"""
import json
import logging
import os
import re
import secrets
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, Response, abort, g, jsonify, render_template, request, session

import billing
import db
import humanizer
import mailer
import sitesettings

logger = logging.getLogger(__name__)

bp = Blueprint('engage', __name__)


def env_int(name, default, minimum=0):
    raw = os.environ.get(name, '').strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        logger.warning('%s=%r is not a whole number; using %s', name, raw, default)
        return default
    return value if value >= minimum else default


# The editor: free words a day per account (0 = no limit), and bonus words that never expire, used once the day's
# words run out. Editor Pro, the student plan, an active paid API plan (and an admin account) remove the daily limit.
# Referrals: when a friend who signed up with your link verifies their email, you both get bonus words.
# These are site settings (admin page, Site tab; the env names FREE_DAILY_WORDS, ... still work until one is saved).
def free_daily_words():
    return sitesettings.get('free_daily_words')


def referrer_bonus_words():
    return sitesettings.get('referrer_bonus_words')


def referred_bonus_words():
    return sitesettings.get('referred_bonus_words')


def referral_words_limit():
    return sitesettings.get('referral_words_limit')     # rewarded friends per account


_SETTING_NAMES = {'FREE_DAILY_WORDS': free_daily_words, 'REFERRER_BONUS_WORDS': referrer_bonus_words,
                  'REFERRED_BONUS_WORDS': referred_bonus_words, 'REFERRAL_WORDS_LIMIT': referral_words_limit}


def __getattr__(name):
    # The old constant names, read live: engage.FREE_DAILY_WORDS
    if name in _SETTING_NAMES:
        return _SETTING_NAMES[name]()
    raise AttributeError(name)


UNLIMITED_WITH_PLAN = os.environ.get('EDITOR_UNLIMITED_WITH_PLAN', '1') != '0'
SHARE_LIFETIME = timedelta(days=env_int('SHARE_DAYS', 30, 1))
MAX_SHARES = 50                     # live share links per account
MAX_TEXT = 20000                    # characters, like the editor
MAX_STATS_TEXT = MAX_TEXT * 5       # the word counter takes longer texts
WORDS_PER_MINUTE_BY_HAND = 25       # the "time saved" estimate: rewriting by hand at 25 words a minute
FEEDBACK_REASONS = {
    'natural': 'Reads naturally', 'meaning': 'Changed the meaning', 'awkward': 'Awkward wording',
    'too_little': 'Not changed enough', 'grammar': 'Grammar mistakes', 'tone': 'Wrong tone', 'other': 'Something else',
}
SHARE_ID = re.compile(r'^[A-Za-z0-9_-]{8,24}$')

# Set by app (engage.setup): the rate limiter, its 429 reply, the site's public address, and who is asking
_deps = {}


def setup(limiter, too_many_requests, base_url, account=None):
    _deps.update(limiter=limiter, too_many=too_many_requests, base_url=base_url,
                 account=account)


def limited(bucket, limit, window):
    """A 429 response if `bucket` is over its limit, else None."""
    limiter = _deps.get('limiter')
    retry_after = limiter.hit(bucket, limit, window) if limiter else 0
    return _deps['too_many'](retry_after) if retry_after else None


def signed_in(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'Sign in first.'}), 401
        return f(*args, **kwargs)
    return wrapped


def account_required(f):
    """Signed in, or (for the API) a working key in X-API-Key, which decides when present. Sets g.account_id, and
    g.api_key_id for a key (else None)."""
    @wraps(f)
    def wrapped(*args, **kwargs):
        user_id, key_id, error = _deps['account']()
        if error:
            return error
        g.account_id, g.api_key_id = user_id, key_id
        return f(*args, **kwargs)
    return wrapped


def client_ip():
    return request.remote_addr or 'unknown'


def tools_limited():
    """The free tools' rate limit: per API key when one is sent (a wrong key gets its 401), else per address.
    Returns an error response, or None."""
    if request.headers.get('X-API-Key'):
        _user_id, key_id, error = _deps['account']()
        if error:
            return error
        return limited(f'tools:key:{key_id}', 60, 60)
    return limited(f'tools:{client_ip()}', 40, 60)


# ==========================================
#   TABLES
# ==========================================

def init_tables(conn):
    for column, definition in [('bonus_words', 'INTEGER NOT NULL DEFAULT 0'), ('nudge_sent_at', 'TIMESTAMP')]:
        db.ensure_column(conn, 'users', column, definition)
    for column, definition in [('words_rewarded_at', 'TIMESTAMP'), ('referrer_words', 'INTEGER NOT NULL DEFAULT 0'),
                               ('referred_words', 'INTEGER NOT NULL DEFAULT 0')]:
        db.ensure_column(conn, 'referrals', column, definition)
    # Free words used per account and UTC day
    conn.execute('''CREATE TABLE IF NOT EXISTS editor_daily
                    (user_id INTEGER NOT NULL,
                     day TEXT NOT NULL,
                     words INTEGER NOT NULL DEFAULT 0,
                     PRIMARY KEY (user_id, day))''')
    # One row per editor rewrite: counts only, never text
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS editor_activity
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     user_id INTEGER NOT NULL,
                     created_at TIMESTAMP NOT NULL,
                     words INTEGER NOT NULL,
                     tone TEXT NOT NULL,
                     ultimate INTEGER NOT NULL DEFAULT 0,
                     changed REAL,
                     seconds REAL)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_editor_activity_user ON editor_activity (user_id, created_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_editor_activity_time ON editor_activity (created_at)')
    # Ratings of results; the texts only when the user ticks "include my text"
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS feedback
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     user_id INTEGER,
                     created_at TIMESTAMP NOT NULL,
                     rating TEXT NOT NULL,
                     reasons TEXT,
                     comment TEXT,
                     tone TEXT,
                     ultimate INTEGER NOT NULL DEFAULT 0,
                     words INTEGER,
                     changed REAL,
                     input_text TEXT,
                     output_text TEXT)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_feedback_time ON feedback (created_at)')
    # Share links: a result its owner chose to publish, until it expires or is deleted
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS shares
                    (id TEXT PRIMARY KEY,
                     user_id INTEGER NOT NULL,
                     created_at TIMESTAMP NOT NULL,
                     expires_at TIMESTAMP NOT NULL,
                     tone TEXT,
                     ultimate INTEGER NOT NULL DEFAULT 0,
                     input_text TEXT NOT NULL,
                     output_text TEXT NOT NULL,
                     diff_html TEXT NOT NULL,
                     changed REAL,
                     views INTEGER NOT NULL DEFAULT 0)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_shares_user ON shares (user_id)')


def delete_user_data(conn, user_id):
    """Everything this module keeps about an account (used when an admin deletes it); ratings stay, anonymously."""
    for table in ('editor_daily', 'editor_activity', 'shares'):
        conn.execute(f'DELETE FROM {table} WHERE user_id = ?', (user_id,))
    conn.execute('UPDATE feedback SET user_id = NULL, input_text = NULL, output_text = NULL WHERE user_id = ?', (user_id,))


FEEDBACK_TEXT_DAYS = 180


def housekeeping(conn, now):
    """Drop expired share links and old daily counters, and the text sent with ratings after FEEDBACK_TEXT_DAYS
    (the rating itself stays). Run with the app's other clean-up."""
    conn.execute('DELETE FROM shares WHERE expires_at <= ?', (now,))
    conn.execute('DELETE FROM editor_daily WHERE day < ?', (day_of(now - timedelta(days=7)),))
    conn.execute('UPDATE feedback SET input_text = NULL, output_text = NULL WHERE created_at <= ? AND input_text IS NOT NULL',
                 (now - timedelta(days=FEEDBACK_TEXT_DAYS),))


# ==========================================
#   DAILY WORDS AND BONUS WORDS
# ==========================================

WORD = re.compile(r'\S+')


def count_words(text):
    return len(WORD.findall(text or ''))


def day_of(now):
    return now.strftime('%Y-%m-%d')


def plan_of(conn, user, now):
    """Which plan sets the account's editor words: 'pro' (Editor Pro, bought or given by an admin), 'student',
    'api' (an active paid API plan), 'admin' (an admin account), 'open' (no daily limit for anyone) or 'free'."""
    if free_daily_words() == 0:
        return 'open'
    import admin    # (imported here: admin is loaded by the app before any request)
    if (user['email'] or '').lower() in admin.admin_emails():
        return 'admin'
    editor = billing.editor_plan(conn, user['id'], now)
    if editor:
        return 'student' if editor['source'] == 'student' else 'pro'
    if UNLIMITED_WITH_PLAN:
        sub = conn.execute('SELECT plan_id, period_end FROM api_subscriptions WHERE user_id = ?', (user['id'],)).fetchone()
        if sub and sub['plan_id'] not in (billing.TRIAL_PLAN, billing.NO_PLAN) and db.to_datetime(sub['period_end']) > now:
            return 'api'
    return 'free'


def is_unlimited(conn, user, now):
    return plan_of(conn, user, now) != 'free'


def has_pro_tools(conn, user, now):
    """The larger limits of the AI detector, grammar and plagiarism checkers: Pro, students, old paid plans and
    admins."""
    return checker_level(conn, user, now) != 'free'


def checker_level(conn, user, now):
    """The checkers' limits for an account: 'paid' (Pro, an old paid plan or an admin: the larger words per check and
    no daily limit), 'student' (the larger words per check, with a daily limit) or 'free'."""
    if user is None:
        return 'free'
    import admin    # (imported here: admin is loaded by the app before any request)
    if (user['email'] or '').lower() in admin.admin_emails() or billing.has_paid_plan(conn, user['id'], now):
        return 'paid'
    editor = billing.editor_plan(conn, user['id'], now)
    return 'student' if editor and editor['source'] == 'student' else 'free'


def allowance(conn, user, now):
    """What the account may still rewrite today."""
    plan = plan_of(conn, user, now)
    unlimited = plan != 'free'
    row = conn.execute('SELECT words FROM editor_daily WHERE user_id = ? AND day = ?', (user['id'], day_of(now))).fetchone()
    used = row['words'] if row else 0
    daily_limit = free_daily_words()
    daily_left = max(0, daily_limit - used)
    bonus = user['bonus_words'] or 0
    midnight = datetime(now.year, now.month, now.day) + timedelta(days=1)
    return {'unlimited': unlimited, 'plan': plan, 'daily_limit': daily_limit, 'used_today': used, 'daily_left': daily_left,
            'bonus': bonus, 'left': None if unlimited else daily_left + bonus,
            'resets_in': int((midnight - now).total_seconds())}


def quota_for(user_id, now=None):
    now = now or db.utcnow()
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, email, bonus_words FROM users WHERE id = ?', (user_id,)).fetchone()
        return allowance(conn, user, now) if user else None
    finally:
        conn.close()


def out_of_words_message(words, quota):
    left = quota['left'] or 0
    tail = ('They reset at midnight UTC. For unlimited words, get Editor Pro, or the free student plan with a school '
            'email (both on your dashboard); you can also invite friends to earn bonus words.')
    if left <= 0:
        return f"You've used today's {quota['daily_limit']:,} free words. {tail}"
    return f'This text has {words:,} words, but you have {left:,} left today. Shorten it, or: {tail[0].lower()}{tail[1:]}'


def reserve_words(user_id, words, now):
    """Take `words` from today's free words, then from the bonus words. Returns (reservation, None) or (None, quota)
    when there aren't enough; give a reservation back with refund_words() if the rewrite fails."""
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, email, bonus_words FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return None, None
        if is_unlimited(conn, user, now):
            return {'user_id': user_id, 'unlimited': True}, None
        day = day_of(now)
        conn.execute('INSERT INTO editor_daily (user_id, day, words) VALUES (?, ?, 0) ON CONFLICT (user_id, day) DO NOTHING',
                     (user_id, day))
        quota = allowance(conn, user, now)
        if words > quota['left']:
            conn.commit()
            return None, quota
        from_daily = min(words, quota['daily_left'])
        from_bonus = words - from_daily
        ok = True
        if from_bonus:
            ok = conn.execute('UPDATE users SET bonus_words = bonus_words - ? WHERE id = ? AND bonus_words >= ?',
                              (from_bonus, user_id, from_bonus)).rowcount == 1
        if ok and from_daily:
            ok = conn.execute('UPDATE editor_daily SET words = words + ? WHERE user_id = ? AND day = ? AND words + ? <= ?',
                              (from_daily, user_id, day, from_daily, quota['daily_limit'])).rowcount == 1
        if not ok:      # another request took them first
            conn.rollback()
            return None, allowance(conn, user, now)
        conn.commit()
        return {'user_id': user_id, 'day': day, 'daily': from_daily, 'bonus': from_bonus}, None
    finally:
        conn.close()


def refund_words(reservation):
    if not reservation or reservation.get('unlimited'):
        return
    conn = db.connect()
    try:
        if reservation['daily']:
            conn.execute('UPDATE editor_daily SET words = MAX(0, words - ?) WHERE user_id = ? AND day = ?'
                         if not db.is_postgres() else
                         'UPDATE editor_daily SET words = GREATEST(0, words - ?) WHERE user_id = ? AND day = ?',
                         (reservation['daily'], reservation['user_id'], reservation['day']))
        if reservation['bonus']:
            conn.execute('UPDATE users SET bonus_words = bonus_words + ? WHERE id = ?', (reservation['bonus'], reservation['user_id']))
        conn.commit()
    finally:
        conn.close()


def grant_bonus_words(conn, user_id, words):
    conn.execute('UPDATE users SET bonus_words = bonus_words + ? WHERE id = ?', (words, user_id))


# ==========================================
#   REFERRALS: BONUS WORDS ON VERIFICATION
# ==========================================

def reward_referral_words(conn, user_id, now):
    """Once a referred account is verified, both accounts get bonus words (once per referral, up to
    referral_words_limit() rewarded friends per referrer). Returns {'referrer_id', 'words'} for the thank-you email, or
    None. The caller commits."""
    referrer_bonus, referred_bonus = referrer_bonus_words(), referred_bonus_words()
    if not (referrer_bonus or referred_bonus):
        return None
    ref = conn.execute('SELECT id, referrer_id FROM referrals WHERE referred_id = ? AND words_rewarded_at IS NULL',
                       (user_id,)).fetchone()
    if ref is None or ref['referrer_id'] == user_id:
        return None
    if conn.execute('UPDATE referrals SET words_rewarded_at = ? WHERE id = ? AND words_rewarded_at IS NULL',
                    (now, ref['id'])).rowcount != 1:
        return None
    rewarded = conn.execute('SELECT COUNT(*) AS n FROM referrals WHERE referrer_id = ? AND referrer_words > 0',
                            (ref['referrer_id'],)).fetchone()['n']
    referrer_words = referrer_bonus if rewarded < referral_words_limit() else 0
    conn.execute('UPDATE referrals SET referrer_words = ?, referred_words = ? WHERE id = ?',
                 (referrer_words, referred_bonus, ref['id']))
    grant_bonus_words(conn, user_id, referred_bonus)
    if referrer_words:
        grant_bonus_words(conn, ref['referrer_id'], referrer_words)
        return {'referrer_id': ref['referrer_id'], 'words': referrer_words}
    return None


def thank_referrer(reward):
    """Email the referrer about their bonus words (after the reward is committed)."""
    if not reward:
        return
    conn = db.connect()
    try:
        user = conn.execute('SELECT username, email, bonus_words FROM users WHERE id = ?', (reward['referrer_id'],)).fetchone()
    finally:
        conn.close()
    if user:
        base = _deps.get('base_url', lambda: '')()
        mailer.send(user['email'], f"A friend joined: {reward['words']:,} bonus words for you", 'referral_words',
                    username=user['username'], words=f"{reward['words']:,}", balance=f"{user['bonus_words']:,}",
                    editor_url=f'{base}/editor', dashboard_url=f'{base}/dashboard')


def referral_words_summary(conn, user_id):
    row = conn.execute('''SELECT COUNT(*) AS joined, SUM(CASE WHEN words_rewarded_at IS NOT NULL THEN 1 ELSE 0 END) AS verified,
                                 COALESCE(SUM(referrer_words), 0) AS words
                          FROM referrals WHERE referrer_id = ?''', (user_id,)).fetchone()
    return {'joined': row['joined'] or 0, 'verified': row['verified'] or 0, 'words_earned': row['words'] or 0,
            'per_friend': referrer_bonus_words(), 'friend_gets': referred_bonus_words()}


# ==========================================
#   USAGE AND STATS
# ==========================================

def record_activity(user_id, words, tone, ultimate, changed, seconds, now=None):
    conn = db.connect()
    try:
        conn.execute('''INSERT INTO editor_activity (user_id, created_at, words, tone, ultimate, changed, seconds)
                        VALUES (?, ?, ?, ?, ?, ?, ?)''',
                     (user_id, now or db.utcnow(), words, tone, int(bool(ultimate)), changed, round(seconds, 2)))
        conn.commit()
    except Exception as e:
        logger.error('Editor activity not recorded: %s', type(e).__name__)
    finally:
        conn.close()


def stats(user_id, now=None):
    now = now or db.utcnow()
    today = now.date()
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, email, bonus_words FROM users WHERE id = ?', (user_id,)).fetchone()
        totals = conn.execute('''SELECT COUNT(*) AS runs, COALESCE(SUM(words), 0) AS words,
                                        COALESCE(SUM(ultimate), 0) AS ultimate
                                 FROM editor_activity WHERE user_id = ?''', (user_id,)).fetchone()
        tones = conn.execute('''SELECT tone, COUNT(*) AS n FROM editor_activity WHERE user_id = ?
                                GROUP BY tone ORDER BY n DESC''', (user_id,)).fetchall()
        recent = conn.execute('SELECT created_at, words FROM editor_activity WHERE user_id = ? AND created_at >= ?',
                              (user_id, now - timedelta(days=90))).fetchall()
        quota = allowance(conn, user, now) if user else None
        referral = referral_words_summary(conn, user_id)
    finally:
        conn.close()

    by_day = defaultdict(int)
    for row in recent:
        by_day[db.to_datetime(row['created_at']).date()] += row['words']
    chart = [{'day': (today - timedelta(days=n)).isoformat(), 'words': by_day.get(today - timedelta(days=n), 0)}
             for n in range(13, -1, -1)]
    week = sum(by_day.get(today - timedelta(days=n), 0) for n in range(7))
    last_week = sum(by_day.get(today - timedelta(days=n), 0) for n in range(7, 14))
    # Days in a row with a rewrite, up to today (or yesterday, so the streak isn't lost before today's first rewrite)
    streak, day = 0, today if by_day.get(today) else today - timedelta(days=1)
    while by_day.get(day):
        streak += 1
        day -= timedelta(days=1)
    names = {'standard': 'Standard', 'professional': 'Professional', 'casual': 'Casual', 'academic': 'Academic', 'mixed': 'Mixed'}
    return {
        'words_week': week, 'words_last_week': last_week, 'words_total': totals['words'], 'runs_total': totals['runs'],
        'ultimate_runs': totals['ultimate'], 'time_saved_minutes': round(totals['words'] / WORDS_PER_MINUTE_BY_HAND),
        'words_per_minute_by_hand': WORDS_PER_MINUTE_BY_HAND,
        'top_tone': names.get(tones[0]['tone'], tones[0]['tone']) if tones else None,
        'tones': [{'tone': names.get(t['tone'], t['tone']), 'runs': t['n']} for t in tones],
        'streak_days': streak, 'chart': chart, 'quota': quota, 'referral': referral,
    }


# ==========================================
#   ROUTES: QUOTA, STATS, FEEDBACK
# ==========================================

@bp.route('/api/editor/quota')
@signed_in
def editor_quota():
    return jsonify(quota_for(session['user_id']) or {})


@bp.route('/api/editor/stats')
@signed_in
def editor_stats():
    return jsonify(stats(session['user_id']))


def bounded_text(value):
    return value if isinstance(value, str) and value.strip() and len(value) <= MAX_TEXT else None


@bp.route('/api/feedback', methods=['POST'])
@account_required
def feedback():
    blocked = limited(f"feedback:{g.account_id}", 60, 3600)
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    rating = data.get('rating')
    if rating not in ('up', 'down'):
        return jsonify({'error': 'rating must be "up" or "down"'}), 400
    reasons = data.get('reasons') or []
    if not isinstance(reasons, list) or not all(r in FEEDBACK_REASONS for r in reasons):
        return jsonify({'error': f"reasons must be a list of: {', '.join(FEEDBACK_REASONS)}"}), 400
    comment = data.get('comment') or ''
    if not isinstance(comment, str) or len(comment) > 500:
        return jsonify({'error': 'The comment can be up to 500 characters.'}), 400
    tone = data.get('tone') if data.get('tone') in humanizer.TONES else None
    include = data.get('include_text') is True
    source, result = (bounded_text(data.get('input')), bounded_text(data.get('output'))) if include else (None, None)
    def number(key):
        value = data.get(key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1e6 else None
    conn = db.connect()
    try:
        conn.execute('''INSERT INTO feedback (user_id, created_at, rating, reasons, comment, tone, ultimate, words, changed,
                                              input_text, output_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (g.account_id, db.utcnow(), rating, json.dumps(sorted(set(reasons))), comment.strip() or None,
                      tone, int(data.get('ultimate') is True), number('words'), number('changed'), source, result))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Thanks! Your rating helps us improve the rewrites.'})


def feedback_summary(conn, since):
    rows = conn.execute('SELECT rating, reasons, ultimate FROM feedback WHERE created_at >= ?', (since,)).fetchall()
    reasons = Counter()
    up = down = 0
    by_mode = {'standard': [0, 0], 'ultimate': [0, 0]}
    for r in rows:
        good = r['rating'] == 'up'
        up += good
        down += not good
        by_mode['ultimate' if r['ultimate'] else 'standard'][0 if good else 1] += 1
        for reason in json.loads(r['reasons'] or '[]'):
            reasons[FEEDBACK_REASONS.get(reason, reason)] += 1
    return {'up': up, 'down': down, 'reasons': reasons.most_common(), 'by_mode': by_mode}


# ==========================================
#   SHARE LINKS
# ==========================================

def share_url(share_id):
    return f"{_deps.get('base_url', lambda: '')()}/s/{share_id}"


@bp.route('/api/shares', methods=['POST'])
@account_required
def create_share():
    blocked = limited(f"share:{g.account_id}", 30, 3600)
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    source, result = bounded_text(data.get('input')), bounded_text(data.get('output'))
    if not source or not result:
        return jsonify({'error': f'Send the original text and its rewrite (up to {MAX_TEXT:,} characters each).'}), 400
    tone = data.get('tone') if data.get('tone') in humanizer.TONES else None
    now = db.utcnow()
    metrics = humanizer.calculate_diff_metrics(source, result)
    conn = db.connect()
    try:
        conn.execute('DELETE FROM shares WHERE user_id = ? AND expires_at <= ?', (g.account_id, now))
        live = conn.execute('SELECT COUNT(*) AS n FROM shares WHERE user_id = ?', (g.account_id,)).fetchone()['n']
        if live >= MAX_SHARES:
            conn.commit()
            return jsonify({'error': f'You have {MAX_SHARES} share links. Delete some from your dashboard first.'}), 400
        share_id = secrets.token_urlsafe(9)
        conn.execute('''INSERT INTO shares (id, user_id, created_at, expires_at, tone, ultimate, input_text, output_text,
                                            diff_html, changed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (share_id, g.account_id, now, now + SHARE_LIFETIME, tone, int(data.get('ultimate') is True),
                      source, result, metrics['diff_html'], metrics['structural_score']))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'id': share_id, 'url': share_url(share_id),
                    'created_at': db.timestamp_str(now), 'expires_at': db.timestamp_str(now + SHARE_LIFETIME)})


@bp.route('/api/shares', methods=['GET'])
@account_required
def list_shares():
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT id, created_at, expires_at, views, output_text FROM shares
                               WHERE user_id = ? AND expires_at > ? ORDER BY created_at DESC''',
                            (g.account_id, db.utcnow())).fetchall()
    finally:
        conn.close()
    return jsonify({'shares': [{'id': r['id'], 'url': share_url(r['id']), 'created_at': db.timestamp_str(r['created_at']),
                                'expires_at': db.timestamp_str(r['expires_at']), 'views': r['views'],
                                'preview': ' '.join(r['output_text'].split())[:120]} for r in rows]})


@bp.route('/api/shares/<share_id>', methods=['DELETE'])
@account_required
def delete_share(share_id):
    conn = db.connect()
    try:
        deleted = conn.execute('DELETE FROM shares WHERE id = ? AND user_id = ?', (share_id, g.account_id)).rowcount
        conn.commit()
    finally:
        conn.close()
    if not deleted:
        return jsonify({'error': 'Share link not found.', 'code': 'share_not_found'}), 404
    return jsonify({'success': True})


@bp.route('/s/<share_id>')
def view_share(share_id):
    if not SHARE_ID.match(share_id):
        abort(404)
    now = db.utcnow()
    conn = db.connect()
    try:
        row = conn.execute('SELECT * FROM shares WHERE id = ? AND expires_at > ?', (share_id, now)).fetchone()
        if row is None:
            abort(404)
        conn.execute('UPDATE shares SET views = views + 1 WHERE id = ?', (share_id,))
        conn.commit()
    finally:
        conn.close()
    names = {'standard': 'Standard', 'professional': 'Professional', 'casual': 'Casual', 'academic': 'Academic', 'mixed': 'Mixed'}
    response = Response(render_template(
        'share.html', share=row, tone=names.get(row['tone'], 'Standard'), words=count_words(row['input_text']),
        out_words=count_words(row['output_text']), created=db.to_datetime(row['created_at']).strftime('%d %b %Y'),
        expires=db.to_datetime(row['expires_at']).strftime('%d %b %Y')))
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


# ==========================================
#   FREE TOOLS
# ==========================================

def _opener_pattern():
    # Stock openers the engine rewrites most of the time (chance >= 0.8): "Moreover,", "In conclusion,", "Firstly,"
    words = [w for options in humanizer.TRANSITIONS if options[1] >= 0.8 for w in options[0]]
    alternation = '|'.join(sorted((re.escape(w).replace(r'\ ', r'\s+') for w in words), key=len, reverse=True))
    return re.compile(r"(?:^[ \t]*(?:[-*•]\s+|\d+[.)]\s+)?|(?<=[.!?])\s+|(?<=[.!?][\"”’)\]])\s+)(?P<m>(?:" + alternation +
                      r"))(?=[ \t]*,)", re.I | re.M)


def _opener_suggestions():
    table = {}
    for words, chance, options in humanizer.TRANSITIONS:
        picks = options.get('standard') or options.get('*') or []
        for w in words:
            table[w.lower()] = [p.rstrip(',') for p in picks]
    return table


_TOOLS = {}


def tool_rules():
    if not _TOOLS:
        _TOOLS['opener'] = _opener_pattern()
        _TOOLS['opener_options'] = _opener_suggestions()
        _TOOLS['filler'] = re.compile(r'\b' + humanizer.FILLERS + r'\b,?', re.I)
        _TOOLS['contrast'] = re.compile(r"\bnot\s+(?:just|only|merely|simply)\b[^.!?\n]{1,90}?\bbut(?:\s+also)?\b", re.I)
        _TOOLS['its_not'] = re.compile(r"\b(?:it|this|that)['’]s\s+not\s+(?:just\s+|about\s+)?[^.!?\n]{1,60}?[,;—–]\s*"
                                       r"(?:it|this|that)['’]s\b", re.I)
        words = {}
        for table in (humanizer.AI_WORDS, humanizer.AI_FAVOURITES):
            for key, options in table.items():
                lemma, pos = key.split('|')
                picks = options.get('standard') or options.get('*') or next(iter(options.values()), [])
                words[(lemma, pos)] = picks
        _TOOLS['words'] = words
        _TOOLS['lemmas'] = {lemma for lemma, _ in words}
    return _TOOLS


KINDS = {
    'opener': ('Stock opener', 'AI drafts open many sentences with this. Often you can drop it or use a plainer word.'),
    'filler': ('Empty filler', 'It adds nothing: state the point directly.'),
    'today': ('"In today\'s world" filler', 'Say "today", or cut it.'),
    'phrase': ('Overused phrase', 'A stock phrase AI drafts lean on. Say it more plainly.'),
    'word': ('AI-favourite word', 'Common in AI drafts. A plainer word usually reads better.'),
    'intensifier': ('Empty intensifier', 'Cut it, or use a stronger word.'),
    'contrast': ('"Not X but Y" contrast', 'A favourite AI pattern. State the point directly.'),
    'dash': ('Em dash', 'AI drafts use many. A comma, colon or full stop often reads better.'),
}


def _fallback_lemma(word):
    """Base form without spaCy: drop a common ending if that gives a word on the list."""
    lemmas = tool_rules()['lemmas']
    w = word.lower()
    if w in lemmas:
        return w
    for ending, add in (('ies', 'y'), ('ied', 'y'), ('ing', ''), ('ing', 'e'), ('ed', ''), ('ed', 'e'), ('es', ''),
                        ('s', ''), ('d', ''), ('ly', ''), ('ly', 'le')):
        if w.endswith(ending) and (w[:-len(ending)] + add) in lemmas:
            return w[:-len(ending)] + add
    return None


def find_ai_phrases(text):
    """Wording that AI drafts overuse, as [{start, end, kind, label, tip, suggestions}] in reading order.
    This is a style check, not an AI detector."""
    rules = tool_rules()
    found = []

    def add(start, end, kind, suggestions=()):
        label, tip = KINDS[kind]
        found.append({'start': start, 'end': end, 'kind': kind, 'label': label, 'tip': tip,
                      'suggestions': [s for s in suggestions if s][:3]})

    for m in rules['opener'].finditer(text):
        key = ' '.join(m.group('m').lower().split())
        add(m.start('m'), m.end('m'), 'opener', rules['opener_options'].get(key, []))
    for m in rules['filler'].finditer(text):
        add(m.start(), m.end(), 'filler', [])
    for m in humanizer.TODAY_FILLER.finditer(text):
        add(m.start(), m.end(), 'today', ['today'])
    for regex, options, _keys, _before in humanizer.PHRASE_RULES:
        for m in regex.finditer(text):
            picks = options.get('standard') or options.get('*') or []
            add(m.start('phrase'), m.end('phrase'), 'phrase', picks)
    for m in humanizer.EMPTY_INTENSIFIER.finditer(text):
        # not a graded use: "the very first", "not very", "so very"
        if not humanizer.INTENSIFIER_GRADED_BEFORE.search(text[max(0, m.start() - 30):m.start()]):
            add(m.start('word'), m.end('word'), 'intensifier', [])
    for regex in (rules['contrast'], rules['its_not']):
        for m in regex.finditer(text):
            add(m.start(), m.end(), 'contrast')
    dashes = [m for m in re.finditer('—', text)]
    if len(dashes) >= 2 and len(dashes) * 120 >= count_words(text):
        for m in dashes:
            add(m.start(), m.end(), 'dash', [',', ':', '.'])

    # Words: by lemma and part of speech with spaCy, else by a simple base form
    words = rules['words']
    if humanizer.NLP is not None:
        for token in humanizer.NLP(text):
            picks = words.get((token.lemma_.lower(), token.pos_)) or words.get((token.lower_, token.pos_))
            if picks is not None:
                add(token.idx, token.idx + len(token.text), 'word', picks)
    else:
        for m in re.finditer(r"[A-Za-z]+", text):
            lemma = _fallback_lemma(m.group(0))
            if lemma:
                picks = next((p for (l, _pos), p in words.items() if l == lemma), [])
                add(m.start(), m.end(), 'word', picks)

    # Keep the first (and longest) of overlapping matches
    found.sort(key=lambda f: (f['start'], -(f['end'] - f['start'])))
    kept, end = [], -1
    for f in found:
        if f['start'] >= end:
            kept.append(f)
            end = f['end']
    return kept


def phrase_report(text):
    findings = find_ai_phrases(text)
    segments, at = [], 0
    for f in findings:
        if f['start'] > at:
            segments.append({'text': text[at:f['start']]})
        segments.append({'text': text[f['start']:f['end']], 'kind': f['kind'], 'label': f['label'], 'tip': f['tip'],
                         'suggestions': f['suggestions']})
        at = f['end']
    if at < len(text):
        segments.append({'text': text[at:]})
    words = count_words(text)
    counts = Counter(f['kind'] for f in findings)
    per_100 = round(len(findings) * 100 / words, 1) if words else 0
    level = 'low' if per_100 < 1.5 else 'medium' if per_100 < 4 else 'high'
    return {'segments': segments, 'total': len(findings), 'words': words, 'per_100_words': per_100, 'level': level,
            'counts': [{'kind': k, 'label': KINDS[k][0], 'count': n} for k, n in counts.most_common()]}


@bp.route('/ai-phrase-checker')
def ai_phrase_checker():
    return sitesettings.tool_off('ai-phrases') or render_template('tools_ai_phrases.html', max_chars=MAX_TEXT)


@bp.route('/word-counter')
def word_counter():
    return sitesettings.tool_off('word-counter') or render_template('tools_word_counter.html', max_chars=MAX_STATS_TEXT)


@bp.route('/api/tools/ai-phrases', methods=['POST'])
def ai_phrases_api():
    blocked = sitesettings.tool_off('ai-phrases') or tools_limited()
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    text = data.get('text') if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        return jsonify({'error': 'Paste some text to check.'}), 400
    if len(text) > MAX_TEXT:
        return jsonify({'error': f'Text too long (max {MAX_TEXT:,} characters).'}), 400
    try:
        return jsonify(phrase_report(text))
    except Exception as e:
        logger.error('AI-phrase check failed: %s', type(e).__name__)
        return jsonify({'error': 'The check failed. Please try again.'}), 500


# The word counter's figures, as the page (tools_word_counter.html) computes them in the browser
STATS_WORD = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)*")      # letters or digits, joined by ' or - ("don't", "well-known")
STATS_SENTENCE_BREAK = re.compile(r"(?<=[.!?…])[\"”’)\]]*\s+|\n+")
READ_WPM, SPEAK_WPM = 238, 150
STOP_WORDS = frozenset((
    "a an and are as at be been but by can could did do does for from had has have he her his i if in into is it its "
    "it's me my no not of on or our she so than that the their them then there these they this those to too us was we "
    "were what when which who will with would you your yours just also more most very about after all any because "
    "before being both each few how only other out over own same should some such through under until up while why "
    "can't don't won't i'm you're we're they're").split())


def syllables(word):
    word = re.sub(r'[^a-z]', '', word.lower())
    if not word:
        return 0
    if len(word) <= 3:
        return 1
    word = re.sub(r'^y', '', re.sub(r'(?:[^laeiouy]es|ed|[^laeiouy]e)$', '', word))
    return max(1, len(re.findall(r'[aeiouy]{1,2}', word)) or 1)


def duration(words, wpm):
    seconds = round(words / wpm * 60)
    if seconds < 60:
        return f'{seconds} sec'
    m, s = divmod(seconds, 60)
    return f"{m} min{f' {s} sec' if s else ''}" if m < 60 else f'{m // 60} h {m % 60} min'


def _base_letters(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text) if not unicodedata.combining(c)).casefold()


def keyword_counts(lower, n, top=12):
    counts = Counter()
    for i in range(len(lower) - n + 1):
        gram = lower[i:i + n]
        if n == 1:
            if gram[0] in STOP_WORDS or len(gram[0]) < 3 or gram[0].isdigit():
                continue
        elif gram[0] in STOP_WORDS or gram[-1] in STOP_WORDS:
            continue
        counts[' '.join(gram)] += 1
    total = len(lower)
    # ties in alphabetical order with accents as their base letter, like the page's localeCompare ("ünï" before "wör")
    ranked = sorted(((k, c) for k, c in counts.items() if n == 1 or c > 1),
                    key=lambda kc: (-kc[1], _base_letters(kc[0]), kc[0]))[:top]
    return [{'keyword': k, 'count': c, 'density': round(c * n / total * 100, 1) if total else 0} for k, c in ranked]


def text_stats(text):
    words = STATS_WORD.findall(text)
    sentences = [s.strip() for s in STATS_SENTENCE_BREAK.split(text) if s and STATS_WORD.search(s)]
    sentence_words = [len(STATS_WORD.findall(s)) for s in sentences]
    lower = [w.lower().replace('’', "'") for w in words]
    n = len(words)
    readability = None
    if n >= 10 and sentences:
        wps, spw = n / len(sentences), sum(syllables(w) for w in words) / n
        ease = max(0.0, min(100.0, 206.835 - 1.015 * wps - 84.6 * spw))
        grade = max(0.0, 0.39 * wps + 11.8 * spw - 15.59)
        label = ('Very easy to read' if ease >= 80 else 'Easy to read' if ease >= 65 else 'Fairly difficult' if ease >= 50
                 else 'Difficult' if ease >= 30 else 'Very difficult')
        readability = {'flesch_reading_ease': round(ease, 1), 'grade_level': round(grade, 1), 'label': label}
    return {
        'words': n,
        'characters': len(text),
        'characters_no_spaces': len(re.sub(r'\s', '', text)),
        'sentences': len(sentences),
        'paragraphs': len([p for p in re.split(r'\n\s*\n', text) if p.strip()]),
        'unique_words': len(set(lower)),
        'reading_time_seconds': round(n / READ_WPM * 60), 'reading_time': duration(n, READ_WPM),
        'speaking_time_seconds': round(n / SPEAK_WPM * 60), 'speaking_time': duration(n, SPEAK_WPM),
        'reading_wpm': READ_WPM, 'speaking_wpm': SPEAK_WPM,
        'average_sentence_words': round(n / len(sentences), 1) if sentences else None,
        'longest_sentence_words': max(sentence_words) if sentences else None,
        'average_word_letters': round(sum(len(w) for w in words) / n, 1) if n else None,
        'readability': readability,
        'keywords': {'words': keyword_counts(lower, 1), 'two_word_phrases': keyword_counts(lower, 2),
                     'three_word_phrases': keyword_counts(lower, 3)},
    }


@bp.route('/api/tools/text-stats', methods=['POST'])
def text_stats_api():
    blocked = sitesettings.tool_off('word-counter') or tools_limited()
    if blocked:
        return blocked
    data = request.get_json(silent=True)
    text = data.get('text') if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        return jsonify({'error': 'Send some text to count.'}), 400
    if len(text) > MAX_STATS_TEXT:
        return jsonify({'error': f'Text too long (max {MAX_STATS_TEXT:,} characters).'}), 400
    return jsonify(text_stats(text))


# ==========================================
#   INSTALLABLE APP (SERVICE WORKER)
# ==========================================

@bp.route('/sw.js')
def service_worker():
    response = Response(render_template('sw.js'), mimetype='application/javascript')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Service-Worker-Allowed'] = '/'
    return response


@bp.route('/offline')
def offline():
    return render_template('offline.html')


# ==========================================
#   "GET STARTED" EMAIL
# ==========================================

def send_get_started_emails(now):
    """Once per account: a verified account at least a day old (and under two weeks) that has never used the editor
    gets one short email with a link to it. Returns the number sent."""
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT u.id, u.username, u.email FROM users u
                               WHERE u.email_verified = 1 AND u.banned_at IS NULL AND u.nudge_sent_at IS NULL
                                 AND u.created_at <= ? AND u.created_at >= ?
                                 AND NOT EXISTS (SELECT 1 FROM editor_activity a WHERE a.user_id = u.id)
                               ORDER BY u.id LIMIT 200''', (now - timedelta(days=1), now - timedelta(days=14))).fetchall()
        claimed = []
        for row in rows:
            if conn.execute('UPDATE users SET nudge_sent_at = ? WHERE id = ? AND nudge_sent_at IS NULL',
                            (now, row['id'])).rowcount == 1:
                claimed.append(row)
        conn.commit()
    finally:
        conn.close()
    base = _deps.get('base_url', lambda: '')()
    sent = 0
    for row in claimed:
        sent += bool(mailer.send(row['email'], "Your first rewrite takes 10 seconds", 'get_started',
                                 username=row['username'], editor_url=f'{base}/editor',
                                 checker_url=f'{base}/ai-phrase-checker', daily_words=f'{free_daily_words():,}'))
    return sent


def admin_overview(conn, now):
    day_start = datetime(now.year, now.month, now.day)
    row = conn.execute('''SELECT COUNT(*) AS runs, COALESCE(SUM(words), 0) AS words, COUNT(DISTINCT user_id) AS users
                          FROM editor_activity WHERE created_at >= ?''', (day_start,)).fetchone()
    week = conn.execute('''SELECT COUNT(*) AS runs, COALESCE(SUM(words), 0) AS words, COUNT(DISTINCT user_id) AS users
                           FROM editor_activity WHERE created_at >= ?''', (now - timedelta(days=7),)).fetchone()
    shares = conn.execute('SELECT COUNT(*) AS n FROM shares WHERE expires_at > ?', (now,)).fetchone()['n']
    return {'today': dict(row), 'week': dict(week), 'live_shares': shares,
            'feedback_30d': feedback_summary(conn, now - timedelta(days=30))}
