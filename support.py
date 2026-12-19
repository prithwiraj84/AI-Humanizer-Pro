"""
Support inbox: people write to us from the site and the admin answers from the admin page.

- Signed-in users have /support: their conversations, and a form to start a new one.
- Visitors without an account use the form on /contact. It needs the bot check (Turnstile, when configured) and their
  email address. Replies reach them by email with a signed link back to the conversation.
- New messages are emailed to ADMIN_EMAILS, with Reply-To set to the sender. Staff replies are emailed to the user.
- Closed conversations are deleted a year after their last message, and all of an account's conversations are
  deleted with the account.
"""
import logging
import re
from datetime import timedelta

from flask import Blueprint, g, jsonify, redirect, render_template, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import accounts
import admin
import db
import mailer
import sitesettings

logger = logging.getLogger(__name__)

bp = Blueprint('support', __name__)

CATEGORIES = {'account': 'My account', 'billing': 'Payments and plans', 'api': 'The API', 'bug': 'Something is broken',
              'tools': 'The checkers (AI, grammar, plagiarism)', 'other': 'Something else'}
MAX_MESSAGE = 5000
MAX_SUBJECT = 150
NEW_PER_HOUR = 5
GUEST_LINK_DAYS = 180
KEEP_CLOSED = timedelta(days=365)
STATUSES = ('open', 'answered', 'closed')

_deps = {}


def setup(turnstile_passed, base_url, client_ip):
    _deps.update(turnstile=turnstile_passed, base_url=base_url, client_ip=client_ip)


def init_tables(conn):
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS support_threads
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     user_id INTEGER,
                     email TEXT NOT NULL,
                     name TEXT,
                     subject TEXT NOT NULL,
                     category TEXT NOT NULL,
                     status TEXT NOT NULL DEFAULT 'open',
                     created_at TIMESTAMP NOT NULL,
                     updated_at TIMESTAMP NOT NULL,
                     user_unread INTEGER NOT NULL DEFAULT 0,
                     admin_unread INTEGER NOT NULL DEFAULT 1)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_support_threads_user ON support_threads (user_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_support_threads_status ON support_threads (status, updated_at)')
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS support_messages
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     thread_id INTEGER NOT NULL,
                     author TEXT NOT NULL,
                     admin_id INTEGER,
                     body TEXT NOT NULL,
                     created_at TIMESTAMP NOT NULL)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_support_messages_thread ON support_messages (thread_id)')


def housekeeping(conn, now):
    old = [r['id'] for r in conn.execute("SELECT id FROM support_threads WHERE status = 'closed' AND updated_at <= ?",
                                         (now - KEEP_CLOSED,))]
    for thread_id in old:
        conn.execute('DELETE FROM support_messages WHERE thread_id = ?', (thread_id,))
        conn.execute('DELETE FROM support_threads WHERE id = ?', (thread_id,))


def _delete_threads(conn, where, params):
    ids = [r['id'] for r in conn.execute(f'SELECT id FROM support_threads WHERE {where}', params)]
    for thread_id in ids:
        conn.execute('DELETE FROM support_messages WHERE thread_id = ?', (thread_id,))
        conn.execute('DELETE FROM support_threads WHERE id = ?', (thread_id,))


@accounts.on_delete
def delete_user_threads(conn, user_id):
    """An account's conversations, and those it started as a guest with the same address, go with it."""
    user = conn.execute('SELECT email FROM users WHERE id = ?', (user_id,)).fetchone()
    _delete_threads(conn, 'user_id = ?', (user_id,))
    if user:
        _delete_threads(conn, 'user_id IS NULL AND lower(email) = ?', (user['email'].lower(),))


