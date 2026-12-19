"""
The student plan: a free year of unlimited editor words for an account that confirms a school email address. The
school address may differ from the sign-in address; it gets a 6-digit code (accounts.issue_code), and entering the
code starts the year. Two weeks before the year ends the student is reminded to confirm the address again.

Which addresses count:
- domains ending in .edu, or in .edu.XX / .ac.XX where XX is a two-letter country code (du.ac.in, ox.ac.uk, uw.edu.pl);
- domains in the bundled list of university domains, and their subdomains. The list is data/university_domains.txt,
  from the Hipo university-domains-list (MIT licence);
- domains the admin allows (the student_domains_allowed setting).
These never count: a bare .ac domain (anyone can register one), free email providers, and domains the admin blocks.
One school address serves one account (editor_plans.school_email is unique).
"""
import logging
import os
import re
from datetime import timedelta

from flask import Blueprint, jsonify, request, session

import accounts
import admin
import billing
import db
import mailer
import sitesettings

logger = logging.getLogger(__name__)

bp = Blueprint('students', __name__)

STUDENT_YEAR = timedelta(days=365)
RENEW_WINDOW = timedelta(days=30)      # a student plan can be confirmed again this close to its end
DOMAINS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'university_domains.txt')
EMAIL = re.compile(r'^[^@\s]{1,64}@([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)$')
SCHOOL_SUFFIX = re.compile(r'(^|\.)edu$|\.(edu|ac)\.[a-z]{2}$')
FREE_MAIL = {
    'gmail.com', 'googlemail.com', 'yahoo.com', 'ymail.com', 'outlook.com', 'hotmail.com', 'live.com', 'msn.com',
    'icloud.com', 'me.com', 'mac.com', 'aol.com', 'proton.me', 'protonmail.com', 'pm.me', 'gmx.com', 'gmx.net',
    'gmx.de', 'mail.com', 'mail.ru', 'yandex.com', 'yandex.ru', 'qq.com', '163.com', '126.com', 'zoho.com',
    'rediffmail.com', 'tutanota.com', 'tuta.io', 'fastmail.com', 'hey.com',
}

_known = None


def known_domains():
    """The bundled university domains (loaded once)."""
    global _known
    if _known is None:
        try:
            with open(DOMAINS_PATH, encoding='utf-8') as f:
                _known = {line.strip() for line in f if line.strip() and not line.startswith('#')}
        except OSError:
            logger.warning('University domain list missing: %s', DOMAINS_PATH)
            _known = set()
    return _known


def _domain_list(conn, key):
    return {d.strip().lower().lstrip('@.') for d in (db.get_setting(conn, key) or '').replace('\n', ',').split(',') if d.strip()}


def _suffixes(domain):
    parts = domain.split('.')
    return {'.'.join(parts[k:]) for k in range(len(parts) - 1)}


def school_domain_ok(conn, email):
    """(True, domain) if the address is a school one, else (False, reason shown to the user)."""
    match = EMAIL.match((email or '').strip().lower())
    if not match:
        return False, 'Enter a valid email address.'
    domain = match.group(1)
    suffixes = _suffixes(domain)
    if suffixes & _domain_list(conn, 'student_domains_blocked'):
        return False, "Addresses at this domain can't be used for the student plan."
    if domain in FREE_MAIL or suffixes & FREE_MAIL:
        return False, 'Use the email address your school or university gave you, not a personal one.'
    if SCHOOL_SUFFIX.search(domain) or suffixes & known_domains() or suffixes & _domain_list(conn, 'student_domains_allowed'):
        return True, domain
    return False, ("We don't recognise this as a school or university address. Use one ending in .edu, .ac.xx or "
                   ".edu.xx, or contact us if your university uses another domain.")


def _status(conn, user_id, now):
    row = conn.execute('SELECT * FROM editor_plans WHERE user_id = ?', (user_id,)).fetchone()
    if row is None or row['source'] != 'student':
        return {'active': False, 'school_email': row['school_email'] if row else None, 'period_end': None,
                'can_confirm': True}
    end = db.to_datetime(row['period_end'])
    return {'active': end > now, 'school_email': row['school_email'], 'period_end': db.timestamp_str(end),
            'can_confirm': end - now <= RENEW_WINDOW}


@bp.route('/api/student')
def student_status():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    conn = db.connect()
    try:
        return jsonify(dict(_status(conn, session['user_id'], db.utcnow()), open=sitesettings.flag('student_plan')))
    finally:
        conn.close()


