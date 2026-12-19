"""
The checkers: AI detector (/ai-detector), grammar checker (/grammar-checker) and plagiarism checker
(/plagiarism-checker). This module holds their pages, routes, daily limits, background jobs, the plagiarism check
history (kept 30 days) and the account's own spelling dictionary. The engines are toolmodels.py (detector and
grammar models), grammar.py and plagiarism.py. They all run on this server; no text goes to an outside service.

Limits (all can be changed in env):
                       not signed in    free account                       Editor Pro / student / API plan
  AI detector          500 words        2,000 words, 20 checks a day       10,000 words, 200 a day
  grammar              1,000 words      5,000 words                        20,000 words
  plagiarism           (sign in)        3 checks a day, 1,500 words each   30 a day, 5,000 words each

The AI detector's bands come from measurements on labelled texts (round 18, scratch notes in the README). They're
shown on its page and never adjusted to favour our own humanizer.
"""
import json
import logging
import re
import statistics
import threading
from datetime import timedelta

from flask import Blueprint, Response, jsonify, render_template, request, session

import accounts
import db
import engage
import grammar
import paraphraser
import plagiarism
import toolmodels

logger = logging.getLogger(__name__)

bp = Blueprint('checks', __name__)
env_int = engage.env_int

LIMITS = {
    'detect': {'guest_words': env_int('DETECTOR_WORDS_GUEST', 500), 'free_words': env_int('DETECTOR_WORDS_FREE', 2000),
               'pro_words': env_int('DETECTOR_WORDS_PRO', 10000), 'free_daily': env_int('DETECTOR_DAILY_FREE', 20),
               'pro_daily': env_int('DETECTOR_DAILY_PRO', 200), 'guest_daily': env_int('DETECTOR_DAILY_GUEST', 10)},
    'grammar': {'guest_words': env_int('GRAMMAR_WORDS_GUEST', 1000), 'free_words': env_int('GRAMMAR_WORDS_FREE', 5000),
                'pro_words': env_int('GRAMMAR_WORDS_PRO', 20000), 'free_daily': 0, 'pro_daily': 0, 'guest_daily': 0},
    'plagiarism': {'guest_words': 0, 'free_words': env_int('PLAGIARISM_WORDS_FREE', 1500),
                   'pro_words': env_int('PLAGIARISM_WORDS_PRO', 5000), 'free_daily': env_int('PLAGIARISM_DAILY_FREE', 3),
                   'pro_daily': env_int('PLAGIARISM_DAILY_PRO', 30), 'guest_daily': 0},
}
MAX_CHARS = 200_000                 # whatever the word limit, a request this long is refused
SYNC_WORDS = {'detect': 1500, 'grammar': 4000}      # longer texts (signed in) run as background jobs
MAX_SOURCES = 10
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
HISTORY_DAYS = 30
DICTIONARY_MAX = 1000

