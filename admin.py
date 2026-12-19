"""
Admin panel: look up users, see payments, issue refunds, grant plans, credits and bonus words, manage coupons,
suspend, reinstate or delete accounts, read ratings of results, set Pro's prices, manage the student plan
and its email domains, answer the support inbox (support.py), and check that email is being sent.

Admins are the accounts whose email is listed in ADMIN_EMAILS (comma-separated) and has been
verified (by the emailed link, Google/GitHub sign-in or a password reset), so nobody can claim
the role by signing up with an admin's address. Everyone else gets a 404, which doesn't reveal
that the panel exists. Every change is recorded in admin_actions.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, abort, g, jsonify, render_template, request, session

import accounts
import billing
import db
import engage
import mailer
import sitesettings

logger = logging.getLogger(__name__)

bp = Blueprint('admin', __name__, url_prefix='/admin')

COUPON_CODE = re.compile(r'^[A-Z0-9_-]{3,32}$')


def admin_emails():
    return {e.strip().lower() for e in os.environ.get('ADMIN_EMAILS', '').split(',') if e.strip()}


def current_admin():
    """The signed-in user if they're an admin, otherwise None."""
    user_id, emails = session.get('user_id'), admin_emails()
    if not user_id or not emails:
        return None
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, username, email, email_verified FROM users WHERE id = ?', (user_id,)).fetchone()
    finally:
        conn.close()
    return user if user and user['email_verified'] and user['email'].lower() in emails else None


def admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        g.admin = current_admin()
        if g.admin is None:
            abort(404)
        return f(*args, **kwargs)
    return wrapped


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def log_action(conn, action, target_user_id=None, **details):
    conn.execute('INSERT INTO admin_actions (admin_id, action, target_user_id, details, created_at) VALUES (?, ?, ?, ?, ?)',
                 (g.admin['id'], action, target_user_id, json.dumps(details), db.utcnow()))
    logger.info('Admin %s: %s (user %s)', g.admin['id'], action, target_user_id)


def ts(value):
    return db.timestamp_str(value)


def to_minor(value):
    """'99' or '99.50' (rupees / dollars) -> 9900 / 9950, or None if not a positive amount."""
    try:
        amount = round(float(str(value).strip()) * 100)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def payment_dict(p):
    return {'id': p['id'], 'user_id': p['user_id'], 'email': p['email'], 'product': billing.product_name(p['plan_id']),
            'amount': billing.format_price(p['amount'], p['currency']), 'currency': p['currency'],
            'refunded': billing.format_price(p['refunded_amount'] or 0, p['currency']) if p['refunded_amount'] else None,
            'refundable': (p['amount'] - (p['refunded_amount'] or 0)) / 100 if p['razorpay_payment_id'] else 0,
            'status': p['status'], 'coupon': p['coupon_code'], 'auto_renewal': bool(p['razorpay_subscription_id']),
            'razorpay_payment_id': p['razorpay_payment_id'], 'invoice_id': p['invoice_id'], 'invoice_number': p['invoice_number'],
            'created_at': ts(p['created_at']), 'paid_at': ts(p['paid_at'])}


PAYMENT_QUERY = '''SELECT p.*, u.email, i.id AS invoice_id, i.number AS invoice_number
                   FROM payments p JOIN users u ON u.id = p.user_id LEFT JOIN invoices i ON i.payment_id = p.id'''

# ==========================================
#   PAGES
# ==========================================

@bp.route('')
@admin_required
def panel():
    # Pro first, then pay as you go, then the old plans (still granted on request, no longer sold)
    order = {'bundle': 0, 'topup': 1}
    products = [{'id': pid, 'name': p['name'] + ('' if billing.on_sale(pid) or '(old plan)' in p['name'] else ' (not sold)')}
                for pid, p in sorted(billing.PRODUCTS.items(), key=lambda item: order.get(item[1]['kind'], 2))]
    return render_template('admin.html', products=products)