@accounts.on_export
def export_threads(conn, user_id):
    user = conn.execute('SELECT email FROM users WHERE id = ?', (user_id,)).fetchone()
    threads = conn.execute('''SELECT * FROM support_threads WHERE user_id = ? OR (user_id IS NULL AND lower(email) = ?)
                              ORDER BY id''', (user_id, user['email'].lower())).fetchall()
    return {'support_conversations.json': [dict(_thread_dict(t), messages=_messages(conn, t['id'])) for t in threads]}


def _thread_dict(t, staff=False):
    item = {'id': t['id'], 'subject': t['subject'], 'category': t['category'],
            'category_label': CATEGORIES.get(t['category'], t['category']), 'status': t['status'],
            'created_at': db.timestamp_str(t['created_at']), 'updated_at': db.timestamp_str(t['updated_at']),
            'unread': bool(t['admin_unread'] if staff else t['user_unread'])}
    if staff:
        item.update(email=t['email'], name=t['name'], user_id=t['user_id'])
    return item


def _messages(conn, thread_id, staff=False):
    rows = conn.execute('''SELECT m.*, u.username AS admin_name FROM support_messages m
                           LEFT JOIN users u ON u.id = m.admin_id WHERE m.thread_id = ? ORDER BY m.id''', (thread_id,)).fetchall()
    return [{'author': r['author'], 'body': r['body'], 'created_at': db.timestamp_str(r['created_at']),
             **({'admin': r['admin_name']} if staff and r['author'] == 'staff' else {})} for r in rows]


def unread_count(user_id):
    """Conversations with a staff reply the user hasn't read (the nav's dot)."""
    if not user_id:
        return 0
    conn = db.connect()
    try:
        return conn.execute('SELECT COUNT(*) AS n FROM support_threads WHERE user_id = ? AND user_unread = 1',
                            (user_id,)).fetchone()['n']
    except Exception:
        return 0
    finally:
        conn.close()


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _text(data, key, limit):
    value = data.get(key)
    return value.strip()[:limit + 1] if isinstance(value, str) else ''


def _check_message(data):
    """(subject, category, message, None) or (..., error)."""
    subject, message = _text(data, 'subject', MAX_SUBJECT), _text(data, 'message', MAX_MESSAGE)
    category = data.get('category') if data.get('category') in CATEGORIES else 'other'
    if not subject:
        return subject, category, message, 'Add a subject.'
    if len(subject) > MAX_SUBJECT:
        return subject, category, message, f'Keep the subject under {MAX_SUBJECT} characters.'
    if len(message) < 10:
        return subject, category, message, 'Write a little more about what you need.'
    if len(message) > MAX_MESSAGE:
        return subject, category, message, f'Keep the message under {MAX_MESSAGE:,} characters.'
    return subject, category, message, None


def _serializer():
    from flask import current_app
    return URLSafeTimedSerializer(current_app.secret_key, salt='support-thread')


def guest_link(thread_id, email):
    token = _serializer().dumps({'t': thread_id, 'e': email.lower()})
    return f"{_deps['base_url']()}/support/t/{token}"


def _guest_thread(conn, token):
    try:
        data = _serializer().loads(token, max_age=GUEST_LINK_DAYS * 86400)
    except (BadSignature, SignatureExpired):
        return None
    t = conn.execute('SELECT * FROM support_threads WHERE id = ?', (data.get('t'),)).fetchone()
    return t if t and t['email'].lower() == data.get('e') else None


def _notify_admins(thread, message, is_new):
    emails = admin.admin_emails()
    if not emails:
        return
    for to in emails:
        mailer.send(to, f"{'New' if is_new else 'Reply in'} support conversation: {thread['subject'][:80]}", 'support_new',
                    reply_to=thread['email'], subject_line=thread['subject'], sender=thread['name'] or thread['email'],
                    email=thread['email'], category=CATEGORIES.get(thread['category'], thread['category']),
                    message=message, is_new=is_new, signed_in=bool(thread['user_id']),
                    admin_url=f"{_deps['base_url']()}/admin?tab=support&thread={thread['id']}")


