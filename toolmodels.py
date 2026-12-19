"""
The models behind the AI detector and the grammar checker, run on this server (no outside service):
- data/detector/ (or DETECTOR_DIR): fakespot-ai/roberta-base-ai-text-detection-v1, a RoBERTa-base classifier of
  human-written vs AI-generated English (Apache 2.0), in CTranslate2's 8-bit format: about 130 MB on disk and
  150 MB of memory while loaded. Its final layer is replaced by data/detector_head.json (DETECTOR_HEAD), refitted in
  round 20 on texts by 2024-25 models and ChatGPT answers: the original layer let a fifth of real ChatGPT answers
  through as "Unclear". checks.py's thresholds are set for this layer, so the detector won't load without it.
- data/grammar/ (or GRAMMAR_DIR): visheratin/t5-efficient-mini-grammar-correction (MIT), a small T5 that returns a
  sentence with its grammar and spelling corrected: about 33 MB on disk and 60 MB of memory.
Both are built by scripts/build_paraphraser.py --detector --grammar and uploaded as data/detector.zip and
data/grammar.zip (start.py unpacks them). Without them, the pages say the check isn't installed; the grammar checker's
spelling and rules still work.

The server has little memory, so each model loads on first use and is dropped again after IDLE_SECONDS without use,
and the heavy checks (detector, grammar model, plagiarism) run one at a time (heavy_slot).
"""
import json
import logging
import os
import threading
import time
from contextlib import contextmanager

import paraphraser

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DETECTOR_DIR = os.environ.get('DETECTOR_DIR') or os.path.join(BASE_DIR, 'data', 'detector')
GRAMMAR_DIR = os.environ.get('GRAMMAR_DIR') or os.path.join(BASE_DIR, 'data', 'grammar')
DETECTOR_HEAD = os.environ.get('DETECTOR_HEAD') or os.path.join(BASE_DIR, 'data', 'detector_head.json')
IDLE_SECONDS = paraphraser.env_number('TOOL_MODEL_IDLE_SECONDS', 600, minimum=0)
HEAVY_WAIT = paraphraser.env_number('TOOL_QUEUE_SECONDS', 120, minimum=1)
THREADS = paraphraser.THREADS

_load_lock = threading.Lock()
_heavy = threading.Lock()          # one heavy check at a time: the CPU is the bottleneck
_waiting = 0
_waiting_lock = threading.Lock()


class Detector:
    """Probability that a text is AI-generated, for windows of up to max_tokens tokens."""

    def __init__(self, path):
        import ctranslate2
        import numpy
        with open(os.path.join(path, 'humanizer.json'), encoding='utf-8') as f:
            self.info = json.load(f)
        self.encoder = ctranslate2.Encoder(path, device='cpu', compute_type='int8', inter_threads=1, intra_threads=THREADS)
        self.bpe = paraphraser.ByteBPE(path)
        with numpy.load(os.path.join(path, 'head.npz')) as head:      # the classification head, applied here
            self.head = {name: head[name].astype(numpy.float32) for name in head.files}
        self.ai = int(self.info['ai'])
        self.max_tokens = int(self.info.get('max_tokens', 510))
        self.numpy = numpy
        self.use_refit(DETECTOR_HEAD)

    def use_refit(self, path):
        """Swap in the refitted final layer: P(AI) = sigmoid(weight . h + bias), as two softmax rows (+/- half)."""
        np = self.numpy
        with open(path, encoding='utf-8') as f:
            refit = json.load(f)
        weight = np.asarray(refit['weight'], dtype=np.float32)
        hidden = self.head['dense_weight'].shape[0]
        if weight.shape != (hidden,) or not np.isfinite(weight).all() or not np.isfinite(refit['bias']):
            raise ValueError(f'{path} does not fit this model ({weight.shape} for {hidden} units)')
        out_weight = np.zeros((2, hidden), dtype=np.float32)
        out_bias = np.zeros(2, dtype=np.float32)
        out_weight[self.ai], out_weight[1 - self.ai] = weight / 2, -weight / 2
        out_bias[self.ai], out_bias[1 - self.ai] = refit['bias'] / 2, -refit['bias'] / 2
        self.head['out_weight'], self.head['out_bias'] = out_weight, out_bias

    @staticmethod
    def clean(text):
        """As the model's authors prepare text: line breaks and tabs as spaces, single spaces."""
        for c in '\n\t\r':
            text = text.replace(c, ' ')
        text = text.replace(' ,', ',')
        while '  ' in text:
            text = text.replace('  ', ' ')
        return text.strip()

    def tokens(self, text):
        return self.bpe.tokens(self.clean(text))

    def score_tokens(self, windows, batch=4):
        """AI probability for each window (a list of BPE tokens, at most max_tokens long)."""
        np = self.numpy
        out = [0.0] * len(windows)
        order = sorted(range(len(windows)), key=lambda k: len(windows[k]))
        for start in range(0, len(order), batch):
            ids = order[start:start + batch]
            rows = [['<s>'] + windows[k][:self.max_tokens] + ['</s>'] for k in ids]
            states = self.encoder.forward_batch(rows, token_type_ids=[[0] * len(r) for r in rows])
            first = np.array(states.last_hidden_state)[:, 0, :]
            hidden = np.tanh(first @ self.head['dense_weight'].T + self.head['dense_bias'])
            logits = hidden @ self.head['out_weight'].T + self.head['out_bias']
            logits -= logits.max(axis=1, keepdims=True)
            probs = np.exp(logits) / np.exp(logits).sum(axis=1, keepdims=True)
            for k, p in zip(ids, probs[:, self.ai]):
                out[k] = float(p)
        return out


WINDOW_TOKENS = 400        # paragraphs are scored together in windows of about this many tokens