@bp.route('/api/overview')
@admin_required
def overview():
    now = db.utcnow()
    conn = db.connect()
    try:
        users = conn.execute('''SELECT COUNT(*) AS total, SUM(CASE WHEN email_verified = 1 THEN 1 ELSE 0 END) AS verified,
                                       SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS week
                                FROM users''', (now - timedelta(days=7),)).fetchone()
        paying = conn.execute(f'''SELECT COUNT(*) AS n FROM api_subscriptions
                                  WHERE plan_id IN ({",".join("?" * len(billing.PLANS))}) AND period_end > ?''',
                              (*billing.PLANS, now)).fetchone()['n']
        autopay = conn.execute(f'''SELECT COUNT(*) AS n FROM autopay_subscriptions
                                   WHERE status IN ({",".join("?" * len(billing.AUTOPAY_LIVE))})''', billing.AUTOPAY_LIVE).fetchone()['n']
        revenue = conn.execute('''SELECT currency, SUM(amount - refunded_amount) AS total, COUNT(*) AS n FROM payments
                                  WHERE status IN ('paid', 'refunded') AND paid_at >= ? GROUP BY currency''',
                               (now - timedelta(days=30),)).fetchall()
        requests_day = conn.execute('SELECT COUNT(*) AS n FROM api_usage WHERE timestamp >= ?', (now - timedelta(days=1),)).fetchone()['n']
        suspended = conn.execute('SELECT COUNT(*) AS n FROM users WHERE banned_at IS NOT NULL').fetchone()['n']
        editor = engage.admin_overview(conn, now)
        plans = conn.execute('''SELECT SUM(CASE WHEN source = 'student' THEN 1 ELSE 0 END) AS students,
                                       SUM(CASE WHEN source != 'student' THEN 1 ELSE 0 END) AS pro
                                FROM editor_plans WHERE period_end > ?''', (now,)).fetchone()
        pro = conn.execute('SELECT COUNT(*) AS n FROM api_subscriptions WHERE plan_id = ? AND period_end > ?',
                           (billing.PRO_PLAN, now)).fetchone()['n']
        support_open = conn.execute("SELECT COUNT(*) AS n FROM support_threads WHERE status = 'open'").fetchone()['n']
    finally:
        conn.close()
    return jsonify({
        'users': users['total'] or 0, 'verified': users['verified'] or 0, 'signups_week': users['week'] or 0,
        'paying': paying, 'autopay': autopay, 'requests_day': requests_day, 'suspended': suspended,
        'editor': editor, 'mail': mail_status(),
        'editor_pro': plans['pro'] or 0, 'pro': pro, 'students': plans['students'] or 0, 'support_open': support_open,
        'revenue_30d': [{'currency': r['currency'], 'total': billing.format_price(r['total'] or 0, r['currency']), 'payments': r['n']}
                        for r in revenue],
    })

# ==========================================
#   USERS
# ==========================================

@bp.route('/api/users')
@admin_required
def search_users():
    q = (request.args.get('q') or '').strip().lower()[:100]
    conn = db.connect()
    try:
        sql = '''SELECT u.id, u.username, u.email, u.created_at, u.email_verified, u.banned_at, s.plan_id, s.period_end,
                        s.credits
                 FROM users u LEFT JOIN api_subscriptions s ON s.user_id = u.id'''
        if q:
            rows = conn.execute(sql + ' WHERE lower(u.email) LIKE ? OR lower(u.username) LIKE ? OR CAST(u.id AS TEXT) = ? '
                                      'ORDER BY u.id DESC LIMIT 50', (f'%{q}%', f'%{q}%', q)).fetchall()
        else:
            rows = conn.execute(sql + ' ORDER BY u.id DESC LIMIT 50').fetchall()
    finally:
        conn.close()
    return jsonify({'users': [{'id': r['id'], 'username': r['username'], 'email': r['email'], 'created_at': ts(r['created_at']),
                               'verified': bool(r['email_verified']), 'plan': billing.plan_label(r['plan_id']) if r['plan_id'] else None,
                               'credits': r['credits'] or 0, 'suspended': bool(r['banned_at'])} for r in rows]})


