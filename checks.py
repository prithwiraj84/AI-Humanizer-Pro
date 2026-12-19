"""
The checkers: AI detector (/ai-detector), grammar checker (/grammar-checker) and plagiarism checker
(/plagiarism-checker). This module holds their pages, routes, daily limits, background jobs, the plagiarism check
history (kept 30 days) and the account's own spelling dictionary. The engines are toolmodels.py (detector and
grammar models), grammar.py and plagiarism.py. They all run on this server; no text goes to an outside service.

Limits (defaults; all can be changed on the admin page, Site tab, or with the older env names):
                       not signed in    free account                       Editor Pro / student plan
  AI detector          500 words        2,000 words, 20 checks a day       10,000 words, 200 a day
  grammar              1,000 words      5,000 words                        20,000 words
  plagiarism           (sign in)        3 checks a day, 1,500 words each   30 a day, 5,000 words each

The REST API: an API key (X-API-Key) can call the same three checkers. Each check uses one request from the account's
plan or pay-as-you-go requests, like a rewrite, and is given back if the check fails on our side. API checks have
Editor Pro's word limits and no daily limit; 30 checks a minute per key. Long texts, and every plagiarism check, run as
background jobs, polled at /api/tools/jobs/<id> with the same key.

The AI detector's bands come from measurements on labelled texts (round 18, scratch notes in the README). They're
shown on its page and never adjusted to favour our own humanizer.
"""
import json
import logging
import re
import statistics
import threading
import time
from collections.abc import Mapping
from datetime import timedelta

from flask import Blueprint, Response, jsonify, render_template, request, session

import accounts
import billing
import db
import engage
import grammar
import paraphraser
import plagiarism
import sitesettings
import toolmodels

logger = logging.getLogger(__name__)

bp = Blueprint('checks', __name__)
TOOL_OF = {'detect': 'ai-detector', 'grammar': 'grammar', 'plagiarism': 'plagiarism'}


class Limits(Mapping):
    """LIMITS['detect']['free_words']: the checkers' limits, read live from the site settings (admin page, Site tab)."""

    def __getitem__(self, kind):
        if kind not in TOOL_OF:
            raise KeyError(kind)
        values = {}
        for level in ('guest', 'free', 'pro'):
            for what in ('words', 'daily'):
                key = f'{kind}_{level}_{what}'
                values[f'{level}_{what}'] = sitesettings.get(key) if key in sitesettings.REGISTRY else 0
        return values

    def __iter__(self):
        return iter(TOOL_OF)

    def __len__(self):
        return len(TOOL_OF)


LIMITS = Limits()
MAX_CHARS = 200_000                 # whatever the word limit, a request this long is refused
SYNC_WORDS = {'detect': 1500, 'grammar': 4000}      # longer texts (signed in) run as background jobs
MAX_SOURCES = 10
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
HISTORY_DAYS = 30
DICTIONARY_MAX = 1000

# The AI detector's bands, for the 8-bit model with the refitted final layer (data/detector_head.json; see the README).
# Thresholds were chosen on one half of the labelled texts ("Likely AI": at most 3% of human texts; "Likely human":
# at most 2% of AI texts); texts under SHORT_WORDS words get their own, as short texts score less steadily.
DETECT_MIN_WORDS = 50
AI_AT = 0.48
HUMAN_BELOW = 0.21
SHORT_WORDS = 100
SHORT_AI_AT = 0.59
SHORT_HUMAN_BELOW = 0.12
# Rates on the other half (19 Dec 2026): human texts (news, essays, reviews, stories, abstracts, answers to questions);
# AI texts by ChatGPT and by 2024-25 models (Claude 3.5, GPT-4o, Gemini 1.5, Llama 3, Mistral, DeepSeek-V3); our
# humanizer's outputs. Chat: 300 real ChatGPT answers (GPT-3.5 and GPT-4, from WildChat) the detector never saw.
CALIBRATION = {
    'human_texts': 819, 'human_flagged': 2.9, 'human_unclear': 10.6, 'human_cleared': 86.4,
    'ai_texts': 810, 'ai_caught': 97.3, 'ai_cleared': 1.0, 'modern_texts': 330, 'modern_caught': 94.5,
    'chat_texts': 300, 'chat_caught': 93.7, 'chat_cleared': 2.3, 'chat_caught_before': 79.7,
    'humanized_texts': 180, 'humanized_flagged': 100.0,
    'model': 'fakespot-ai/roberta-base-ai-text-detection-v1', 'license': 'Apache 2.0',
    'head_license': 'CC BY-SA 4.0',
}
# Planted-passage test (19 Dec 2026): 150 arXiv abstracts or ~50-word stretches of them, put into unrelated text
# copied, lightly edited (about 1 word in 8 dropped, neighbours swapped) or rewritten by our humanizer; 100 clean texts
PLAGIARISM_MEASURED = {
    'yours': {'verbatim': 100, 'edited': 75, 'humanized': 86},         # all 50 of each found; % of the passage highlighted
    'index_whole': (25, 25), 'index_slice': (15, 25), 'index_edited': (18, 50), 'index_humanized': (21, 50),
    'clean_texts': 100, 'clean_matched': 0,
}
# Held out from development: false alarms on 20,823 words of clean human text (Wikipedia, arXiv abstracts, our own
# samples), and 261 sentences from arXiv abstracts with one planted error each
# Measured 2026-12-19 on 42,788 words of clean, edited text (essays, arXiv abstracts, Wikipedia) with 276 planted
# mistakes; learner sentences: 60 written apart from development, scored once before any rule was fitted to them
GRAMMAR_MEASURED = {'false_alarms_per_1000': 3.2, 'planted': 276, 'caught': 271, 'caught_pct': 98,
                    'model_extra_alarms_per_1000': 0.1, 'learner_sentences': 60, 'learner_caught': 54}

