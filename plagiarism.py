"""
Plagiarism checker, our own: nothing is sent to an outside service. A text is compared with three things:

1. Sources the user gives (pasted, or .txt / .docx / .pdf files). This is the most detailed comparison: shared runs
   of words ("same words") and sentences that say the same thing in other words ("same meaning"). Paraphrase
   candidates are pairs of sentences with many content words in common. The meaning model (paraphraser.entailment)
   confirms them in both directions when it is installed.
2. Documents checked on this site before. Only their fingerprints (hashes of short word sequences) are kept, never
   the text. A match says "a document checked here on <date>", nothing more. The user can untick saving their
   document. Fingerprints are deleted with the account, and after SITE_DAYS.
3. The built-in index of open papers (data/plagiarism/, made by scripts/build_plagiarism_index.py): fingerprints of
   arXiv's paper abstracts, with title, first authors, year and a link. It holds no text, so the highlighted share of
   a match is an estimate from where the fingerprints fall.

Fingerprints are taken from the text's "meaning stream": its content words in lower case, with stopwords dropped,
simple word endings removed and synonyms mapped to one word ("big" and "large" read the same). So a copy with
swapped synonyms or changed word forms still matches. They are hashes of every K words, thinned out by winnowing
(the smallest hash in each window of W). A copied run of K + W - 1 content words or more always leaves a shared
fingerprint.

Excluded from the score by default: text in quotation marks, and a references / bibliography section at the end.
"""
import bisect
import gzip
import io
import json
import logging
import os
import re
import threading
import zipfile
import zlib
from collections import defaultdict
from datetime import timedelta

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_DIR = os.environ.get('PLAGIARISM_DIR') or os.path.join(BASE_DIR, 'data', 'plagiarism')
SYNONYMS_PATH = os.path.join(BASE_DIR, 'data', 'synonyms.json.gz')

K = 5                   # content words per fingerprint
W_TEXT = 4              # winnowing window for the user's sources and the site's memory (dense)
SITE_DAYS = 730
SITE_MAX_DOCS = int(os.environ.get('PLAGIARISM_SITE_MAX_DOCS', '20000') or 20000)
MIN_EXACT_WORDS = 8     # a shared run shorter than this isn't reported
GAP_FILL = 12           # index matches this close (in content words) are read as one copied stretch
MAX_FILE_BYTES = 10 * 1024 * 1024

STOPWORDS = frozenset('''
a about above after again against all also am an and any are aren't as at be because been before being below between
both but by can cannot could couldn't did didn't do does doesn't doing don't down during each few for from further
had hadn't has hasn't have haven't having he he'd he'll he's her here here's hers herself him himself his how how's i
i'd i'll i'm i've if in into is isn't it it's its itself let's me more most mustn't my myself no nor not of off on once
only or other ought our ours ourselves out over own same shan't she she'd she'll she's should shouldn't so some such
than that that's the their theirs them themselves then there there's these they they'd they'll they're they've this
those through to too under until up very was wasn't we we'd we'll we're we've were weren't what what's when when's
where where's which while who who's whom why why's will with won't would wouldn't you you'd you'll you're you've your
yours yourself yourselves may might must shall us via upon thus also however therefore within without per etc
'''.split())
TOKEN = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")

_syn_lock = threading.Lock()
_canon = {}


def _synonyms():
    """word -> one representative of its synonym group (groups of at most 8 words, from data/synonyms.json.gz)."""
    if _canon:
        return _canon
    with _syn_lock:
        if _canon:
            return _canon
        parent, size = {}, {}

        def find(x):
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        try:
            with gzip.open(SYNONYMS_PATH, 'rt', encoding='utf-8') as f:
                table = json.load(f)
        except (OSError, ValueError):
            table = {}
        for key, value in sorted(table.items()):
            word = key.split('|')[0].lower()
            for syn, _n in (value[1] if isinstance(value, list) and len(value) > 1 else []):
                syn = syn.lower()
                if ' ' in syn or ' ' in word:
                    continue
                a, b = find(word), find(syn)
                if a == b:
                    continue
                if size.get(a, 1) + size.get(b, 1) > 8:
                    continue
                if b < a:
                    a, b = b, a
                parent[b] = a
                size[a] = size.get(a, 1) + size.get(b, 1)
        canon = {w: find(w) for w in list(parent)}
        _canon.update(canon or {'': ''})
    return _canon