# The AI detector's bands (measured on the 8-bit model; see the README)
DETECT_MIN_WORDS = 50
AI_AT = 0.99
HUMAN_BELOW = 0.20
# Rates on the held-out half of the labelled texts (the other half set the two thresholds): human-written answers,
# encyclopedia-style answers and pre-2020 arXiv abstracts; ChatGPT answers and AI drafts; our humanizer's outputs
CALIBRATION = {
    'human_texts': 519, 'human_flagged': 2.7, 'human_unclear': 38.5, 'human_cleared': 58.8,
    'ai_texts': 480, 'ai_caught': 98.1, 'humanized_texts': 180, 'humanized_flagged': 100.0,
    'model': 'fakespot-ai/roberta-base-ai-text-detection-v1', 'license': 'Apache 2.0',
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
GRAMMAR_MEASURED = {'false_alarms_per_1000': 4.0, 'planted': 261, 'caught': 255, 'caught_pct': 98,
                    'model_extra_alarms_per_1000': 1.2}

_deps = {}


def setup(jobs, limiter, too_many_requests, client_ip):
    _deps.update(jobs=jobs, limiter=limiter, too_many=too_many_requests, client_ip=client_ip)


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
    """(user row or None, 'guest' | 'free' | 'pro')."""
    user_id = session.get('user_id')
    if not user_id:
        return None, 'guest'
    conn = db.connect()
    try:
        user = conn.execute('SELECT id, email, bonus_words FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return None, 'guest'
        return user, 'pro' if engage.has_pro_tools(conn, user, db.utcnow()) else 'free'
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
    lim = LIMITS[kind]
    return {'words': lim[f'{level}_words'], 'daily': lim.get(f'{level}_daily', 0), 'level': level,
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
                'free': ' Editor Pro and the student plan allow up to {:,}.'.format(lim['pro_words']), 'pro': ''}[level]
        return user, level, words, (jsonify({'error': f"This text has {words:,} words; the limit is {lim['words']:,}.{more}",
                                             'code': 'too_many_words', 'limit': lim['words']}), 400)
    too_many = _limited(f"{kind}:{'u%s' % user['id'] if user else _deps['client_ip']()}", 20 if user else 10, 60)
    if too_many:
        return user, level, words, too_many
    return user, level, words, None


def _daily_error(kind, level, lim):
    more = ' Editor Pro and the student plan allow {:,} a day.'.format(lim['pro_daily']) if level == 'free' else ''
    return jsonify({'error': f"You've used today's {lim['daily']:,} checks. They reset at midnight UTC.{more}",
                    'code': 'daily_checks'}), 429


def _busy():
    response = jsonify({'error': 'The checker is busy with other texts. Please try again in a minute.', 'code': 'busy'})
    response.status_code = 503
    response.headers['Retry-After'] = '30'
    return response


def _start_job(user_id, target, *args):
    jobs = _deps['jobs']
    key = jobs.start(user_id)
    if key is None:
        return None
    threading.Thread(target=target, args=(key,) + args, daemon=True).start()
    response = jsonify({'job': key, 'status': 'running', 'status_url': f'/api/tools/jobs/{key}'})
    response.status_code = 202
    return response


@bp.route('/api/tools/jobs/<key>')
def check_job(key):
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    job = _deps['jobs'].fetch(key, session['user_id'])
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

def band_of(score):
    return 'ai' if score >= AI_AT else 'human' if score < HUMAN_BELOW else 'unclear'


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
    band = band_of(score)
    return {
        'score': round(score, 4), 'percent': round(score * 100, 1), 'band': band, 'label': BAND_LABELS[band],
        'words': engage.count_words(text), 'tokens': reading['tokens'],
        'paragraphs': [{'start': p['start'], 'end': p['end'], 'score': round(p['score'], 4), 'band': band_of(p['score'])}
                       for p in reading['paragraphs']],
        'signals': signals(text), 'thresholds': {'ai': AI_AT, 'human': HUMAN_BELOW}, 'calibration': CALIBRATION,
    }


def _run_detect(text, progress=None, wait=None):
    with toolmodels.heavy_slot(wait):
        with toolmodels.detector.use() as model:
            return detector_result(text, toolmodels.detect(model, text, progress))


def _detect_job(key, text, user_id):
    jobs = _deps['jobs']
    try:
        jobs.finish(key, result=_run_detect(text, lambda p: jobs.progress(key, max(0.02, p))))
    except TimeoutError:
        _give_back(user_id, 'detect', db.utcnow())
        jobs.finish(key, error='The checker is busy with other texts. Please try again in a minute.')
    except Exception as e:
        logger.error('AI detector job failed: %s', type(e).__name__)
        _give_back(user_id, 'detect', db.utcnow())
        jobs.finish(key, error='The check failed. Please try again.')


@bp.route('/ai-detector')
def ai_detector_page():
    user, level = _account()
    return render_template('ai_detector.html', available=toolmodels.detector.available(), limits=limits_for('detect', level),
                           all_limits=LIMITS['detect'], cal=CALIBRATION, min_words=DETECT_MIN_WORDS,
                           ai_at=AI_AT, human_below=HUMAN_BELOW, max_chars=MAX_CHARS)


@bp.route('/api/tools/ai-detect', methods=['POST'])
def ai_detect():
    data = request.get_json(silent=True)
    text = data.get('text') if isinstance(data, dict) else None
    user, level, words, error = _gate('detect', text)
    if error:
        return error
    if not toolmodels.detector.available():
        return jsonify({'error': "The AI detector isn't installed on this server yet.", 'code': 'not_installed'}), 503
    if words < DETECT_MIN_WORDS:
        return jsonify({'error': f'Add more text: the detector needs at least {DETECT_MIN_WORDS} words to say anything useful.',
                        'code': 'too_short'}), 400
    lim = limits_for('detect', level)
    now = db.utcnow()
    if user is None:
        too_many = _limited(f"detect_guest_day:{_deps['client_ip']()}", lim['daily'] or LIMITS['detect']['guest_daily'], 86400)
        if too_many:
            return too_many
    elif not _take_daily(user['id'], 'detect', lim['daily'], now):
        return _daily_error('detect', level, lim)
    if user is not None and words > SYNC_WORDS['detect']:
        started = _start_job(user['id'], _detect_job, text, user['id'])
        if started is None:
            _give_back(user['id'], 'detect', now)
            return jsonify({'error': 'A check or rewrite of yours is still running. Please wait for it to finish.',
                            'code': 'job_running'}), 409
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


def _grammar_job(key, text, extra, style, deep):
    jobs = _deps['jobs']
    try:
        result = _run_grammar(text, extra, style, deep, lambda p: jobs.progress(key, max(0.02, p)))
        jobs.finish(key, result=dict(result, categories=grammar.CATEGORIES))
    except TimeoutError:
        jobs.finish(key, error='The checker is busy with other texts. Please try again in a minute.')
    except Exception as e:
        logger.error('Grammar job failed: %s', type(e).__name__)
        jobs.finish(key, error='The check failed. Please try again.')


@bp.route('/grammar-checker')
def grammar_page():
    user, level = _account()
    return render_template('grammar_checker.html', limits=limits_for('grammar', level), all_limits=LIMITS['grammar'],
                           model_available=toolmodels.grammar.available(), measured=GRAMMAR_MEASURED,
                           categories=grammar.CATEGORIES, max_chars=MAX_CHARS)


@bp.route('/api/tools/grammar', methods=['POST'])
def grammar_api():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    text = data.get('text')
    user, level, words, error = _gate('grammar', text)
    if error:
        return error
    style = data.get('style') is True
    deep = data.get('deep') is True and user is not None and toolmodels.grammar.available()
    extra = _user_words(user['id']) if user else []
    if user is not None and (words > SYNC_WORDS['grammar'] or (deep and words > 800)):
        started = _start_job(user['id'], _grammar_job, text, extra, style, deep)
        if started is None:
            return jsonify({'error': 'A check or rewrite of yours is still running. Please wait for it to finish.',
                            'code': 'job_running'}), 409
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

def _plagiarism_job(key, user_id, text, sources, options, title, now):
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
        jobs.finish(key, result=dict(report, text=text, history_id=history_id, title=title, saved=options['save'],
                                     source_names=[s['name'] for s in sources]))
    except TimeoutError:
        _give_back(user_id, 'plagiarism', now)
        jobs.finish(key, error='The checker is busy with other texts. Please try again in a few minutes.')
    except Exception as e:
        logger.error('Plagiarism check failed: %s', type(e).__name__)
        _give_back(user_id, 'plagiarism', now)
        jobs.finish(key, error='The check failed. Please try again.')


@bp.route('/plagiarism-checker')
def plagiarism_page():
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
    """JSON {text, sources: [{name, text}], quotes, references, site, save}, or a form with the same fields and
    files (document, source_files)."""
    if 'user_id' not in session:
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
                sources.append({'name': str(item.get('name') or f'Source {len(sources) + 1}')[:120], 'text': item['text'][:MAX_CHARS]})
        if files:
            for upload in files.getlist('source_files')[:MAX_SOURCES]:
                if upload and upload.filename:
                    sources.append({'name': upload.filename[:120],
                                    'text': plagiarism.read_upload(upload.filename, upload.read(MAX_UPLOAD_BYTES + 1))[:MAX_CHARS]})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if len(sources) > MAX_SOURCES:
        return jsonify({'error': f'Up to {MAX_SOURCES} sources at a time.'}), 400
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
    started = _start_job(user['id'], _plagiarism_job, user['id'], text, sources, options, title, now)
    if started is None:
        _give_back(user['id'], 'plagiarism', now)
        return jsonify({'error': 'A check or rewrite of yours is still running. Please wait for it to finish.',
                        'code': 'job_running'}), 409
    return started


@bp.route('/api/checks/history')
def history():
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    conn = db.connect()
    try:
        rows = conn.execute('''SELECT id, kind, created_at, title, words, score FROM check_history
                               WHERE user_id = ? ORDER BY id DESC LIMIT 100''', (session['user_id'],)).fetchall()
    finally:
        conn.close()
    return jsonify({'history': [{'id': r['id'], 'kind': r['kind'], 'created_at': db.timestamp_str(r['created_at']),
                                 'title': r['title'], 'words': r['words'], 'score': r['score']} for r in rows],
                    'days': HISTORY_DAYS})


def _history_row(history_id):
    conn = db.connect()
    try:
        return conn.execute('SELECT * FROM check_history WHERE id = ? AND user_id = ?',
                            (history_id, session['user_id'])).fetchone()
    finally:
        conn.close()


@bp.route('/api/checks/history/<int:history_id>', methods=['GET', 'DELETE'])
def history_item(history_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    if request.method == 'DELETE':
        conn = db.connect()
        try:
            gone = conn.execute('DELETE FROM check_history WHERE id = ? AND user_id = ?', (history_id, session['user_id'])).rowcount
            conn.commit()
        finally:
            conn.close()
        return (jsonify({'success': True}) if gone else (jsonify({'error': 'Not found.'}), 404))
    row = _history_row(history_id)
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
    if 'user_id' not in session:
        return jsonify({'error': 'Sign in first.'}), 401
    row = _history_row(history_id)
    if row is None:
        return jsonify({'error': 'Not found.'}), 404
    pdf = report_pdf(row)
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'inline; filename="plagiarism-report-{history_id}.pdf"'})
