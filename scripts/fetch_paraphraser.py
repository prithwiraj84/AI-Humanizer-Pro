"""
Installs the optional models and the plagiarism index from their zips:
  data/paraphraser.zip   -> data/paraphraser/    (the T5 paraphraser; or downloaded from PARAPHRASER_URL)
  data/backtranslate.zip -> data/backtranslate/  (optional back-translation; or from BACKTRANSLATE_URL)
  data/entailment.zip    -> data/entailment/     (optional meaning check; or from ENTAILMENT_URL)
  data/detector.zip      -> data/detector/       (the AI detector; or from DETECTOR_URL)
  data/grammar.zip       -> data/grammar/        (the grammar checker's deep check; or from GRAMMAR_URL)
  data/plagiarism.zip    -> data/plagiarism/     (the plagiarism checker's paper index; or from PLAGIARISM_URL)
The models come from scripts/build_paraphraser.py --zip (with --detector, --grammar) and the index from
scripts/build_plagiarism_index.py --zip. PARAPHRASER_DIR, BACKTRANSLATE_DIR, ENTAILMENT_DIR, DETECTOR_DIR,
GRAMMAR_DIR and PLAGIARISM_DIR move the installed folders, as they do for the app.
An uploaded zip is unpacked, checked and swapped in (replacing one already installed), then deleted to free the
disk space. A zip is left alone, with a message, if unpacking it would leave less than MIN_FREE_MB (default 150)
of disk free. start.py runs this at every start; it can also be run by hand:
    python scripts/fetch_paraphraser.py

It never stops the app from starting: without a model, its feature simply isn't offered.
"""
import json
import os
import shutil
import sys
import urllib.request
import zipfile

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
# (folder, environment variable that moves it, environment variable with a download link)
MODELS = [('paraphraser', 'PARAPHRASER_DIR', 'PARAPHRASER_URL'), ('backtranslate', 'BACKTRANSLATE_DIR', 'BACKTRANSLATE_URL'),
          ('entailment', 'ENTAILMENT_DIR', 'ENTAILMENT_URL'), ('detector', 'DETECTOR_DIR', 'DETECTOR_URL'),
          ('grammar', 'GRAMMAR_DIR', 'GRAMMAR_URL'), ('plagiarism', 'PLAGIARISM_DIR', 'PLAGIARISM_URL')]
LABELS = {'paraphraser': 'Deep Rewrite model', 'backtranslate': 'Back-translation models', 'entailment': 'Meaning-check model',
          'detector': 'AI detector model', 'grammar': 'Grammar model', 'plagiarism': 'Plagiarism index'}
OFF_MESSAGES = {'paraphraser': 'Deep Rewrite stays off', 'detector': "the AI detector page says it isn't installed",
                'plagiarism': 'the plagiarism checker compares only with your sources and documents checked on the site'}
INDEX_FILES = ('offsets.u32', 'rem.u16', 'docs.u8', 'meta.bin', 'meta.idx')


def min_free_bytes():
    try:
        return max(0, int(os.environ.get('MIN_FREE_MB', '150') or 150)) * 1024 * 1024
    except ValueError:
        return 150 * 1024 * 1024