_deps = {}


def setup(jobs, limiter, too_many_requests, client_ip, api=None):
    """api: the app's helpers for API keys: key_account, plan_required, quota_warning, quota_headers, log_usage, base_url."""
    _deps.update(jobs=jobs, limiter=limiter, too_many=too_many_requests, client_ip=client_ip, api=api or {})


def init_tables(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS check_usage
                    (user_id INTEGER NOT NULL,
                     day TEXT NOT NULL,
                     kind TEXT NOT NULL,
                     count INTEGER NOT NULL DEFAULT 0,
                     PRIMARY KEY (user_id, day, kind))''')
    conn.execute(db.ddl('''CREATE TABLE IF NOT EXISTS check_history
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     user_id INTEGER NOT NULL,
                     kind TEXT NOT NULL,
                     created_at TIMESTAMP NOT NULL,
                     title TEXT,
                     words INTEGER,
                     score REAL,
                     data TEXT NOT NULL)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_check_history_user ON check_history (user_id, created_at)')
    conn.execute('''CREATE TABLE IF NOT EXISTS user_words
                    (user_id INTEGER NOT NULL,
                     word TEXT NOT NULL,
                     PRIMARY KEY (user_id, word))''')
    plagiarism.init_tables(conn, db.ddl)


def housekeeping(conn, now):
    conn.execute('DELETE FROM check_history WHERE created_at <= ?', (now - timedelta(days=HISTORY_DAYS),))
    conn.execute('DELETE FROM check_usage WHERE day < ?', (engage.day_of(now - timedelta(days=7)),))
    plagiarism.housekeeping(conn, now)


@accounts.on_delete
def delete_user_checks(conn, user_id):
    for table in ('check_usage', 'check_history', 'user_words'):
        conn.execute(f'DELETE FROM {table} WHERE user_id = ?', (user_id,))
    plagiarism.forget_docs(conn, 'user_id = ?', (user_id,))


@accounts.on_export
def export_checks(conn, user_id):
    history = conn.execute('SELECT id, kind, created_at, title, words, score, data FROM check_history WHERE user_id = ? ORDER BY id',
                           (user_id,)).fetchall()
    words = [r['word'] for r in conn.execute('SELECT word FROM user_words WHERE user_id = ? ORDER BY word', (user_id,))]
    stored = conn.execute('SELECT COUNT(*) AS n FROM plag_docs WHERE user_id = ?', (user_id,)).fetchone()['n']
    return {
        'check_history.json': [{'kind': r['kind'], 'created_at': db.timestamp_str(r['created_at']), 'title': r['title'],
                                'words': r['words'], 'score': r['score'], **json.loads(r['data'])} for r in history],
        'my_dictionary.json': words,
        'plagiarism_fingerprints.json': {'documents_with_stored_fingerprints': stored,
                                         'note': 'Only hashes are stored, never the text, so there is nothing to read here.'},
    }

# ==========================================
#   WHO IS ASKING, AND THEIR LIMITS
# ==========================================

def _limited(bucket, limit, window):
    retry = _deps['limiter'].hit(bucket, limit, window) if _deps.get('limiter') else 0
    return _deps['too_many'](retry) if retry else None


def _account():
    """(user row or None, 'guest' | 'free' | 'student' | 'paid'); see engage.checker_level."""
    user_id = session.get('user_id')
    if not user_id:
        return None, 'guest'
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, email, bonus_words FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return None, 'guest'
        return user, engage.checker_level(conn, user, db.utcnow())
    finally:
        conn.close()


def _take_daily(user_id, kind, limit, now):
    """Count one check today; False if the day's limit is used up."""
    if not limit:
        return True
    day = engage.day_of(now)
    conn = db.connect()
    try:
        conn.execute('INSERT INTO check_usage (user_id, day, kind, count) VALUES (?, ?, ?, 0) ON CONFLICT DO NOTHING',
                     (user_id, day, kind))
        ok = conn.execute('UPDATE check_usage SET count = count + 1 WHERE user_id = ? AND day = ? AND kind = ? AND count < ?',
                          (user_id, day, kind, limit)).rowcount == 1
        conn.commit()
        return ok
    finally:
        conn.close()


def _give_back(user_id, kind, now):
    conn = db.connect()
    try:
        conn.execute('UPDATE check_usage SET count = count - 1 WHERE user_id = ? AND day = ? AND kind = ? AND count > 0',
                     (user_id, engage.day_of(now), kind))
        conn.commit()
    finally:
        conn.close()


def _used_today(user_id, kind):
    conn = db.connect()
    try:
        row = conn.execute('SELECT count FROM check_usage WHERE user_id = ? AND day = ? AND kind = ?',
                           (user_id, engage.day_of(db.utcnow()), kind)).fetchone()
        return row['count'] if row else 0
    finally:
        conn.close()


def limits_for(kind, level):
    """Words per check and checks a day for a level. Students and paid plans share the larger words per check (the
    'pro' settings); students keep the daily limit, paid plans have none."""
    lim = LIMITS[kind]
    base = 'pro' if level in ('student', 'paid') else level
    return {'words': lim[f'{base}_words'], 'daily': 0 if level == 'paid' else lim.get(f'{base}_daily', 0), 'level': level,
            'pro_words': lim['pro_words'], 'pro_daily': lim['pro_daily'], 'free_words': lim['free_words'],
            'free_daily': lim['free_daily'], 'guest_words': lim['guest_words']}


