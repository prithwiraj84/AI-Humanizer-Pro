"""
Grammar checker, run entirely on this server: no outside service. It has three layers. Each issue it finds is
{start, end, category, rule, message, suggestions}, with character offsets into the text.

1. Spelling. Words are checked against the SCOWL size-60 list (data/spelling_words.txt.gz: US and UK spellings, with
   their inflected forms) plus the account's own dictionary. These are skipped: capitalised words (names, brands),
   acronyms, words with digits, web and email addresses, and code. Suggestions are list words one or two edits away,
   most common first.
2. Rules:
   - grammar: a/an, repeated words, confusable words (its/it's, your/you're, their/there, then/than, "could of",
     ...), and subject-verb agreement for pronouns and plain plural subjects (with spaCy);
   - capitals: at the start of a sentence, and "i";
   - punctuation: spaces around punctuation, doubled punctuation, unmatched brackets and quotes;
   - consistency: mixed US/UK spelling.
   Style rules (long sentences, passive voice, wordy phrases) are off unless asked for.
3. The correction model (toolmodels.grammar), when it is installed and asked for. This small T5 model returns each
   sentence corrected. Its small edits (up to 3 words) become suggestions. Edits that touch names or numbers, swap
   "the" and "a", or change a content word into a different word are dropped, since those can change the meaning.
"""
import difflib
import gzip
import json
import logging
import os
import re
import threading
from collections import Counter

import humanizer

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORDS_PATH = os.path.join(BASE_DIR, 'data', 'spelling_words.txt.gz')
EXTRA_PATH = os.path.join(BASE_DIR, 'data', 'spelling_extra.txt.gz')      # technical words (scripts/build_spelling_extra.py)
BIGRAMS_PATH = os.path.join(BASE_DIR, 'data', 'bigrams.json.gz')

CATEGORIES = {
    'spelling': 'Spelling', 'grammar': 'Grammar', 'punctuation': 'Punctuation', 'capitalization': 'Capitals',
    'consistency': 'Consistency', 'style': 'Style',
}

_load_lock = threading.Lock()
_data = {}


def _load():
    """The word list (as written and in lower case) and rough word frequencies (from the bigram counts)."""
    if _data:
        return _data
    with _load_lock:
        if _data:
            return _data
        words = set()
        try:
            with gzip.open(WORDS_PATH, 'rt', encoding='utf-8') as f:
                words = {line.strip() for line in f if line.strip()}
        except OSError:
            logger.warning('Spelling list missing (%s): spelling is not checked', WORDS_PATH)
        try:
            with gzip.open(EXTRA_PATH, 'rt', encoding='utf-8') as f:
                extra = {line.strip() for line in f if line.strip() and not line.startswith('#')}
        except OSError:
            extra = set()
        freq = Counter()
        try:
            with gzip.open(BIGRAMS_PATH, 'rt', encoding='utf-8') as f:
                for pair, n in json.load(f).items():
                    for w in pair.split(' '):
                        freq[w] += n
        except (OSError, ValueError):
            pass
        lower = {w.lower() for w in words}
        # technical words are accepted, but not offered as suggestions (they'd crowd out everyday words)
        _data.update(words=words, lower=lower, accepted=lower | extra, freq=freq, ok=bool(words))
    return _data


def available():
    return os.path.isfile(WORDS_PATH)

# ==========================================
#   TEXT HELPERS
# ==========================================

WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
PROTECTED = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\S+|`[^`\n]*`|\b\w+\.(?:com|org|net|io|in|co|edu|gov|py|js|html|css|txt|pdf|docx?)\b"
                       r"|#\w+|@\w+|\b[A-Za-z]+_[A-Za-z_]+\b")
ABBREVIATIONS = {'mr', 'mrs', 'ms', 'dr', 'prof', 'sr', 'jr', 'st', 'vs', 'etc', 'e.g', 'i.e', 'eg', 'ie', 'no', 'fig',
                 'approx', 'inc', 'ltd', 'co', 'corp', 'dept', 'est', 'u.s', 'u.k', 'a.m', 'p.m', 'jan', 'feb', 'mar', 'apr',
                 'jun', 'jul', 'aug', 'sep', 'sept', 'oct', 'nov', 'dec', 'vol', 'pp', 'ch', 'cf', 'al'}
FUNCTION_WORDS = frozenset('''
a an the this that these those some any each every no all both either neither my your his her its our their
i you he she it we they me him us them myself yourself himself herself itself ourselves themselves
is am are was were be been being do does did doing done have has had having will would shall should can could may
might must ought not n't to of in on at by for with from into onto about over under after before between through
during without within along across against among around behind beyond toward towards upon than then as if so and
or but nor yet because while although though since unless until whether which who whom whose what where when why how
there here up down out off very too also just only even still already again
'''.split())


def protected_spans(text):
    return [(m.start(), m.end()) for m in PROTECTED.finditer(text)]


def _inside(spans, start, end):
    return any(a <= start < b or a < end <= b for a, b in spans)


def sentence_spans(text, doc=None):
    """(start, end) of each sentence: spaCy's when parsed, else split after . ! ? (not after abbreviations)."""
    if doc is not None:
        return [(s.start_char, s.end_char) for s in doc.sents if s.text.strip()]
    spans, start = [], 0
    for m in re.finditer(r'[.!?]+["”’)\]]*(?=\s)|\n\s*\n', text):
        before = re.search(r'(\w[\w.]*)\.?$', text[start:m.start()])
        if m.group(0).startswith('.') and before and before.group(1).lower().rstrip('.') in ABBREVIATIONS:
            continue
        if text[start:m.end()].strip():
            spans.append((start, m.end()))
        start = m.end()
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _issue(start, end, category, rule, message, suggestions=()):
    return {'start': start, 'end': end, 'category': category, 'rule': rule, 'message': message,
            'suggestions': [s for s in dict.fromkeys(suggestions) if s is not None][:5]}


def _match_case(original, suggestion):
    if original[:1].isupper() and suggestion:
        return suggestion[0].upper() + suggestion[1:]
    return suggestion

# ==========================================
#   SPELLING
# ==========================================

SPELLING_FIXES = {
    'alot': 'a lot', 'noone': 'no one', 'everytime': 'every time', 'eachother': 'each other', 'infact': 'in fact',
    'thankyou': 'thank you', 'aswell': 'as well', 'incase': 'in case', 'atleast': 'at least', 'alittle': 'a little',
    'nevermind': 'never mind', 'inspite': 'in spite', 'ofcourse': 'of course', 'irregardless': 'regardless',
    'definately': 'definitely', 'seperate': 'separate', 'recieve': 'receive', 'occured': 'occurred', 'untill': 'until',
    'wich': 'which', 'becuase': 'because', 'beleive': 'believe', 'goverment': 'government', 'enviroment': 'environment',
    'accomodate': 'accommodate', 'tommorow': 'tomorrow', 'tomorow': 'tomorrow', 'wierd': 'weird', 'arguement': 'argument',
    'existance': 'existence', 'occurence': 'occurrence', 'publically': 'publicly', 'succesful': 'successful',
    'concious': 'conscious', 'calender': 'calendar', 'neccessary': 'necessary', 'begining': 'beginning',
}
SUFFIXES = ("'s", "s'", "'ll", "'ve", "'re", "'d", "'m", "n't")
# Contractions typed without the apostrophe ("dont", "youre", "im"): the ending and the words it can follow
CONTRACTIONS = {"n't": ('do', 'does', 'did', 'is', 'are', 'was', 'were', 'has', 'have', 'had', 'would', 'should', 'could',
                        'must', 'need', 'might', 'ca', 'wo'),
                "'re": ('you', 'they', 'we', 'who', 'what'),
                "'ve": ('i', 'you', 'we', 'they', 'would', 'should', 'could', 'might', 'must', 'who'),
                "'ll": ('i', 'you', 'he', 'she', 'we', 'they', 'it', 'that', 'who', 'there'),
                "'m": ('i',),
                "'d": ('i', 'you', 'he', 'she', 'we', 'they', 'it', 'that', 'who', 'there'),
                "'s": ('he', 'she', 'that', 'what', 'who', 'where', 'there', 'here', 'how', 'when', 'why', 'everyone',
                       'nobody', 'somebody', 'someone')}
LETTERS = 'abcdefghijklmnopqrstuvwxyz'


def known(word, extra=frozenset()):
    data = _load()
    w = word.replace('’', "'")
    lw = w.lower()
    accepted = data['accepted']
    if w in data['words'] or lw in accepted or lw in extra:
        return True
    for suffix in SUFFIXES:
        if lw.endswith(suffix) and len(lw) > len(suffix) + 1:
            base = lw[:-len(suffix)]
            if base in accepted or base in extra:
                return True
    return False


def _edits1(word):
    splits = [(word[:k], word[k:]) for k in range(len(word) + 1)]
    deletes = [a + b[1:] for a, b in splits if b]
    transposes = [a + b[1] + b[0] + b[2:] for a, b in splits if len(b) > 1]
    replaces = [a + c + b[1:] for a, b in splits if b for c in LETTERS]
    inserts = [a + c + b for a, b in splits for c in LETTERS]
    return set(deletes + transposes + replaces + inserts)


def suggestions_for(word, limit=5):
    """Spelling suggestions: list words one edit away, else two (for words up to 12 letters), most common first;
    a split into two words ("alot" -> "a lot") when both halves are words."""
    data = _load()
    lw = word.lower().replace('’', "'")
    if lw in SPELLING_FIXES:
        return [_match_case(word, SPELLING_FIXES[lw])]
    for ending, bases in CONTRACTIONS.items():
        bare = ending.replace("'", '')
        if lw.endswith(bare) and lw[:-len(bare)] in bases:
            fixed = lw[:-len(bare)] + ending
            return ['I' + fixed[1:] if fixed.startswith("i'") else _match_case(word, fixed)]
    lower, freq = data['lower'], data['freq']
    one = {c for c in _edits1(lw) if c in lower}
    pool = one
    if not one and len(lw) <= 12:
        pool = {c2 for c1 in _edits1(lw) for c2 in _edits1(c1) if c2 in lower}
    ranked = sorted(pool, key=lambda c: (-(freq.get(c, 0) > 0), c[:1] != lw[:1], -freq.get(c, 0), abs(len(c) - len(lw)), c))
    out = [_match_case(word, c) for c in ranked[:limit]]
    if len(out) < limit:
        for k in range(2, len(lw) - 1):
            a, b = lw[:k], lw[k:]
            if a in lower and b in lower and (len(a) > 1 or a in ('a', 'i')) and len(b) > 1 and freq.get(a) and freq.get(b):
                out.append(_match_case(word, f'{a} {b}'))
                break
    return out[:limit]


SPELLING_BUDGET = 200       # different unknown words looked up per check (each lookup tries thousands of edits)


def spelling_issues(text, spans, extra=frozenset(), sentence_starts=frozenset(), names=frozenset(), capped=None):
    """`names`: offsets of words spaCy reads as names (proper nouns, people, places), skipped at a sentence start.
    `capped`: a one-item list set to True when more different unknown words were found than SPELLING_BUDGET."""
    capped = capped if capped is not None else [False]
    data = _load()
    if not data['ok']:
        return []
    issues, budget, seen = [], SPELLING_BUDGET, {}
    for m in WORD.finditer(text):
        word = m.group(0)
        if len(word) < 2 or _inside(spans, m.start(), m.end()):
            continue
        before = text[max(0, m.start() - 1):m.start()]
        after = text[m.end():m.end() + 1]
        if before in ('@', '#', '/', '\\', '_', '-', '.') or after in ('_', '/', '\\', '@') or \
                (after == '.' and text[m.end() + 1:m.end() + 2].isalpha()):
            continue          # handles, paths, file names, hyphenated parts are checked as whole words below
        if any(c.isupper() for c in word[1:]) or (word[0].isupper() and m.start() not in sentence_starts):
            continue          # acronyms, CamelCase, names
        if known(word, extra):
            continue
        if word[0].isupper() and (known(word.lower(), extra) or m.start() in names):
            continue
        if word[0].isupper() and m.start() in sentence_starts and not suggestions_for(word, 1):
            continue
        if word not in seen:
            if len(seen) >= budget:
                capped[0] = True
                continue      # suggestions cost time: at most SPELLING_BUDGET different unknown words a check
            seen[word] = suggestions_for(word)
        options = seen[word]
        if word[0].isupper() and not options:
            continue          # a sentence-initial name we don't know
        issues.append(_issue(m.start(), m.end(), 'spelling', 'spelling', 'Possible spelling mistake.', options))
    return issues

# ==========================================
#   RULES
# ==========================================

A_PREFIXES = ('use', 'usa', 'usu', 'uti', 'uto', 'ubiq', 'unan', 'ukr', 'ukul', 'ura', 'ure', 'uri', 'uro', 'uvu', 'ufo',
              'eu', 'ewe', 'once', 'one-', 'uk')
AN_PREFIXES = ('hour', 'honest', 'honor', 'honour', 'heir')
EITHER = ('herb', 'histor', 'sql', 'hotel', 'habitu', 'hypoth')
LETTER_AN = set('AEFHILMNORSX')


def wants_an(word):
    """True if the word takes "an", False for "a", None when either is used."""
    w = word.strip('"“”‘’\'(')
    if not w:
        return None
    lw = w.lower()
    if lw.startswith(EITHER):
        return None
    if w.isupper() and w.isalpha() and len(w) <= 5:
        reads_as_word = len(w) >= 4 and any(c in 'AEIOU' for c in w[1:3])
        if not reads_as_word:
            return w[0] in LETTER_AN
        if w[0] == 'U':
            return False
    if lw == 'one' or lw.startswith(A_PREFIXES):
        return False
    if lw.startswith('uni'):
        return lw[3:4] in ('m', 'n', 'd')       # "an unimportant", but "a university", "a unique"
    if lw.startswith(AN_PREFIXES):
        return True
    return lw[0] in 'aeiou'


ARTICLE = re.compile(r"\b(a|an|A|An)(\s+)([\"“‘(]?[A-Za-z][\w'’-]*)")


def article_issues(text, spans):
    issues = []
    for m in ARTICLE.finditer(text):
        if _inside(spans, m.start(), m.end()):
            continue
        article, word = m.group(1), m.group(3)
        if article[0] == 'A':
            before = text[:m.start()].rstrip(' "“‘(')
            if before and before[-1] not in '.!?\n:':
                continue          # "Plan A", "Type A" ...
        if text[m.end(1):m.end(1) + 1] == '.' or m.group(2).count('\n'):
            continue
        prev = text[max(0, m.start() - 12):m.start()].lower()
        if re.search(r"(vitamin|plan|type|grade|part|class|section|option|exhibit|appendix|group|model|figure)\s*$", prev):
            continue
        expect = wants_an(word)
        if expect is None:
            continue
        has_an = article.lower() == 'an'
        if expect != has_an:
            fixed = ('an' if expect else 'a')
            issues.append(_issue(m.start(1), m.end(1), 'grammar', 'a_an',
                                 f'Use "{fixed}" before "{word.strip(chr(34))}".' if expect else
                                 f'Use "a" before "{word}": it starts with a consonant sound.',
                                 [_match_case(article, fixed)]))
    return issues


REPEATED = re.compile(r"\b(\w+)([ \t]+)(\1)\b", re.I)
REPEAT_OK = {'had', 'that', 'do', 'bye', 'ha', 'no', 'very', 'so', 'tsk', 'knock', 'chop', 'well'}


def repeated_issues(text, spans):
    issues = []
    for m in REPEATED.finditer(text):
        w = m.group(1).lower()
        if w in REPEAT_OK or w.isdigit() or _inside(spans, m.start(), m.end()):
            continue
        if m.group(1) != m.group(3) and (m.group(1).isupper() or m.group(3).isupper()) and len(w) > 1:
            continue          # "at AT&T"
        if text[m.end(3):m.end(3) + 1] in ('&', '-', '.') and m.group(3).isupper():
            continue
        issues.append(_issue(m.start(2), m.end(3), 'grammar', 'repeated_word', f'"{m.group(1)}" is repeated.', ['']))
    return issues


CONFUSABLES = [
    # (pattern with a group named "w" for the wrong word, suggestion, message, rule)
    (r"\b(?:could|would|should|must|might|may)\s+(?P<w>of)\b(?!\s+course)", 'have',
     'Use "have" after could / would / should ("could have").', 'could_of'),
    (r"\b(?P<w>its)\s+(?:a|an|the|not|been|so|too|just|really|always|never|also|still|about|because|what|how|why|when|"
     r"like|here|there|now|actually|probably|definitely|ok|okay|got|raining|almost|quite|getting|my|your|our|me|you|him|"
     r"them|us|often|usually|generally|typically|sometimes)\b", "it's", '"it\'s" means "it is"; "its" is possessive ("its colour").', 'its_its'),
    (r"\b(?P<w>it['’]s)\s+own\b", 'its', 'Use "its own" (possessive).', 'its_own'),
    (r"\b(?P<w>your)\s+(?:not|gonna|able|sure|probably|definitely|already|so|too|really|the|a|an|always|never)\b",
     "you're", '"you\'re" means "you are".', 'your_youre'),
    (r"\b(?P<w>you['’]re)\s+own\b", 'your', 'Use "your own" (possessive).', 'youre_own'),
    (r"\b(?P<w>their)\s+(?:is|are|was|were|will be|has been|have been|had been)\b", 'there',
     'Use "there" ("there is", "there are").', 'their_there'),
    (r"\b(?P<w>there|they['’]re)\s+own\b", 'their', 'Use "their own" (possessive).', 'their_own'),
    (r"\b(?:more|less|better|worse|rather|greater|smaller|larger|bigger|fewer|higher|lower|faster|slower|older|younger|"
     r"other|longer|shorter|easier|harder|cheaper|stronger|weaker|earlier|later than|further)\s+(?P<w>then)\b", 'than',
     'Use "than" in comparisons.', 'then_than'),
    (r"\b(?:to|will|would|could|might|can|cannot|can['’]t|don['’]t|didn['’]t|never|may|must|should)\s+(?P<w>loose)\b",
     'lose', '"lose" is the verb (to lose a game); "loose" means not tight.', 'loose_lose'),
    (r"\b(?:an|the)\s+(?P<w>affect)\s+(?:of|on)\b", 'effect', '"effect" is the noun; "affect" is usually the verb.',
     'affect_effect'),
    (r"\b(?P<w>should|could|would)['’]ve\s+(?P<x>went)\b", None, None, None),
]
CONFUSABLES = [(re.compile(p, re.I), s, msg, rule) for p, s, msg, rule in CONFUSABLES if rule]


def confusable_issues(text, spans):
    issues = []
    for regex, suggestion, message, rule in CONFUSABLES:
        for m in regex.finditer(text):
            if _inside(spans, m.start('w'), m.end('w')):
                continue
            issues.append(_issue(m.start('w'), m.end('w'), 'grammar', rule, message,
                                 [_match_case(m.group('w'), suggestion)]))
    return issues


I_PRONOUN = re.compile(r"(?<![\w.'’(\[-])i(?=(?:['’](?:m|ve|ll|d))?(?![\w'’)\]-])(?!\.\w))")
LOWER_START_OK = re.compile(r"^(?:iPhone|iPad|iOS|iCloud|iMac|eBay|eBook|macOS|npm|e\.g\.|i\.e\.|etc\.|vs\.|http|www\.)")


def capital_issues(text, spans, sentences):
    issues = []
    for m in I_PRONOUN.finditer(text):
        if not _inside(spans, m.start(), m.end()):
            issues.append(_issue(m.start(), m.end(), 'capitalization', 'lowercase_i', 'Write "I" as a capital.', ['I']))
    starts = []
    for start, end in sentences:
        chunk = text[start:end]
        starts.append((start + re.match(r'[\s"“‘(\[]*', chunk).end(), end))
    # spaCy often keeps "... there. this is ..." as one sentence: a lower-case word after . ! ? and a space starts one
    # too, unless the full stop ends an abbreviation, an initial or an ellipsis
    seen = {p for p, _e in starts}
    for m in re.finditer(r'(?<![.!?])([.!?])["”’)\]]*[ \t]+["“‘(]?(?=[a-z])', text):
        pos = m.end()
        before = re.search(r'([\w.]+)$', text[:m.start(1)])
        if pos in seen or (m.group(1) == '.' and before and (before.group(1).lower().rstrip('.') in ABBREVIATIONS
                                                             or len(before.group(1)) == 1)):
            continue
        starts.append((pos, len(text)))
        seen.add(pos)
    for pos, end in sorted(starts):
        if pos >= end or not text[pos].isalpha() or not text[pos].islower():
            continue
        line_start = text.rfind('\n', 0, pos) + 1
        line_prefix = text[line_start:pos]
        if re.match(r'\s*(?:[-*•–]|\d+[.)]|[a-z][.)])\s', text[line_start:pos + 1]) or re.match(r'\s*(?:[-*•–]|\d+[.)])', line_prefix):
            continue          # list items often start in lower case
        prev = text[:pos].rstrip(' "“‘(\t')
        if prev and prev[-1] not in '.!?\n':
            continue          # follows a colon, semicolon or comma: spaCy split a sentence it shouldn't have
        if prev and prev[-1] == '\n' and not text[pos:].split('\n', 1)[0].rstrip().endswith(('.', '!', '?')):
            continue          # a line that isn't a sentence (a heading, an item)
        if LOWER_START_OK.match(text[pos:]) or _inside(spans, pos, pos + 1):
            continue
        word = WORD.match(text, pos)
        if word is None:
            continue
        issues.append(_issue(pos, word.end(), 'capitalization', 'sentence_start', 'Start a sentence with a capital letter.',
                             [word.group(0)[0].upper() + word.group(0)[1:]]))
    return issues


WEB_ENDINGS = {'com', 'org', 'net', 'io', 'in', 'co', 'edu', 'gov', 'uk', 'py', 'js', 'html', 'css', 'txt', 'pdf', 'doc',
               'docx', 'csv', 'json', 'png', 'jpg', 'exe', 'zip', 'app', 'dev', 'ai'}


def punctuation_issues(text, spans):
    issues = []
    for m in re.finditer(r"(?<=[A-Za-z0-9\"”’)])([ \t]+)([,;:!?]|\.(?!\.))(?=[\s\"”’)]|$)", text):
        if _inside(spans, m.start(), m.end()):
            continue
        issues.append(_issue(m.start(1), m.end(1), 'punctuation', 'space_before', f'No space before "{m.group(2)}".', ['']))
    for m in re.finditer(r"(?<=[A-Za-z])( +)([,;:.])(?=([A-Z]?[a-z]{2,})\b)", text):
        if _inside(spans, m.start(), m.end() + 2) or not known(m.group(3).lower()) or \
                (m.group(2) == '.' and m.group(3).lower() in WEB_ENDINGS):
            continue          # (".NET", " .com" and file names aren't sentence breaks)
        issues.append(_issue(m.start(1), m.end(2), 'punctuation', 'space_before', f'Put the space after "{m.group(2)}", not before.',
                             [m.group(2) + ' ']))
    for m in re.finditer(r"(?<=[A-Za-z])([,;])(?=([a-z]{3,})\b)", text):
        if _inside(spans, m.start() - 2, m.end() + 2) or not known(m.group(2)):
            continue
        left = re.search(r'[A-Za-z]+$', text[:m.start()]).group(0)
        if len(left) == 1 and text[max(0, m.start() - 2):m.start() - 1] in ('(', ',', '['):
            continue          # "(x,y)"
        issues.append(_issue(m.start(1), m.end(1), 'punctuation', 'space_after', f'Add a space after "{m.group(1)}".',
                             [m.group(1) + ' ']))
    for m in re.finditer(r"(?<=[a-z]{2})([.!?])(?=[A-Z][a-z]{1,})", text):
        if _inside(spans, m.start() - 3, m.end() + 3):
            continue
        issues.append(_issue(m.start(1), m.end(1), 'punctuation', 'space_after', f'Add a space after "{m.group(1)}".',
                             [m.group(1) + ' ']))
    for m in re.finditer(r",{2,}|;{2,}|:{2,}|(?<!\.)\.\.(?!\.)", text):
        if _inside(spans, m.start(), m.end()):
            continue
        issues.append(_issue(m.start(), m.end(), 'punctuation', 'doubled', 'Doubled punctuation.', [m.group(0)[0]]))
    for m in re.finditer(r"(?<=[a-z,])( {2,})(?=[a-z])", text):
        issues.append(_issue(m.start(1), m.end(1), 'punctuation', 'extra_space', 'Extra space.', [' ']))
    # brackets and quotes, paragraph by paragraph
    offset = 0
    for para in re.split(r'(\n\s*\n)', text):
        if para.strip() and not para.startswith('\n'):
            issues += _bracket_issues(para, offset, spans)
        offset += len(para)
    return issues


def _bracket_issues(para, offset, spans):
    issues, stack = [], []
    if any(c in para for c in '\\^_{}') or 'displaystyle' in para:
        return issues         # formulas and code
    pairs = {')': '(', ']': '[', '}': '{'}
    for k, c in enumerate(para):
        if _inside(spans, offset + k, offset + k + 1):
            continue
        if c in '([{':
            stack.append((c, k))
        elif c in pairs:
            prev = para[max(0, k - 2):k]
            if not stack and (re.match(r'(?:^|\s)[0-9a-zA-Z]$', prev) or re.search(r'(?:^|\s)\d{1,2}$', para[:k]) or prev.endswith(':')):
                continue      # "1)", "a)", ":)"
            if stack and (stack[-1][0] == pairs[c] or (c in ')]' and stack[-1][0] in '([')):
                stack.pop()   # also an interval, "[0, 1)"
            else:
                issues.append(_issue(offset + k, offset + k + 1, 'punctuation', 'unmatched_bracket',
                                     f'"{c}" has no matching "{pairs[c]}".', ['']))
    for c, k in stack:
        issues.append(_issue(offset + k, offset + k + 1, 'punctuation', 'unmatched_bracket', f'"{c}" is never closed.', []))
    quotes = [k for k, c in enumerate(para) if c == '"' and not (k and (para[k - 1].isdigit() or para[k - 1] == '\\'))]
    if len(quotes) % 2:
        k = quotes[-1]
        issues.append(_issue(offset + k, offset + k + 1, 'punctuation', 'unmatched_quote', 'A quotation mark is not closed.', []))
    if para.count('“') != para.count('”'):
        k = para.rfind('“') if para.count('“') > para.count('”') else para.rfind('”')
        issues.append(_issue(offset + k, offset + k + 1, 'punctuation', 'unmatched_quote', 'Quotation marks don\'t pair up.', []))
    return issues


# US / UK spelling pairs (the -ize/-ise family is found from the word list)
US_UK = {
    'color': 'colour', 'favorite': 'favourite', 'behavior': 'behaviour', 'honor': 'honour', 'labor': 'labour',
    'neighbor': 'neighbour', 'humor': 'humour', 'flavor': 'flavour', 'harbor': 'harbour', 'rumor': 'rumour',
    'center': 'centre', 'theater': 'theatre', 'fiber': 'fibre', 'liter': 'litre', 'defense': 'defence',
    'offense': 'offence', 'traveled': 'travelled', 'traveling': 'travelling', 'traveler': 'traveller',
    'canceled': 'cancelled', 'canceling': 'cancelling', 'modeling': 'modelling', 'modeled': 'modelled',
    'labeled': 'labelled', 'labeling': 'labelling', 'catalog': 'catalogue', 'gray': 'grey', 'aging': 'ageing',
    'fulfill': 'fulfil', 'enroll': 'enrol', 'skeptical': 'sceptical', 'aluminum': 'aluminium', 'mold': 'mould',
    'analyze': 'analyse', 'analyzed': 'analysed', 'analyzing': 'analysing', 'paralyze': 'paralyse',
    'jewelry': 'jewellery', 'pajamas': 'pyjamas', 'maneuver': 'manoeuvre', 'estrogen': 'oestrogen', 'tumor': 'tumour',
    'vapor': 'vapour', 'endeavor': 'endeavour', 'savior': 'saviour', 'cozy': 'cosy', 'plow': 'plough',
}
_us_uk = {}


def us_uk_pairs():
    if not _us_uk:
        lower = _load()['lower']
        pairs = {}
        for us, uk in US_UK.items():
            pairs[us] = uk
            for suffix in ('s',):
                if us + suffix in lower and uk + suffix in lower:
                    pairs[us + suffix] = uk + suffix
        for w in lower:
            m = re.fullmatch(r"([a-z]{3,})iz(e|es|ed|ing|ation|ations|er|ers)", w)
            if m and not m.group(1).endswith(('s', 'pr', 'cap', 'se', 'si')) and m.group(1) not in ('s', 'gran', 'pr'):
                uk = f'{m.group(1)}is{m.group(2)}'
                if uk in lower:
                    pairs[w] = uk
        _us_uk.update(pairs=pairs, reverse={uk: us for us, uk in pairs.items()})
    return _us_uk


def consistency_issues(text, spans):
    pairs = us_uk_pairs()
    if not pairs.get('pairs'):
        return []
    found = []
    for m in WORD.finditer(text):
        lw = m.group(0).lower()
        if lw in pairs['pairs']:
            found.append((m, 'us', pairs['pairs'][lw]))
        elif lw in pairs['reverse']:
            found.append((m, 'uk', pairs['reverse'][lw]))
    kinds = Counter(k for _, k, _ in found)
    if len(kinds) < 2:
        return []
    main = 'us' if kinds['us'] > kinds['uk'] else 'uk' if kinds['uk'] > kinds['us'] else found[0][1]
    example = next(m.group(0) for m, k, _ in found if k == main)
    label = 'US' if main == 'us' else 'UK'
    return [_issue(m.start(), m.end(), 'consistency', 'us_uk',
                   f'Mixed spelling: elsewhere you use {label} spelling ("{example}").', [_match_case(m.group(0), other)])
            for m, k, other in found if k != main and not _inside(spans, m.start(), m.end())]


WORDY = {
    'in order to': 'to', 'due to the fact that': 'because', 'at this point in time': 'now', 'in the event that': 'if',
    'a large number of': 'many', 'has the ability to': 'can', 'have the ability to': 'can', 'for the purpose of': 'for',
    'in spite of the fact that': 'although', 'with regard to': 'about', 'in close proximity to': 'near',
    'prior to': 'before', 'in the near future': 'soon', 'on a daily basis': 'daily', 'a majority of': 'most',
    'each and every': 'every', 'first and foremost': 'first', 'end result': 'result', 'past history': 'history',
    'completely eliminate': 'eliminate', 'absolutely essential': 'essential', 'it is important to note that': '',
    'at the present time': 'now', 'in today\'s world': 'today', 'is able to': 'can', 'are able to': 'can',
}
WORDY_RE = re.compile(r"\b(" + '|'.join(re.escape(k) for k in sorted(WORDY, key=len, reverse=True)) + r")\b", re.I)


def style_issues(text, spans, doc):
    issues = []
    for m in WORDY_RE.finditer(text):
        if not _inside(spans, m.start(), m.end()):
            issues.append(_issue(m.start(), m.end(), 'style', 'wordy', 'Wordy: a shorter phrase says the same.',
                                 [_match_case(m.group(0), WORDY[m.group(0).lower()])]))
    for start, end in sentence_spans(text, doc):
        n = len(WORD.findall(text[start:end]))
        if n > 40:
            issues.append(_issue(start, end, 'style', 'long_sentence', f'Long sentence ({n} words): consider splitting it.'))
    if doc is not None:
        for token in doc:
            if token.dep_ == 'auxpass' and token.head.tag_ == 'VBN':
                a, b = sorted((token.idx, token.head.idx))
                end = max(token.idx + len(token.text), token.head.idx + len(token.head.text))
                issues.append(_issue(a, end, 'style', 'passive', 'Passive voice: an active verb is often clearer.'))
    return issues


def comparative_issues(doc, spans):
    """"taller then me" -> "than": "then" straight after a comparative (spaCy's JJR / RBR)."""
    if doc is None:
        return []
    issues = []
    for t in doc:
        if t.lower_ == 'then' and t.i and doc[t.i - 1].tag_ in ('JJR', 'RBR') and doc[t.i - 1].lower_ not in ('later', 'earlier', 'further', 'longer', 'more', 'less', 'better', 'rather') \
                and not _inside(spans, t.idx, t.idx + 4) and t.i + 1 < len(doc) and doc[t.i + 1].pos_ in ('PRON', 'PROPN', 'DET', 'NOUN', 'NUM', 'ADJ'):
            issues.append(_issue(t.idx, t.idx + 4, 'grammar', 'then_than', 'Use "than" in comparisons.', [_match_case(t.text, 'than')]))
    return issues


THIRD = {'he', 'she', 'it', 'this', 'that'}
NOT_THIRD = {'i', 'you', 'we', 'they', 'these', 'those'}
DETERMINERS = {'the', 'a', 'an', 'this', 'that', 'these', 'those', 'each', 'every', 'my', 'your', 'his', 'her', 'its',
               'our', 'their', 'some', 'many', 'most', 'several', 'no'}
AUX_FIX_3SG = {'do': 'does', 'have': 'has', 'are': 'is', "don't": "doesn't", "haven't": "hasn't", "aren't": "isn't",
               'don’t': 'doesn’t', 'haven’t': 'hasn’t', 'aren’t': 'isn’t'}
AUX_FIX_PLURAL = {'does': 'do', 'has': 'have', 'is': 'are', "doesn't": "don't", "hasn't": "haven't", "isn't": "aren't",
                  'doesn’t': 'don’t', 'hasn’t': 'haven’t', 'isn’t': 'aren’t', 'was': 'were', "wasn't": "weren't"}
COLLECTIVE = {'police', 'people', 'staff', 'team', 'family', 'government', 'data', 'media', 'crew', 'cattle', 'audience',
              'committee', 'class', 'group', 'majority', 'number', 'couple', 'pair', 'rest', 'remainder', 'percent', 'lot',
              'kind', 'sort', 'type', 'series', 'species', 'news', 'jury', 'public', 'company', 'band', 'board', 'army',
              'council', 'crowd', 'faculty', 'personnel', 'clergy', 'youth', 'none', 'half', 'bulk', 'variety', 'range'}


def agreement_issues(text, doc, spans):
    if doc is None:
        return []
    try:
        from lemminflect import getInflection
    except ImportError:
        return []
    issues = []
    for subj in doc:
        if subj.dep_ not in ('nsubj', 'nsubjpass') or subj.head.pos_ not in ('VERB', 'AUX'):
            continue
        if any(c.dep_ == 'conj' for c in subj.children) or subj.head.tag_ == 'MD':
            continue
        if any(t.lower_ in ('and', 'or', 'nor', '&') for t in doc[subj.left_edge.i:subj.right_edge.i + 1]):
            continue
        noun = subj.tag_ in ('NN', 'NNS')
        if noun and not any(c.dep_ in ('det', 'poss') and c.lower_ in DETERMINERS for c in subj.children):
            continue          # "bot accounts", "socrates": without a determiner the parse is a guess
        if subj.lower_ in ('this', 'that', 'these', 'those') and subj.tag_ != 'DT':
            continue
        verb = subj.head
        auxes = [c for c in verb.children if c.dep_ in ('aux', 'auxpass') and c.i < verb.i and c.i > subj.i]
        finite = auxes[0] if auxes else verb
        if finite.i < subj.i or finite.i - subj.i > 4 or finite.tag_ == 'MD' or finite.lower_ in ('to', "'s", '’s'):
            continue
        if any(t.text in ',;:—–()' for t in doc[subj.i + 1:finite.i]):
            continue
        s = subj.lower_
        word = finite.text
        lw = word.lower()
        wanted = None
        if s in THIRD or (subj.tag_ == 'NN' and subj.lower_ not in COLLECTIVE and not any(c.dep_ in ('det',) and c.lower_ in ('both', 'all', 'many', 'few', 'several') for c in subj.children)):
            if lw in AUX_FIX_3SG:
                wanted = AUX_FIX_3SG[lw]
            elif not auxes and finite.tag_ == 'VBP' and s in THIRD:
                wanted = getInflection(finite.lemma_, tag='VBZ')
                wanted = wanted[0] if wanted else None
            if lw == 'were':
                before = ' '.join(t.lower_ for t in doc[max(0, subj.i - 3):subj.i])
                wanted = None if re.search(r'\b(if|wish|though|whether|suppose)\b', before) else 'was'
            if lw == 'are' and s in THIRD:
                wanted = 'is'
            if lw == "weren't" and not re.search(r'\b(if|wish)\b', ' '.join(t.lower_ for t in doc[max(0, subj.i - 3):subj.i])):
                wanted = "wasn't"
        elif s in NOT_THIRD or (subj.tag_ == 'NNS' and subj.lower_ not in COLLECTIVE):
            if s == 'i' and lw in ('is', 'are'):
                wanted = 'am'
            elif s == 'i' and lw == 'was':
                wanted = None
            elif lw in AUX_FIX_PLURAL and not (s == 'i' and lw in ('was', "wasn't")):
                wanted = AUX_FIX_PLURAL[lw]
                if s == 'i' and lw in ('is',):
                    wanted = 'am'
            elif not auxes and finite.tag_ == 'VBZ' and lw not in ('is', 'has', 'does', 'was'):
                wanted = finite.lemma_ if finite.lemma_ != lw else None
        if wanted and wanted.lower() != lw and not _inside(spans, finite.idx, finite.idx + len(word)):
            issues.append(_issue(finite.idx, finite.idx + len(word), 'grammar', 'agreement',
                                 f'The verb doesn\'t agree with "{subj.text}".', [_match_case(word, wanted)]))
    return issues

# ==========================================
#   THE CORRECTION MODEL
# ==========================================

TOKEN = re.compile(r"\w+(?:['’]\w+)*|[^\w\s]")
PRONOUN_CASE = [{'me', 'i'}, {'him', 'he'}, {'her', 'she'}, {'us', 'we'}, {'them', 'they'}, {'whom', 'who'}]


def _tokens(s):
    return [(m.group(0), m.start(), m.end()) for m in TOKEN.finditer(s)]


def _join(tokens):
    out = ''
    for t in tokens:
        if out and (t[0].isalnum() or t[0] in '("“‘[') and not out.endswith(('(', '“', '‘', '[', '"')):
            out += ' '
        out += t
    return out


def _lemma(word):
    try:
        from lemminflect import getAllLemmas
    except ImportError:
        return {word.lower()}
    found = {word.lower()}
    for lemmas in getAllLemmas(word.lower()).values():
        found.update(lemmas)
    return found


def model_edits(sentence, corrected, offset, extra=frozenset(), first_word_ok=True):
    """The model's small, safe edits of one sentence, as issues (offsets into the whole text)."""
    a, b = _tokens(sentence), _tokens(corrected)
    words_a, words_b = [t[0] for t in a], [t[0] for t in b]
    ops = [op for op in difflib.SequenceMatcher(a=words_a, b=words_b, autojunk=False).get_opcodes() if op[0] != 'equal']
    if not ops or len(ops) > 3:
        return []      # unchanged, or rewritten too much to trust
    issues = []
    for tag, i1, i2, j1, j2 in ops:
        old, new = words_a[i1:i2], words_b[j1:j2]
        if len(old) > 3 or len(new) > 3:
            return []
        if any(any(c.isdigit() for c in w) for w in old + new):
            continue
        if any(w[:1].isupper() and (k + i1 > 0) for k, w in enumerate(old)):
            continue                           # a name
        if any('⁇' in w for w in new):
            continue                           # a character the model can't write
        if tag != 'replace' or len(old) != 1 or len(new) != 1 or not old[0].isalpha() or not new[0].isalpha():
            continue                           # insertions, deletions, punctuation: mostly style, often wrong
        if {old[0].lower(), new[0].lower()} == {'a', 'an'}:
            pass                               # a/an: the rules check it too
        elif {old[0].lower(), new[0].lower()} in PRONOUN_CASE:
            pass                               # "my brother and me went" -> "I"
        elif old[0].lower() in FUNCTION_WORDS and new[0].lower() in FUNCTION_WORDS:
            if not (_lemma(old[0]) & _lemma(new[0])):
                continue                       # of -> in, the -> a: changes what is said
        content_old = [w for w in old if w.isalpha() and w.lower() not in FUNCTION_WORDS]
        content_new = [w for w in new if w.isalpha() and w.lower() not in FUNCTION_WORDS]
        if tag == 'replace' and (content_old or content_new):
            if len(content_old) != len(content_new):
                continue
            ok = True
            for o, n in zip(content_old, content_new):
                same_word = _lemma(o) & _lemma(n)
                spelling_fix = not known(o, extra) and known(n, extra)
                if not (same_word or spelling_fix or o.lower() == n.lower()):
                    ok = False
            if not ok:
                continue
        elif tag == 'delete' and content_old and not (len(old) == 1 and i1 > 0 and words_a[i1 - 1].lower() == old[0].lower()):
            continue
        elif tag == 'insert' and content_new:
            continue
        if tag == 'insert':
            if i1 == 0:
                continue
            anchor = a[i1 - 1]
            start, end = offset + anchor[1], offset + anchor[2]
            replacement = _join([anchor[0]] + new)
        else:
            start, end = offset + a[i1][1], offset + a[i2 - 1][2]
            replacement = _join(new)
        if all(not w.isalnum() for w in old + new):
            category = 'punctuation'
        elif tag == 'replace' and len(old) == 1 and len(new) == 1 and not known(old[0], extra):
            category = 'spelling'
        else:
            category = 'grammar'
        issues.append(_issue(start, end, category, 'model', 'Suggested correction.', [replacement]))
    return issues

# ==========================================
#   CHECK
# ==========================================

def _parse(text):
    if humanizer.NLP is None or len(text) > 200_000:
        return None
    with humanizer._NLP_LOCK:
        return humanizer.NLP(text)


def check(text, extra_words=(), style=False, correct=None, progress=None):
    """Check a text. `extra_words`: the account's own dictionary. `correct`: a function that returns each sentence
    of a list corrected (the model's), or None to leave the model out. Returns {'issues', 'counts', 'words',
    'model_used'}."""
    extra = frozenset(w.lower() for w in extra_words)
    spans = protected_spans(text)
    doc = _parse(text)
    sentences = sentence_spans(text, doc)
    starts = set()
    for s, _e in sentences:
        lead = re.match(r'[\s"“‘(\[]*', text[s:]).end()
        starts.add(s + lead)
    issues = []
    names = frozenset(t.idx for t in doc if t.pos_ == 'PROPN' or t.ent_type_) if doc is not None else frozenset()
    capped = [False]
    issues += spelling_issues(text, spans, extra, frozenset(starts), names, capped)
    issues += comparative_issues(doc, spans)
    issues += article_issues(text, spans)
    issues += repeated_issues(text, spans)
    issues += confusable_issues(text, spans)
    issues += agreement_issues(text, doc, spans)
    issues += capital_issues(text, spans, sentences)
    issues += punctuation_issues(text, spans)
    issues += consistency_issues(text, spans)
    if style:
        issues += style_issues(text, spans, doc)
    if progress:
        progress(0.3)

    model_used = False
    if correct is not None:
        todo = [(s, e) for s, e in sentences if 3 <= len(WORD.findall(text[s:e])) <= 60 and not _inside(spans, s, e)]
        batch = 16
        for k in range(0, len(todo), batch):
            part = todo[k:k + batch]
            fixed = correct([' '.join(text[s:e].split()) for s, e in part])
            for (s, e), out in zip(part, fixed):
                original = text[s:e]
                if ' '.join(original.split()) != original:
                    continue          # line breaks inside: offsets wouldn't line up
                issues += model_edits(original, out, s, extra)
            if progress:
                progress(0.3 + 0.7 * min(1.0, (k + batch) / max(1, len(todo))))
        model_used = True

    # One issue per stretch of text: rules first, then spelling, then the model; the model's word for a spelling
    # mistake goes first among its suggestions
    rank = {'spelling': 1, 'model': 2}
    issues.sort(key=lambda i: (i['start'], rank.get(i['rule'], 0), -(i['end'] - i['start'])))
    kept = []
    for issue in issues:
        clash = next((k for k in kept if issue['start'] < k['end'] and k['start'] < issue['end']), None)
        if clash is None:
            kept.append(issue)
        elif issue['rule'] == 'model' and clash['rule'] == 'spelling' and issue['suggestions']:
            first = issue['suggestions'][0]
            if (clash['start'], clash['end']) == (issue['start'], issue['end']) and first in clash['suggestions'] or known(first, extra):
                clash['suggestions'] = [first] + [s for s in clash['suggestions'] if s != first]
    kept.sort(key=lambda i: i['start'])
    counts = Counter(i['category'] for i in kept)
    return {'issues': kept, 'counts': {c: counts.get(c, 0) for c in CATEGORIES if counts.get(c)},
            'words': len(WORD.findall(text)), 'model_used': model_used, 'spelling_capped': capped[0]}


def apply_all(text, issues):
    """The text with every issue's first suggestion applied (the page's "Accept all")."""
    out, at = [], 0
    for issue in sorted(issues, key=lambda i: i['start']):
        if issue['start'] < at or not issue['suggestions']:
            continue
        out.append(text[at:issue['start']])
        out.append(issue['suggestions'][0])
        at = issue['end']
    out.append(text[at:])
    return ''.join(out)
