"""
Usage rules for the grammar checker (round 20): verb forms, tense with time words, agreement with words like
"everyone" and "people", word choice (affect/effect, fewer/less, good/well), extra or missing prepositions and
articles, double comparatives and negatives, pronoun case, and capitals for days, months, places and languages.

Every issue explains what is wrong in plain words and, where one is clear, offers the fix. The rules lean towards
missing a mistake rather than flagging correct writing: each one checks the parse (spaCy) and the word's possible
readings (lemminflect) before it says anything. grammar.check runs them after its own rules.
"""
import datetime
import re

import grammar as g

# ==========================================
#   HELPERS
# ==========================================


def _issue(start, end, rule, message, suggestions=(), category='grammar'):
    return g._issue(start, end, category, rule, message, suggestions)


def _inflect(lemma, tag):
    try:
        from lemminflect import getInflection
    except ImportError:
        return None
    forms = getInflection(lemma, tag=tag)
    return forms[0] if forms else None


def _readings(word):
    try:
        from lemminflect import getAllLemmas
    except ImportError:
        return {}
    return getAllLemmas(word.lower())


def _verb_only(word):
    """Every reading of the word is a verb form ("went"), so it can't be a noun or adjective ("finished", "cooked")."""
    found = _readings(word)
    return bool(found.get('VERB') or found.get('AUX')) and not (found.get('NOUN') or found.get('ADJ') or found.get('ADV'))


def _past_not_participle(word):
    """(lemma, past participle) when the word is a simple past whose participle differs ("went" -> go, gone)."""
    try:
        from lemminflect import getInflection
    except ImportError:
        return None
    lw = word.lower()
    for lemma in _readings(lw).get('VERB', ()):
        past = [p.lower() for p in getInflection(lemma, tag='VBD')]
        part = [p.lower() for p in getInflection(lemma, tag='VBN')]
        if lw in past and part and lw not in part:
            return lemma, part[0]
    return None


def _base_of(word):
    """The base form when the word is a past, -s or participle form of a verb (and not also its base form)."""
    try:
        from lemminflect import getInflection
    except ImportError:
        return None
    lw = word.lower()
    for lemma in _readings(lw).get('VERB', ()) + _readings(lw).get('AUX', ()):
        if lemma == lw:
            return None
        forms = {f.lower() for tag in ('VBD', 'VBZ', 'VBN') for f in getInflection(lemma, tag=tag)}
        if lw in forms:
            return lemma
    return None


def _case(original, suggestion):
    return g._match_case(original, suggestion)


def _with_space_before(text, start, end):
    """A span to delete, with the space before it, so removing it leaves one space."""
    while start > 0 and text[start - 1] in ' \t':
        start -= 1
    return start, end


def _tokens_at(doc):
    return {t.idx: t for t in doc} if doc is not None else {}


def _ok(spans, start, end):
    return not g._inside(spans, start, end)


QUOTES = "'’"
SUBJECT_FORM = {'me': 'I', 'him': 'he', 'her': 'she', 'us': 'we', 'them': 'they'}
BE_FOR = {'i': 'am', 'he': 'is', 'she': 'is', 'it': 'is', 'this': 'is', 'that': 'is', 'we': 'are', 'you': 'are',
          'they': 'are', 'these': 'are', 'those': 'are'}

# ==========================================
#   VERB FORMS
# ==========================================

HAVE_PARTICIPLE = re.compile(
    r"\b(?P<aux>have|has|had|['’]ve|haven['’]t|hasn['’]t|hadn['’]t)\s+"
    r"(?:(?:not|never|already|just|ever|also|always|recently|finally|all|both|only|probably|really)\s+)?(?P<w>[A-Za-z]+)\b", re.I)


def participle_issues(text, doc, spans):
    """"have went" -> "have gone": after have/has/had, the past participle."""
    issues = []
    at = _tokens_at(doc)
    for m in HAVE_PARTICIPLE.finditer(text):
        word = m.group('w')
        token = at.get(m.start('w'))
        if token is not None and (token.tag_.startswith('NN') or token.tag_ in ('JJ', 'IN', 'DT')):
            continue
        found = None if word.lower() in ('got', 'forgot') else _past_not_participle(word)
        if not found or not _ok(spans, m.start('w'), m.end('w')):
            continue
        lemma, part = found
        sugs = [_case(word, part)] + (['been'] if lemma == 'go' else [])
        issues.append(_issue(m.start('w'), m.end('w'), 'participle',
                             f'After "{m.group("aux")}", use the past participle "{part}", not "{word}".', sugs))
    return issues


SUBJECT_PRONOUNS = {'i', 'you', 'he', 'she', 'it', 'we', 'they'}


def bare_participle_issues(text, doc, spans):
    """"I seen him" -> "saw": a past participle straight after its subject, with no "have" or "be"."""
    if doc is None:
        return []
    issues = []
    for t in doc:
        if t.tag_ not in ('VBN', 'VBD') or t.i == 0 or any(c.dep_ in ('aux', 'auxpass') for c in t.children):
            continue
        subj = doc[t.i - 1]
        if subj.lower_ not in SUBJECT_PRONOUNS or subj.dep_ not in ('nsubj', 'nsubjpass') or subj.head.i != t.i:
            continue
        lemma = t.lemma_.lower()
        past, part = _forms_of(lemma, 'VBD'), _forms_of(lemma, 'VBN')
        if not past or t.lower_ in past or t.lower_ not in part or not _ok(spans, t.idx, t.idx + len(t.text)):
            continue
        issues.append(_issue(t.idx, t.idx + len(t.text), 'bare_participle',
                             f'"{t.text}" needs "have" before it ("have {t.text}"); on its own, use the past tense '
                             f'"{past[0]}".', [_case(t.text, past[0]), f'have {t.text}' if subj.lower_ not in
                                                ('he', 'she', 'it') else f'has {t.text}']))
    return issues


def _forms_of(lemma, tag):
    try:
        from lemminflect import getInflection
    except ImportError:
        return []
    return [f.lower() for f in getInflection(lemma, tag=tag)]


AUX_BASE = re.compile(
    r"\b(?P<aux>(?i:do|does|did|don['’]t|doesn['’]t|didn['’]t|can|could|will|would|shall|should|may|might|must|"
    r"can['’]t|cannot|couldn['’]t|won['’]t|wouldn['’]t|shouldn['’]t|mustn['’]t))\s+(?:not\s+)?"
    r"(?:(?P<subj>(?i:I|you|he|she|it|we|they))\s+)?"
    r"(?:(?:not|never|also|just|really|always|even|still|ever|only|actually|probably|definitely|certainly)\s+)?"
    r"(?P<w>[A-Za-z]+)\b")