def _gate(kind, text):
    """Check a request against its limits. Returns (user, level, words, None) or (..., error response)."""
    user, level = _account()
    lim = limits_for(kind, level)
    if not isinstance(text, str) or not text.strip():
        return user, level, 0, (jsonify({'error': 'Paste some text to check.'}), 400)
    if len(text) > MAX_CHARS:
        return user, level, 0, (jsonify({'error': f'Text too long (max {MAX_CHARS:,} characters).'}), 400)
    words = engage.count_words(text)
    if not lim['words']:
        return user, level, words, (jsonify({'error': 'Sign in to use this checker.', 'code': 'sign_in'}), 401)
    if words > lim['words']:
        more = {'guest': ' Sign in for up to {:,}.'.format(lim['free_words']),
                'free': ' Pro and the free student plan allow up to {:,}.'.format(lim['pro_words'])}.get(level, '')
        return user, level, words, (jsonify({'error': f"This text has {words:,} words; the limit is {lim['words']:,}.{more}",
                                             'code': 'too_many_words', 'limit': lim['words']}), 400)
    too_many = _limited(f"{kind}:{'u%s' % user['id'] if user else _deps['client_ip']()}", 20 if user else 10, 60)
    if too_many:
        return user, level, words, too_many
    return user, level, words, None


def _daily_error(kind, level, lim):
    more = {'free': ' Pro has no daily limit, and the free student plan allows {:,} a day.'.format(lim['pro_daily']),
            'student': ' Pro has no daily limit.'}.get(level, '')
    return jsonify({'error': f"You've used today's {lim['daily']:,} checks. They reset at midnight UTC.{more}",
                    'code': 'daily_checks'}), 429


def _busy():
    response = jsonify({'error': 'The checker is busy with other texts. Please try again in a minute.', 'code': 'busy'})
    response.status_code = 503
    response.headers['Retry-After'] = '30'
    return response


# ==========================================
#   THE REST API: CHECKS WITH AN API KEY
# ==========================================

API_ENDPOINTS = {'detect': '/api/tools/ai-detect', 'grammar': '/api/tools/grammar', 'plagiarism': '/api/checks/plagiarism'}
API_PER_MINUTE = 30
BUSY_TEXT = 'The checker is busy with other texts. Please try again in a minute.'
RUNNING_TEXT = 'A check or rewrite of yours is still running. Please wait for it to finish.'


def api_tools():
    """Names of the checkers an API key can use here (switched on, and the detector's model installed)."""
    names = []
    if sitesettings.tool_enabled('ai-detector') and toolmodels.detector.available():
        names.append('AI detector')
    if sitesettings.tool_enabled('grammar'):
        names.append('grammar')
    if sitesettings.tool_enabled('plagiarism'):
        names.append('plagiarism')
    return names


def api_info():
    """The checkers an API key can call here, with their limits, for the OpenAPI document and the docs page."""
    info = {}
    if sitesettings.tool_enabled('ai-detector') and LIMITS['detect']['pro_words']:
        info['detect'] = {'per_minute': API_PER_MINUTE, 'min_words': DETECT_MIN_WORDS, 'max_words': LIMITS['detect']['pro_words'],
                          'sync_words': SYNC_WORDS['detect'], 'available': toolmodels.detector.available()}
    if sitesettings.tool_enabled('grammar') and LIMITS['grammar']['pro_words']:
        info['grammar'] = {'per_minute': API_PER_MINUTE, 'max_words': LIMITS['grammar']['pro_words'],
                           'sync_words': SYNC_WORDS['grammar'], 'deep_available': toolmodels.grammar.available()}
    if sitesettings.tool_enabled('plagiarism') and LIMITS['plagiarism']['pro_words']:
        info['plagiarism'] = {'per_minute': API_PER_MINUTE, 'max_words': LIMITS['plagiarism']['pro_words'],
                              'max_sources': MAX_SOURCES, 'index_available': plagiarism.index_available(),
                              'history_days': HISTORY_DAYS}
    return info


def _api_key():
    """For a request with an X-API-Key header (which decides, even with a session): (key row, None), or
    (None, error response) for a wrong, revoked or unverified one; (None, None) without the header."""
    api_key = request.headers.get('X-API-Key')
    if not api_key:
        return None, None
    return _deps['api']['key_account'](api_key)


def _owner():
    """Whose check history: (user id, None) from an API key or the session, or (None, error response)."""
    api_key, error = _api_key()
    if error:
        return None, error
    if api_key:
        return api_key['user_id'], None
    if 'user_id' in session:
        return session['user_id'], None
    return None, (jsonify({'error': 'Sign in, or send an API key in the X-API-Key header.', 'code': 'unauthenticated'}), 401)


def _api_text(kind, text):
    """(words, None), or (words, error response) for a text that can't be checked with an API key."""
    if not isinstance(text, str) or not text.strip():
        return 0, (jsonify({'error': 'Send the text to check in "text".', 'code': 'missing_text'}), 400)
    if len(text) > MAX_CHARS:
        return 0, (jsonify({'error': f'Text too long (max {MAX_CHARS:,} characters).', 'code': 'too_long'}), 400)
    words = engage.count_words(text)
    limit = LIMITS[kind]['pro_words']
    if not limit:
        response = jsonify({'error': 'This checker is switched off for the API.', 'code': 'tool_disabled'})
        response.status_code = 503
        return words, response
    if words > limit:
        return words, (jsonify({'error': f'This text has {words:,} words; the API checks up to {limit:,} at a time.',
                                'code': 'too_many_words', 'limit': limit}), 400)
    return words, None


