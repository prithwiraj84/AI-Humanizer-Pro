"""
Build the plagiarism checker's built-in index (data/plagiarism/) from arXiv's paper abstracts. Run it on a PC, not
on the server. Then upload plagiarism.zip by SFTP into data/; start.py unpacks it.

The arXiv metadata snapshot (CC0) is on Hugging Face as the dataset "librarian-bots/arxiv-metadata-snapshot" (parquet
files with id, title, authors_parsed, versions, abstract and more). Download it first, about 2.6 GB, for example:
    python -c "from huggingface_hub import snapshot_download; snapshot_download('librarian-bots/arxiv-metadata-snapshot',
               repo_type='dataset', local_dir='arxiv', allow_patterns=['README.md', 'data/*.parquet'])"
A JSON-lines file with {id, title, authors, year, abstract} per line works too (used by the tests).

The index holds no text: only fingerprints (plagiarism.py explains them) and each paper's id, title, first authors and
year, with a link back to arXiv as arXiv asks. Fingerprints found in more than --max-df papers are dropped. They are
stock phrases ("in this paper we propose a novel ..."), and matching them proves nothing. If the index would exceed
--max-mb, fingerprints are thinned out by hash value, the same way for every paper, until it fits.

Layout: offsets.u32 (start of each hash bucket), rem.u16 (the rest of each hash), docs.u8 (3-byte paper number),
meta.bin + meta.idx (zlib blocks of JSON lines), index.json.

usage: python scripts/build_plagiarism_index.py ARXIV_DIR_OR_JSONL [--out DIR] [--max-mb 300] [--w 16] [--zip]
"""
import argparse
import glob
import json
import os
import re
import sys
import time
import zipfile
import zlib
from datetime import datetime, timezone
from multiprocessing import Pool

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import plagiarism  # noqa: E402

BUCKET_BITS = 20
META_BLOCK = 256


def _authors(parsed, raw):
    names = []
    for item in (parsed or [])[:3]:
        if item and item[0]:
            names.append(' '.join(x for x in (item[1] if len(item) > 1 else '', item[0]) if x).strip())
    if not names and raw:
        names = [a.strip() for a in re.split(r',| and ', raw)[:3] if a.strip()]
    more = len(parsed or []) > 3 or (raw and raw.count(',') >= 3)
    return ', '.join(names) + (' et al.' if more else '')


def read_rows(source):
    """(id, title, authors, year, abstract) for every paper."""
    if source.endswith('.jsonl'):
        with open(source, encoding='utf-8') as f:
            for line in f:
                r = json.loads(line)
                yield r['id'], r.get('title') or '', _authors(None, r.get('authors') or ''), r.get('year'), r.get('abstract') or ''
        return
    import pyarrow.parquet as pq
    files = sorted(glob.glob(os.path.join(source, 'data', '*.parquet')) or glob.glob(os.path.join(source, '*.parquet')))
    for path in files:
        table = pq.read_table(path, columns=['id', 'title', 'authors', 'authors_parsed', 'versions', 'abstract'])
        cols = {name: table.column(name).to_pylist() for name in table.column_names}
        for k in range(table.num_rows):
            versions = cols['versions'][k] or []
            m = re.search(r'\b(19|20)\d\d\b', (versions[0] or {}).get('created') or '') if versions else None
            yield (cols['id'][k], cols['title'][k] or '', _authors(cols['authors_parsed'][k], cols['authors'][k]),
                   int(m.group(0)) if m else None, cols['abstract'][k] or '')
        print(f'  read {os.path.basename(path)}', flush=True)


def fingerprint(job):
    """Unique winnowed fingerprints of each abstract in a batch: [(position in batch, hashes as uint32)]."""
    import numpy as np
    w, batch = job
    out = []
    for pos, abstract in batch:
        words, _where = plagiarism.meaning_stream(plagiarism.tokenize(abstract))
        hashes = plagiarism.gram_hashes(words)
        if not len(hashes):
            continue
        picks = plagiarism.winnow(hashes, w)
        out.append((pos, np.unique(hashes[picks]).astype(np.uint32)))
    return out