@bp.route('/api/users/<int:user_id>')
@admin_required
def user_detail(user_id):
    now = db.utcnow()
    conn = db.connect()
    try:
        user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return jsonify({'error': 'User not found.'}), 404
        providers = [r['provider'] for r in conn.execute('SELECT provider FROM oauth_accounts WHERE user_id = ?', (user_id,))]
        sub = conn.execute('SELECT * FROM api_subscriptions WHERE user_id = ?', (user_id,)).fetchone()
        payments = conn.execute(PAYMENT_QUERY + ' WHERE p.user_id = ? ORDER BY p.created_at DESC LIMIT 50', (user_id,)).fetchall()
        autopay = conn.execute('SELECT * FROM autopay_subscriptions WHERE user_id = ? ORDER BY created_at DESC LIMIT 5', (user_id,)).fetchall()
        keys = conn.execute('SELECT COUNT(*) AS n FROM api_keys WHERE user_id = ? AND is_active = 1', (user_id,)).fetchone()['n']
        usage = conn.execute('''SELECT COUNT(*) AS total, SUM(CASE WHEN u.timestamp >= ? THEN 1 ELSE 0 END) AS month
                                FROM api_usage u JOIN api_keys k ON k.id = u.api_key_id WHERE k.user_id = ?''',
                             (now - timedelta(days=30), user_id)).fetchone()
        referrals = conn.execute('''SELECT r.status, r.created_at, u.email FROM referrals r JOIN users u ON u.id = r.referred_id
                                    WHERE r.referrer_id = ? ORDER BY r.created_at DESC LIMIT 20''', (user_id,)).fetchall()
        referrer = conn.execute('SELECT id, email FROM users WHERE id = ?', (user['referred_by'],)).fetchone() if user['referred_by'] else None
        profile = conn.execute('SELECT * FROM billing_profiles WHERE user_id = ?', (user_id,)).fetchone()
        quota = engage.allowance(conn, user, now)
        editor = conn.execute('''SELECT COUNT(*) AS runs, COALESCE(SUM(words), 0) AS words, MAX(created_at) AS last
                                 FROM editor_activity WHERE user_id = ?''', (user_id,)).fetchone()
        shares = conn.execute('SELECT COUNT(*) AS n FROM shares WHERE user_id = ? AND expires_at > ?', (user_id, now)).fetchone()['n']
        editor_plan = conn.execute('SELECT * FROM editor_plans WHERE user_id = ?', (user_id,)).fetchone()
    finally:
        conn.close()

    return jsonify({
        'user': {'id': user['id'], 'username': user['username'], 'email': user['email'], 'created_at': ts(user['created_at']),
                 'verified': bool(user['email_verified']), 'providers': providers,
                 'password_login': user['password'] != '!oauth', 'referral_code': user['referral_code'],
                 'referred_by': {'id': referrer['id'], 'email': referrer['email']} if referrer else None,
                 'suspended': bool(user['banned_at']), 'suspended_at': ts(user['banned_at']),
                 'suspended_reason': user['banned_reason'], 'admin_account': user['email'].lower() in admin_emails()},
        'editor': {'runs': editor['runs'] or 0, 'words': editor['words'] or 0, 'last_used': ts(editor['last']),
                   'bonus_words': user['bonus_words'] or 0, 'quota': quota, 'live_shares': shares},
        'editor_plan': {'source': editor_plan['source'], 'cycle': editor_plan['cycle'], 'period_end': ts(editor_plan['period_end']),
                        'active': db.to_datetime(editor_plan['period_end']) > now, 'school_email': editor_plan['school_email'],
                        'verified_at': ts(editor_plan['verified_at'])} if editor_plan else None,
        'subscription': {'plan': billing.plan_label(sub['plan_id']), 'cycle': sub['cycle'], 'requests_limit': sub['requests_limit'],
                         'requests_used': sub['requests_used'], 'credits': sub['credits'], 'period_end': ts(sub['period_end']),
                         'active': db.to_datetime(sub['period_end']) > now and sub['requests_used'] < sub['requests_limit']} if sub else None,
        'autopay': [{'product': billing.product_name(a['product_id']), 'status': a['status'], 'id': a['razorpay_subscription_id'],
                     'created_at': ts(a['created_at'])} for a in autopay],
        'payments': [payment_dict(p) for p in payments],
        'keys': keys, 'requests_total': usage['total'] or 0, 'requests_30d': usage['month'] or 0,
        'referrals': [{'email': r['email'], 'status': r['status'], 'created_at': ts(r['created_at'])} for r in referrals],
        'billing_profile': {'business_name': profile['business_name'], 'gstin': profile['gstin'], 'state_code': profile['state_code'],
                            'address': profile['address']} if profile else None,
    })


@bp.route('/api/users/<int:user_id>/grant', methods=['POST'])
@admin_required
def grant(user_id):
    data = body()
    product_id = data.get('product')
    note = str(data.get('note') or '')[:200]
    if product_id not in billing.PRODUCTS:
        return jsonify({'error': 'Choose a plan or pay as you go.'}), 400
    conn = db.connect()
    try:
        if not conn.execute('SELECT 1 FROM users WHERE id = ?', (user_id,)).fetchone():
            return jsonify({'error': 'User not found.'}), 404
        product = billing.PRODUCTS[product_id]
        now = db.utcnow()
        if product['kind'] in ('editor', 'bundle'):
            # Given, not bought: the dashboard says "from us", and it isn't a paid plan to renew
            billing.grant_editor_plan(conn, user_id, now, billing.CYCLES[product['cycle']]['period'], 'admin',
                                      product['cycle'])
        if product['kind'] == 'bundle':
            billing.grant_plan(conn, user_id, product['plan'], now, product['cycle'])
        elif product['kind'] != 'editor':
            billing.grant_product(conn, user_id, product_id, now)
        log_action(conn, 'grant', user_id, product=product_id, note=note)
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': f'Granted {billing.product_name(product_id)}.'})


@bp.route('/api/users/<int:user_id>/credits', methods=['POST'])
@admin_required
def add_credits(user_id):
    data = body()
    try:
        credits = int(data.get('credits'))
    except (TypeError, ValueError):
        credits = 0
    note = str(data.get('note') or '')[:200]
    if not 0 < credits <= 1_000_000:
        return jsonify({'error': 'Enter a number of requests between 1 and 1,000,000.'}), 400
    conn = db.connect()
    try:
        if not conn.execute('SELECT 1 FROM users WHERE id = ?', (user_id,)).fetchone():
            return jsonify({'error': 'User not found.'}), 404
        billing.add_credits(conn, user_id, credits, db.utcnow())
        log_action(conn, 'credits', user_id, credits=credits, note=note)
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': f'Added {credits:,} requests.'})


@bp.route('/api/users/<int:user_id>/verify', methods=['POST'])
@admin_required
def verify_user(user_id):
    conn = db.connect()
    try:
        updated = conn.execute('UPDATE users SET email_verified = 1 WHERE id = ?', (user_id,)).rowcount
        if updated:
            log_action(conn, 'verify_email', user_id)
        conn.commit()
    finally:
        conn.close()
    if not updated:
        return jsonify({'error': 'User not found.'}), 404
    return jsonify({'success': True, 'message': 'Email marked as verified.'})