def _bool_field(data, name, default=False):
    value = data.get(name, default)
    if not isinstance(value, bool):
        return None, (jsonify({'error': f'{name} must be true or false', 'code': 'invalid_field'}), 400)
    return value, None


class ApiCheck:
    """One check made with an API key: it uses one request up front, given back if the check fails on our side."""

    def __init__(self, kind, key):
        self.kind, self.key, self.user_id = kind, key, key['user_id']
        self.charge, self.started = None, time.perf_counter()
        self._lock = threading.Lock()

    def take(self):
        """None once the request is taken, or the answer to send instead (429, or 402 when none are left)."""
        too_many = _limited(f"api_check:key:{self.key['id']}", API_PER_MINUTE, 60)
        if too_many:
            return too_many
        charge = billing.consume_request(self.user_id, db.utcnow())
        if not charge.allowed:
            return _deps['api']['plan_required'](charge.row)
        self.charge = charge
        if charge.warn:
            _deps['api']['quota_warning'](self.user_id, charge.row)
        return None

    def _log(self, status, error=None):
        _deps['api']['log_usage'](self.key['id'], API_ENDPOINTS[self.kind], status,
                                  (time.perf_counter() - self.started) * 1000, error)

    def done(self):
        self._log('success')

    def failed(self, reason='error'):
        """Give the request back (once) and log the failure."""
        with self._lock:
            charge, self.charge = self.charge, None
        if charge:
            billing.refund_request(self.user_id, charge)
            self._log('error', reason)

    def headers(self, response):
        if isinstance(response, tuple):
            response, status = response
            response.status_code = status
        if self.charge is not None:
            _deps['api']['quota_headers'](response, self.charge)
        return response

    def start_job(self, target, *args):
        started = _start_job(self.user_id, target, *args, base=_deps['api']['base_url']())
        if started is None:
            self.failed('job_running')
            return jsonify({'error': RUNNING_TEXT, 'code': 'job_running'}), 409
        return self.headers(started)


def _start_job(user_id, target, *args, base=''):
    jobs = _deps['jobs']
    key = jobs.start(user_id)
    if key is None:
        return None
    threading.Thread(target=target, args=(key,) + args, daemon=True).start()
    status_url = f'{base}/api/tools/jobs/{key}'
    response = jsonify({'job': key, 'status': 'running', 'status_url': status_url})
    response.status_code = 202
    if base:
        response.headers['Location'] = status_url
    return response


@bp.route('/api/tools/jobs/<key>')
def check_job(key):
    """How a background check is getting on, for the signed-in user or an API key of the account that started it."""
    api_key, error = _api_key()
    if error:
        return error
    if api_key:
        owner = api_key['user_id']
        too_many = _limited(f"jobs:key:{api_key['id']}", 120, 60)
        if too_many:
            return too_many
    elif 'user_id' in session:
        owner = session['user_id']
    else:
        return jsonify({'error': 'Sign in, or send an API key in the X-API-Key header.', 'code': 'unauthenticated'}), 401
    job = _deps['jobs'].fetch(key, owner)
    if job is None:
        return jsonify({'error': 'This check has expired or does not exist. Please run it again.', 'code': 'job_not_found'}), 404
    if not job['finished']:
        return jsonify({'status': 'running', 'progress': round(job['progress'], 2),
                        'queued': job['progress'] == 0 and toolmodels.waiting() > 0})
    if job['error']:
        return jsonify({'error': job['error'], 'status': 'failed'}), 500
    return jsonify(dict(job['result'], status='done'))

# ==========================================
#   AI DETECTOR
# ==========================================

def thresholds_for(words=None):
    """(Likely AI at or above, Likely human below) for a text of this many words."""
    if words is not None and words < SHORT_WORDS:
        return SHORT_AI_AT, SHORT_HUMAN_BELOW
    return AI_AT, HUMAN_BELOW


def band_of(score, words=None):
    ai_at, human_below = thresholds_for(words)
    return 'ai' if score >= ai_at else 'human' if score < human_below else 'unclear'


BAND_LABELS = {'ai': 'Likely AI', 'unclear': 'Unclear', 'human': 'Likely human'}


def signals(text):
    """Supporting signals (no verdict): how much sentence length varies, and AI-typical phrases."""
    sents = [s for s in engage.STATS_SENTENCE_BREAK.split(text) if s and engage.STATS_WORD.search(s)]
    lengths = [len(engage.STATS_WORD.findall(s)) for s in sents]
    variation = None
    if len(lengths) >= 3:
        mean = statistics.mean(lengths)
        cv = statistics.pstdev(lengths) / mean if mean else 0
        variation = {'sentences': len(lengths), 'average_words': round(mean, 1), 'spread': round(cv, 2),
                     'label': 'Varied' if cv >= 0.55 else 'Fairly even' if cv >= 0.35 else 'Very even'}
    try:
        phrases = engage.phrase_report(text)
        ai_phrases = {'count': phrases['total'], 'per_100_words': phrases['per_100_words'], 'level': phrases['level']}
    except Exception:
        ai_phrases = None
    return {'sentence_variation': variation, 'ai_phrases': ai_phrases}


def detector_result(text, reading):
    score = reading['score']
    words = engage.count_words(text)
    band = band_of(score, words)
    ai_at, human_below = thresholds_for(words)
    return {
        'score': round(score, 4), 'percent': round(score * 100, 1), 'band': band, 'label': BAND_LABELS[band],
        'words': words, 'tokens': reading['tokens'],
        'paragraphs': [{'start': p['start'], 'end': p['end'], 'score': round(p['score'], 4),
                        'band': band_of(p['score'], words)} for p in reading['paragraphs']],
        'signals': signals(text), 'thresholds': {'ai': ai_at, 'human': human_below}, 'calibration': CALIBRATION,
    }