def main():
    import numpy as np
    parser = argparse.ArgumentParser()
    parser.add_argument('source')
    parser.add_argument('--out', default=os.path.join(os.path.dirname(HERE), 'data', 'plagiarism'))
    parser.add_argument('--max-mb', type=float, default=300)
    parser.add_argument('--w', type=int, default=16, help='winnowing window (larger = smaller index)')
    parser.add_argument('--max-df', type=int, default=25)
    parser.add_argument('--min-words', type=int, default=40)
    parser.add_argument('--max-docs', type=int, default=0)
    parser.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    parser.add_argument('--zip', action='store_true', help='also write plagiarism.zip next to the folder')
    args = parser.parse_args()
    started = time.time()
    plagiarism._synonyms()

    # 1. papers and their metadata
    meta, abstracts = [], []
    for pid, title, authors, year, abstract in read_rows(args.source):
        abstract = ' '.join(abstract.split())
        if len(abstract.split()) < args.min_words:
            continue
        meta.append({'id': pid, 'title': ' '.join(title.split())[:200], 'authors': authors[:160], 'year': year})
        abstracts.append(abstract)
        if args.max_docs and len(meta) >= args.max_docs:
            break
    n_docs = len(meta)
    if n_docs >= 1 << 24:
        sys.exit('Too many papers for 3-byte numbers')
    print(f'{n_docs:,} papers ({time.time() - started:.0f} s)', flush=True)

    # 2. fingerprints, in parallel
    jobs, size = [], 2000
    for k in range(0, n_docs, size):
        jobs.append((args.w, [(i, abstracts[i]) for i in range(k, min(n_docs, k + size))]))
    hashes_parts, docs_parts = [], []
    done = 0
    with Pool(args.workers) if args.workers > 1 else _Serial() as pool:
        for result in pool.imap_unordered(fingerprint, jobs, chunksize=1):
            for pos, hs in result:
                hashes_parts.append(hs)
                docs_parts.append(np.full(len(hs), pos, dtype=np.uint32))
            done += 1
            if done % 100 == 0:
                print(f'  {done * size:,} papers fingerprinted ({time.time() - started:.0f} s)', flush=True)
    del abstracts
    hashes = np.concatenate(hashes_parts) if hashes_parts else np.zeros(0, np.uint32)
    docs = np.concatenate(docs_parts) if docs_parts else np.zeros(0, np.uint32)
    del hashes_parts, docs_parts
    print(f'{len(hashes):,} fingerprints', flush=True)

    # 3. drop stock phrases
    unique, counts = np.unique(hashes, return_counts=True)
    common = unique[counts > args.max_df]
    keep = ~np.isin(hashes, common)
    hashes, docs = hashes[keep], docs[keep]
    print(f'{len(common):,} stock-phrase fingerprints dropped; {len(hashes):,} left', flush=True)

    # 4. metadata blocks
    meta_blocks, meta_idx, at = [], [0], 0
    for k in range(0, n_docs, META_BLOCK):
        block = zlib.compress('\n'.join(json.dumps(m, ensure_ascii=False, separators=(',', ':'))
                                        for m in meta[k:k + META_BLOCK]).encode('utf-8'), 9)
        meta_blocks.append(block)
        at += len(block)
        meta_idx.append(at)
    meta_bytes = at + 8 * len(meta_idx)

    # 5. fit the budget: thin out by hash value
    budget = args.max_mb * 1024 * 1024 - meta_bytes - 4 * ((1 << BUCKET_BITS) + 1) - 4096
    per_print = 5
    thin = 1
    while len(hashes) * per_print / thin > budget and thin < 64:
        thin += 1
    if thin > 1:
        mixed = (hashes.astype(np.uint64) * np.uint64(2654435761)) & np.uint64(0xFFFFFFFF)
        keep = (mixed % np.uint64(thin)) == 0
        hashes, docs = hashes[keep], docs[keep]
        print(f'thinned 1/{thin} to fit {args.max_mb} MB: {len(hashes):,} fingerprints', flush=True)

    # 6. write
    os.makedirs(args.out, exist_ok=True)
    order = np.lexsort((docs, hashes))
    hashes, docs = hashes[order], docs[order]
    buckets = (hashes >> np.uint32(32 - BUCKET_BITS)).astype(np.int64)
    offsets = np.searchsorted(buckets, np.arange((1 << BUCKET_BITS) + 1), side='left').astype(np.uint32)
    offsets.tofile(os.path.join(args.out, 'offsets.u32'))
    (hashes & np.uint32((1 << (32 - BUCKET_BITS)) - 1)).astype(np.uint16).tofile(os.path.join(args.out, 'rem.u16'))
    packed = np.empty(len(docs) * 3, dtype=np.uint8)
    packed[0::3] = docs & 0xFF
    packed[1::3] = (docs >> 8) & 0xFF
    packed[2::3] = (docs >> 16) & 0xFF
    packed.tofile(os.path.join(args.out, 'docs.u8'))
    with open(os.path.join(args.out, 'meta.bin'), 'wb') as f:
        for block in meta_blocks:
            f.write(block)
    np.array(meta_idx, dtype=np.uint64).tofile(os.path.join(args.out, 'meta.idx'))
    info = {
        'name': 'AI Humanizer plagiarism index', 'built': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        'docs': n_docs, 'fingerprints': int(len(hashes)), 'k': plagiarism.K, 'w': args.w, 'thin': thin,
        'max_df': args.max_df, 'bucket_bits': BUCKET_BITS, 'meta_block': META_BLOCK,
        'guaranteed_words': plagiarism.K + args.w - 1 if thin == 1 else None,
        'sources': [{'name': 'arXiv', 'what': 'paper abstracts', 'docs': n_docs, 'license': 'metadata CC0 1.0',
                     'link': 'https://arxiv.org'}],
    }
    with open(os.path.join(args.out, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(info, f, indent=1)
    total = sum(os.path.getsize(os.path.join(args.out, n)) for n in os.listdir(args.out))
    print(f'index: {total / 1024 / 1024:.1f} MB in {args.out} ({time.time() - started:.0f} s)', flush=True)

    if args.zip:
        target = os.path.join(os.path.dirname(os.path.abspath(args.out)), 'plagiarism.zip')
        with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
            for name in sorted(os.listdir(args.out)):
                z.write(os.path.join(args.out, name), f'plagiarism/{name}')
        print(f'zip: {os.path.getsize(target) / 1024 / 1024:.1f} MB -> {target}')


class _Serial:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @staticmethod
    def imap_unordered(fn, jobs, chunksize=1):
        return map(fn, jobs)


if __name__ == '__main__':
    main()