def stem(word):
    """A light, predictable stemmer (both sides of a comparison go through it)."""
    w = word
    if len(w) > 4 and w.endswith("'s"):
        w = w[:-2]
    for suffix, repl, minimum in (('ational', 'ate', 8), ('ization', 'ize', 8), ('isation', 'ize', 8), ('fulness', 'ful', 8),
                                  ('iveness', 'ive', 8), ('ises', 'ize', 6), ('izes', 'ize', 6), ('ised', 'ize', 6),
                                  ('ized', 'ize', 6), ('ising', 'ize', 7), ('izing', 'ize', 7), ('ise', 'ize', 6),
                                  ('ies', 'y', 5), ('sses', 'ss', 5), ('ing', '', 6), ('ed', '', 5), ('ly', '', 5),
                                  ('es', '', 5), ('s', '', 4)):
        if len(w) >= minimum and w.endswith(suffix) and not (suffix == 's' and w.endswith(('ss', 'us', 'is'))):
            return w[:-len(suffix)] + repl
    return w


def canonical(word):
    """A word's form in the meaning stream, or None for a stopword."""
    w = word.lower().replace('’', "'")
    if w in STOPWORDS or len(w) < 2:
        return None
    canon = _synonyms()
    if w in canon:
        return stem(canon[w])
    s = stem(w)
    for base in (s, s + 'e', w[:-1] if w.endswith('s') else None):
        if base and base in canon:
            return stem(canon[base])
    return s


def tokenize(text):
    """[(start, end, word)] of every word."""
    return [(m.start(), m.end(), m.group(0)) for m in TOKEN.finditer(text)]


def meaning_stream(tokens):
    """(canonical words, index of each in `tokens`)."""
    words, where = [], []
    for k, (_s, _e, w) in enumerate(tokens):
        c = canonical(w)
        if c:
            words.append(c)
            where.append(k)
    return words, where


def gram_hashes(words, k=K):
    """32-bit hash of every k consecutive words (numpy uint64 array, empty if fewer words)."""
    import numpy as np
    n = len(words) - k + 1
    if n <= 0:
        return np.zeros(0, dtype=np.uint64)
    th = np.array([zlib.crc32(w.encode('utf-8')) for w in words], dtype=np.uint64)
    h = np.zeros(n, dtype=np.uint64)
    mask = np.uint64(0xFFFFFFFF)
    for j in range(k):
        h = ((h * np.uint64(16777619)) ^ th[j:j + n]) & mask
    h ^= h >> np.uint64(16)
    h = (h * np.uint64(0x85EBCA6B)) & mask
    h ^= h >> np.uint64(13)
    h = (h * np.uint64(0xC2B2AE35)) & mask
    h ^= h >> np.uint64(16)
    return h


def winnow(hashes, w):
    """Positions picked by winnowing: the rightmost smallest hash in each window of w."""
    import numpy as np
    n = len(hashes)
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    if n <= w:
        return np.array([n - 1 - int(np.argmin(hashes[::-1]))])
    windows = np.lib.stride_tricks.sliding_window_view(hashes, w)
    picks = np.arange(n - w + 1) + (w - 1 - np.argmin(windows[:, ::-1], axis=1))
    return np.unique(picks)

# ==========================================
#   PREPARING THE TEXT
# ==========================================

QUOTED = re.compile(r'“[^”\n]{12,}?”|"[^"\n]{12,}?"')
REFERENCES = re.compile(r'^\s*(?:\d+\.?\s*)?(references|bibliography|works cited|literature cited|sources|reference list)\s*:?\s*$',
                        re.I | re.M)