@bp.route('/api/users/<int:user_id>/words', methods=['POST'])
@admin_required
def add_words(user_id):
    data = body()
    try:
        words = int(data.get('words'))
    except (TypeError, ValueError):
        words = 0
    note = str(data.get('note') or '')[:200]
    if not 0 < words <= 10_000_000:
        return jsonify({'error': 'Enter a number of words between 1 and 10,000,000.'}), 400
    conn = db.connect()
    try:
        if not conn.execute('SELECT 1 FROM users WHERE id = ?', (user_id,)).fetchone():
            return jsonify({'error': 'User not found.'}), 404
        engage.grant_bonus_words(conn, user_id, words)
        log_action(conn, 'bonus_words', user_id, words=words, note=note)
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': f'Added {words:,} bonus words.'})

# ==========================================
#   SUSPEND, REINSTATE, DELETE
# ==========================================

def target_user(conn, user_id):
    """(user, error response): admins can't suspend or delete themselves or another admin."""
    user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    if user is None:
        return None, (jsonify({'error': 'User not found.'}), 404)
    if user['id'] == g.admin['id'] or user['email'].lower() in admin_emails():
        return None, (jsonify({'error': "Admin accounts can't be suspended or deleted here."}), 400)
    return user, None


def stop_autopay(user_id):
    """Cancel every live auto-renewal (API plan and Editor Pro) at Razorpay. Returns None, or an error message if
    one couldn't be cancelled."""
    return accounts.stop_autopay(user_id)


@bp.route('/api/users/<int:user_id>/suspend', methods=['POST'])
@admin_required
def suspend(user_id):
    reason = str(body().get('reason') or '').strip()[:300]
    conn = db.connect()
    try:
        user, error = target_user(conn, user_id)
        if error:
            return error
        if user['banned_at']:
            return jsonify({'error': 'This account is already suspended.'}), 400
    finally:
        conn.close()
    # Suspended accounts aren't charged again
    warning = stop_autopay(user_id)
    conn = db.connect()
    try:
        conn.execute('UPDATE users SET banned_at = ?, banned_reason = ? WHERE id = ?', (db.utcnow(), reason or None, user_id))
        log_action(conn, 'suspend', user_id, reason=reason)
        conn.commit()
    finally:
        conn.close()
    message = 'Account suspended: it is signed out everywhere and its API keys stop working.'
    return jsonify({'success': True, 'message': message + (f' {warning}' if warning else ''), 'warning': warning})


@bp.route('/api/users/<int:user_id>/reinstate', methods=['POST'])
@admin_required
def reinstate(user_id):
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, banned_at, banned_reason FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return jsonify({'error': 'User not found.'}), 404
        if not user['banned_at']:
            return jsonify({'error': "This account isn't suspended."}), 400
        if user['banned_reason'] == DELETED:
            return jsonify({'error': 'This account was deleted.'}), 400
        conn.execute('UPDATE users SET banned_at = NULL, banned_reason = NULL WHERE id = ?', (user_id,))
        log_action(conn, 'reinstate', user_id)
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Account reinstated. It can sign in again.'})


DELETED = accounts.DELETED
# Deleting an account is shared with the dashboard's "Delete account" (accounts.py)
delete_account = accounts.delete_user