TO_BASE = re.compile(r"\b(?P<lead>want|wants|wanted|need|needs|needed|going|gonna|try|tries|tried|like|likes|liked|"
                     r"decide|decided|plan|plans|planned|hope|hoped|have|has|had|able|forgot|forget|love|would like)\s+"
                     r"(?P<aux>to)\s+(?P<w>[A-Za-z]+)\b", re.I)
NOT_DO_AUX = re.compile(r"(?:\b(?:a|an|the|this|that|my|your|his|her|its|our|their|last|free|good)\s+)$", re.I)


def base_form_issues(text, doc, spans):
    """"didn't went", "can sings", "does he likes", "want to went": the base form after do / a modal / to."""
    issues = []
    at = _tokens_at(doc)
    for m in AUX_BASE.finditer(text):
        aux, word = m.group('aux'), m.group('w')
        if NOT_DO_AUX.search(text[max(0, m.start() - 20):m.start()]):
            continue          # "the will", "a can of"
        token, aux_token = at.get(m.start('w')), at.get(m.start('aux'))
        if token is None or aux_token is None or not (token.tag_ in ('VBD', 'VBZ', 'VBN') or
                                                      (token.tag_ == 'VB' and _verb_only(word))):
            continue
        if aux_token.dep_ not in ('aux', 'auxpass') and aux_token.tag_ != 'MD':
            continue          # "What I did was wrong": "did" is the main verb there
        if word.lower() in ('used', 'been', 'got'):
            continue          # "didn't used to" is common; "can been" is caught elsewhere
        base = _base_of(word)
        if not base or not _ok(spans, m.start('w'), m.end('w')):
            continue
        issues.append(_issue(m.start('w'), m.end('w'), 'base_form',
                             f'After "{aux}", use the base form "{base}", not "{word}".', [_case(word, base)]))
    for m in TO_BASE.finditer(text):
        word = m.group('w')
        if not _verb_only(word):
            continue
        base = _base_of(word)
        token = at.get(m.start('w'))
        if not base or (token is not None and token.pos_ not in ('VERB', 'AUX')) or not _ok(spans, m.start('w'), m.end('w')):
            continue
        issues.append(_issue(m.start('w'), m.end('w'), 'base_form',
                             f'After "to", use the base form "{base}", not "{word}".', [_case(word, base)]))
    return issues


MODAL_TO = re.compile(r"\b(?P<m>can|could|may|might|must|shall|should|will|would)\s+(?P<w>to)\s+(?=[a-z]+\b)", re.I)
CAN_ABLE = re.compile(r"\b(?P<w>can\s+(?:be\s+)?able\s+to)\b", re.I)


def modal_issues(text, doc, spans):
    issues = []
    at = _tokens_at(doc)
    for m in MODAL_TO.finditer(text):
        modal = at.get(m.start('m'))
        if modal is None or modal.tag_ != 'MD' or NOT_DO_AUX.search(text[max(0, m.start() - 20):m.start()]) or \
                not _ok(spans, m.start('w'), m.end('w')):
            continue          # "the will to live", "political will to change", "from May to June"
        a, b = _with_space_before(text, m.start('w'), m.end('w'))
        issues.append(_issue(a, b, 'modal_to', f'No "to" after "{m.group("m")}": "{m.group("m")} finish", not '
                                                f'"{m.group("m")} to finish".', ['']))
    for m in CAN_ABLE.finditer(text):
        if not _ok(spans, m.start('w'), m.end('w')):
            continue
        before = re.search(r"([A-Za-z]+)\s+$", text[:m.start()])
        subject = before.group(1).lower() if before else ''
        be = BE_FOR.get(subject, 'is')
        issues.append(_issue(m.start('w'), m.end('w'), 'can_able',
                             '"can" and "able to" mean the same thing: use one of them ("can drive" or '
                             f'"{be} able to drive").', [_case(m.group('w'), 'can'), _case(m.group('w'), f'{be} able to')]))
    return issues


BE_AGREE = re.compile(r"\b(?P<w>(?P<be>am|is|are|was|were|['’]m|['’]re)\s+(?P<v>agree|disagree))\b(?!d)", re.I)
STATIVE = re.compile(r"\b(?P<w>(?P<be>am|is|are|was|were|['’]m|['’]s|['’]re)\s+(?P<v>knowing|belonging|owning|"
                     r"consisting|containing|seeming|having))\b(?P<rest>(?:\s+[A-Za-z]+){0,2})", re.I)
POSSESSIONS = set('''car cars house houses brother brothers sister sisters dog dogs cat cats pet pets phone phones laptop
laptops computer computers bike bikes job jobs degree degrees shop shops business businesses company companies flat flats
apartment apartments garden gardens cousin cousins uncle uncles aunt aunts relatives siblings money land'''.split())


def _present(be, lemma):
    be = be.lower().replace('’', "'")
    if be in ('is', "'s"):
        return _inflect(lemma, 'VBZ') or lemma
    if be in ('was', 'were'):
        return _inflect(lemma, 'VBD') or lemma
    return lemma


FEELINGS = {'interesting': 'interested', 'boring': 'bored', 'exciting': 'excited', 'tiring': 'tired',
            'confusing': 'confused', 'surprising': 'surprised', 'annoying': 'annoyed', 'disappointing': 'disappointed',
            'embarrassing': 'embarrassed', 'amazing': 'amazed', 'terrifying': 'terrified', 'worrying': 'worried',
            'satisfying': 'satisfied', 'frightening': 'frightened', 'frustrating': 'frustrated', 'relaxing': 'relaxed',
            'exhausting': 'exhausted', 'shocking': 'shocked', 'depressing': 'depressed', 'fascinating': 'fascinated'}
FEELING = re.compile(r"\b(?P<s>I|[Ww]e)\s+(?:am|are|was|were|['’]m|['’]re|feel|felt|got|get)\s+"
                     r"(?:(?:so|very|really|quite|too|always|not|never|getting|extremely)\s+)?"
                     r"(?P<w>(?i:" + '|'.join(FEELINGS) + r"))\s+(?:in|about|with|by|of)\b")


