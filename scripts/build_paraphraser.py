"""
Builds the optional Deep Rewrite models in CTranslate2's 8-bit format:
  data/paraphraser/     the T5 paraphraser (~225 MB), needed for Deep Rewrite
  data/backtranslate/   with --backtranslate: OPUS-MT translation models for back-translation through
                        another language (~150 MB per language), a second, human-trained source of rewrites
  data/entailment/      with --entailment: a small entailment model (~88 MB), Deep Rewrite's meaning check
  data/detector/        with --detector: the AI detector's classifier (~125 MB), for the AI detector page
  data/grammar/         with --grammar: a small grammar-correction model (~32 MB), for the grammar checker

Run it once on a computer with a few GB of free disk (it downloads PyTorch and the original models);
the server only needs the results plus the small ctranslate2 and sentencepiece packages:
    pip install torch --index-url https://download.pytorch.org/whl/cpu
    pip install "transformers<5" ctranslate2 sentencepiece
    python scripts/build_paraphraser.py                       # writes data/paraphraser/
    python scripts/build_paraphraser.py --backtranslate       # also writes data/backtranslate/ (French)
    python scripts/build_paraphraser.py --backtranslate --entailment --zip
    python scripts/build_paraphraser.py --skip-t5 --entailment --zip     # only the meaning check
    python scripts/build_paraphraser.py --skip-t5 --detector --grammar --zip

--zip also packs each folder as data/<name>.zip. Copy the folders to the server, or upload the zips to the
server's data folder (start.py unpacks them), or host the zips and set PARAPHRASER_URL / BACKTRANSLATE_URL /
ENTAILMENT_URL / DETECTOR_URL / GRAMMAR_URL so start.py downloads them. --skip-t5 leaves the T5 paraphraser as it is.
--data-dir writes somewhere other than data/; --detector-src / --grammar-src read local copies of the models.

Models and licences (MODEL_LICENSE.txt in each folder):
- humarin/chatgpt_paraphraser_on_T5_base: OpenRAIL; its use restrictions apply to everyone who uses it.
- Helsinki-NLP/opus-mt-en-<lang> and opus-mt-<lang>-en (OPUS-MT, University of Helsinki): CC-BY 4.0,
  which requires credit to the authors when the models are used or shared.
- cross-encoder/nli-MiniLM2-L6-H768 (sentence-transformers): Apache License 2.0.
- fakespot-ai/roberta-base-ai-text-detection-v1 (Mozilla Fakespot): Apache License 2.0.
- visheratin/t5-efficient-mini-grammar-correction: MIT; trained on Google's C4_200M synthetic data (CC BY 4.0),
  fine-tuned from google/t5-efficient-mini (Apache License 2.0), whose sentencepiece vocabulary it uses.
"""
import argparse
import json
import os
import shutil

import ctranslate2

T5_MODEL = 'humarin/chatgpt_paraphraser_on_T5_base'
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')

T5_LICENSE = f"""Deep Rewrite model: {T5_MODEL}
Converted to CTranslate2 (8-bit) by scripts/build_paraphraser.py.

License: OpenRAIL. The model card and license terms, including the use restrictions that apply to
anyone using or redistributing the model, are at https://huggingface.co/{T5_MODEL}
"""

OPUS_LICENSE = """Back-translation models: {models}
OPUS-MT by the Language Technology Research Group, University of Helsinki (Tiedemann & Thottingal,
"OPUS-MT - Building open translation services for the World", EAMT 2020): https://github.com/Helsinki-NLP/Opus-MT
Converted to CTranslate2 (8-bit) by scripts/build_paraphraser.py; not otherwise changed.

License: Creative Commons Attribution 4.0 International (CC BY 4.0): https://creativecommons.org/licenses/by/4.0/
"""

NLI_MODEL = 'cross-encoder/nli-MiniLM2-L6-H768'
NLI_LICENSE = f"""Meaning check model: {NLI_MODEL}
A cross-encoder for natural language inference by the sentence-transformers project, distilled from
RoBERTa-large (MiniLMv2). Converted to CTranslate2 (8-bit) by scripts/build_paraphraser.py, with its
classification head stored in head.npz; not otherwise changed.

License: Apache License 2.0: https://www.apache.org/licenses/LICENSE-2.0
Model card: https://huggingface.co/{NLI_MODEL}
"""

DETECTOR_MODEL = 'fakespot-ai/roberta-base-ai-text-detection-v1'
DETECTOR_LICENSE = f"""AI detector model: {DETECTOR_MODEL}
A RoBERTa-base classifier of human-written vs AI-generated English text, by Mozilla's Fakespot team.
Converted to CTranslate2 (8-bit) by scripts/build_paraphraser.py, with its classification head stored in
head.npz; not otherwise changed. Its scores are shown as they come; they are not proof of authorship.

License: Apache License 2.0: https://www.apache.org/licenses/LICENSE-2.0
Model card: https://huggingface.co/{DETECTOR_MODEL}
"""