def _run_detect(text, progress=None, wait=None):
    with toolmodels.heavy_slot(wait):
        with toolmodels.detector.use() as model:
            return detector_result(text, toolmodels.detect(model, text, progress))


def _detect_job(key, text, on_fail, on_done=None):
    """A background detection; on_fail(reason) gives back the day's check or the API request."""
    jobs = _deps['jobs']
    try:
        result = _run_detect(text, lambda p: jobs.progress(key, max(0.02, p)))
    except TimeoutError:
        on_fail('busy')
        jobs.finish(key, error=BUSY_TEXT)
        return
    except Exception as e:
        logger.error('AI detector job failed: %s', type(e).__name__)
        on_fail(type(e).__name__)
        jobs.finish(key, error='The check failed. Please try again.')
        return
    if on_done:
        on_done()
    jobs.finish(key, result=result)


def _daily_give_back(user_id, kind):
    return lambda reason: _give_back(user_id, kind, db.utcnow())


def _not_installed():
    return jsonify({'error': "The AI detector isn't installed on this server yet.", 'code': 'not_installed'}), 503


def _too_short():
    return jsonify({'error': f'Add more text: the detector needs at least {DETECT_MIN_WORDS} words to say anything useful.',
                    'code': 'too_short'}), 400


def _api_detect(api_key, data):
    words, error = _api_text('detect', data.get('text'))
    background, bad = _bool_field(data, 'background')
    error = error or bad
    if error:
        return error
    if not toolmodels.detector.available():
        return _not_installed()
    if words < DETECT_MIN_WORDS:
        return _too_short()
    check = ApiCheck('detect', api_key)
    refused = check.take()
    if refused:
        return refused
    text = data['text']
    if background or words > SYNC_WORDS['detect']:
        return check.start_job(_detect_job, text, check.failed, check.done)
    try:
        result = _run_detect(text, wait=20)
    except TimeoutError:
        check.failed('busy')
        return _busy()
    except Exception as e:
        logger.error('AI detector failed: %s', type(e).__name__)
        check.failed(type(e).__name__)
        return jsonify({'error': 'The check failed. Please try again.'}), 500
    check.done()
    return check.headers(jsonify(result))


@bp.route('/ai-detector')
def ai_detector_page():
    off = sitesettings.tool_off('ai-detector')
    if off:
        return off
    user, level = _account()
    return render_template('ai_detector.html', available=toolmodels.detector.available(), limits=limits_for('detect', level),
                           all_limits=LIMITS['detect'], cal=CALIBRATION, min_words=DETECT_MIN_WORDS,
                           ai_at=AI_AT, human_below=HUMAN_BELOW, short_words=SHORT_WORDS, short_ai_at=SHORT_AI_AT,
                           short_human_below=SHORT_HUMAN_BELOW, max_chars=MAX_CHARS)


@bp.route('/api/tools/ai-detect', methods=['POST'])
def ai_detect():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    api_key, error = _api_key()
    error = error or sitesettings.tool_off('ai-detector')
    if error:
        return error
    if api_key:
        return _api_detect(api_key, data)
    text = data.get('text')
    user, level, words, error = _gate('detect', text)
    if error:
        return error
    if not toolmodels.detector.available():
        return _not_installed()
    if words < DETECT_MIN_WORDS:
        return _too_short()
    lim = limits_for('detect', level)
    now = db.utcnow()
    if user is None:
        too_many = _limited(f"detect_guest_day:{_deps['client_ip']()}", lim['daily'] or LIMITS['detect']['guest_daily'], 86400)
        if too_many:
            return too_many
    elif not _take_daily(user['id'], 'detect', lim['daily'], now):
        return _daily_error('detect', level, lim)
    if user is not None and words > SYNC_WORDS['detect']:
        started = _start_job(user['id'], _detect_job, text, _daily_give_back(user['id'], 'detect'))
        if started is None:
            _give_back(user['id'], 'detect', now)
            return jsonify({'error': RUNNING_TEXT, 'code': 'job_running'}), 409
        return started
    try:
        return jsonify(_run_detect(text, wait=20))
    except TimeoutError:
        if user:
            _give_back(user['id'], 'detect', now)
        return _busy()
    except Exception as e:
        logger.error('AI detector failed: %s', type(e).__name__)
        if user:
            _give_back(user['id'], 'detect', now)
        return jsonify({'error': 'The check failed. Please try again.'}), 500

# ==========================================
#   GRAMMAR CHECKER
# ==========================================

def _user_words(user_id):
    if not user_id:
        return []
    conn = db.connect()
    try:
        return [r['word'] for r in conn.execute('SELECT word FROM user_words WHERE user_id = ?', (user_id,))]
    finally:
        conn.close()


def _run_grammar(text, extra, style, deep, progress=None, wait=None):
    if deep and toolmodels.grammar.available():
        with toolmodels.heavy_slot(wait):
            with toolmodels.grammar.use() as model:
                return grammar.check(text, extra, style, model.correct, progress)
    return grammar.check(text, extra, style, None, progress)


def _grammar_job(key, text, extra, style, deep, on_fail=None, on_done=None):
    jobs = _deps['jobs']
    try:
        result = _run_grammar(text, extra, style, deep, lambda p: jobs.progress(key, max(0.02, p)))
    except TimeoutError:
        if on_fail:
            on_fail('busy')
        jobs.finish(key, error=BUSY_TEXT)
        return
    except Exception as e:
        logger.error('Grammar job failed: %s', type(e).__name__)
        if on_fail:
            on_fail(type(e).__name__)
        jobs.finish(key, error='The check failed. Please try again.')
        return
    if on_done:
        on_done()
    jobs.finish(key, result=dict(result, categories=grammar.CATEGORIES))