def state_verb_issues(text, doc, spans):
    issues = []
    for m in FEELING.finditer(text):
        w = m.group('w')
        if _ok(spans, m.start('w'), m.end('w')):
            fixed = FEELINGS[w.lower()]
            issues.append(_issue(m.start('w'), m.end('w'), 'ed_ing',
                                 f'Use "{fixed}" for how someone feels; "{w}" describes what causes the feeling '
                                 f'("the film was {w.lower()}").', [_case(w, fixed)]))
    for m in BE_AGREE.finditer(text):
        if not _ok(spans, m.start('w'), m.end('w')):
            continue
        lemma = m.group('v').lower()
        fixed = _present(m.group('be'), lemma)
        be = m.group('be')
        fix = ' ' + fixed if be[0] in QUOTES else _case(m.group('w'), fixed)
        third = _inflect(lemma, 'VBZ') or lemma
        issues.append(_issue(m.start('w'), m.end('w'), 'be_agree',
                             f'"{lemma}" is a verb, so it doesn\'t take "{be.strip(QUOTES)}": "I {lemma}", "she {third}".',
                             [fix]))
    at = _tokens_at(doc)
    for m in STATIVE.finditer(text):
        verb = m.group('v').lower()
        if not _ok(spans, m.start('w'), m.end('w')):
            continue
        tail = [at.get(m.start('rest') + k.start()) for k in re.finditer(r'\S+', m.group('rest'))]
        if verb == 'having' and any(t is not None and t.i + 1 < len(t.doc) and t.lower_ in POSSESSIONS and
                                    t.doc[t.i + 1].tag_ in ('VBN', 'NN', 'NNS', 'RP') for t in tail):
            continue          # "having a car delivered", "having car trouble", "having friends over"
        rest = m.group('rest').lower().split()
        if verb == 'having':
            if not rest or not (rest[0] in POSSESSIONS or (len(rest) > 1 and rest[0] in
                                ('a', 'an', 'one', 'two', 'three', 'four', 'five', 'many', 'several', 'no', 'some')
                                and rest[1] in POSSESSIONS)):
                continue      # "having lunch", "having a meeting" are fine
        lemma = {'knowing': 'know', 'belonging': 'belong', 'owning': 'own', 'consisting': 'consist', 'containing': 'contain',
                 'seeming': 'seem', 'having': 'have'}[verb]
        if m.group('be')[0] in "'’":
            continue          # "I'm knowing" is rare; "it's containing" ambiguous
        fixed = _present(m.group('be'), lemma)
        issues.append(_issue(m.start('w'), m.end('w'), 'stative',
                             f'"{lemma}" describes a state, so it isn\'t used with "-ing" here: "{fixed}".', [_case(m.group('w'), fixed)]))
    return issues

# ==========================================
#   TENSE WITH TIME WORDS
# ==========================================

DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november',
          'december')
LAST_WHAT = set(('week', 'month', 'year', 'night', 'summer', 'winter', 'spring', 'autumn', 'fall', 'time', 'weekend',
                 'semester', 'term', 'evening', 'morning') + DAYS + MONTHS)


def _finished_time(doc):
    """Tokens that mark a finished time: "yesterday", "last week", "two years ago", "in 2019"."""
    out = []
    for t in doc:
        lw = t.lower_
        if t.i + 1 < len(doc) and doc[t.i + 1].lower_ in ("'s", '’s'):
            continue          # "yesterday's meeting"
        if lw == 'yesterday' or lw == 'ago':
            out.append(t)
        elif lw == 'last' and t.i + 1 < len(doc) and doc[t.i + 1].lower_ in LAST_WHAT:
            out.append(doc[t.i + 1])
        elif lw == 'in' and t.i + 1 < len(doc) and re.fullmatch(r'(19|20)\d\d', doc[t.i + 1].text) and \
                int(doc[t.i + 1].text) < datetime.date.today().year and \
                not (t.i + 2 < len(doc) and doc[t.i + 2].lower_ in ('and', 'to', '-')):
            out.append(doc[t.i + 1])
    return out


def _clause_verb(token):
    t = token
    for _ in range(6):
        if t.pos_ in ('VERB', 'AUX') and t.dep_ not in ('aux', 'auxpass'):
            return t
        if t.head.i == t.i:
            return None
        t = t.head
    return None


def tense_issues(text, doc, spans):
    """Present perfect or present simple with a finished time ("have visited ... last year", "Yesterday I go");
    past simple with "since 2015"."""
    if doc is None:
        return []
    issues = []
    seen = set()
    for marker in _finished_time(doc):
        verb = _clause_verb(marker)
        if verb is None or verb.i in seen:
            continue
        lo, hi = sorted((marker.i, verb.i))
        if any(t.text in '.:;!?' or '\n' in t.text for t in doc[lo:hi]):
            continue          # the parse joined two sentences ("... a few days ago: This sounds ...")
        seen.add(verb.i)
        auxes = [c for c in verb.children if c.dep_ == 'aux' and c.i < verb.i]
        have = [a for a in auxes if a.lemma_ == 'have' and a.tag_ in ('VBP', 'VBZ')]
        # (spaCy sometimes tags the wrong form after "have" as a plain past: "... and I have went there yesterday")
        if have and verb.tag_ in ('VBN', 'VBD') and not any(a.lemma_ in ('will', 'would', 'must', 'may', 'might', 'should') for a in auxes):
            aux = have[0]
            start, end = aux.idx, verb.idx + len(verb.text)
            if any(c.dep_ == 'neg' for c in verb.children) or not _ok(spans, start, end) or \
                    any(t.pos_ != 'ADV' for t in doc[aux.i + 1:verb.i]):
                continue          # "Have you seen ...": the subject sits between, so the fix isn't one swap
            nxt = doc[verb.i + 1] if verb.i + 1 < len(doc) else None
            past = 'went' if verb.lemma_ == 'be' and nxt is not None and nxt.lower_ == 'to' else _inflect(verb.lemma_, 'VBD')
            if not past or past == 'was':
                continue
            phrase = text[start:end]
            issues.append(_issue(start, end, 'tense_finished',
                                 f'With a finished time like "{marker.text}", use the past simple: "{past}", not "{phrase}".',
                                 [_case(phrase, past)]))
        elif not auxes and verb.tag_ in ('VBP', 'VBZ') and verb.lemma_ not in ('be', 'have') and \
                verb.i > 0 and not any(c.dep_ == 'nsubj' and c.lower_ in ('it',) for c in verb.children):
            if marker.lower_ != 'yesterday' and marker.lower_ != 'ago':
                continue      # "Last week" with a present verb can be a plan or a story; only flag the clearest cases
            past = _inflect(verb.lemma_, 'VBD')
            if not past or not _ok(spans, verb.idx, verb.idx + len(verb.text)):
                continue
            issues.append(_issue(verb.idx, verb.idx + len(verb.text), 'tense_past',
                                 f'"{marker.text}" is in the past, so use the past tense: "{past}", not "{verb.text}".',
                                 [_case(verb.text, past)]))
    for t in doc:
        if t.lower_ != 'since' or t.i + 1 >= len(doc):
            continue
        nxt = doc[t.i + 1]
        if not (re.fullmatch(r'(19|20)\d\d', nxt.text) or nxt.lower_ in DAYS + MONTHS + ('yesterday', 'childhood')
                or (nxt.lower_ == 'last' and t.i + 2 < len(doc) and doc[t.i + 2].lower_ in LAST_WHAT)):
            continue
        verb = t.head if t.head.pos_ in ('VERB', 'AUX') else None
        if verb is None or verb.tag_ != 'VBD' or any(c.dep_ in ('aux', 'auxpass') for c in verb.children):
            continue
        subj = next((c for c in verb.children if c.dep_ == 'nsubj'), None)
        if subj is None:
            continue
        has = 'has' if subj.lower_ in ('he', 'she', 'it') or subj.tag_ in ('NN', 'NNP') else 'have'
        part = _inflect(verb.lemma_, 'VBN')
        if not part or not _ok(spans, verb.idx, verb.idx + len(verb.text)):
            continue
        fixed = f'{has} {part}'
        issues.append(_issue(verb.idx, verb.idx + len(verb.text), 'tense_since',
                             f'With "since {nxt.text}", use the present perfect: "{fixed}", not "{verb.text}".', [fixed]))
    return issues