def excluded_spans(text, quotes=True, references=True):
    """{'quotes': [(start, end)], 'references': [(start, end)]}: parts left out of the score."""
    out = {'quotes': [], 'references': []}
    if quotes:
        out['quotes'] = [(m.start(), m.end()) for m in QUOTED.finditer(text) if len(m.group(0).split()) >= 3]
    if references:
        heads = list(REFERENCES.finditer(text))
        if heads and heads[-1].start() > len(text) * 0.3:
            out['references'] = [(heads[-1].start(), len(text))]
    return out


def _in(spans, pos):
    return any(a <= pos < b for a, b in spans)


def read_upload(filename, data):
    """The text of an uploaded .txt, .docx or .pdf (ValueError with a message for the user)."""
    name = (filename or '').lower()
    if len(data) > MAX_FILE_BYTES:
        raise ValueError('That file is too large (max 10 MB).')
    if name.endswith('.txt') or name.endswith('.md'):
        # UTF-16 only with its byte-order mark: without one, nearly any even-length file "decodes" as UTF-16
        utf16 = data[:2] in (b'\xff\xfe', b'\xfe\xff')
        for encoding in (('utf-16',) if utf16 else ('utf-8-sig', 'cp1252')):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ValueError("We couldn't read that text file.")
    if name.endswith('.docx'):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                info = z.getinfo('word/document.xml')
                if info.file_size > 50 * 1024 * 1024:
                    raise ValueError('That document is too large.')
                xml = z.read(info).decode('utf-8', 'replace')
        except (zipfile.BadZipFile, KeyError):
            raise ValueError("We couldn't read that Word file.")
        xml = re.sub(r'</w:p>', '\n', xml)
        xml = re.sub(r'<w:tab/>', '\t', xml)
        xml = re.sub(r'<w:br[^>]*/>', '\n', xml)
        text = re.sub(r'<[^>]+>', '', xml)
        import html
        return html.unescape(text)
    if name.endswith('.pdf'):
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError('PDF files are not supported on this server yet. Paste the text instead.')
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise ValueError('That PDF is password-protected.')
            pages = []
            for page in reader.pages[:300]:
                pages.append(page.extract_text() or '')
            text = '\n'.join(pages)
        except ValueError:
            raise
        except Exception:
            raise ValueError("We couldn't read that PDF.")
        if not text.strip():
            raise ValueError('That PDF has no text we can read (it may be scanned images).')
        return text
    raise ValueError('Upload a .txt, .docx or .pdf file.')

# ==========================================
#   THE USER'S OWN SOURCES
# ==========================================

SENTENCE = re.compile(r'[^.!?\n]+(?:[.!?]+["”’)]*|\n|$)')


def sentences(text):
    out = []
    for m in SENTENCE.finditer(text):
        s = m.group(0)
        lead = len(s) - len(s.lstrip())
        body = s.strip()
        if len(body.split()) >= 5:
            out.append((m.start() + lead, m.start() + lead + len(body), body))
    return out


def _exact_runs(tokens, source_tokens, skip):
    """Spans of `tokens` (start, end token index) that appear word for word in the source, at least MIN_EXACT_WORDS
    long."""
    n = 5
    words = [t[2].lower() for t in tokens]
    src = [t[2].lower() for t in source_tokens]
    grams = {tuple(src[i:i + n]) for i in range(len(src) - n + 1)}
    hit = [False] * len(words)
    for i in range(len(words) - n + 1):
        if tuple(words[i:i + n]) in grams:
            for j in range(i, i + n):
                hit[j] = True
    runs, start = [], None
    for i, h in enumerate(hit + [False]):
        if h and start is None:
            start = i
        elif not h and start is not None:
            if i - start >= MIN_EXACT_WORDS and not all(skip[j] for j in range(start, i)):
                runs.append((start, i))
            start = None
    return runs


def _content(text):
    return {c for c in (canonical(w) for _s, _e, w in tokenize(text)) if c}