def _create(conn, user_id, email, name, subject, category, message, now):
    row = conn.execute('''INSERT INTO support_threads (user_id, email, name, subject, category, status, created_at, updated_at,
                                                       user_unread, admin_unread)
                          VALUES (?, ?, ?, ?, ?, 'open', ?, ?, 0, 1) RETURNING id''',
                       (user_id, email, name, subject, category, now, now)).fetchone()
    conn.execute("INSERT INTO support_messages (thread_id, author, body, created_at) VALUES (?, 'user', ?, ?)",
                 (row['id'], message, now))
    return conn.execute('SELECT * FROM support_threads WHERE id = ?', (row['id'],)).fetchone()


# ==========================================
#   PAGES AND USER ROUTES
# ==========================================

@bp.route('/support')
def support_page():
    if 'user_id' not in session:
        return redirect('/contact#message')
    return render_template('support.html', categories=CATEGORIES, max_message=MAX_MESSAGE, guest=None)


@bp.route('/support/t/<token>')
def guest_page(token):
    conn = db.connect()
    try:
        thread = _guest_thread(conn, token)
        if thread is None:
            return render_template('error.html', code=404,
                                   message='This link has expired or is not valid. Write to us again from the contact page.'), 404
        conn.execute('UPDATE support_threads SET user_unread = 0 WHERE id = ?', (thread['id'],))
        conn.commit()
        messages = _messages(conn, thread['id'])
    finally:
        conn.close()
    return render_template('support.html', categories=CATEGORIES, max_message=MAX_MESSAGE,
                           guest={'token': token, 'thread': _thread_dict(thread), 'messages': messages})


@bp.route('/api/support/threads')
def my_threads():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    conn = db.connect()
    try:
        rows = conn.execute('SELECT * FROM support_threads WHERE user_id = ? ORDER BY updated_at DESC LIMIT 100',
                            (session['user_id'],)).fetchall()
    finally:
        conn.close()
    return jsonify({'threads': [_thread_dict(t) for t in rows], 'categories': CATEGORIES})