# ==========================================
#   AGREEMENT
# ==========================================

SINGULAR_PRONOUNS = {'everyone', 'everybody', 'someone', 'somebody', 'anyone', 'anybody', 'nobody', 'everything',
                     'nothing', 'something', 'anything'}
NEEDS_OF = {'each', 'either', 'neither', 'one'}
PLURAL_NOUNS = {'people', 'children', 'men', 'women', 'feet', 'teeth', 'mice', 'geese', 'police', 'cattle'}
SINGULAR_NOUNS = {'news', 'information', 'advice', 'furniture', 'equipment', 'homework', 'luggage', 'baggage', 'knowledge',
                  'mathematics', 'physics', 'evidence', 'feedback', 'progress', 'traffic', 'weather'}
TO_SINGULAR = {'are': 'is', 'were': 'was', 'have': 'has', 'do': 'does', "don't": "doesn't", "aren't": "isn't",
               "weren't": "wasn't", "haven't": "hasn't", 'don’t': 'doesn’t', 'aren’t': 'isn’t', 'weren’t': 'wasn’t',
               'haven’t': 'hasn’t'}
TO_PLURAL = {'is': 'are', 'was': 'were', 'has': 'have', 'does': 'do', "doesn't": "don't", "isn't": "aren't",
             "wasn't": "weren't", "hasn't": "haven't", 'doesn’t': 'don’t', 'isn’t': 'aren’t', 'wasn’t': 'weren’t',
             'hasn’t': 'haven’t'}


def agreement_more_issues(text, doc, spans):
    """"Everyone have", "Each of the students have", "One of my friends live", "The people is", "The news are",
    "There is many people"."""
    if doc is None:
        return []
    issues = []
    for subj in doc:
        if subj.dep_ not in ('nsubj', 'expl') or subj.head.pos_ not in ('VERB', 'AUX'):
            continue
        verb = subj.head
        auxes = [c for c in verb.children if c.dep_ in ('aux', 'auxpass') and subj.i < c.i < verb.i]
        finite = auxes[0] if auxes else verb
        if finite.i < subj.i or finite.tag_ == 'MD' or any(t.text in ',;:()—–' for t in doc[subj.i + 1:finite.i]):
            continue
        if finite.i - subj.i > 8:
            continue
        lw = finite.lower_
        word = finite.text
        want = None
        if subj.dep_ == 'expl' and subj.lower_ == 'there' and lw in ('is', 'was', "'s", '’s'):
            attr = next((c for c in verb.children if c.dep_ in ('attr', 'nsubj') and c.i > verb.i), None)
            if attr is not None and attr.tag_ == 'NNS' and attr.lower_ not in ('lots', 'means', 'series', 'species', 'news') and \
                    not any(c.dep_ == 'det' and c.lower_ in ('a', 'an') for c in attr.children) and \
                    not any(t.lower_ in ('lot', 'number', 'plenty', 'variety', 'range', 'list', 'couple', 'and', 'or')
                            for t in doc[verb.i + 1:attr.i]):
                want = 'are' if lw in ('is', "'s", '’s') else 'were'
                if lw in ("'s", '’s'):
                    continue
                message = f'"{attr.text}" is plural, so use "there {want}".'
        elif subj.lower_ in SINGULAR_PRONOUNS or subj.lower_ in NEEDS_OF or \
                (subj.tag_ == 'NN' and any(c.dep_ == 'det' and c.lower_ in ('each', 'every') for c in subj.children)):
            if subj.lower_ in NEEDS_OF and not any(c.dep_ == 'prep' and c.lower_ == 'of' for c in subj.children):
                continue      # "They each have", "one never knows": only "each of ...", "one of ..."
            if any(t.lower_ in ('and', 'or') for t in doc[subj.left_edge.i:subj.i + 1]):
                continue
            if lw in TO_SINGULAR:
                want = TO_SINGULAR[lw]
            elif not auxes and finite.tag_ == 'VBP':
                want = _inflect(finite.lemma_, 'VBZ')
            name = text[subj.left_edge.idx:subj.right_edge.idx + len(subj.right_edge.text)] if subj.lower_ in NEEDS_OF \
                else subj.text
            message = f'"{name}" takes a singular verb: "{want}", not "{word}".'
        elif subj.lower_ in PLURAL_NOUNS and subj.tag_ in ('NNS', 'NN'):
            if lw in TO_PLURAL:
                want = TO_PLURAL[lw]
            elif not auxes and finite.tag_ == 'VBZ':
                want = finite.lemma_
            message = f'"{subj.text}" is plural, so use "{want}", not "{word}".'
        elif subj.lower_ in SINGULAR_NOUNS and not any(c.dep_ in ('conj', 'cc') for c in subj.children):
            if lw in TO_SINGULAR:
                want = TO_SINGULAR[lw]
            elif not auxes and finite.tag_ == 'VBP':
                want = _inflect(finite.lemma_, 'VBZ')
            message = f'"{subj.text}" takes a singular verb: "{want}", not "{word}".'
        if not want or want.lower() == lw or not _ok(spans, finite.idx, finite.idx + len(word)):
            continue
        issues.append(_issue(finite.idx, finite.idx + len(word), 'agreement', message, [_case(word, want)]))
    return issues

# ==========================================
#   WORD CHOICE
# ==========================================

COUNT_PLURAL_SKIP = {'series', 'species', 'means', 'news', 'lens', 'physics', 'mathematics', 'economics', 'politics',
                     'crossroads', 'headquarters', 'thanks', 'odds', 'glasses', 'clothes', 'trousers', 'pants', 'scissors'}