def compare_sources(text, tokens, skip, sources, entail=None, progress=None):
    """Matches against the user's sources: [{'name', 'index', 'spans': [(start, end, 'exact'|'meaning')]}].
    `entail`: function [(premise, hypothesis)] -> [probability], or None (then only near-identical wording counts as
    same meaning)."""
    results = []
    user_sents = sentences(text)
    for si, source in enumerate(sources):
        src_tokens = tokenize(source['text'])
        spans = []
        covered = [False] * len(tokens)
        for a, b in _exact_runs(tokens, src_tokens, skip):
            spans.append((tokens[a][0], tokens[b - 1][1], 'exact'))
            for j in range(a, b):
                covered[j] = True
        # paraphrase: sentences not already mostly matched word for word
        src_sents = [(s, e, body, _content(body)) for s, e, body in sentences(source['text'])]
        candidates = []
        tok_starts = [t[0] for t in tokens]
        for s, e, body in user_sents:
            first, last = bisect.bisect_left(tok_starts, s), bisect.bisect_left(tok_starts, e)
            if last <= first or sum(covered[first:last]) >= 0.5 * (last - first) or all(skip[first:last]):
                continue
            mine = _content(body)
            if len(mine) < 4:
                continue
            best = []
            for ss, se, sbody, theirs in src_sents:
                if not theirs:
                    continue
                shared = len(mine & theirs)
                score = shared / min(len(mine), len(theirs))
                if shared >= 4 and score >= 0.5:
                    best.append((score, sbody))
            best.sort(reverse=True)
            for score, sbody in best[:2]:
                candidates.append((s, e, body, sbody, score))
        if candidates:
            confirmed = set()
            if entail is not None:
                pairs = [(c[3], c[2]) for c in candidates] + [(c[2], c[3]) for c in candidates]
                probs = entail(pairs)
                if probs is not None:
                    n = len(candidates)
                    for k, c in enumerate(candidates):
                        if min(probs[k], probs[k + n]) >= 0.6:
                            confirmed.add((c[0], c[1]))
                else:
                    entail = None
            if entail is None:
                confirmed = {(c[0], c[1]) for c in candidates if c[4] >= 0.8}
            for s, e in sorted(confirmed):
                spans.append((s, e, 'meaning'))
        if spans:
            results.append({'name': source.get('name') or f'Source {si + 1}', 'index': si, 'spans': _merge(spans)})
        if progress:
            progress((si + 1) / len(sources))
    return results


def _merge(spans):
    """Sorted spans with overlaps joined ('exact' wins over 'meaning' where both apply)."""
    out = []
    for s, e, kind in sorted(spans):
        if out and s <= out[-1][1]:
            ps, pe, pk = out[-1]
            out[-1] = (ps, max(pe, e), 'exact' if 'exact' in (pk, kind) else pk)
        else:
            out.append((s, e, kind))
    return out

# ==========================================
#   FINGERPRINT MATCHES (SITE MEMORY, BUILT-IN INDEX)
# ==========================================

def query_prints(text, tokens, skip):
    """Every fingerprint of the text (not thinned out, so a sparse index still finds its matches), with the span of
    words each covers: (hashes, [(first token, last token)])."""
    words, where = meaning_stream(tokens)
    keep = [k for k, t in enumerate(where) if not skip[t]]
    words = [words[k] for k in keep]
    where = [where[k] for k in keep]
    hashes = gram_hashes(words)
    return hashes, [(where[i], where[i + K - 1]) for i in range(len(hashes))]


def spans_from_hits(tokens, positions, hit_grams, gap=GAP_FILL):
    """Character spans covered by matched fingerprints, filling small gaps between them (a sparse index can't see
    every word of a copied stretch)."""
    grams = sorted(hit_grams)
    if not grams:
        return []
    spans = []
    start_g = prev_g = grams[0]
    for g in grams[1:] + [None]:
        if g is not None and g - prev_g <= gap:
            prev_g = g
            continue
        a, b = positions[start_g][0], positions[prev_g][1]
        spans.append((tokens[a][0], tokens[b][1], 'match'))
        if g is not None:
            start_g = prev_g = g
    return spans