GRAMMAR_MODEL = 'visheratin/t5-efficient-mini-grammar-correction'
GRAMMAR_VOCAB = 'google/t5-efficient-mini'
GRAMMAR_LICENSE = f"""Grammar model: {GRAMMAR_MODEL}
T5-Efficient-MINI fine-tuned for English grammar correction on a subset of Google's C4_200M synthetic dataset
(CC BY 4.0: https://github.com/google-research-datasets/C4_200M-synthetic-dataset-for-grammatical-error-correction).
Converted to CTranslate2 (8-bit) by scripts/build_paraphraser.py; not otherwise changed. The sentencepiece
vocabulary (spiece.model) is the base model's, {GRAMMAR_VOCAB} (Apache License 2.0).

License: MIT: https://huggingface.co/{GRAMMAR_MODEL}
"""


def folder_size(path):
    return sum(os.path.getsize(os.path.join(root, f)) for root, _, files in os.walk(path) for f in files) / 1e6


def pack(path):
    archive = shutil.make_archive(path, 'zip', path)
    print(f'Packed as {archive} ({os.path.getsize(archive) / 1e6:.0f} MB)')


def build_t5(out):
    converter = ctranslate2.converters.TransformersConverter(T5_MODEL, copy_files=['spiece.model'])
    converter.convert(out, quantization='int8', force=True)
    with open(os.path.join(out, 'humanizer.json'), 'w', encoding='utf-8') as f:
        json.dump({'name': T5_MODEL, 'license': 'OpenRAIL', 'prefix': 'paraphrase: ',
                   'tokenizer': 'sentencepiece', 'tokenizer_file': 'spiece.model'}, f, indent=2)
    with open(os.path.join(out, 'MODEL_LICENSE.txt'), 'w', encoding='utf-8') as f:
        f.write(T5_LICENSE)
    print(f'Deep Rewrite model written to {out} ({folder_size(out):.0f} MB)')


def build_backtranslation(out, pivots):
    os.makedirs(out, exist_ok=True)
    models, entries = [], []
    for lang in pivots:
        for name in (f'en-{lang}', f'{lang}-en'):
            repo = f'Helsinki-NLP/opus-mt-{name}'
            converter = ctranslate2.converters.TransformersConverter(repo, copy_files=['source.spm', 'target.spm'])
            converter.convert(os.path.join(out, name), quantization='int8', force=True)
            models.append(repo)
        entries.append({'lang': lang, 'forward': f'en-{lang}', 'back': f'{lang}-en'})
    with open(os.path.join(out, 'humanizer.json'), 'w', encoding='utf-8') as f:
        json.dump({'license': 'CC-BY-4.0', 'models': models, 'pivots': entries}, f, indent=2)
    with open(os.path.join(out, 'MODEL_LICENSE.txt'), 'w', encoding='utf-8') as f:
        f.write(OPUS_LICENSE.format(models=', '.join(models)))
    print(f'Back-translation models written to {out} ({folder_size(out):.0f} MB)')


def build_entailment(out):
    """The encoder in CTranslate2's format; its classification head (dense, tanh, projection on the first token's
    state) as numbers in head.npz, which paraphraser.Entailer applies."""
    import numpy
    from transformers import AutoModelForSequenceClassification
    converter = ctranslate2.converters.TransformersConverter(NLI_MODEL, copy_files=['vocab.json', 'merges.txt'])
    converter.convert(out, quantization='int8', force=True)
    model = AutoModelForSequenceClassification.from_pretrained(NLI_MODEL)
    head = model.classifier
    numpy.savez(os.path.join(out, 'head.npz'),
                dense_weight=head.dense.weight.detach().numpy(), dense_bias=head.dense.bias.detach().numpy(),
                out_weight=head.out_proj.weight.detach().numpy(), out_bias=head.out_proj.bias.detach().numpy())
    labels = {label.lower(): int(k) for k, label in model.config.id2label.items()}
    with open(os.path.join(out, 'humanizer.json'), 'w', encoding='utf-8') as f:
        json.dump({'name': NLI_MODEL, 'license': 'Apache-2.0', 'tokenizer': 'byte-level BPE',
                   'labels': labels, 'entailment': labels['entailment']}, f, indent=2)
    with open(os.path.join(out, 'MODEL_LICENSE.txt'), 'w', encoding='utf-8') as f:
        f.write(NLI_LICENSE)
    print(f'Meaning check model written to {out} ({folder_size(out):.0f} MB)')