GOOD_VERBS = ('sing|sings|sang|sung|singing|play|plays|played|playing|work|works|worked|working|run|runs|ran|running|'
              'speak|speaks|spoke|speaking|write|writes|wrote|writing|cook|cooks|cooked|cooking|perform|performs|performed|'
              'performing|swim|swims|swam|swimming|dance|dances|danced|dancing|drive|drives|drove|driving|sleep|sleeps|'
              'slept|sleeping|went|go|goes|going|explain|explains|explained|teach|teaches|taught|draw|draws|drew|'
              'paint|paints|painted|read|reads|behave|behaves|behaved|handle|handles|handled|manage|manages|managed')
GOOD = re.compile(r"\b(?:" + GOOD_VERBS + r")\s+(?:(?:very|really|so|quite|pretty|extremely|too)\s+)?(?P<w>good)\b"
                  r"(?=\s*(?:[.,!?;:)]|$|\s+(?:today|now|too|and|but|enough|tonight|yesterday|lately|again|all)\b))", re.I)
DOUBLE_NEG = re.compile(r"\b(?:don['’]t|doesn['’]t|didn['’]t|can['’]t|cannot|won['’]t|isn['’]t|aren['’]t|wasn['’]t|"
                        r"weren['’]t|haven['’]t|hasn['’]t|hadn['’]t|never)\s+(?:(?:really|even|ever)\s+)?"
                        r"(?:have|has|had|know|knew|see|saw|need|want|get|got|do|did|go|find|found|give|gave|hear|heard|"
                        r"like|eat|ate|buy|bought|own|feel|felt|mean|meant)\s+(?P<w>no|nothing|nobody|nowhere|none|no one)\b",
                        re.I)
ANY_FOR = {'no': 'any', 'nothing': 'anything', 'nobody': 'anybody', 'nowhere': 'anywhere', 'none': 'any', 'no one': 'anyone'}
UNCOUNTABLE_PLURALS = {'advices': 'advice', 'furnitures': 'furniture', 'informations': 'information',
                       'equipments': 'equipment', 'luggages': 'luggage', 'baggages': 'baggage',
                       'homeworks': 'homework', 'feedbacks': 'feedback', 'softwares': 'software',
                       'jewelleries': 'jewellery', 'jewelries': 'jewelry'}
UNCOUNTABLE_PLURAL_RE = re.compile(r"\b(?P<w>" + '|'.join(UNCOUNTABLE_PLURALS) + r")\b", re.I)
A_UNCOUNTABLE = re.compile(r"\b(?P<w>an?)\s+(?P<n>information|advice|furniture|equipment|luggage|baggage|homework|"
                           r"feedback|evidence|software)\b", re.I)


def word_choice_issues(text, doc, spans):
    issues = []
    at = _tokens_at(doc)
    for m in GOOD.finditer(text):
        if _ok(spans, m.start('w'), m.end('w')):
            issues.append(_issue(m.start('w'), m.end('w'), 'good_well',
                                 'Use "well" to say how something is done ("sings well"); "good" describes a thing.',
                                 [_case(m.group('w'), 'well')]))
    for m in DOUBLE_NEG.finditer(text):
        w = m.group('w')
        if _ok(spans, m.start('w'), m.end('w')):
            issues.append(_issue(m.start('w'), m.end('w'), 'double_negative',
                                 f'Two negatives cancel each other out: use "{ANY_FOR[w.lower()]}" after "not".',
                                 [_case(w, ANY_FOR[w.lower()])]))
    for m in UNCOUNTABLE_PLURAL_RE.finditer(text):
        w = m.group('w')
        single = UNCOUNTABLE_PLURALS[w.lower()]
        if _ok(spans, m.start('w'), m.end('w')):
            issues.append(_issue(m.start('w'), m.end('w'), 'uncountable',
                                 f'"{single}" has no plural: write "{single}" or "some {single}".', [_case(w, single)]))
    for m in A_UNCOUNTABLE.finditer(text):
        noun = at.get(m.start('n'))
        if noun is None or noun.dep_ == 'compound' or not _ok(spans, m.start('w'), m.end('n')) or \
                (noun.i + 1 < len(noun.doc) and noun.doc[noun.i + 1].pos_ in ('NOUN', 'PROPN')):
            continue          # "a software company", "an information system" are fine
        a, b = m.start('w'), m.start('n')
        issues.append(_issue(a, b - 1, 'uncountable',
                             f'"{m.group("n")}" can\'t be counted, so it doesn\'t take "{m.group("w")}": "some {m.group("n")}".',
                             [_case(m.group('w'), 'some')]))
    if doc is None:
        return issues
    for t in doc:
        lw = t.lower_
        if lw in ('more', 'most') and t.i + 1 < len(doc):
            nxt = doc[t.i + 1]
            after = doc[t.i + 2] if t.i + 2 < len(doc) else None
            if lw == 'more' and after is not None and after.pos_ in ('NOUN', 'PROPN') and \
                    not (t.i > 0 and doc[t.i - 1].lower_ in ('a', 'an', 'the')):
                continue
            if nxt.tag_ in ('JJR', 'JJS', 'RBR', 'RBS') and nxt.lower_.endswith(('er', 'est')) and \
                    nxt.lower_ not in ('other', 'over', 'never', 'ever', 'clever', 'tender', 'proper', 'bitter', 'sober',
                                       'slender', 'eager', 'honest', 'modest') and _ok(spans, t.idx, nxt.idx + len(nxt.text)):
                plain = 'more' if lw == 'more' else 'most'
                issues.append(_issue(t.idx, nxt.idx + len(nxt.text), 'double_comparative',
                                     f'"{nxt.text}" already means "{plain} …", so drop "{t.text}".', [_case(t.text, nxt.text)]))
        elif lw == 'less' and t.i + 1 < len(doc):
            nxt = doc[t.i + 1]
            plural = nxt.tag_ == 'NNS' and (nxt.lemma_.lower() != nxt.lower_ or nxt.lower_ in PLURAL_NOUNS)
            if plural and nxt.lower_ not in COUNT_PLURAL_SKIP and \
                    not (t.i > 0 and doc[t.i - 1].lower_ in ('no', 'much', 'or')) and _ok(spans, t.idx, t.idx + 4):
                issues.append(_issue(t.idx, t.idx + 4, 'fewer',
                                     f'Use "fewer" with things you can count ("fewer {nxt.text}"); "less" is for amounts.',
                                     [_case(t.text, 'fewer')]))
        elif lw in ('a', 'an') and t.dep_ == 'det' and t.i + 1 < len(doc):
            nxt = doc[t.i + 1]
            if nxt.tag_ == 'NNS' and nxt.lemma_.lower() != nxt.lower_ and nxt.lower_ not in COUNT_PLURAL_SKIP and \
                    not nxt.lower_.endswith("'s") and _ok(spans, t.idx, nxt.idx + len(nxt.text)) and \
                    text[nxt.idx + len(nxt.text):nxt.idx + len(nxt.text) + 1] != '-' and \
                    not (t.i + 2 < len(doc) and doc[t.i + 2].pos_ == 'NOUN'):
                single = nxt.lemma_.lower()
                article = 'an' if g.wants_an(single) else 'a'
                issues.append(_issue(t.idx, nxt.idx + len(nxt.text), 'a_plural',
                                     f'"{nxt.text}" is plural, so it doesn\'t take "{t.text}": write "{nxt.text}" or '
                                     f'"{article} {single}".', [_case(t.text, nxt.text), _case(t.text, f'{article} {single}')]))
    return issues