class Index:
    """The built-in index, memory-mapped: little RAM however large it is."""

    def __init__(self, path):
        import numpy as np
        with open(os.path.join(path, 'index.json'), encoding='utf-8') as f:
            self.info = json.load(f)
        self.bits = int(self.info['bucket_bits'])
        self.offsets = np.memmap(os.path.join(path, 'offsets.u32'), dtype=np.uint32, mode='r')
        self.rem = np.memmap(os.path.join(path, 'rem.u16'), dtype=np.uint16, mode='r')
        self.docs = np.memmap(os.path.join(path, 'docs.u8'), dtype=np.uint8, mode='r')
        self.meta_idx = np.memmap(os.path.join(path, 'meta.idx'), dtype=np.uint64, mode='r')
        self.meta_path = os.path.join(path, 'meta.bin')
        self.block = int(self.info.get('meta_block', 256))
        self.np = np

    def lookup(self, hashes):
        """{doc id: [positions in `hashes` that matched]}."""
        np = self.np
        shift = np.uint64(32 - self.bits)
        low_mask = np.uint64((1 << (32 - self.bits)) - 1)
        found = defaultdict(list)
        for pos, h in enumerate(hashes):
            b = int(h >> shift)
            lo, hi = int(self.offsets[b]), int(self.offsets[b + 1])
            if lo == hi:
                continue
            r = int(h & low_mask)
            seg = self.rem[lo:hi]
            for k in np.nonzero(seg == r)[0]:
                i = (lo + int(k)) * 3
                d = int(self.docs[i]) | (int(self.docs[i + 1]) << 8) | (int(self.docs[i + 2]) << 16)
                found[d].append(pos)
        return found

    def meta(self, doc_ids):
        """{doc id: {'id', 'title', 'authors', 'year', 'url', 'source'}}."""
        out = {}
        blocks = defaultdict(list)
        for d in doc_ids:
            blocks[d // self.block].append(d)
        with open(self.meta_path, 'rb') as f:
            for b, ids in blocks.items():
                start, end = int(self.meta_idx[b]), int(self.meta_idx[b + 1])
                f.seek(start)
                lines = zlib.decompress(f.read(end - start)).decode('utf-8').split('\n')
                for d in ids:
                    row = json.loads(lines[d - b * self.block])
                    out[d] = row
        return out


_index = None
_index_failed = False
_index_lock = threading.Lock()


def index_available():
    return not _index_failed and os.path.isfile(os.path.join(INDEX_DIR, 'index.json'))


def get_index():
    global _index, _index_failed
    if _index is None and index_available():
        with _index_lock:
            if _index is None:
                try:
                    _index = Index(INDEX_DIR)
                except Exception as e:
                    _index_failed = True
                    logger.error('Plagiarism index failed to open: %s', type(e).__name__)
    return _index


def index_info():
    if not index_available():
        return None
    try:
        with open(os.path.join(INDEX_DIR, 'index.json'), encoding='utf-8') as f:
            info = json.load(f)
        return {'docs': info.get('docs'), 'built': info.get('built'), 'sources': info.get('sources'),
                'guaranteed_words': info.get('guaranteed_words')}
    except (OSError, ValueError):
        return None


def index_gap(index):
    """How far apart (in content words) two of a paper's fingerprints may be and still be read as one copied stretch.
    The index keeps about one fingerprint per (w + 1) / 2 content words, times `thin` when it was thinned to fit, with
    at most w between neighbours before thinning; a gap filler tuned for the dense comparison would leave a copied
    abstract as scattered islands. (PLAGIARISM_INDEX_GAP overrides it, for measuring.)"""
    override = os.environ.get('PLAGIARISM_INDEX_GAP', '').strip()
    if override.isdigit():
        return int(override)
    return max(GAP_FILL, int(index.info.get('w', 16)) * int(index.info.get('thin', 1)))


def match_index(tokens, hashes, positions, min_hits=2, limit=20):
    index = get_index()
    if index is None or not len(hashes):
        return []
    found = index.lookup(hashes)
    ranked = sorted(((len(set(p)), d) for d, p in found.items() if len(set(p)) >= min_hits), reverse=True)[:limit]
    if not ranked:
        return []
    meta = index.meta([d for _n, d in ranked])
    gap = index_gap(index)
    out = []
    for n, d in ranked:
        spans = spans_from_hits(tokens, positions, set(found[d]), gap=gap)
        row = dict(meta.get(d, {}))
        if row.get('id') and not row.get('url') and row.get('source', 'arXiv') == 'arXiv':
            row['url'] = f"https://arxiv.org/abs/{row['id']}"
        out.append({'kind': 'index', 'doc': d, 'hits': n, 'spans': spans, **row})
    return out

# ----- the site's memory (database)

def init_tables(conn, ddl):
    conn.execute(ddl('''CREATE TABLE IF NOT EXISTS plag_docs
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     user_id INTEGER,
                     created_at TIMESTAMP NOT NULL,
                     words INTEGER NOT NULL DEFAULT 0)'''))
    conn.execute('CREATE INDEX IF NOT EXISTS idx_plag_docs_user ON plag_docs (user_id)')
    conn.execute('''CREATE TABLE IF NOT EXISTS plag_prints
                    (hash BIGINT NOT NULL,
                     doc_id INTEGER NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_plag_prints_hash ON plag_prints (hash)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_plag_prints_doc ON plag_prints (doc_id)')


def site_prints(hashes):
    """The fingerprints stored for a document: winnowed (dense) and unique."""
    picks = winnow(hashes, W_TEXT)
    return sorted({int(hashes[p]) for p in picks})


def match_site(conn, tokens, hashes, positions, user_id, min_hits=3):
    """Documents checked here before (not the user's own) that share fingerprints: [{'kind': 'site', 'date',
    'spans'}]."""
    if not len(hashes):
        return []
    unique = sorted({int(h) for h in hashes})
    hits = defaultdict(set)
    for k in range(0, len(unique), 500):
        part = unique[k:k + 500]
        rows = conn.execute(f'''SELECT p.hash, p.doc_id FROM plag_prints p JOIN plag_docs d ON d.id = p.doc_id
                                WHERE p.hash IN ({",".join("?" * len(part))}) AND (d.user_id IS NULL OR d.user_id != ?)''',
                            (*part, user_id or -1)).fetchall()
        for r in rows:
            hits[r['doc_id']].add(int(r['hash']))
    docs = sorted(((len(v), d) for d, v in hits.items() if len(v) >= min_hits), reverse=True)[:10]
    out = []
    for n, d in docs:
        row = conn.execute('SELECT created_at FROM plag_docs WHERE id = ?', (d,)).fetchone()
        grams = {i for i, h in enumerate(hashes) if int(h) in hits[d]}
        out.append({'kind': 'site', 'doc': d, 'hits': n, 'created_at': row['created_at'] if row else None,
                    'spans': spans_from_hits(tokens, positions, grams, gap=4)})
    return out


def remember(conn, user_id, hashes, words, now):
    """Save a checked document's fingerprints (the caller commits)."""
    prints = site_prints(hashes)
    if not prints:
        return None
    doc = conn.execute('INSERT INTO plag_docs (user_id, created_at, words) VALUES (?, ?, ?) RETURNING id',
                       (user_id, now, words)).fetchone()['id']
    for k in range(0, len(prints), 400):
        part = prints[k:k + 400]
        conn.execute('INSERT INTO plag_prints (hash, doc_id) VALUES ' + ','.join(['(?, ?)'] * len(part)),
                     [v for h in part for v in (h, doc)])
    return doc


def forget_docs(conn, where, params):
    ids = [r['id'] for r in conn.execute(f'SELECT id FROM plag_docs WHERE {where}', params).fetchall()]
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        marks = ','.join('?' * len(part))
        conn.execute(f'DELETE FROM plag_prints WHERE doc_id IN ({marks})', part)
        conn.execute(f'DELETE FROM plag_docs WHERE id IN ({marks})', part)


def housekeeping(conn, now):
    forget_docs(conn, 'created_at <= ?', (now - timedelta(days=SITE_DAYS),))
    count = conn.execute('SELECT COUNT(*) AS n FROM plag_docs').fetchone()['n']
    if count > SITE_MAX_DOCS:
        cutoff = conn.execute('SELECT id FROM plag_docs ORDER BY id DESC LIMIT 1 OFFSET ?', (SITE_MAX_DOCS,)).fetchone()
        if cutoff:
            forget_docs(conn, 'id <= ?', (cutoff['id'],))

# ==========================================
#   THE WHOLE CHECK
# ==========================================

def check(text, sources=(), conn=None, user_id=None, use_site=True, use_index=True, quotes=True, references=True,
          entail=None, progress=None):
    """Compare `text` with the user's sources, the site's memory (with `conn`) and the built-in index. Returns the
    report: similarity (share of counted words matched), split into same words / same meaning / matched, the sources
    ranked, the highlighted spans and what was excluded. The site's memory is only read here (see remember())."""
    tokens = tokenize(text)
    excluded = excluded_spans(text, quotes, references)
    skipped = excluded['quotes'] + excluded['references']
    skip = [_in(skipped, s) for s, _e, _w in tokens]
    counted = sum(1 for k in range(len(tokens)) if not skip[k])
    report_sources = []

    if sources:
        for r in compare_sources(text, tokens, skip, list(sources), entail,
                                 progress=(lambda p: progress(0.6 * p)) if progress else None):
            report_sources.append({'kind': 'yours', 'title': r['name'], 'index': r['index'], 'spans': r['spans']})
    hashes, positions = query_prints(text, tokens, skip)
    if use_site and conn is not None:
        for m in match_site(conn, tokens, hashes, positions, user_id):
            report_sources.append({'kind': 'site', 'title': 'A document checked on this site',
                                   'date': str(m['created_at'])[:10] if m['created_at'] else None, 'spans': m['spans']})
    if progress:
        progress(0.75)
    if use_index:
        for m in match_index(tokens, hashes, positions):
            report_sources.append({'kind': 'index', 'title': m.get('title'), 'authors': m.get('authors'),
                                   'year': m.get('year'), 'id': m.get('id'), 'url': m.get('url'),
                                   'source': m.get('source', 'arXiv'),
                                   'spans': m['spans']})
    if progress:
        progress(0.95)

    # Word by word: which kind of match covers it
    kind_of = [None] * len(tokens)
    starts = [t[0] for t in tokens]
    for src in report_sources:
        covered = 0
        for s, e, kind in src['spans']:
            a, b = bisect.bisect_left(starts, s), bisect.bisect_left(starts, e)
            for k in range(a, b):
                if skip[k]:
                    continue
                covered += 1
                if kind_of[k] != 'exact':
                    kind_of[k] = kind if kind_of[k] is None or kind == 'exact' else kind_of[k]
        src['words'] = covered
        src['percent'] = round(100 * covered / counted, 1) if counted else 0
    report_sources = [s for s in report_sources if s['words'] > 0]
    report_sources.sort(key=lambda s: -s['words'])
    matched = sum(1 for k in kind_of if k)
    split = {kind: sum(1 for k in kind_of if k == kind) for kind in ('exact', 'meaning', 'match')}

    def pct(n):
        return round(100 * n / counted, 1) if counted else 0

    return {
        'similarity': pct(matched), 'same_words': pct(split['exact']), 'same_meaning': pct(split['meaning']),
        'matched_index': pct(split['match']), 'words': len(tokens), 'counted_words': counted,
        'excluded': {'quotes': sum(1 for k in range(len(tokens)) if _in(excluded['quotes'], tokens[k][0])),
                     'references': sum(1 for k in range(len(tokens)) if _in(excluded['references'], tokens[k][0]))},
        'excluded_spans': [[s, e, 'quote'] for s, e in excluded['quotes']] + [[s, e, 'references'] for s, e in excluded['references']],
        'sources': [dict(s, spans=[list(x) for x in s['spans']]) for s in report_sources],
        'index': index_info() if use_index else None,
        'hashes': hashes,
    }