def _api_grammar(api_key, data):
    words, error = _api_text('grammar', data.get('text'))
    style, bad_style = _bool_field(data, 'style')
    deep, bad_deep = _bool_field(data, 'deep')
    background, bad_background = _bool_field(data, 'background')
    error = error or bad_style or bad_deep or bad_background
    if error:
        return error
    deep = deep and toolmodels.grammar.available()
    check = ApiCheck('grammar', api_key)
    refused = check.take()
    if refused:
        return refused
    text, extra = data['text'], _user_words(api_key['user_id'])
    if background or words > SYNC_WORDS['grammar'] or (deep and words > 800):
        return check.start_job(_grammar_job, text, extra, style, deep, check.failed, check.done)
    try:
        result = _run_grammar(text, extra, style, deep, wait=20)
    except TimeoutError:
        check.failed('busy')
        return _busy()
    except Exception as e:
        logger.error('Grammar check failed: %s', type(e).__name__)
        check.failed(type(e).__name__)
        return jsonify({'error': 'The check failed. Please try again.'}), 500
    check.done()
    return check.headers(jsonify(dict(result, categories=grammar.CATEGORIES)))


@bp.route('/grammar-checker')
def grammar_page():
    off = sitesettings.tool_off('grammar')
    if off:
        return off
    user, level = _account()
    return render_template('grammar_checker.html', limits=limits_for('grammar', level), all_limits=LIMITS['grammar'],
                           model_available=toolmodels.grammar.available(), measured=GRAMMAR_MEASURED,
                           categories=grammar.CATEGORIES, max_chars=MAX_CHARS)


@bp.route('/api/tools/grammar', methods=['POST'])
def grammar_api():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    api_key, error = _api_key()
    error = error or sitesettings.tool_off('grammar')
    if error:
        return error
    if api_key:
        return _api_grammar(api_key, data)
    text = data.get('text')
    user, level, words, error = _gate('grammar', text)
    if error:
        return error
    style = data.get('style') is True
    deep = data.get('deep') is True and toolmodels.grammar.available()
    extra = _user_words(user['id']) if user else []
    if user is not None and (words > SYNC_WORDS['grammar'] or (deep and words > 800)):
        started = _start_job(user['id'], _grammar_job, text, extra, style, deep)
        if started is None:
            return jsonify({'error': RUNNING_TEXT, 'code': 'job_running'}), 409
        return started
    try:
        return jsonify(dict(_run_grammar(text, extra, style, deep, wait=20), categories=grammar.CATEGORIES))
    except TimeoutError:
        return _busy()
    except Exception as e:
        logger.error('Grammar check failed: %s', type(e).__name__)
        return jsonify({'error': 'The check failed. Please try again.'}), 500


@bp.route('/api/dictionary', methods=['GET', 'POST'])
def dictionary():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in to keep your own dictionary.'}), 401
    if request.method == 'GET':
        return jsonify({'words': sorted(_user_words(session['user_id']))})
    data = request.get_json(silent=True)
    word = str((data or {}).get('word') or '').strip() if isinstance(data, dict) else ''
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’-]{0,39}", word):
        return jsonify({'error': 'Add a single word (letters, apostrophes and hyphens).'}), 400
    conn = db.connect()
    try:
        n = conn.execute('SELECT COUNT(*) AS n FROM user_words WHERE user_id = ?', (session['user_id'],)).fetchone()['n']
        if n >= DICTIONARY_MAX:
            return jsonify({'error': f'Your dictionary is full ({DICTIONARY_MAX:,} words).'}), 400
        conn.execute('INSERT INTO user_words (user_id, word) VALUES (?, ?) ON CONFLICT DO NOTHING',
                     (session['user_id'], word.lower()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'word': word.lower()})


@bp.route('/api/dictionary/<word>', methods=['DELETE'])
def dictionary_remove(word):
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    conn = db.connect()
    try:
        conn.execute('DELETE FROM user_words WHERE user_id = ? AND word = ?', (session['user_id'], word.lower()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True})

# ==========================================
#   PLAGIARISM CHECKER
# ==========================================

def _plagiarism_job(key, user_id, text, sources, options, title, now, on_fail, on_done=None):
    """A plagiarism check (always in the background); on_fail(reason) gives back the day's check or the API request."""
    jobs = _deps['jobs']
    try:
        with toolmodels.heavy_slot():
            entail = paraphraser.entailment if paraphraser.entailment_available() else None
            conn = db.connect()
            try:
                report = plagiarism.check(text, sources, conn, user_id, use_site=options['site'],
                                          use_index=options['index'], quotes=options['quotes'],
                                          references=options['references'], entail=entail,
                                          progress=lambda p: jobs.progress(key, max(0.02, p)))
                hashes = report.pop('hashes')
                if options['save']:
                    plagiarism.remember(conn, user_id, hashes, report['words'], now)
                data = {'text': text, 'report': report, 'options': options,
                        'source_names': [s['name'] for s in sources]}
                history_id = conn.execute('''INSERT INTO check_history (user_id, kind, created_at, title, words, score, data)
                                             VALUES (?, 'plagiarism', ?, ?, ?, ?, ?) RETURNING id''',
                                          (user_id, now, title, report['words'], report['similarity'],
                                           json.dumps(data))).fetchone()['id']
                conn.commit()
            finally:
                conn.close()
    except TimeoutError:
        on_fail('busy')
        jobs.finish(key, error='The checker is busy with other texts. Please try again in a few minutes.')
        return
    except Exception as e:
        logger.error('Plagiarism check failed: %s', type(e).__name__)
        on_fail(type(e).__name__)
        jobs.finish(key, error='The check failed. Please try again.')
        return
    if on_done:
        on_done()
    jobs.finish(key, result=dict(report, text=text, history_id=history_id, title=title, saved=options['save'],
                                 source_names=[s['name'] for s in sources]))


