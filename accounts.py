"""
The account's own controls, shared with the admin page:
- delete_user(): removes an account's personal data. The dashboard's "Delete account" and the admin's Delete both
  use it. Payments and invoices are kept, without the name and email, because accounting and tax law require it.
- export_zip(): "Download my data", a ZIP of JSON files plus the invoices as PDFs.
- account codes: 6-digit codes emailed to confirm an action. They are used to delete an account that signs in with
  Google or GitHub, and to confirm a school email for the student plan. Only a keyed hash of each code is kept.

Modules with tables of their own (support conversations, check history, ...) register on_delete and on_export
functions, so deleting and exporting an account cover them too.
"""
import hashlib
import hmac
import io
import json
import logging
import secrets
import zipfile
from datetime import timedelta

from flask import Blueprint, Response, jsonify, request, session

import billing
import db
import engage
import invoices
import mailer

logger = logging.getLogger(__name__)

bp = Blueprint('accounts', __name__)

DELETED = 'deleted'                     # banned_reason of an account kept only as an anonymous placeholder
CODE_LIFETIME = timedelta(minutes=15)
MAX_CODE_ATTEMPTS = 5
EXPORTS_PER_DAY = 3

# Set by app (accounts.setup)
_deps = {}
_cleanups = []      # fn(conn, user_id): delete what a module keeps about the account (inside the caller's transaction)
_exports = []       # fn(conn, user_id) -> {file name: JSON-able data} for "Download my data"


def setup(limiter, too_many_requests, verify_password, secret_key, base_url, business_name, admin_emails):
    _deps.update(limiter=limiter, too_many=too_many_requests, verify_password=verify_password, secret=secret_key,
                 base_url=base_url, business_name=business_name, admin_emails=admin_emails)


def on_delete(fn):
    _cleanups.append(fn)
    return fn


def on_export(fn):
    _exports.append(fn)
    return fn