def complete(name, path):
    """True if `path` holds every file paraphraser.py loads for this model."""
    try:
        if name == 'plagiarism':
            with open(os.path.join(path, 'index.json'), encoding='utf-8') as f:
                info = json.load(f)
            return info.get('docs', 0) > 0 and all(os.path.isfile(os.path.join(path, n)) for n in INDEX_FILES)
        with open(os.path.join(path, 'humanizer.json'), encoding='utf-8') as f:
            info = json.load(f)
        if name in ('paraphraser', 'grammar'):
            return all(os.path.isfile(os.path.join(path, n)) for n in ('model.bin', info['tokenizer_file']))
        if name == 'detector':
            return isinstance(info['ai'], int) and all(
                os.path.isfile(os.path.join(path, n)) for n in ('model.bin', 'head.npz', 'merges.txt', 'vocabulary.json'))
        if name == 'entailment':
            return isinstance(info['entailment'], int) and all(
                os.path.isfile(os.path.join(path, n)) for n in ('model.bin', 'head.npz', 'merges.txt', 'vocabulary.json'))
        return bool(info['pivots']) and all(
            os.path.isfile(os.path.join(path, pivot[direction], n))
            for pivot in info['pivots'] for direction in ('forward', 'back')
            for n in ('model.bin', 'source.spm', 'target.spm'))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def unpack(name, archive, work, out_dir):
    """Unpack `archive` in `work`, check it, and swap it in for `out_dir`."""
    unpacked = os.path.join(work, 'model')
    with zipfile.ZipFile(archive) as z:
        for entry in z.namelist():      # refuse paths that would land outside the folder
            if entry.startswith(('/', '\\')) or ':' in entry or '..' in entry.replace('\\', '/').split('/'):
                raise ValueError(f'unsafe path in archive: {entry}')
        need = sum(i.file_size for i in z.infolist())
        free = shutil.disk_usage(work).free
        if free - need < min_free_bytes():
            raise LowDisk(f'unpacking needs {need / 2**20:.0f} MB and would leave {max(0, free - need) / 2**20:.0f} MB free '
                          f'(at least {min_free_bytes() / 2**20:.0f} MB must stay free); free some space and restart')
        z.extractall(unpacked)
    root = unpacked
    if not complete(name, root):
        # a zip made from the folder itself holds it as its only entry
        inside = [os.path.join(unpacked, e) for e in os.listdir(unpacked)]
        if len(inside) == 1 and os.path.isdir(inside[0]) and complete(name, inside[0]):
            root = inside[0]
        else:
            raise ValueError('the archive is missing model files (see scripts/build_paraphraser.py --zip)')
    old = os.path.join(work, 'old')
    if os.path.exists(out_dir):
        os.replace(out_dir, old)        # same volume: a rename, so the swap is quick
    try:
        shutil.move(root, out_dir)
    except Exception:
        if os.path.exists(old) and not os.path.exists(out_dir):
            os.replace(old, out_dir)    # put the model that was there back
        raise


class LowDisk(Exception):
    pass


def install(name, dir_variable, url_variable):
    out_dir = os.environ.get(dir_variable) or os.path.join(DATA_DIR, name)
    uploaded = os.path.join(DATA_DIR, name + '.zip')
    # Work next to the destination (some hosts give /tmp only ~100 MB of memory), in a folder with a fixed name
    # so an install cut short is cleared away at the next start
    work = os.path.join(os.path.dirname(os.path.abspath(out_dir)), '.installing-' + name)
    shutil.rmtree(work, ignore_errors=True)
    url = os.environ.get(url_variable, '').strip()
    if not os.path.isfile(uploaded) and (complete(name, out_dir) or not url):
        if not complete(name, out_dir) and name in OFF_MESSAGES:
            print(f'No {LABELS[name]} (upload data/{name}.zip or set {url_variable}); {OFF_MESSAGES[name]}', file=sys.stderr)
        return
    try:
        os.makedirs(work)
        if os.path.isfile(uploaded):
            unpack(name, uploaded, work, out_dir)
            os.remove(uploaded)
        else:
            archive = os.path.join(work, name + '.zip')
            request = urllib.request.Request(url, headers={'User-Agent': 'ai-humanizer-model-fetch/1.0'})
            with urllib.request.urlopen(request, timeout=300) as response, open(archive, 'wb') as out:
                shutil.copyfileobj(response, out)
            unpack(name, archive, work, out_dir)
        print(f'{LABELS[name]} installed in {out_dir}')
    except LowDisk as e:
        print(f'Not installing data/{name}.zip yet: {e}', file=sys.stderr)
    except Exception as e:
        print(f'Could not install the {name} zip: {e}', file=sys.stderr)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    for name, dir_variable, url_variable in MODELS:
        install(name, dir_variable, url_variable)


if __name__ == '__main__':
    main()