def build_detector(out, source=DETECTOR_MODEL):
    """Like build_entailment: the RoBERTa encoder in CTranslate2's format, the classification head in head.npz,
    which paraphraser.Detector applies."""
    import numpy
    from transformers import AutoModelForSequenceClassification
    converter = ctranslate2.converters.TransformersConverter(source, copy_files=['vocab.json', 'merges.txt'])
    converter.convert(out, quantization='int8', force=True)
    model = AutoModelForSequenceClassification.from_pretrained(source)
    head = model.classifier
    numpy.savez(os.path.join(out, 'head.npz'),
                dense_weight=head.dense.weight.detach().numpy(), dense_bias=head.dense.bias.detach().numpy(),
                out_weight=head.out_proj.weight.detach().numpy(), out_bias=head.out_proj.bias.detach().numpy())
    labels = {label.lower(): int(k) for k, label in model.config.id2label.items()}
    with open(os.path.join(out, 'humanizer.json'), 'w', encoding='utf-8') as f:
        json.dump({'name': DETECTOR_MODEL, 'license': 'Apache-2.0', 'tokenizer': 'byte-level BPE',
                   'labels': labels, 'ai': labels['ai'], 'max_tokens': 510}, f, indent=2)
    with open(os.path.join(out, 'MODEL_LICENSE.txt'), 'w', encoding='utf-8') as f:
        f.write(DETECTOR_LICENSE)
    print(f'AI detector model written to {out} ({folder_size(out):.0f} MB)')


def build_grammar(out, source=GRAMMAR_MODEL, vocab=None):
    """The T5 grammar model in CTranslate2's format, with the base model's sentencepiece file (paraphraser.Model
    reads it). The model takes a sentence as it is, with no prefix, and returns it corrected."""
    converter = ctranslate2.converters.TransformersConverter(source)
    converter.convert(out, quantization='int8', force=True)
    if vocab is None:
        from huggingface_hub import hf_hub_download
        vocab = hf_hub_download(GRAMMAR_VOCAB, 'spiece.model')
    shutil.copyfile(vocab, os.path.join(out, 'spiece.model'))
    with open(os.path.join(out, 'humanizer.json'), 'w', encoding='utf-8') as f:
        json.dump({'name': GRAMMAR_MODEL, 'license': 'MIT', 'prefix': '',
                   'tokenizer': 'sentencepiece', 'tokenizer_file': 'spiece.model'}, f, indent=2)
    with open(os.path.join(out, 'MODEL_LICENSE.txt'), 'w', encoding='utf-8') as f:
        f.write(GRAMMAR_LICENSE)
    print(f'Grammar model written to {out} ({folder_size(out):.0f} MB)')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    parser.add_argument('--zip', action='store_true', help='also pack each folder as data/<name>.zip')
    parser.add_argument('--backtranslate', action='store_true', help='also build the back-translation models')
    parser.add_argument('--pivots', default='fr', help='comma-separated pivot languages (default: fr)')
    parser.add_argument('--entailment', action='store_true', help="also build the meaning check's entailment model")
    parser.add_argument('--detector', action='store_true', help="also build the AI detector's model")
    parser.add_argument('--grammar', action='store_true', help="also build the grammar checker's model")
    parser.add_argument('--skip-t5', action='store_true', help="don't rebuild the T5 paraphraser")
    parser.add_argument('--data-dir', default=DATA_DIR, help='where to write the model folders (default: data/)')
    parser.add_argument('--detector-src', default=DETECTOR_MODEL, help='a local copy of the detector model (optional)')
    parser.add_argument('--grammar-src', default=GRAMMAR_MODEL, help='a local copy of the grammar model (optional)')
    parser.add_argument('--grammar-vocab', default=None, help="a local copy of the base model's spiece.model (optional)")
    args = parser.parse_args()
    data_dir = args.data_dir

    if not args.skip_t5:
        out = os.path.join(data_dir, 'paraphraser')
        build_t5(out)
        if args.zip:
            pack(out)
    if args.backtranslate:
        out = os.path.join(data_dir, 'backtranslate')
        build_backtranslation(out, [p.strip() for p in args.pivots.split(',') if p.strip()])
        if args.zip:
            pack(out)
    if args.entailment:
        out = os.path.join(data_dir, 'entailment')
        build_entailment(out)
        if args.zip:
            pack(out)
    if args.detector:
        out = os.path.join(data_dir, 'detector')
        build_detector(out, args.detector_src)
        if args.zip:
            pack(out)
    if args.grammar:
        out = os.path.join(data_dir, 'grammar')
        build_grammar(out, args.grammar_src, args.grammar_vocab)
        if args.zip:
            pack(out)


if __name__ == '__main__':
    main()