def init_tables(conn):
    # One live code per account and purpose ('delete', 'student'); `detail` holds what the code confirms (the
    # school email address)
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS account_codes
                    (user_id INTEGER NOT NULL,
                     purpose TEXT NOT NULL,
                     detail TEXT,
                     code_hash TEXT NOT NULL,
                     expires_at TIMESTAMP NOT NULL,
                     sent_at TIMESTAMP NOT NULL,
                     attempts INTEGER NOT NULL DEFAULT 0,
                     PRIMARY KEY (user_id, purpose))'''))


def housekeeping(conn, now):
    conn.execute('DELETE FROM account_codes WHERE expires_at <= ?', (now,))


def limited(bucket, limit, window):
    retry_after = _deps['limiter'].hit(bucket, limit, window) if _deps.get('limiter') else 0
    return _deps['too_many'](retry_after) if retry_after else None


# ==========================================
#   EMAILED CODES
# ==========================================

def _digest(user_id, purpose, code):
    return hmac.new(_deps['secret'].encode(), f'{purpose}:{user_id}:{code}'.encode(), hashlib.sha256).hexdigest()


def issue_code(conn, user_id, purpose, now, detail=None):
    """A new 6-digit code for this account and purpose (replacing any earlier one). The caller commits and emails it."""
    code = f'{secrets.randbelow(1000000):06d}'
    conn.execute('''INSERT INTO account_codes (user_id, purpose, detail, code_hash, expires_at, sent_at, attempts)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT (user_id, purpose) DO UPDATE SET detail = excluded.detail, code_hash = excluded.code_hash,
                        expires_at = excluded.expires_at, sent_at = excluded.sent_at, attempts = 0''',
                 (user_id, purpose, detail, _digest(user_id, purpose, code), now + CODE_LIFETIME, now))
    return code


def check_code(conn, user_id, purpose, code, now):
    """(row, None) when `code` is the live code (it is then used up), else (None, message). The caller commits."""
    code = ''.join(c for c in str(code or '') if c.isdigit())
    if len(code) != 6:
        return None, 'Enter the 6-digit code from the email.'
    row = conn.execute('SELECT * FROM account_codes WHERE user_id = ? AND purpose = ?', (user_id, purpose)).fetchone()
    if row is None or db.to_datetime(row['expires_at']) <= now:
        return None, 'This code has expired. Send a new one.'
    if not hmac.compare_digest(row['code_hash'], _digest(user_id, purpose, code)):
        attempts = row['attempts'] + 1
        if attempts >= MAX_CODE_ATTEMPTS:
            conn.execute('DELETE FROM account_codes WHERE user_id = ? AND purpose = ?', (user_id, purpose))
            return None, 'Too many wrong codes. Send a new one.'
        conn.execute('UPDATE account_codes SET attempts = ? WHERE user_id = ? AND purpose = ?', (attempts, user_id, purpose))
        return None, "That code isn't right. Check the email and try again."
    conn.execute('DELETE FROM account_codes WHERE user_id = ? AND purpose = ?', (user_id, purpose))
    return row, None


# ==========================================
#   DELETING AN ACCOUNT
# ==========================================

def stop_autopay(user_id, now=None):
    """Cancel every live auto-renewal of the account (API plan and Editor Pro) at Razorpay. Returns None, or an
    error message if one couldn't be cancelled."""
    try:
        billing.cancel_all_autopay(user_id, now or db.utcnow())
    except Exception as e:
        logger.error('Could not cancel auto-renewal for user %s: %s', user_id, type(e).__name__)
        return "Auto-renewal couldn't be cancelled at Razorpay. Cancel it in the Razorpay dashboard."
    return None


def delete_user(conn, user, now):
    """Remove an account's personal data. With payments or invoices on record (kept for accounting and tax law),
    the account row stays as an anonymous placeholder ('anonymized'); otherwise it is removed entirely ('deleted').
    Stop its auto-renewals first (stop_autopay). The caller commits."""
    user_id = user['id']
    keys = [r['id'] for r in conn.execute('SELECT id FROM api_keys WHERE user_id = ?', (user_id,))]
    for key_id in keys:
        conn.execute('DELETE FROM api_usage WHERE api_key_id = ?', (key_id,))
    conn.execute('DELETE FROM api_keys WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM oauth_accounts WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM email_codes WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM account_codes WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM password_resets WHERE lower(email) = ?', (user['email'].lower(),))
    conn.execute('DELETE FROM login_failures WHERE email = ?', (user['email'].lower(),))
    conn.execute('DELETE FROM editor_plans WHERE user_id = ?', (user_id,))
    conn.execute('UPDATE users SET referred_by = NULL WHERE referred_by = ?', (user_id,))
    engage.delete_user_data(conn, user_id)
    for cleanup in _cleanups:
        cleanup(conn, user_id)
    kept = conn.execute('''SELECT 1 FROM payments WHERE user_id = ? AND status != 'created'
                           UNION SELECT 1 FROM invoices WHERE user_id = ?''', (user_id, user_id)).fetchone()
    conn.execute("DELETE FROM payments WHERE user_id = ? AND status = 'created'", (user_id,))
    if kept:
        conn.execute('''UPDATE users SET username = ?, email = ?, password = '!deleted', avatar_url = NULL, referral_code = NULL,
                               bonus_words = 0, banned_at = ?, banned_reason = ? WHERE id = ?''',
                     (f'deleted-{user_id}', f'deleted-{user_id}@deleted.invalid', now, DELETED, user_id))
        conn.execute('DELETE FROM billing_profiles WHERE user_id = ?', (user_id,))
        return 'anonymized'
    conn.execute('DELETE FROM referrals WHERE referrer_id = ? OR referred_id = ?', (user_id, user_id))
    for table in ('api_subscriptions', 'billing_profiles', 'autopay_subscriptions'):
        conn.execute(f'DELETE FROM {table} WHERE user_id = ?', (user_id,))
    conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
    return 'deleted'


def signs_in_with_password(user):
    return bool(user['password']) and not user['password'].startswith('!')


def _current_user(conn):
    return conn.execute('SELECT * FROM users WHERE id = ?', (session.get('user_id'),)).fetchone() if session.get('user_id') else None


@bp.route('/api/account/delete/code', methods=['POST'])
def send_delete_code():
    """Email a code that confirms deleting the account (for accounts without a password: Google / GitHub sign-in)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    too_many = limited(f"delete_code:{session['user_id']}", 3, 900)
    if too_many:
        return too_many
    now = db.utcnow()
    conn = db.connect()
    try:
        user = _current_user(conn)
        if user is None:
            return jsonify({'error': 'Sign in first.'}), 401
        code = issue_code(conn, user['id'], 'delete', now)
        conn.commit()
    finally:
        conn.close()
    message = mailer.build(user['email'], f"Code to delete your {_deps['business_name']} account: {code}", 'delete_code',
                           username=user['username'], code=code, minutes=int(CODE_LIFETIME.total_seconds() // 60))
    if not mailer.deliver(message):
        return jsonify({'error': "We couldn't send the email. Please try again later."}), 503
    return jsonify({'success': True, 'message': f"We sent a code to {user['email']}."})


@bp.route('/api/account/delete', methods=['POST'])
def delete_own_account():
    """Delete the signed-in account: its password (or an emailed code) and the word DELETE confirm it."""
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    too_many = limited(f"delete_account:{session['user_id']}", 10, 900)
    if too_many:
        return too_many
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    if str(data.get('confirm') or '').strip() != 'DELETE':
        return jsonify({'error': 'Type DELETE in capitals to confirm.'}), 400
    now = db.utcnow()
    conn = db.connect()
    try:
        user = _current_user(conn)
        if user is None:
            return jsonify({'error': 'Sign in first.'}), 401
        if user['email'].lower() in _deps['admin_emails']():
            return jsonify({'error': 'Admin accounts can\'t be deleted here. Remove the address from ADMIN_EMAILS first.'}), 400
        password = data.get('password')
        if isinstance(password, str) and password:
            if not _deps['verify_password'](user['password'], password):
                return jsonify({'error': "That password isn't right."}), 400
        elif data.get('code'):
            _row, error = check_code(conn, user['id'], 'delete', data.get('code'), now)
            conn.commit()
            if error:
                return jsonify({'error': error}), 400
        else:
            return jsonify({'error': 'Enter your password.' if signs_in_with_password(user) else
                            'Send yourself a code, then enter it.'}), 400
    finally:
        conn.close()

    warning = stop_autopay(user['id'], now)
    if warning:
        return jsonify({'error': warning + ' Then delete the account, or contact us.'}), 502
    conn = db.connect()
    try:
        outcome = delete_user(conn, user, now)
        conn.execute('INSERT INTO admin_actions (admin_id, action, target_user_id, details, created_at) VALUES (?, ?, ?, ?, ?)',
                     (user['id'], 'self_delete', user['id'], json.dumps({'outcome': outcome}), now))
        conn.commit()
    finally:
        conn.close()
    session.clear()
    logger.info('User %s deleted their account (%s)', user['id'], outcome)
    mailer.send(user['email'], f"Your {_deps['business_name']} account has been deleted", 'account_deleted',
                username=user['username'], kept=outcome == 'anonymized')
    return jsonify({'success': True, 'outcome': outcome, 'redirect': '/',
                    'message': 'Your account has been deleted.' + (
                        ' Your payments and invoices are kept, without your name and email, as tax law requires.'
                        if outcome == 'anonymized' else '')})


# ==========================================
#   DOWNLOAD MY DATA
# ==========================================

def _rows(conn, sql, params, skip=()):
    out = []
    for row in conn.execute(sql, params).fetchall():
        item = {}
        for key in row.keys():
            if key in skip:
                continue
            value = row[key]
            item[key] = db.timestamp_str(value) if hasattr(value, 'strftime') else value
        out.append(item)
    return out


def _fix_times(items, *columns):
    """SQLite gives timestamps back as text: same format as PostgreSQL's."""
    for item in items:
        for column in columns:
            if item.get(column):
                item[column] = db.timestamp_str(item[column])
    return items


def export_files(conn, user_id):
    """Everything kept about the account, as {file name: data}. Secrets never appear: no password hash, no API key
    (only its first characters), no code hashes."""
    user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    files = {
        'profile.json': {
            'username': user['username'], 'email': user['email'], 'email_verified': bool(user['email_verified']),
            'created_at': db.timestamp_str(user['created_at']), 'avatar_url': user['avatar_url'],
            'referral_code': user['referral_code'], 'bonus_words': user['bonus_words'],
            'password_set': signs_in_with_password(user),
            'sign_in_with': [r['provider'] for r in conn.execute('SELECT provider FROM oauth_accounts WHERE user_id = ?', (user_id,))],
        },
        'editor_words_per_day.json': _rows(conn, 'SELECT day, words FROM editor_daily WHERE user_id = ? ORDER BY day', (user_id,)),
        'editor_activity.json': _fix_times(_rows(conn, '''SELECT created_at, words, tone, ultimate, changed, seconds
                                                          FROM editor_activity WHERE user_id = ? ORDER BY created_at''', (user_id,)),
                                           'created_at'),
        'share_links.json': _fix_times(_rows(conn, '''SELECT id, created_at, expires_at, tone, ultimate, input_text, output_text,
                                                             changed, views FROM shares WHERE user_id = ? ORDER BY created_at''',
                                             (user_id,)), 'created_at', 'expires_at'),
        'ratings.json': _fix_times(_rows(conn, '''SELECT created_at, rating, reasons, comment, tone, ultimate, words, changed,
                                                         input_text, output_text FROM feedback WHERE user_id = ? ORDER BY created_at''',
                                         (user_id,)), 'created_at'),
        'api_keys.json': _fix_times(_rows(conn, '''SELECT key_name, key_prefix, created_at, is_active FROM api_keys
                                                   WHERE user_id = ? ORDER BY created_at''', (user_id,)), 'created_at'),
        'api_usage.json': _fix_times(_rows(conn, '''SELECT k.key_prefix, u.endpoint, u.status, u.response_time, u.error_message,
                                                           u.timestamp FROM api_usage u JOIN api_keys k ON k.id = u.api_key_id
                                                    WHERE k.user_id = ? ORDER BY u.timestamp''', (user_id,)), 'timestamp'),
        'api_plan.json': _fix_times(_rows(conn, '''SELECT plan_id, cycle, requests_limit, requests_used, credits, period_start,
                                                          period_end FROM api_subscriptions WHERE user_id = ?''', (user_id,)),
                                    'period_start', 'period_end'),
        'editor_plan.json': _fix_times(_rows(conn, '''SELECT source, cycle, period_end, school_email, verified_at, created_at
                                                      FROM editor_plans WHERE user_id = ?''', (user_id,)),
                                       'period_end', 'verified_at', 'created_at'),
        'auto_renewals.json': _fix_times(_rows(conn, '''SELECT product_id, currency, amount, status, created_at, updated_at
                                                        FROM autopay_subscriptions WHERE user_id = ? ORDER BY created_at''',
                                               (user_id,)), 'created_at', 'updated_at'),
        'payments.json': _fix_times(_rows(conn, '''SELECT id, plan_id AS product, currency, amount, status, created_at, paid_at,
                                                          coupon_code, discount, refunded_amount, razorpay_payment_id
                                                   FROM payments WHERE user_id = ? AND status != 'created' ORDER BY created_at''',
                                            (user_id,)), 'created_at', 'paid_at'),
        'billing_profile.json': invoices.get_profile(conn, user_id),
        'referrals.json': {
            'people_you_referred': _fix_times(_rows(conn, '''SELECT created_at, status, referrer_credits, referrer_words
                                                             FROM referrals WHERE referrer_id = ? ORDER BY created_at''',
                                                    (user_id,)), 'created_at'),
            'referred_by_someone': bool(conn.execute('SELECT 1 FROM referrals WHERE referred_id = ?', (user_id,)).fetchone()),
        },
    }
    for export in _exports:
        files.update(export(conn, user_id))
    return files


README = '''Your data from {business}, exported on {date} (UTC).