EFFECT_OK = {'change', 'reform', 'cure', 'repair', 'escape', 'entry', 'transfer', 'compromise', 'merger', 'transformation',
             'improvement', 'rescue', 'recovery', 'settlement', 'arrest', 'sale', 'payment', 'delivery', 'transition', 'shift',
             'turnaround', 'reconciliation', 'withdrawal', 'release', 'landing', 'exchange', 'closure'}
ACCEPT = re.compile(r"\b(?:please|to|will|would|could|can|cannot|can['’]t|did|didn['’]t|don['’]t|not|we|I|they)\s+"
                    r"(?P<w>except)\s+(?:my|your|our|his|her|their|the|this|that|these|those|it|them|an?)\b", re.I)
TOO = re.compile(r"\b(?:am|is|are|was|were|be|been|being|feel|feels|felt|seem|seems|seemed|look|looks|looked|get|gets|got|"
                 r"became|become|it['’]s|that['’]s|way|far|a bit)\s+(?P<w>to)\s+"
                 r"(?:heavy|late|early|big|small|hot|cold|expensive|hard|difficult|easy|tired|busy|young|old|high|loud|soon|"
                 r"often|much|many|good|bad|far|full|weak|strong|bright|tight|sweet|salty|spicy|boring|complicated|"
                 r"dangerous|risky|crowded|noisy|small|tall|cheap|lazy|shy|scared|afraid|nervous|excited|angry)\b"
                 r"(?!\s+(?:the|a|an)\b)", re.I)
RATHER_THEN = re.compile(r"\brather\s+[a-z]+(?:\s+[a-z]+)?\s+(?P<w>then)\b(?![.,!?])", re.I)
YOUR_YOURE = re.compile(r"\b(?P<w>your)\s+(?:(?:going|gonna|trying|supposed|about)\s+to\b|(?:kidding|joking)\b|"
                        r"(?:welcome|right|wrong|correct|amazing|awesome|beautiful|crazy|lucky|late|kidding)\s*(?:[.,!?]|$|"
                        r"\s+(?:about|again|though|now|too|and)\b))", re.I)
THEIR_THEYRE = re.compile(r"\b(?P<w>their)\s+(?:(?:going|gonna|trying|supposed|about)\s+to\b|not\b)", re.I)
WHOS_NOUN = re.compile(r"\b(?P<w>who['’]s|they['’]re)\s+(?P<n>[a-z]+)\s+(?P<v>[a-z]+)\b", re.I)
WHOSE_WHOS = re.compile(r"\b(?P<w>whose)\s+(?:going|coming|been|there|here|ready|calling|in charge)\b", re.I)
OWNED = POSSESSIONS | {'house', 'home', 'parents', 'mother', 'father', 'mom', 'mum', 'dad', 'family', 'teacher', 'teachers',
                       'team', 'school', 'room', 'office', 'project', 'friends', 'boss', 'manager', 'baby', 'wife',
                       'husband', 'son', 'daughter', 'name', 'names', 'address', 'idea', 'ideas', 'plan', 'plans'}


def confusable_more_issues(text, doc, spans):
    issues = []
    table = [
        (ACCEPT, 'accept', '"accept" means to take or agree to; "except" means "apart from".', 'accept_except'),
        (TOO, 'too', '"too" means "more than enough" ("too heavy"); "to" goes before a verb or a place.', 'to_too'),
        (RATHER_THEN, 'than', 'Use "than" after "rather": "rather walk than drive".', 'then_than'),
        (YOUR_YOURE, "you're", '"you\'re" means "you are"; "your" means "belonging to you".', 'your_youre'),
        (THEIR_THEYRE, "they're", '"they\'re" means "they are"; "their" means "belonging to them".', 'their_theyre'),
        (WHOSE_WHOS, "who's", '"who\'s" means "who is"; "whose" asks who something belongs to.', 'whose_whos'),
    ]
    for regex, fix, message, rule in table:
        for m in regex.finditer(text):
            if _ok(spans, m.start('w'), m.end('w')):
                issues.append(_issue(m.start('w'), m.end('w'), rule, message, [_case(m.group('w'), fix)]))
    if doc is None:
        return issues
    for t in doc:
        lw = t.lower_.replace('’', "'")
        nxt = doc[t.i + 1] if t.i + 1 < len(doc) else None
        if lw.startswith('effect') and nxt is None:
            nxt = t
        after = doc[t.i + 2] if t.i + 2 < len(doc) else None
        if nxt is None:
            continue
        if lw in ('effect', 'effects', 'effected', 'effecting') and t.pos_ == 'VERB' and \
                any(c.dep_ == 'dobj' for c in t.children) and \
                not any(c.dep_ == 'dobj' and c.lemma_.lower() in EFFECT_OK for c in t.children):
            fixed = 'affect' + lw[len('effect'):]
            issues.append(_issue(t.idx, t.idx + len(t.text), 'affect_effect',
                                 '"affect" is the verb for changing something ("it affected my mood"); "effect" as a '
                                 'verb means "bring about" ("effect a change").', [_case(t.text, fixed)]))
        elif lw == 'there' and nxt.lower_ in OWNED and nxt.tag_ in ('NN', 'NNS') and after is not None and \
                after.tag_ in ('VBZ', 'VBP', 'VBD', 'MD') and \
                (t.i == 0 or doc[t.i - 1].is_punct or doc[t.i - 1].lower_ in ('and', 'but', 'so', 'because')):
            issues.append(_issue(t.idx, t.idx + len(t.text), 'there_their', '"their" means "belonging to them"; "there" is a '
                                 'place.', [_case(t.text, 'their')]))
    at = _tokens_at(doc)
    for m in WHOS_NOUN.finditer(text):
        noun, verb = at.get(m.start('n')), at.get(m.start('v'))
        if noun is None or verb is None or noun.pos_ != 'NOUN' or verb.pos_ not in ('AUX', 'VERB'):
            continue
        if m.group('w').lower().startswith('who'):
            if noun.tag_ != 'NN':
                continue
            issues.append(_issue(m.start('w'), m.end('w'), 'whose_whos', '"whose" asks who something belongs to; '
                                 '"who\'s" means "who is".', [_case(m.group('w'), 'whose')]))
        elif noun.lower_ in OWNED:
            issues.append(_issue(m.start('w'), m.end('w'), 'theyre_their', '"their" means "belonging to them"; '
                                 '"they\'re" means "they are".', [_case(m.group('w'), 'their')]))
    return [i for i in issues if _ok(spans, i['start'], i['end'])]