@bp.route('/api/student/start', methods=['POST'])
def start():
    """Send a code to the school address."""
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    if not sitesettings.flag('student_plan'):
        return jsonify({'error': 'The free student plan is closed to new verifications for now.', 'code': 'student_plan_off'}), 403
    too_many = accounts.limited(f"student_code:{session['user_id']}", 3, 900) or \
        accounts.limited(f"student_code_day:{session['user_id']}", 10, 86400)
    if too_many:
        return too_many
    data = request.get_json(silent=True)
    email = str((data or {}).get('email') or '').strip().lower() if isinstance(data, dict) else ''
    now = db.utcnow()
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, username FROM users WHERE id = ?', (session['user_id'],)).fetchone()
        if user is None:
            return jsonify({'error': 'Sign in first.'}), 401
        ok, detail = school_domain_ok(conn, email)
        if not ok:
            return jsonify({'error': detail}), 400
        status = _status(conn, user['id'], now)
        if status['active'] and not status['can_confirm']:
            return jsonify({'error': f"Your student plan is active until {status['period_end'][:10]}. You can confirm "
                                     f"your school email again in its last {RENEW_WINDOW.days} days."}), 400
        taken = conn.execute('SELECT user_id FROM editor_plans WHERE school_email = ? AND user_id != ?',
                             (email, user['id'])).fetchone()
        if taken:
            return jsonify({'error': 'This school email is already used by another account.'}), 400
        for family, name in (('pro', billing.PRO_NAME), ('editor', billing.EDITOR_NAME)):
            if billing.live_autopay(conn, user['id'], family):
                return jsonify({'error': f'Turn off {name} auto-renewal first (on your dashboard), so you '
                                         "aren't charged while the student plan is on."}), 400
        code = accounts.issue_code(conn, user['id'], 'student', now, detail=email)
        conn.commit()
    finally:
        conn.close()
    message = mailer.build(email, f'Your student plan code: {code}', 'student_code', username=user['username'], code=code,
                           minutes=int(accounts.CODE_LIFETIME.total_seconds() // 60))
    if not mailer.deliver(message):
        return jsonify({'error': "We couldn't send the email. Please try again later."}), 503
    return jsonify({'success': True, 'message': f'We sent a 6-digit code to {email}. It works for '
                                                f'{int(accounts.CODE_LIFETIME.total_seconds() // 60)} minutes.'})


@bp.route('/api/student/verify', methods=['POST'])
def verify():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    if not sitesettings.flag('student_plan'):
        return jsonify({'error': 'The free student plan is closed to new verifications for now.', 'code': 'student_plan_off'}), 403
    too_many = accounts.limited(f"student_verify:{session['user_id']}", 10, 900)
    if too_many:
        return too_many
    data = request.get_json(silent=True)
    code = (data or {}).get('code') if isinstance(data, dict) else None
    now = db.utcnow()
    conn = db.connect()
    try:
        row, error = accounts.check_code(conn, session['user_id'], 'student', code, now)
        if error:
            conn.commit()
            return jsonify({'error': error}), 400
        email = row['detail']
        ok, detail = school_domain_ok(conn, email)       # the admin may have blocked it since
        if not ok:
            conn.commit()
            return jsonify({'error': detail}), 400
        try:
            end = billing.grant_editor_plan(conn, session['user_id'], now, STUDENT_YEAR, 'student', school_email=email)
            conn.commit()
        except db.IntegrityError:
            conn.rollback()
            return jsonify({'error': 'This school email is already used by another account.'}), 400
    finally:
        conn.close()
    logger.info('Student plan for user %s (%s)', session['user_id'], email.split('@')[1])
    return jsonify({'success': True, 'period_end': db.timestamp_str(end),
                    'message': f'Student plan on: unlimited words until {end:%d %b %Y}.'})

# ==========================================
#   ADMIN
# ==========================================

@bp.route('/admin/api/students')
@admin.admin_required
def admin_students():
    now = db.utcnow()
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT e.*, u.email, u.username FROM editor_plans e JOIN users u ON u.id = e.user_id
                               WHERE e.source = 'student' ORDER BY e.period_end DESC LIMIT 200''').fetchall()
        allowed = sorted(_domain_list(conn, 'student_domains_allowed'))
        blocked = sorted(_domain_list(conn, 'student_domains_blocked'))
    finally:
        conn.close()
    return jsonify({'students': [{'user_id': r['user_id'], 'email': r['email'], 'username': r['username'],
                                  'school_email': r['school_email'], 'verified_at': db.timestamp_str(r['verified_at']),
                                  'period_end': db.timestamp_str(r['period_end']),
                                  'active': db.to_datetime(r['period_end']) > now} for r in rows],
                    'allowed': allowed, 'blocked': blocked, 'known_domains': len(known_domains())})


@bp.route('/admin/api/students/<int:user_id>/revoke', methods=['POST'])
@admin.admin_required
def admin_revoke(user_id):
    now = db.utcnow()
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM editor_plans WHERE user_id = ? AND source = 'student'", (user_id,)).fetchone()
        if row is None or db.to_datetime(row['period_end']) <= now:
            return jsonify({'error': 'This account has no active student plan.'}), 400
        billing.end_editor_plan(conn, user_id, now)
        admin.log_action(conn, 'student_revoke', user_id, school_email=row['school_email'])
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Student plan ended. The account is back on the free daily words.'})


@bp.route('/admin/api/students/domains', methods=['POST'])
@admin.admin_required
def admin_domains():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    cleaned = {}
    for key in ('allowed', 'blocked'):
        items = [d.strip().lower().lstrip('@.') for d in str(data.get(key) or '').replace('\n', ',').split(',') if d.strip()]
        bad = [d for d in items if not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', d)]
        if bad:
            return jsonify({'error': f'Not a domain: {bad[0]}'}), 400
        if len(items) > 500:
            return jsonify({'error': 'At most 500 domains in each list.'}), 400
        cleaned[key] = sorted(set(items))
    conn = db.connect()
    try:
        db.set_setting(conn, 'student_domains_allowed', ','.join(cleaned['allowed']) or None)
        db.set_setting(conn, 'student_domains_blocked', ','.join(cleaned['blocked']) or None)
        admin.log_action(conn, 'student_domains', None, allowed=len(cleaned['allowed']), blocked=len(cleaned['blocked']))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Student email domains saved.', **cleaned})
