"""
Build data/spelling_extra.txt.gz: technical and newer words the SCOWL list lacks (convolutional, neuromorphic,
cohomology, ...), taken from arXiv's paper abstracts (the metadata snapshot is CC0). Run once on a PC, not on the
server.

A word is kept if it is written in lower case in at least --min-docs abstracts and isn't a likely misspelling: a
word one edit away that is --typo-ratio times more common rules it out ("recieve" next to "receive").

usage: python scripts/build_spelling_extra.py ARXIV_DIR [--min-docs 20] [--exclude ids.jsonl]
ARXIV_DIR holds the parquet files of the Hugging Face dataset "arxiv-community/arxiv_dataset" style snapshot (columns
id, abstract). Needs pyarrow.
"""
import argparse
import glob
import gzip
import json
import os
import re
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), 'data')
LETTERS = 'abcdefghijklmnopqrstuvwxyz'
WORD = re.compile(r"(?<![\w$\\-])[a-z]{3,24}(?![\w$])")


def edits1(word):
    splits = [(word[:k], word[k:]) for k in range(len(word) + 1)]
    return set([a + b[1:] for a, b in splits if b] + [a + b[1] + b[0] + b[2:] for a, b in splits if len(b) > 1]
               + [a + c + b[1:] for a, b in splits if b for c in LETTERS] + [a + c + b for a, b in splits for c in LETTERS])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('arxiv')
    parser.add_argument('--min-docs', type=int, default=20)
    parser.add_argument('--typo-ratio', type=float, default=30)
    parser.add_argument('--exclude', help='JSON lines with "id" fields to leave out (held-out test texts)')
    parser.add_argument('--out', default=os.path.join(DATA, 'spelling_extra.txt.gz'))
    args = parser.parse_args()
    import pyarrow.parquet as pq

    exclude = set()
    if args.exclude:
        with open(args.exclude, encoding='utf-8') as f:
            exclude = {json.loads(line)['id'] for line in f if line.strip()}
    with gzip.open(os.path.join(DATA, 'spelling_words.txt.gz'), 'rt', encoding='utf-8') as f:
        scowl = {line.strip().lower() for line in f if line.strip()}

    docs = Counter()
    papers = 0
    for path in sorted(glob.glob(os.path.join(args.arxiv, 'data', '*.parquet')) or glob.glob(os.path.join(args.arxiv, '*.parquet'))):
        table = pq.read_table(path, columns=['id', 'abstract'])
        for pid, abstract in zip(table.column('id').to_pylist(), table.column('abstract').to_pylist()):
            if not abstract or pid in exclude:
                continue
            papers += 1
            docs.update(set(WORD.findall(abstract)))
        print(os.path.basename(path), papers, len(docs), flush=True)

    candidates = {w: n for w, n in docs.items() if n >= args.min_docs and w not in scowl}
    kept = []
    for w, n in candidates.items():
        rival = max((docs.get(v, 0) for v in edits1(w) if v in scowl or v in candidates), default=0)
        if rival < n * args.typo_ratio:
            kept.append(w)
    kept.sort()
    with gzip.open(args.out, 'wt', encoding='utf-8', newline='\n', compresslevel=9) as f:
        f.write(f'# Words from {papers:,} arXiv abstracts (metadata CC0), in at least {args.min_docs} of them, not in SCOWL 60.\n')
        f.write('\n'.join(kept) + '\n')
    print(f'{len(candidates)} candidates, {len(kept)} kept -> {args.out}')


if __name__ == '__main__':
    sys.exit(main())