def paragraph_spans(text):
    """(start, end) of each non-blank line or block of the text, in order."""
    spans, start = [], None
    for k, c in enumerate(text + '\n'):
        if c == '\n':
            if start is not None and text[start:k].strip():
                spans.append((start, k))
            start = None
        elif start is None:
            start = k
    return spans


def detect(model, text, progress=None):
    """The detector's reading of a text: an AI probability for each paragraph (paragraphs are grouped into windows
    of about WINDOW_TOKENS tokens; a longer one is split into equal parts) and for the whole text (the windows'
    average, weighted by their length). Returns {'score', 'paragraphs': [{'start', 'end', 'score'}], 'tokens'}."""
    spans = paragraph_spans(text)
    counts = [len(model.tokens(text[a:b])) for a, b in spans]
    windows = []        # (paragraph indexes, token list)
    group, size = [], 0

    def close():
        nonlocal group, size
        if group:
            windows.append((group, model.tokens(' '.join(text[spans[k][0]:spans[k][1]] for k in group))))
        group, size = [], 0

    for k, n in enumerate(counts):
        if n > model.max_tokens:
            close()
            tokens = model.tokens(text[spans[k][0]:spans[k][1]])
            parts = -(-len(tokens) // WINDOW_TOKENS)
            step = -(-len(tokens) // parts)
            for p in range(parts):
                windows.append(([k], tokens[p * step:(p + 1) * step]))
            continue
        if group and size + n > WINDOW_TOKENS:
            close()
        group.append(k)
        size += n
    close()

    scores = []
    for start in range(0, len(windows), 4):
        scores += model.score_tokens([w[1][:model.max_tokens] for w in windows[start:start + 4]])
        if progress:
            progress(min(len(windows), start + 4) / len(windows))
    para_sum, para_weight = [0.0] * len(spans), [0] * len(spans)
    total, weight = 0.0, 0
    for (members, tokens), score in zip(windows, scores):
        n = min(len(tokens), model.max_tokens)
        total += score * n
        weight += n
        for k in members:
            para_sum[k] += score * n
            para_weight[k] += n
    return {'score': total / weight if weight else 0.0, 'tokens': weight,
            'paragraphs': [{'start': a, 'end': b, 'score': para_sum[k] / para_weight[k] if para_weight[k] else 0.0}
                           for k, (a, b) in enumerate(spans)]}


class GrammarModel(paraphraser.Model):
    """The T5 grammar model: each sentence back, corrected (unchanged when it is already fine)."""

    def correct(self, sentences, beam=2):
        encoded = [self.source(s) for s in sentences]
        usable = [k for k, tokens in enumerate(encoded) if len(tokens) <= paraphraser.MAX_TOKENS]
        results = self.translator.translate_batch([encoded[k] for k in usable], beam_size=beam, max_batch_size=16,
                                                  max_decoding_length=paraphraser.MAX_TOKENS + 16) if usable else []
        out = list(sentences)
        for k, r in zip(usable, results):
            out[k] = self.sp.decode(r.hypotheses[0]).strip()
        return out


class _Lazy:
    """A model loaded on first use, dropped after IDLE_SECONDS unused; a failed load is remembered."""

    def __init__(self, name, path, factory, marker='model.bin'):
        self.name, self.path, self.factory, self.marker = name, path, factory, marker
        self.model, self.failed, self.last_used, self.users = None, False, 0.0, 0

    def available(self):
        return (not self.failed and os.path.isfile(os.path.join(self.path, self.marker))
                and os.path.isfile(os.path.join(self.path, 'humanizer.json')))

    @contextmanager
    def use(self):
        with _load_lock:
            if self.model is None:
                if self.failed:
                    raise RuntimeError(f'{self.name} unavailable')
                started = time.monotonic()
                try:
                    self.model = self.factory(self.path)
                except Exception as e:
                    self.failed = True
                    logger.error('%s failed to load from %s: %s', self.name, self.path, type(e).__name__)
                    raise
                logger.info('%s loaded in %.1f s', self.name, time.monotonic() - started)
                _start_reaper()
            self.users += 1
            model = self.model
        try:
            yield model
        finally:
            with _load_lock:
                self.users -= 1
                self.last_used = time.monotonic()

    def drop_if_idle(self, now):
        with _load_lock:
            if self.model is not None and self.users == 0 and now - self.last_used >= IDLE_SECONDS:
                self.model = None
                logger.info('%s unloaded after %d idle seconds', self.name, IDLE_SECONDS)


detector = _Lazy('AI detector model', DETECTOR_DIR, Detector)
grammar = _Lazy('Grammar model', GRAMMAR_DIR, GrammarModel)

_reaper_started = False


def _start_reaper():
    """(Called under _load_lock.) A daemon thread that drops idle models, started with the first load."""
    global _reaper_started
    if _reaper_started:
        return
    _reaper_started = True

    def reap():
        while True:
            time.sleep(min(60, max(1, IDLE_SECONDS / 4)))
            now = time.monotonic()
            for lazy in (detector, grammar):
                lazy.drop_if_idle(now)
    threading.Thread(target=reap, daemon=True, name='tool-model-reaper').start()


def waiting():
    """Heavy checks waiting for their turn now (shown as "queued")."""
    return _waiting


@contextmanager
def heavy_slot(timeout=None):
    """Run one heavy check at a time. Raises TimeoutError if the slot isn't free within `timeout` seconds."""
    global _waiting
    with _waiting_lock:
        _waiting += 1
    try:
        got = _heavy.acquire(timeout=HEAVY_WAIT if timeout is None else timeout)
    finally:
        with _waiting_lock:
            _waiting -= 1
    if not got:
        raise TimeoutError('busy')
    try:
        yield
    finally:
        _heavy.release()