@bp.route('/api/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def delete_user(user_id):
    confirm = str(body().get('confirm') or '').strip().lower()
    conn = db.connect()
    try:
        user, error = target_user(conn, user_id)
        if error:
            return error
        if confirm != user['email'].lower():
            return jsonify({'error': "Type the account's email address to confirm."}), 400
    finally:
        conn.close()
    warning = stop_autopay(user_id)
    if warning:
        return jsonify({'error': warning + ' Then delete the account.'}), 502
    conn = db.connect()
    try:
        outcome = delete_account(conn, user, db.utcnow())
        log_action(conn, 'delete_account', user_id, outcome=outcome)
        conn.commit()
    finally:
        conn.close()
    message = ('Account deleted.' if outcome == 'deleted' else
               'Account deleted. Its payments and invoices are kept, without its name and email, for the accounts.')
    return jsonify({'success': True, 'message': message, 'outcome': outcome})

# ==========================================
#   RATINGS OF RESULTS
# ==========================================

@bp.route('/api/feedback')
@admin_required
def list_feedback():
    rating = request.args.get('rating')
    conn = db.connect()
    try:
        sql = '''SELECT f.*, u.email FROM feedback f LEFT JOIN users u ON u.id = f.user_id'''
        if rating in ('up', 'down'):
            rows = conn.execute(sql + ' WHERE f.rating = ? ORDER BY f.id DESC LIMIT 100', (rating,)).fetchall()
        else:
            rows = conn.execute(sql + ' ORDER BY f.id DESC LIMIT 100').fetchall()
        summary = engage.feedback_summary(conn, db.utcnow() - timedelta(days=30))
    finally:
        conn.close()
    return jsonify({'summary': summary, 'feedback': [
        {'id': r['id'], 'email': r['email'], 'created_at': ts(r['created_at']), 'rating': r['rating'],
         'reasons': [engage.FEEDBACK_REASONS.get(x, x) for x in json.loads(r['reasons'] or '[]')], 'comment': r['comment'],
         'tone': r['tone'], 'ultimate': bool(r['ultimate']), 'words': r['words'], 'changed': r['changed'],
         'input': r['input_text'], 'output': r['output_text']} for r in rows]})

# ==========================================
#   EMAIL
# ==========================================

def mail_status():
    status = mailer.status()
    setting = os.environ.get('REQUIRE_EMAIL_VERIFICATION', '')
    # (the same rule as app.verification_required)
    status['verification_required'] = setting == '1' if setting in ('0', '1') else status['configured']
    for key in ('last_sent_at', 'last_error_at'):
        if status[key]:
            status[key] = datetime.utcfromtimestamp(status[key]).strftime('%Y-%m-%d %H:%M:%S')
    return status


@bp.route('/api/mail')
@admin_required
def mail():
    return jsonify(mail_status())


@bp.route('/api/mail/check')
@admin_required
def mail_check():
    """Why emails may land in spam: the sender address and its domain's DNS records (looked up when asked)."""
    return jsonify(mailer.deliverability())


@bp.route('/api/mail/test', methods=['POST'])
@admin_required
def mail_test():
    sent = mailer.deliver(mailer.build(g.admin['email'], 'Test email from the admin panel', 'admin_test',
                                       username=g.admin['username'], description=mailer.describe()))
    conn = db.connect()
    try:
        log_action(conn, 'test_email', None, sent=sent)
        conn.commit()
    finally:
        conn.close()
    if not sent:
        return jsonify({'error': f"Sending failed ({mailer.status()['last_error']}). Check the server log and the "
                                 "email settings.", 'mail': mail_status()}), 502
    return jsonify({'success': True, 'message': f"Sent to {g.admin['email']}. Check the inbox (and spam).",
                    'mail': mail_status()})

# ==========================================
#   PAYMENTS
# ==========================================

@bp.route('/api/payments')
@admin_required
def list_payments():
    status = request.args.get('status') or 'paid,refunded'
    statuses = [s for s in status.split(',') if s in ('created', 'paid', 'refunded')] or ['paid', 'refunded']
    q = (request.args.get('q') or '').strip().lower()[:100]
    params = list(statuses)
    sql = PAYMENT_QUERY + f' WHERE p.status IN ({",".join("?" * len(statuses))})'
    if q:
        sql += ' AND (lower(u.email) LIKE ? OR p.razorpay_payment_id = ? OR p.razorpay_order_id = ? OR lower(i.number) = ?)'
        params += [f'%{q}%', q, q, q]
    conn = db.connect()
    try:
        rows = conn.execute(sql + ' ORDER BY p.created_at DESC LIMIT 100', params).fetchall()
    finally:
        conn.close()
    return jsonify({'payments': [payment_dict(p) for p in rows]})


@bp.route('/api/payments/<int:payment_id>/refund', methods=['POST'])
@admin_required
def refund(payment_id):
    data = body()
    amount = None
    if str(data.get('amount') or '').strip():
        amount = to_minor(data.get('amount'))
        if amount is None:
            return jsonify({'error': 'Enter a valid amount, or leave it empty for a full refund.'}), 400
    revoke = data.get('revoke', True) is not False
    try:
        payment = billing.refund_payment(payment_id, db.utcnow(), amount, revoke)
    except billing.PaymentError as e:
        return jsonify({'error': str(e)}), 400
    conn = db.connect()
    try:
        log_action(conn, 'refund', payment['user_id'], payment=payment_id, amount=amount or 'full', revoke=revoke,
                   refund_id=payment['refund_id'])
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Refund issued. Razorpay returns the money in 5-7 working days.'})

# ==========================================
#   COUPONS
# ==========================================

@bp.route('/api/coupons')
@admin_required
def list_coupons():
    conn = db.connect()
    try:
        rows = conn.execute('SELECT * FROM coupons ORDER BY created_at DESC LIMIT 200').fetchall()
    finally:
        conn.close()
    return jsonify({'coupons': [{'code': c['code'], 'percent_off': c['percent_off'], 'max_redemptions': c['max_redemptions'],
                                 'redeemed': c['redeemed_count'], 'expires_at': ts(c['expires_at']), 'applies_to': c['applies_to'] or '',
                                 'active': bool(c['active'])} for c in rows]})


@bp.route('/api/coupons', methods=['POST'])
@admin_required
def create_coupon():
    data = body()
    code = billing.normalize_code(data.get('code'))
    if not COUPON_CODE.match(code):
        return jsonify({'error': 'Use 3-32 letters, digits, "-" or "_" for the code.'}), 400
    try:
        percent = int(data.get('percent_off'))
    except (TypeError, ValueError):
        percent = 0
    if not 1 <= percent <= 100:
        return jsonify({'error': 'The discount must be between 1% and 100%.'}), 400
    max_redemptions = None
    if str(data.get('max_redemptions') or '').strip():
        try:
            max_redemptions = int(data['max_redemptions'])
        except (TypeError, ValueError):
            max_redemptions = 0
        if max_redemptions < 1:
            return jsonify({'error': 'Maximum uses must be a positive number, or empty for unlimited.'}), 400
    expires_at = None
    if str(data.get('expires_at') or '').strip():
        try:
            # The coupon works through the end of that day (UTC)
            expires_at = datetime.strptime(str(data['expires_at']).strip(), '%Y-%m-%d') + timedelta(days=1)
        except ValueError:
            return jsonify({'error': 'Use YYYY-MM-DD for the expiry date.'}), 400
    targets = [t.strip() for t in str(data.get('applies_to') or '').split(',') if t.strip()]
    allowed = set(billing.PRODUCTS) | {'plans', 'monthly', 'yearly', 'editor', 'pro'}
    if any(t not in allowed for t in targets):
        return jsonify({'error': 'Unknown product in "applies to".'}), 400

    conn = db.connect()
    try:
        conn.execute('''INSERT INTO coupons (code, percent_off, max_redemptions, redeemed_count, expires_at, active, applies_to, created_at)
                        VALUES (?, ?, ?, 0, ?, 1, ?, ?)''',
                     (code, percent, max_redemptions, expires_at, ','.join(targets) or None, db.utcnow()))
        log_action(conn, 'coupon_create', None, code=code, percent_off=percent)
        conn.commit()
    except db.IntegrityError:
        return jsonify({'error': 'A coupon with that code already exists.'}), 400
    finally:
        conn.close()
    return jsonify({'success': True, 'message': f'Coupon {code} created.'})


@bp.route('/api/coupons/<code>/toggle', methods=['POST'])
@admin_required
def toggle_coupon(code):
    code = billing.normalize_code(code)
    conn = db.connect()
    try:
        updated = conn.execute('UPDATE coupons SET active = 1 - active WHERE code = ?', (code,)).rowcount
        if updated:
            log_action(conn, 'coupon_toggle', None, code=code)
        conn.commit()
    finally:
        conn.close()
    if not updated:
        return jsonify({'error': 'Coupon not found.'}), 404
    return jsonify({'success': True})

# ==========================================
#   PLANS: EDITOR PRO PRICES
# ==========================================

TIER_LABELS = {'india': 'India', 'lower': 'Lower-income countries', 'middle': 'Middle-income countries',
               'high': 'High-income countries'}


@bp.route('/api/plans')
@admin_required
def pro_plan_prices():
    """Pro's monthly price per region (yearly is 10 months); a region without one set uses the built-in price."""
    prices = billing.pro_prices()
    tiers = []
    for tier, info in billing.PRICE_TIERS.items():
        amount = prices[tier]
        tiers.append({'tier': tier, 'label': TIER_LABELS.get(tier, tier), 'currency': info['currency'],
                      'monthly': '' if billing.pro_price_is_default(tier) else f'{amount / 100:g}',
                      'monthly_price': billing.format_price(amount, info['currency']),
                      'yearly_price': billing.format_price(amount * billing.CYCLES['yearly']['price_months'], info['currency']),
                      'default_price': billing.format_price(info['prices']['pro'], info['currency'])})
    return jsonify({'tiers': tiers, 'name': billing.PRO_NAME, 'requests': billing.PLANS[billing.PRO_PLAN]['requests'],
                    'min_price': billing.format_price(billing.MIN_CHARGE, 'INR') + ' / ' + billing.format_price(billing.MIN_CHARGE, 'USD')})


@bp.route('/api/plans', methods=['POST'])
@admin_required
def set_pro_plan_price():
    data = body()
    tier = data.get('tier')
    if tier not in billing.PRICE_TIERS:
        return jsonify({'error': 'Unknown region.'}), 400
    raw = str(data.get('monthly') or '').strip()
    amount = to_minor(raw) if raw else None
    if raw and (amount is None or amount < billing.MIN_CHARGE or amount > 10_000_000):
        return jsonify({'error': 'Enter a monthly price of at least 1, or leave it empty for the built-in price.'}), 400
    conn = db.connect()
    try:
        billing.set_pro_price(conn, tier, amount)
        log_action(conn, 'pro_price', None, tier=tier, amount=amount)
        conn.commit()
    finally:
        conn.close()
    price = billing.format_price(billing.pro_prices()[tier], billing.PRICE_TIERS[tier]['currency'])
    return jsonify({'success': True, 'message': f"{billing.PRO_NAME} for {TIER_LABELS[tier]}: {price} a month"
                                                f"{'' if amount else ' (the built-in price)'}."})

# ==========================================
#   SITE SETTINGS (sitesettings.py)
# ==========================================

# Shown as set / not set only, never their values; they stay in the server's environment
SECRETS = [
    ('Razorpay API keys', ('RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET'), 'Payments'),
    ('Razorpay webhook secret', ('RAZORPAY_WEBHOOK_SECRET',), 'Confirms payments if the browser closes'),
    ('Email: SMTP password', ('SENDER_EMAIL', 'SENDER_PASSWORD'), 'Sign-up codes, receipts, replies'),
    ('Email: Brevo API key', ('SENDER_EMAIL', 'BREVO_API_KEY'), 'Instead of SMTP'),
    ('Google sign-in', ('GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET'), ''),
    ('GitHub sign-in', ('GITHUB_CLIENT_ID', 'GITHUB_CLIENT_SECRET'), ''),
    ('Cloudflare Turnstile', ('TURNSTILE_SITE_KEY', 'TURNSTILE_SECRET_KEY'), 'Bot check on sign-up and the contact form'),
    ('CRON_SECRET', ('CRON_SECRET',), 'The daily tasks (GitHub Actions)'),
    ('SECRET_KEY', ('SECRET_KEY',), 'Keeps people signed in across restarts'),
    ('DATABASE_URL', ('DATABASE_URL',), 'PostgreSQL; without it, SQLite'),
]


def server_info():
    """What the admin page shows about the server: no secret values, no email addresses."""
    import shutil
    import humanizer
    import paraphraser
    import plagiarism
    import toolmodels
    env = os.environ.get
    key_id = env('RAZORPAY_KEY_ID', '')
    try:
        free_mb = shutil.disk_usage(os.path.dirname(os.path.abspath(__file__))).free // (1024 * 1024)
    except OSError:
        free_mb = None
    verification = env('REQUIRE_EMAIL_VERIFICATION', '')
    return {
        'secrets': [{'label': label, 'set': all(env(name, '').strip() for name in names), 'names': list(names), 'note': note}
                    for label, names, note in SECRETS],
        'settings': [
            {'label': 'Site address (SITE_URL)', 'value': env('SITE_URL', '') or 'Not set: the address each request comes in on'},
            {'label': 'Admins (ADMIN_EMAILS)', 'value': f"{len(admin_emails())} address{'es' if len(admin_emails()) != 1 else ''}"},
            {'label': 'Email verification for new accounts',
             'value': {'1': 'Required', '0': 'Off'}.get(verification, 'Required (email is set up)' if mailer.is_configured() else 'Off (email is not set up)')},
            {'label': 'Behind a proxy (TRUST_PROXY)', 'value': 'Yes' if env('TRUST_PROXY') == '1' or env('RENDER') else 'No'},
            {'label': 'Database', 'value': 'PostgreSQL' if db.is_postgres() else 'SQLite'},
            {'label': 'Email', 'value': {'smtp': 'SMTP', 'brevo': 'Brevo API'}.get(mailer.provider(), 'Not set up')},
            {'label': 'Razorpay', 'value': 'Live keys' if key_id.startswith('rzp_live_') else 'Test keys' if key_id.startswith('rzp_test_')
             else 'Not set up'},
        ],
        'models': [
            {'label': 'Deep Rewrite', 'ready': humanizer.deep_rewrite_available()},
            {'label': 'Meaning check', 'ready': paraphraser.entailment_available()},
            {'label': 'AI detector', 'ready': toolmodels.detector.available()},
            {'label': 'Grammar deep check', 'ready': toolmodels.grammar.available()},
            {'label': 'Plagiarism index', 'ready': plagiarism.index_available()},
        ],
        'disk_free_mb': free_mb,
    }


def site_state():
    lists = {name: {'label': spec['label'], 'max': spec['max'], 'fields': spec['fields'], 'items': sitesettings.list_items(name)}
             for name, spec in sitesettings.LISTS.items()}
    images = {name: dict(label=spec['label'], help=spec['help'], **(sitesettings.assets_summary()[name] or {'url': None}))
              for name, spec in sitesettings.ASSETS.items()}
    import ads
    slots = ads.slots()
    ads_state = {'client': bool(ads.client()), 'enabled': ads.enabled(), 'slots': bool(slots['in_page']),
                 'ads_txt': ads.ads_txt() is not None}
    return {'groups': sitesettings.describe(), 'lists': lists, 'images': images, 'server': server_info(), 'ads': ads_state}


def _settings_error(e):
    return jsonify({'error': str(e), 'errors': getattr(e, 'errors', {})}), 400


@bp.route('/api/site')
@admin_required
def site_settings():
    return jsonify(site_state())


@bp.route('/api/site', methods=['POST'])
@admin_required
def save_site_settings():
    values = body().get('values')
    if not isinstance(values, dict) or not values:
        return jsonify({'error': 'Nothing to save.'}), 400
    conn = db.connect()
    try:
        changed = sitesettings.save(conn, values)
        if changed:
            log_action(conn, 'site_settings', None, changed={k: _loggable(k, old, new) for k, (old, new) in changed.items()})
        conn.commit()
        sitesettings.invalidate()
        if 'theme_color' in changed:
            # the app icons have the browser bar colour behind transparent corners
            sitesettings.regenerate_icons(conn, db.utcnow())
            conn.commit()
            sitesettings.invalidate()
    except sitesettings.SettingsError as e:
        conn.rollback()
        return _settings_error(e)
    finally:
        conn.close()
    names = [sitesettings.REGISTRY[k].label for k in changed]
    return jsonify({'success': True, 'message': f"Saved: {', '.join(names)}." if names else 'No changes.', **site_state()})


def _loggable(key, old, new):
    """Old and new values for the activity log (long texts shortened)."""
    short = lambda v: v if not isinstance(v, str) or len(v) <= 80 else v[:77] + '…'
    return [short(old), short(new)]


@bp.route('/api/site/reset', methods=['POST'])
@admin_required
def reset_site_setting():
    key = body().get('key')
    if key not in sitesettings.REGISTRY:
        return jsonify({'error': 'Unknown setting.'}), 400
    conn = db.connect()
    try:
        sitesettings.reset(conn, key)
        log_action(conn, 'site_setting_reset', None, key=key)
        conn.commit()
        sitesettings.invalidate()
        if key == 'theme_color':
            sitesettings.regenerate_icons(conn, db.utcnow())
            conn.commit()
            sitesettings.invalidate()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': f'{sitesettings.REGISTRY[key].label} is back to its default.', **site_state()})


@bp.route('/api/site/images/<name>', methods=['POST', 'DELETE'])
@admin_required
def site_image(name):
    if name not in sitesettings.ASSETS:
        return jsonify({'error': 'Unknown image.'}), 404
    conn = db.connect()
    try:
        if request.method == 'DELETE':
            sitesettings.delete_asset(conn, name)
            log_action(conn, 'site_image_removed', None, image=name)
            message = f"{sitesettings.ASSETS[name]['label']} removed; the built-in one is back."
        else:
            upload = request.files.get('file')
            data = upload.read(sitesettings.UPLOAD_MAX_BYTES + 1) if upload else b''
            files = sitesettings.save_asset(conn, name, data, db.utcnow())
            log_action(conn, 'site_image', None, image=name, files=sorted(files))
            message = f"{sitesettings.ASSETS[name]['label']} updated" + (
                f' ({len(files) - 1} icon sizes made from it).' if name == 'icon' else '.')
        conn.commit()
        sitesettings.invalidate()
    except sitesettings.SettingsError as e:
        conn.rollback()
        return _settings_error(e)
    finally:
        conn.close()
    return jsonify({'success': True, 'message': message, **site_state()})


@bp.route('/api/site/lists/<name>', methods=['POST'])
@bp.route('/api/site/lists/<name>/<item_id>', methods=['PUT', 'DELETE'])
@admin_required
def site_list(name, item_id=None):
    if name not in sitesettings.LISTS:
        return jsonify({'error': 'Unknown list.'}), 404
    conn = db.connect()
    try:
        if request.method == 'DELETE':
            sitesettings.delete_item(conn, name, item_id)
            log_action(conn, 'site_list_delete', None, list=name, item=item_id)
            message = 'Deleted.'
        else:
            item = sitesettings.save_item(conn, name, item_id, body().get('item'))
            log_action(conn, 'site_list_save', None, list=name, item=item['id'], new=item_id is None)
            message = 'Added.' if item_id is None else 'Saved.'
        conn.commit()
        sitesettings.invalidate()
    except LookupError:
        conn.rollback()
        return jsonify({'error': 'Not found.'}), 404
    except sitesettings.SettingsError as e:
        conn.rollback()
        return _settings_error(e)
    finally:
        conn.close()
    return jsonify({'success': True, 'message': message, **site_state()})


@bp.route('/api/site/lists/<name>/order', methods=['POST'])
@admin_required
def site_list_order(name):
    conn = db.connect()
    try:
        sitesettings.reorder(conn, name, body().get('ids'))
        log_action(conn, 'site_list_order', None, list=name)
        conn.commit()
        sitesettings.invalidate()
    except sitesettings.SettingsError as e:
        conn.rollback()
        return _settings_error(e)
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Order saved.', **site_state()})


@bp.route('/api/site/export')
@admin_required
def site_export():
    data = sitesettings.export()
    data['exported_at'] = ts(db.utcnow())
    response = jsonify(data)
    response.headers['Content-Disposition'] = f"attachment; filename=site-settings-{db.utcnow():%Y-%m-%d}.json"
    return response


@bp.route('/api/site/import', methods=['POST'])
@admin_required
def site_import():
    """Body: an export (from the file picker), with ?apply=1 to import it; without, a preview of what would change."""
    data = request.get_json(silent=True)
    apply = request.args.get('apply') == '1'
    conn = db.connect()
    try:
        if apply:
            plan = sitesettings.apply_import(conn, data, db.utcnow())
            log_action(conn, 'site_import', None, settings=[c['key'] for c in plan['settings']], lists=sorted(plan['lists']),
                       images=plan['images'])
            conn.commit()
            sitesettings.invalidate()
        else:
            plan = sitesettings.plan_import(data)
    except sitesettings.SettingsError as e:
        conn.rollback()
        return _settings_error(e)
    finally:
        conn.close()
    result = {'success': True, 'plan': plan}
    if apply:
        result.update(message='Settings imported.', **site_state())
    return jsonify(result)

# ==========================================
#   AUDIT LOG
# ==========================================

@bp.route('/api/actions')
@admin_required
def actions():
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT a.*, u.email AS admin_email, t.email AS target_email FROM admin_actions a
                               LEFT JOIN users u ON u.id = a.admin_id LEFT JOIN users t ON t.id = a.target_user_id
                               ORDER BY a.id DESC LIMIT 100''').fetchall()
    finally:
        conn.close()
    return jsonify({'actions': [{'action': r['action'], 'admin': r['admin_email'], 'target': r['target_email'],
                                 'target_user_id': r['target_user_id'], 'details': json.loads(r['details'] or '{}'),
                                 'created_at': ts(r['created_at'])} for r in rows]})