@bp.route('/api/support/threads/<int:thread_id>')
def my_thread(thread_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    conn = db.connect()
    try:
        t = conn.execute('SELECT * FROM support_threads WHERE id = ? AND user_id = ?', (thread_id, session['user_id'])).fetchone()
        if t is None:
            return jsonify({'error': 'Conversation not found.'}), 404
        conn.execute('UPDATE support_threads SET user_unread = 0 WHERE id = ?', (thread_id,))
        conn.commit()
        return jsonify({'thread': _thread_dict(t), 'messages': _messages(conn, thread_id)})
    finally:
        conn.close()


@bp.route('/api/support/threads', methods=['POST'])
def new_thread():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first, or use the form on the contact page.'}), 401
    subject, category, message, error = _check_message(_body())
    if error:
        return jsonify({'error': error}), 400
    too_many = accounts.limited(f"support_new:{session['user_id']}", NEW_PER_HOUR, 3600)   # (mistakes don't count)
    if too_many:
        return too_many
    now = db.utcnow()
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, username, email FROM users WHERE id = ?', (session['user_id'],)).fetchone()
        if user is None:
            return jsonify({'error': 'Sign in first.'}), 401
        thread = _create(conn, user['id'], user['email'], user['username'], subject, category, message, now)
        conn.commit()
    finally:
        conn.close()
    _notify_admins(thread, message, True)
    return jsonify({'success': True, 'thread': _thread_dict(thread),
                    'message': "Sent. We'll reply here and by email, usually within a working day."})


def _add_user_message(conn, thread, message, now):
    conn.execute("INSERT INTO support_messages (thread_id, author, body, created_at) VALUES (?, 'user', ?, ?)",
                 (thread['id'], message, now))
    conn.execute("UPDATE support_threads SET status = 'open', admin_unread = 1, updated_at = ? WHERE id = ?", (now, thread['id']))


@bp.route('/api/support/threads/<int:thread_id>/reply', methods=['POST'])
def reply(thread_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    too_many = accounts.limited(f"support_reply:{session['user_id']}", 30, 3600)
    if too_many:
        return too_many
    message = _text(_body(), 'message', MAX_MESSAGE)
    if not message or len(message) > MAX_MESSAGE:
        return jsonify({'error': f'Write a message (up to {MAX_MESSAGE:,} characters).'}), 400
    now = db.utcnow()
    conn = db.connect()
    try:
        thread = conn.execute('SELECT * FROM support_threads WHERE id = ? AND user_id = ?', (thread_id, session['user_id'])).fetchone()
        if thread is None:
            return jsonify({'error': 'Conversation not found.'}), 404
        _add_user_message(conn, thread, message, now)
        conn.commit()
        messages = _messages(conn, thread_id)
    finally:
        conn.close()
    _notify_admins(thread, message, False)
    return jsonify({'success': True, 'messages': messages})


@bp.route('/api/support/contact', methods=['POST'])
def contact_form():
    """The contact page's form: for visitors without an account (a signed-in user's message goes to their inbox)."""
    if not sitesettings.flag('contact_form'):
        return jsonify({'error': 'The contact form is closed. Please email us instead.', 'code': 'contact_form_off'}), 403
    data = _body()
    subject, category, message, error = _check_message(data)
    if error:
        return jsonify({'error': error}), 400
    too_many = accounts.limited(f"support_contact:{_deps['client_ip']()}", NEW_PER_HOUR, 3600)
    if too_many:
        return too_many
    now = db.utcnow()
    if 'user_id' in session:
        conn = db.connect()
        try:
            user = conn.execute('SELECT id, username, email FROM users WHERE id = ?', (session['user_id'],)).fetchone()
            if user:
                thread = _create(conn, user['id'], user['email'], user['username'], subject, category, message, now)
                conn.commit()
        finally:
            conn.close()
        if user:
            _notify_admins(thread, message, True)
            return jsonify({'success': True, 'redirect': '/support',
                            'message': "Sent. You'll find the reply in Support (in your account menu) and by email."})
    email = _text(data, 'email', 254).lower()
    name = _text(data, 'name', 80)[:80]
    if not accounts_email_ok(email):
        return jsonify({'error': 'Enter your email address, so we can reply.'}), 400
    if not _deps['turnstile'](data.get('turnstile_token') or data.get('cf-turnstile-response')):
        return jsonify({'error': 'Please complete the check that you are not a robot.'}), 400
    conn = db.connect()
    try:
        thread = _create(conn, None, email, name or None, subject, category, message, now)
        conn.commit()
    finally:
        conn.close()
    link = guest_link(thread['id'], email)
    mailer.send(email, f"We got your message: {subject[:80]}", 'support_received', name=name, subject_line=subject,
                message=message, thread_url=link)
    _notify_admins(thread, message, True)
    return jsonify({'success': True, 'message': f"Sent. We'll reply to {email}, usually within a working day."})


def accounts_email_ok(email):
    return bool(re.fullmatch(r'[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}', email or ''))


@bp.route('/api/support/guest/<token>/reply', methods=['POST'])
def guest_reply(token):
    too_many = accounts.limited(f"support_guest_reply:{_deps['client_ip']()}", 20, 3600)
    if too_many:
        return too_many
    message = _text(_body(), 'message', MAX_MESSAGE)
    if not message or len(message) > MAX_MESSAGE:
        return jsonify({'error': f'Write a message (up to {MAX_MESSAGE:,} characters).'}), 400
    now = db.utcnow()
    conn = db.connect()
    try:
        thread = _guest_thread(conn, token)
        if thread is None:
            return jsonify({'error': 'This link has expired. Write to us again from the contact page.'}), 404
        _add_user_message(conn, thread, message, now)
        conn.commit()
        messages = _messages(conn, thread['id'])
    finally:
        conn.close()
    _notify_admins(thread, message, False)
    return jsonify({'success': True, 'messages': messages})

# ==========================================
#   ADMIN
# ==========================================

@bp.route('/admin/api/support')
@admin.admin_required
def admin_threads():
    status = request.args.get('status', 'open')
    conn = db.connect()
    try:
        if status in STATUSES:
            rows = conn.execute('SELECT * FROM support_threads WHERE status = ? ORDER BY updated_at DESC LIMIT 200', (status,)).fetchall()
        else:
            rows = conn.execute('SELECT * FROM support_threads ORDER BY updated_at DESC LIMIT 200').fetchall()
        counts = {r['status']: r['n'] for r in conn.execute('SELECT status, COUNT(*) AS n FROM support_threads GROUP BY status')}
    finally:
        conn.close()
    return jsonify({'threads': [_thread_dict(t, staff=True) for t in rows], 'counts': counts})


@bp.route('/admin/api/support/<int:thread_id>')
@admin.admin_required
def admin_thread(thread_id):
    conn = db.connect()
    try:
        t = conn.execute('SELECT * FROM support_threads WHERE id = ?', (thread_id,)).fetchone()
        if t is None:
            return jsonify({'error': 'Conversation not found.'}), 404
        conn.execute('UPDATE support_threads SET admin_unread = 0 WHERE id = ?', (thread_id,))
        conn.commit()
        return jsonify({'thread': _thread_dict(t, staff=True), 'messages': _messages(conn, thread_id, staff=True)})
    finally:
        conn.close()


@bp.route('/admin/api/support/<int:thread_id>/reply', methods=['POST'])
@admin.admin_required
def admin_reply(thread_id):
    message = _text(_body(), 'message', MAX_MESSAGE * 2)
    if not message:
        return jsonify({'error': 'Write a reply.'}), 400
    now = db.utcnow()
    conn = db.connect()
    try:
        t = conn.execute('SELECT * FROM support_threads WHERE id = ?', (thread_id,)).fetchone()
        if t is None:
            return jsonify({'error': 'Conversation not found.'}), 404
        conn.execute("INSERT INTO support_messages (thread_id, author, admin_id, body, created_at) VALUES (?, 'staff', ?, ?, ?)",
                     (thread_id, g.admin['id'], message, now))
        conn.execute("UPDATE support_threads SET status = 'answered', user_unread = 1, admin_unread = 0, updated_at = ? WHERE id = ?",
                     (now, thread_id))
        admin.log_action(conn, 'support_reply', t['user_id'], thread=thread_id)
        conn.commit()
        messages = _messages(conn, thread_id, staff=True)
    finally:
        conn.close()
    url = f"{_deps['base_url']()}/support?t={thread_id}" if t['user_id'] else guest_link(thread_id, t['email'])
    sent = mailer.send(t['email'], f"Re: {t['subject'][:80]}", 'support_reply', name=t['name'], subject_line=t['subject'],
                       message=message, thread_url=url)
    return jsonify({'success': True, 'messages': messages, 'emailed': bool(sent),
                    'message': 'Reply sent.' if sent else "Reply saved, but the email couldn't be sent (check Email on the overview)."})


@bp.route('/admin/api/support/<int:thread_id>/status', methods=['POST'])
@admin.admin_required
def admin_status(thread_id):
    status = _body().get('status')
    if status not in ('open', 'closed'):
        return jsonify({'error': 'Status must be open or closed.'}), 400
    conn = db.connect()
    try:
        updated = conn.execute('UPDATE support_threads SET status = ?, updated_at = ? WHERE id = ?',
                               (status, db.utcnow(), thread_id)).rowcount
        if updated:
            admin.log_action(conn, f'support_{status}', None, thread=thread_id)
        conn.commit()
    finally:
        conn.close()
    if not updated:
        return jsonify({'error': 'Conversation not found.'}), 404
    return jsonify({'success': True})