# ==========================================
#   PREPOSITIONS AND ARTICLES
# ==========================================

PREPOSITIONS = [
    (re.compile(r"\bdiscuss(?:ed|es|ing)?\s+(?P<w>about)\b(?!\s+\d)", re.I),
     '"discuss" already means "talk about", so drop "about".'),
    (re.compile(r"\b(?:return|revert)(?:ed|s|ing)?\s+(?P<w>back)\b", re.I),
     '"return" and "revert" already mean "go back", so drop "back".'),
    (re.compile(r"\bcop(?:e|ed|es|ing)\s+(?P<w>up)\s+with\b", re.I), 'The phrase is "cope with", without "up".'),
    (re.compile(r"\breach(?:ed|es|ing)?\s+(?P<w>to)\s+(?=(?:the|a|an|my|our|his|her|their|your|home|school|college|office|"
                r"station|airport|hotel|destination|[A-Z][a-z]+)\b)"), '"reach" takes no "to": "reached the station".'),
    (re.compile(r"\bmarried\s+(?P<w>with)\s+(?=(?:him|her|them|me|you|us|[A-Z][a-z]+)\b)"),
     'You marry someone: "married him", without "with".'),
    (re.compile(r"\b(?:go|goes|going|went|gone|come|comes|coming|came|return|returns|returned|returning|reach|reached|"
                r"arrive|arrives|arrived|get|gets|got|walk|walked|drive|drove|run|ran|head|headed|rush|rushed)\s+"
                r"(?P<w>to)\s+home\b(?![-\w]|\s+(?:page|screen|base|plate|run|office|team|ground|stretch|country|town|state|"
                r"button|directory|folder|tab|menu|key|loan|care|game|field|network|address|delivery)\b)", re.I),
     'After a verb of movement, "home" needs no "to": "go home".'),
    (re.compile(r"\bemphasi[sz](?:e|es|ed|ing)\s+(?P<w>on)\b", re.I), '"emphasise" takes no "on": "emphasise the point".'),
    (re.compile(r"\bcomprise[sd]?\s+(?P<w>of)\b", re.I), '"comprise" takes no "of": "comprises three parts" '
                                                          '(or "consists of three parts").'),
]
EXPLAIN_ME = re.compile(r"\b(?P<w>explain(?:s|ed|ing)?\s+(?P<o>me|him|us))\b(?!\s+(?:as|away|that)\b)", re.I)
SUGGEST_TO = re.compile(r"\b(?P<w>(?P<v>suggest|suggested|suggests)\s+(?:to\s+)?(?P<o>me|him|her|us|them)\s+to\s+"
                        r"(?P<b>[a-z]+))\b", re.I)
BETWEEN_I = re.compile(r"\b(?P<p>(?i:between|for|to|with|from|like|about|of|among|against|by))\s+"
                       r"(?:you|him|her|them|us|[A-Z][a-z]+)\s+and\s+(?P<w>I)\b(?!['’])")
SUBJECT_ME = re.compile(r"(?:^|(?<=[.!?]\s)|(?<=\n))(?P<w>(?P<a>Me|Him|Her|Us|Them|[A-Z][a-z]+)\s+and\s+"
                        r"(?P<b>me|him|her|us|them|I))\s+(?P<v>[a-z]+)\b")
PROFESSIONS = set('''engineer doctor teacher student nurse lawyer architect artist accountant manager developer designer
writer actor singer farmer pilot scientist programmer officer driver chef cook dentist surgeon pharmacist photographer
journalist plumber electrician mechanic consultant analyst banker clerk waiter receptionist professor lecturer researcher
entrepreneur businessman businesswoman housewife painter musician dancer athlete soldier policeman doctor'''.split())


def preposition_issues(text, doc, spans):
    issues = []
    for regex, message in PREPOSITIONS:
        for m in regex.finditer(text):
            if not _ok(spans, m.start('w'), m.end('w')):
                continue
            a, b = _with_space_before(text, m.start('w'), m.end('w'))
            issues.append(_issue(a, b, 'extra_word', message, ['']))
    for m in EXPLAIN_ME.finditer(text):
        if _ok(spans, m.start('w'), m.end('w')):
            verb = m.group('w')[:-len(m.group('o'))].rstrip()
            issues.append(_issue(m.start('w'), m.end('w'), 'explain_to',
                                 f'You explain something to someone: "{verb} to {m.group("o")}".', [f'{verb} to {m.group("o")}']))
    for m in SUGGEST_TO.finditer(text):
        if not _ok(spans, m.start('w'), m.end('w')):
            continue
        subject = SUBJECT_FORM[m.group('o').lower()]
        issues.append(_issue(m.start('w'), m.end('w'), 'suggest_that',
                             f'Use "{m.group("v")} that someone do something": "{m.group("v")} that {subject} {m.group("b")}".',
                             [f'{m.group("v")} that {subject} {m.group("b")}']))
    at = _tokens_at(doc)
    for m in BETWEEN_I.finditer(text):
        me = at.get(m.start('w'))
        if me is not None and me.dep_ in ('nsubj', 'nsubjpass'):
            continue          # "by Monday and I will ...": "I" starts a new clause
        if _ok(spans, m.start('w'), m.end('w')):
            issues.append(_issue(m.start('w'), m.end('w'), 'pronoun_case',
                                 f'After "{m.group("p")}", use "me": "{m.group("p")} you and me".', ['me']))
    for m in SUBJECT_ME.finditer(text):
        verb = at.get(m.start('v'))
        a, b = m.group('a'), m.group('b')
        if verb is None or verb.pos_ not in ('VERB', 'AUX') or not _ok(spans, m.start('w'), m.end('w')):
            continue
        if a.lower() not in SUBJECT_FORM and b.lower() not in SUBJECT_FORM:
            continue          # "Tom and I went" is fine
        first = SUBJECT_FORM.get(a.lower(), a)
        second = SUBJECT_FORM.get(b.lower(), b)
        if first == 'I':
            first, second = second, 'I'
        fixed = f'{first[0].upper() + first[1:]} and {second}'
        if fixed == m.group('w'):
            continue
        issues.append(_issue(m.start('w'), m.end('w'), 'pronoun_case',
                             f'Before the verb, use "I", "he", "she", "we" or "they": "{fixed} {m.group("v")}".', [fixed]))
    if doc is not None:
        for t in doc:
            if t.lower_ not in PROFESSIONS or t.tag_ != 'NN' or t.dep_ not in ('attr', 'ROOT') or t.head.lemma_ != 'be':
                continue
            if any(c.dep_ in ('det', 'poss', 'nummod') for c in t.children) or t.i == 0:
                continue
            if t.i + 1 < len(doc) and doc[t.i + 1].lower_ == 'of':
                continue      # "She is head of sales", "captain of the team": one-of-a-kind roles go without
            first = t
            while first.i > 0 and doc[first.i - 1].dep_ in ('amod', 'compound') and doc[first.i - 1].head.i == t.i:
                first = doc[first.i - 1]
            if doc[first.i - 1].lemma_ != 'be' and doc[first.i - 1].lower_ not in ('not', 'also', 'still'):
                continue
            if not _ok(spans, first.idx, t.idx + len(t.text)):
                continue
            article = 'an' if g.wants_an(first.text) else 'a'
            phrase = text[first.idx:t.idx + len(t.text)]
            issues.append(_issue(first.idx, t.idx + len(t.text), 'missing_article',
                                 f'Use "a" or "an" before a job or role: "{article} {phrase}".', [f'{article} {phrase}']))
    return issues