@bp.route('/plagiarism-checker')
def plagiarism_page():
    off = sitesettings.tool_off('plagiarism')
    if off:
        return off
    user, level = _account()
    return render_template('plagiarism.html', limits=limits_for('plagiarism', level), all_limits=LIMITS['plagiarism'],
                           index=plagiarism.index_info(), meaning_check=paraphraser.entailment_available(),
                           used_today=_used_today(user['id'], 'plagiarism') if user else 0, max_sources=MAX_SOURCES,
                           history_days=HISTORY_DAYS, site_days=plagiarism.SITE_DAYS, measured=PLAGIARISM_MEASURED)


def _flag(form, key, default=True):
    value = form.get(key)
    if value is None:
        return default
    return value in (True, 'true', '1', 'on', 'yes', 1)


@bp.route('/api/checks/plagiarism', methods=['POST'])
def plagiarism_api():
    """JSON {text, title, sources: [{name, text}], quotes, references, site, save}, or a form with the same fields and
    files (document, source_files). With an API key it uses one request; "save" (keep the text's fingerprints for
    later checks on this site) is then off unless asked for."""
    api_key, error = _api_key()
    error = error or sitesettings.tool_off('plagiarism')
    if error:
        return error
    if api_key is None and 'user_id' not in session:
        return jsonify({'error': 'Sign in to check for plagiarism.', 'code': 'sign_in'}), 401
    if request.content_length and request.content_length > MAX_UPLOAD_BYTES + 512 * 1024:
        return jsonify({'error': 'Uploads are limited to 10 MB in all.'}), 413
    if request.is_json:
        data = request.get_json(silent=True) or {}
        files = []
    else:
        data = request.form.to_dict()
        files = request.files
        try:
            data['sources'] = json.loads(data.get('sources') or '[]')
        except ValueError:
            data['sources'] = []
    text = data.get('text') if isinstance(data.get('text'), str) else ''
    title = str(data.get('title') or '').strip()[:120]
    try:
        if files and files.get('document') and files['document'].filename:
            upload = files['document']
            text = plagiarism.read_upload(upload.filename, upload.read(MAX_UPLOAD_BYTES + 1))
            title = title or upload.filename[:120]
        sources = []
        for item in (data.get('sources') or [])[:MAX_SOURCES]:
            if isinstance(item, dict) and isinstance(item.get('text'), str) and item['text'].strip():
                name = item.get('name') or item.get('title') or f'Source {len(sources) + 1}'
                sources.append({'name': str(name)[:120], 'text': item['text'][:MAX_CHARS]})
        if files:
            for upload in files.getlist('source_files')[:MAX_SOURCES]:
                if upload and upload.filename:
                    sources.append({'name': upload.filename[:120],
                                    'text': plagiarism.read_upload(upload.filename, upload.read(MAX_UPLOAD_BYTES + 1))[:MAX_CHARS]})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if len(sources) > MAX_SOURCES:
        return jsonify({'error': f'Up to {MAX_SOURCES} sources at a time.'}), 400
    if api_key:
        return _api_plagiarism(api_key, data, text, title, sources)
    user, level, words, error = _gate('plagiarism', text)
    if error:
        return error
    lim = limits_for('plagiarism', level)
    options = {'quotes': _flag(data, 'quotes'), 'references': _flag(data, 'references'), 'site': _flag(data, 'site'),
               'save': _flag(data, 'save'), 'index': _flag(data, 'index') and plagiarism.index_available()}
    now = db.utcnow()
    if not _take_daily(user['id'], 'plagiarism', lim['daily'], now):
        return _daily_error('plagiarism', level, lim)
    title = title or (' '.join(text.split()[:8]) + ('…' if len(text.split()) > 8 else ''))
    started = _start_job(user['id'], _plagiarism_job, user['id'], text, sources, options, title, now,
                         _daily_give_back(user['id'], 'plagiarism'))
    if started is None:
        _give_back(user['id'], 'plagiarism', now)
        return jsonify({'error': RUNNING_TEXT, 'code': 'job_running'}), 409
    return started


def _api_plagiarism(api_key, data, text, title, sources):
    words, error = _api_text('plagiarism', text)
    if error:
        return error
    options = {'quotes': _flag(data, 'quotes'), 'references': _flag(data, 'references'), 'site': _flag(data, 'site'),
               'save': _flag(data, 'save', False), 'index': _flag(data, 'index') and plagiarism.index_available()}
    check = ApiCheck('plagiarism', api_key)
    refused = check.take()
    if refused:
        return refused
    title = title or (' '.join(text.split()[:8]) + ('…' if len(text.split()) > 8 else ''))
    return check.start_job(_plagiarism_job, api_key['user_id'], text, sources, options, title, db.utcnow(),
                           check.failed, check.done)