Each .json file holds one kind of record; invoices/ has your invoices as PDFs.
Your editor texts are never stored, so they aren't here, except where you chose to keep them:
share links and ratings sent with "include my text".
API keys appear only by their first characters; the full key was shown once, when it was made.

To delete your account, use Delete account on your dashboard.
'''


def export_zip(user_id, now):
    conn = db.connect()
    try:
        files = export_files(conn, user_id)
        invoice_ids = [r['id'] for r in conn.execute('SELECT id FROM invoices WHERE user_id = ? ORDER BY id', (user_id,))]
    finally:
        conn.close()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('README.txt', README.format(business=_deps.get('business_name', 'AI Humanizer'),
                                                     date=now.strftime('%Y-%m-%d %H:%M')))
        for name, data in files.items():
            archive.writestr(name, json.dumps(data, indent=2, ensure_ascii=False, default=str))
        for invoice_id in invoice_ids:
            try:
                result = invoices.pdf_for(invoice_id, user_id)
            except Exception as e:
                logger.error('Invoice %s PDF for export failed: %s', invoice_id, type(e).__name__)
                continue
            if result:
                archive.writestr(f'invoices/{result[0]}', result[1])
    return buffer.getvalue()


@bp.route('/api/account/export', methods=['GET'])
def export_my_data():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    too_many = limited(f"export:{session['user_id']}", EXPORTS_PER_DAY, 86400)
    if too_many:
        return too_many
    now = db.utcnow()
    data = export_zip(session['user_id'], now)
    return Response(data, mimetype='application/zip', headers={
        'Content-Disposition': f'attachment; filename="my-data-{now:%Y-%m-%d}.zip"'})