# ==========================================
#   CAPITALS
# ==========================================

OBJECT_NOUNS = set('''car house book phone job dog cat computer laptop ticket pen bag bike friend letter apartment flat gift present
picture photo camera watch bottle cup chair table shirt dress jacket coat umbrella key wallet idea question problem
mistake decision plan answer story song movie film meeting party trip dream boyfriend girlfriend husband wife sister
brother cousin baby child bicycle motorcycle scooter boat apple orange banana sandwich burger message gun knife
horse map clock tablet passport visa license licence card account'''.split())
OBJECT_VERBS = {'buy', 'have', 'need', 'want', 'get', 'own', 'rent', 'find', 'sell', 'borrow', 'lend', 'order', 'book',
                'make', 'take', 'write', 'send', 'read', 'watch', 'drive', 'ask'}


def object_article_issues(text, doc, spans):
    """"I bought car" -> "a car": an everyday singular noun you can count, as the object, with nothing before it."""
    if doc is None:
        return []
    issues = []
    for t in doc:
        if t.lower_ not in OBJECT_NOUNS or t.tag_ != 'NN' or t.dep_ != 'dobj' or t.head.lemma_.lower() not in OBJECT_VERBS:
            continue
        if any(c.dep_ in ('det', 'poss', 'nummod', 'compound', 'predet') for c in t.children):
            continue
        nxt = doc[t.i + 1] if t.i + 1 < len(doc) else None
        if nxt is not None and ((nxt.pos_ in ('NOUN', 'PROPN') and nxt.dep_ != 'npadvmod') or nxt.text in ('-', "'s", '’s')):
            continue          # "car insurance": the parse may be wrong about which word is the object
        first = t
        while first.i > 0 and doc[first.i - 1].dep_ in ('amod', 'advmod') and doc[first.i - 1].head.i in (t.i, first.i):
            first = doc[first.i - 1]
        before = doc[first.i - 1] if first.i > 0 else None
        if before is None or before.i != t.head.i and before.pos_ not in ('ADV', 'PART'):
            continue          # something else sits between the verb and the noun
        if not _ok(spans, first.idx, t.idx + len(t.text)):
            continue
        phrase = text[first.idx:t.idx + len(t.text)]
        article = 'an' if g.wants_an(first.text) else 'a'
        issues.append(_issue(first.idx, t.idx + len(t.text), 'missing_article',
                             f'"{t.text}" is a singular noun you can count, so it needs "a", "an" or "the": '
                             f'"{article} {phrase}".', [f'{article} {phrase}', f'the {phrase}']))
    return issues


PROPER = set('''monday tuesday wednesday thursday friday saturday sunday january february april june july september
october november december india japan france germany italy spain canada australia england scotland ireland wales
america africa europe asia russia brazil mexico argentina egypt kenya nigeria pakistan bangladesh nepal bhutan
srilanka indonesia malaysia singapore thailand vietnam korea philippines netherlands belgium switzerland sweden norway
denmark finland poland greece portugal austria london paris delhi mumbai kolkata bangalore bengaluru chennai hyderabad
pune ahmedabad jaipur lucknow tokyo beijing shanghai dubai sydney melbourne toronto berlin rome madrid moscow
english hindi bengali french german spanish japanese american indian british european african asian italian
russian arabic urdu tamil telugu marathi gujarati punjabi kannada malayalam canadian australian chinese korean
christmas diwali eid easter ramadan holi'''.split())
PROPER_RE = re.compile(r"(?<![\w@#/.\-'’])(?P<w>[a-z]+)(?![\w@/\-'’]|\.\w)")


def capital_more_issues(text, doc, spans):
    issues = []
    for m in PROPER_RE.finditer(text):
        w = m.group('w')
        if w not in PROPER or not _ok(spans, m.start('w'), m.end('w')):
            continue
        if w in ('english', 'french', 'german', 'spanish', 'italian', 'chinese', 'japanese') and \
                re.match(r"\s+(?:fries|toast|horn|press|kiss|door|window|bean|beans|mustard|dressing|lavender)\b", text[m.end():]):
            continue
        issues.append(_issue(m.start('w'), m.end('w'), 'proper_noun',
                             'Days, months, holidays, countries, cities, nationalities and languages start with a capital letter.',
                             [w[0].upper() + w[1:]], category='capitalization'))
    return issues

# ==========================================
#   ALL
# ==========================================


def issues(text, doc, spans):
    found = []
    for rule in (participle_issues, bare_participle_issues, base_form_issues, modal_issues, state_verb_issues, tense_issues,
                 agreement_more_issues, word_choice_issues, confusable_more_issues, preposition_issues,
                 object_article_issues, capital_more_issues):
        try:
            found += rule(text, doc, spans)
        except Exception:      # a rule must never break the whole check
            g.logger.exception('grammar rule %s failed', rule.__name__)
    return found