@bp.route('/api/checks/history')
def history():
    user_id, error = _owner()
    if error:
        return error
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT id, kind, created_at, title, words, score FROM check_history
                               WHERE user_id = ? ORDER BY id DESC LIMIT 100''', (user_id,)).fetchall()
    finally:
        conn.close()
    return jsonify({'history': [{'id': r['id'], 'kind': r['kind'], 'created_at': db.timestamp_str(r['created_at']),
                                 'title': r['title'], 'words': r['words'], 'score': r['score']} for r in rows],
                    'days': HISTORY_DAYS})


def _history_row(history_id, user_id):
    conn = db.connect()
    try:
        return conn.execute('SELECT * FROM check_history WHERE id = ? AND user_id = ?',
                            (history_id, user_id)).fetchone()
    finally:
        conn.close()


@bp.route('/api/checks/history/<int:history_id>', methods=['GET', 'DELETE'])
def history_item(history_id):
    user_id, error = _owner()
    if error:
        return error
    if request.method == 'DELETE':
        conn = db.connect()
        try:
            gone = conn.execute('DELETE FROM check_history WHERE id = ? AND user_id = ?', (history_id, user_id)).rowcount
            conn.commit()
        finally:
            conn.close()
        return (jsonify({'success': True}) if gone else (jsonify({'error': 'Not found.'}), 404))
    row = _history_row(history_id, user_id)
    if row is None:
        return jsonify({'error': 'Not found.'}), 404
    data = json.loads(row['data'])
    return jsonify({'id': row['id'], 'title': row['title'], 'created_at': db.timestamp_str(row['created_at']), **data})


SPAN_COLORS = {'exact': (200, 40, 40), 'meaning': (200, 110, 0), 'match': (30, 90, 200), 'quote': (120, 120, 120),
               'references': (120, 120, 120)}


def report_pdf(row):
    """The plagiarism report as a PDF (fpdf2, like the invoices)."""
    from fpdf import FPDF
    import invoices
    data = json.loads(row['data'])
    report, text = data['report'], data['text']
    pdf = FPDF(format='A4')

    def line(width, height, text):
        # back to the left margin afterwards (fpdf2 leaves the cursor at the right edge, where nothing fits)
        pdf.multi_cell(width, height, text, new_x='LMARGIN', new_y='NEXT')
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_page()
    pdf.set_font('Helvetica', 'B', 16)
    pdf.cell(0, 10, invoices.latin1('Plagiarism report'), new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 10)
    pdf.cell(0, 6, invoices.latin1(f"{row['title'] or 'Untitled'}  ·  {db.timestamp_str(row['created_at'])} UTC"), new_x='LMARGIN', new_y='NEXT')
    pdf.ln(2)
    pdf.set_font('Helvetica', 'B', 12)
    pdf.cell(0, 8, invoices.latin1(f"Similarity: {report['similarity']}%"), new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 10)
    parts = [f"same words {report['same_words']}%", f"same meaning {report['same_meaning']}%",
             f"matched in the index or on this site {report['matched_index']}%"]
    line(0, 5, invoices.latin1(', '.join(parts) + f". {report['counted_words']:,} of {report['words']:,} words counted "
                                         f"(quotes: {report['excluded']['quotes']:,} words left out, references: "
                                         f"{report['excluded']['references']:,})."))
    pdf.ln(2)
    pdf.set_font('Helvetica', 'B', 11)
    pdf.cell(0, 7, 'Sources', new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 9)
    if not report['sources']:
        line(0, 5, 'No matching sources found.')
    for k, s in enumerate(report['sources'], 1):
        label = s.get('title') or 'Untitled'
        if s['kind'] == 'index':
            label += f" - {s.get('authors') or ''} ({s.get('year') or 'n.d.'}). {s.get('url') or ''}"
        elif s['kind'] == 'site':
            label += f" ({s.get('date') or ''})"
        else:
            label += ' (your source)'
        line(0, 5, invoices.latin1(f"{k}. {s['percent']}%  {label}"))
    pdf.ln(3)
    pdf.set_font('Helvetica', 'B', 11)
    pdf.cell(0, 7, 'Your text', new_x='LMARGIN', new_y='NEXT')
    pdf.set_font('Helvetica', '', 9)
    line(0, 4.5, invoices.latin1('Red: same words. Orange: same meaning. Blue: matched a paper in the index or a '
                                           'document checked here. Grey: left out (quotes, references).'))
    pdf.ln(1)
    marks = []
    for s in report['sources']:
        for a, b, kind in s['spans']:
            marks.append((a, b, kind))
    for a, b, kind in report.get('excluded_spans', []):
        marks.append((a, b, kind))
    colour = [None] * (len(text) + 1)
    for a, b, kind in sorted(marks, key=lambda m: m[2] == 'exact'):
        for i in range(max(0, a), min(len(text), b)):
            colour[i] = kind
    at = 0
    while at < len(text):
        kind = colour[at]
        end = at
        while end < len(text) and colour[end] == kind:
            end += 1
        pdf.set_text_color(*SPAN_COLORS.get(kind, (20, 20, 20)))
        pdf.write(4.5, invoices.latin1(text[at:end]))
        at = end
    pdf.set_text_color(20, 20, 20)
    pdf.ln(8)
    pdf.set_font('Helvetica', 'I', 8)
    index = report.get('index') or {}
    line(0, 4, invoices.latin1(
        'Checked against your sources, documents checked on this site (fingerprints only) and '
        + (f"{index.get('docs', 0):,} arXiv paper abstracts. " if index else 'no built-in index. ')
        + 'It cannot see the rest of the web or paywalled papers, so a low score is not proof of originality.'))
    return bytes(pdf.output())


@bp.route('/api/checks/history/<int:history_id>.pdf')
def history_pdf(history_id):
    user_id, error = _owner()
    if error:
        return error
    row = _history_row(history_id, user_id)
    if row is None:
        return jsonify({'error': 'Not found.'}), 404
    pdf = report_pdf(row)
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'inline; filename="plagiarism-report-{history_id}.pdf"'})
