# AI Humanizer Pro

Rewrite AI-generated drafts in a natural, human voice. Pick a tone, review every highlighted change,
and use the same engine from your own apps through a paid REST API.

The web editor is free with a confirmed account: 5,000 words a day, plus bonus words for inviting
friends, and unlimited with any paid API plan. The REST API is sold as prepaid plans and top-ups through
Razorpay, priced by region so it stays affordable everywhere.

## Features

**Editor**
- Five tones: standard, professional, casual, academic and mixed, and one switch, Ultimate Humanized
  Mode, for the strongest rewrite: Chaos Mode, Maximum change and, where the models are installed, Deep
  Rewrite together (all described below). It runs in the background and shows its progress, up to
  6,000 characters at a time. The API keeps the three as separate options.
  Mixed writes each sentence in one of the other four tones (its words, openers, contractions and the
  kinds of edit that suit it), drawn at random but never the same one for three sentences in a row, and
  holds every sentence to casual's amount of change. Measured on 60 AI-written paragraphs kept out of
  development, it changes about as much as casual and standard, a little less (with the rules alone,
  73% of the text stayed in stretches of 8 or more words, against about 70%). In a blind review of the
  Chaos Mode + Deep Rewrite outputs, two reviewers ranked it the most natural of the three a little
  more often (47 first places of 120, against 35 for casual and 38 for standard) and flagged fewer
  changes of meaning (47 flags, against 53 and 58); a jarring change of tone was flagged 10 times
  (casual 21, standard 5). Two open
  AI-text detectors still scored every output of all three tones as AI, as they did the input: mixing
  tones does not get text past detectors.
- Deep Rewrite (beta, optional): small models on the server reword whole sentences before the
  rule-based layers run, and again afterwards on any sentence that still keeps a long stretch of the
  original wording. Each sentence gets several kinds of rewrite, some rebuilt around another of its
  phrases, and of those that pass every meaning check (where installed, an entailment model's too) the
  one keeping the least of the original wording is used. Up to 6,000 characters. Offered only when
  the models are installed.
- Maximum change (opt-in, built on Chaos Mode and Deep Rewrite; in the editor, part of Ultimate
  Humanized Mode): for when the most change matters
  more than staying close to what the text says. The models' rewrites face looser checks of length
  and wording (a rewrite may be shorter or longer, drop a describing word or a topic noun, or bring in
  a semicolon or a dash), the most changed of the rewrites the meaning check still accepts both ways
  is used, a wider margin of them counts as faithful, the second pass may take every sentence, and the
  rules break up stretches of 5 or more unchanged words. The checks of names, numbers, dates,
  negations, claims, causes, tense and who does what all stay, and so does the meaning-check model,
  which the looser checks need: without it Maximum change adds little to Chaos Mode. Measured on the
  60 held-out paragraphs (one run each), it changes about 35% of the words, against 21% for Chaos
  Mode + Deep Rewrite, and the longest unchanged run averages about 17 words (23); on the 40
  formatted texts described below, about 36% (21%) and 21 words (27). It is slower: about 36 seconds
  for a 130-word paragraph on an 8-core PC (23), and 153 seconds for a 5,776-character text (111).
  And it changes meaning far more often: in a blind review of the 60 paragraphs, two reviewers
  flagged 254 sentences changed in meaning (about 4 in 10) and 208 awkward ones, against 94 (about 1
  in 7) and 124 for Chaos Mode + Deep Rewrite, and ranked it last of three versions in 105 of
  120 reviews. Most of the changes of meaning are small shifts ("accept" → "concede",
  "emerging field" → "growing technology", a dropped detail), but some reverse a claim. Read every
  sentence before using its output. Stricter settings were tried on 30 other paragraphs: keeping
  Chaos Mode's narrower choice among faithful rewrites changed about as much and made no fewer
  errors; keeping its model checks as well cut the meaning flags by about a third, but the extra
  change over Chaos Mode by more than half. Fewer errors come only with less change, which is what
  Chaos Mode + Deep Rewrite is for. More change does not get text past detectors: two open AI-text
  detectors still scored all 100 held-out outputs of Maximum change as AI, as they did the inputs.
- A change map: new words in red, moved words (restructured sentences) underlined in yellow, and the
  longest unchanged run in blue (the most words of the input still in a row, ignoring case and
  punctuation), with counts of changed and moved words and restructured sentences.
- The six most recent results are kept in the browser's local storage (never on the server).
- Free words: 5,000 a day for each account (`FREE_DAILY_WORDS`), counted when a rewrite starts and given
  back if it fails, with a meter under the editor. Bonus words from invites are used once the day's
  words run out and never expire. Admins and accounts with an active paid plan have no limit. API
  requests don't count against the editor's words.
- Rate each result with a thumbs up or down, with optional reasons and a comment; the text itself is
  sent only if you tick the box. Admins see the ratings, by tone and mode, in the admin panel.
- Share links: a public before-and-after page (`/s/<id>`, not indexed by search engines) with a "Made
  with AI Humanizer" link. Links expire after 30 days (`SHARE_DAYS`) and can be deleted earlier from the
  dashboard; at most 50 live links per account.
- A browser notification when a background rewrite finishes while the tab is in the background (only
  after you allow it).
- A five-step quick tour on the first visit, available again from the "Quick tour" button.

**Engagement and free tools**
- Dashboard overview: words this week against the week before, estimated time saved (against rewriting
  by hand at 25 words a minute), total words and rewrites, most-used tone, a 14-day chart with the
  current streak, words left today, share links and invites. API keys and billing have their own tabs.
- Invite friends: a personal link; when a friend signs up with it and confirms their email, the inviter
  gets 5,000 bonus words and the friend 2,000 (`REFERRER_BONUS_WORDS`, `REFERRED_BONUS_WORDS`), for up
  to 50 friends (`REFERRAL_WORDS_LIMIT`). The API credits for a friend's first purchase still apply.
- Install as an app (a progressive web app): "Install app" in the account menu and the phone menu. Chrome,
  Edge and Samsung Internet install in one click; on iPhone and iPad (Safari's Share, then Add to Home
  Screen), Firefox and Safari on a Mac it shows the steps for that browser. Browsers install only from an
  `https://` address, so the server needs HTTPS. Includes maskable icons for Android, app shortcuts (Editor,
  phrase checker, word counter, dashboard), an offline page with a small word counter, and cached styles and
  scripts.
- AI phrase checker (`/ai-phrase-checker`, free, no account): highlights stock openers, filler,
  AI-favourite words, empty intensifiers, "not just X, but Y" contrasts and heavy use of dashes, with
  plainer options for each and a "Fix with humanizer" button that opens the text in the editor. It is
  not an AI detector, and the text is checked in memory and not stored.
- Word counter (`/word-counter`, free, runs in the browser): words, characters, sentences, paragraphs,
  reading and speaking time, readability (Flesch), keyword density for words and 2- and 3-word phrases,
  and length limits for titles, meta descriptions and social posts.
- A "get started" email to new accounts that confirmed their email but haven't used the editor after a
  day (sent once, by the daily task).

**Rewriting engine** (rule-based, no external AI service)
- A sentence planner decides what each sentence gets. It lists every edit that is safe there (word
  swaps, the phrase table, sentence templates, moved phrases, reordered lists, splits), chooses a
  combination that breaks up the longest stretches of the input still word for word, within a risk
  budget set by the tone, and checks each sentence's names, numbers and negations before keeping it.
  Where no safe edit exists, the words stay. `HUMANIZER_CORE=legacy` switches back to the previous
  engine, which adds edits by chance, for one release.
- Six layers: stock AI phrases, openers and transitions ("plays a crucial role in", "In today's
  fast-paced digital landscape", "cannot be overstated", "questions regarding X" → "questions about
  X"); contractions by tone; word choice; sentence structure (passive to active, "the integration of
  X" → "integrating X", "there are X that" → "X", "it is important to do X" → "doing X is
  important", "it is crucial for X to Y" → "X needs to Y", "this highlights the importance of X" →
  "this shows why X matters", "X is a technique that does Y" → "X does Y", "the key is to do X" →
  "doing X is the key", "changed the way we work" → "changed how we work", "is one of the most" →
  "is among the most", "The authors warn that the sample was small" → "The sample was small, the
  authors warn", "The museum will reopen next spring" → "Next spring, the museum will reopen", "Not
  only does X…, but…", moving adverbial phrases and clauses, reordering lists); rhythm (splitting
  long sentences, including trailing "…, making it …", "…, including …" and "…, although …"
  clauses, a long list of things one subject does ("During sleep, the brain reorganizes neural
  connections, strengthens important memories, trims clutter, and clears metabolic waste" → "…
  reorganizes neural connections and strengthens important memories. It also trims clutter and
  clears metabolic waste.") and a long "… while supporting X" ("Deep sleep lowers blood pressure,
  heart rate, and breathing while supporting tissue repair and growth hormone release" → "… heart
  rate, and breathing. At the same time, deep sleep supports tissue repair and growth hormone
  release."), and joining related short ones so lengths vary like human writing, with varied
  openings); punctuation.
- Each rule checks that it fits before it fires: a phrase isn't moved where it would describe
  something else ("its highest level since 2019" keeps "since 2019" in place), lists that run in
  order ("small, medium and large") keep their order, a joined sentence keeps the capital of a name
  but not of an ordinary word, and "offered her services" never becomes "had her services".
- A last pass looks for stretches of the input still word for word: in Chaos Mode 6 or more words in
  a row (8 otherwise), across sentence breaks too, each get one more edit inside them where a safe one
  fits: a word swap there, a contraction, a possessive ("the history of the region" → "the region's
  history"), a template or move, or a split. It goes through the same checks as the layers above, and
  names, numbers and quotations stay, so a stretch made of them can remain.
- Measured on 24 new AI-written paragraphs that played no part in development (stories, emails,
  product copy, reviews, how-tos, science, history, academic and opinion texts; 3 runs each),
  Standard changes about 9% of the words (the previous version 6%) and Chaos Mode about 10% (7%).
  The longest unchanged run averages about 32 words (44 before), and about 3 sentences in 10 come
  back word for word (half before). With Deep Rewrite, on a held-out set of 60 paragraphs, Standard
  now changes about 24% and Chaos Mode about 26%, with the longest run at about 19 and 17 words
  (before the Deep Rewrite changes described below: 19% and 24%, 21 and 18 words; one run each).
  In a blind review of the 24 paragraphs (rules only) neither version changed a meaning, and
  the new one had more sentences with awkward or slightly shifted wording (about 13 in 100, against
  8); the cases found were fixed afterwards. Names, numbers, key terms and most common words stay,
  and a sentence with no safe edit is left as written, so the rules alone keep much of the wording.
- Word choice uses hand-checked swaps for overused AI words and formal words, each with rules for
  where it fits ("nearly" stays in "not nearly enough", "sufficient" never follows "an", "cultivate"
  only becomes "build" for things like trust). WordNet synonyms are only tried when the Deep Rewrite
  model is loaded to check each swap in its sentence: about a quarter of them take another sense of
  the word ("sunny" → "gay", "employs 4,500 people" → "applies"), which no word statistic catches.
- Two data files widen what the rules can change without a model. `data/lexicon10.json` holds about
  210 words, each with rules for where its swap fits, sentences where it must swap and sentences
  where it must not ("much bigger" → "far bigger" but not "very much"; "has been shown to" → "has
  been found to" but not "shown to the committee"). `data/phrases10.json` holds about 85 multi-word
  rewrites ("across the globe" → "around the world"). Four general sentence edits join them: "also"
  moved to the end ("also rely on local forests for food" → "rely on local forests for food as
  well"), a frequency adverb to the front ("Adults generally need" → "Generally, adults need"), "the
  plants that share the planet" → "the plants sharing the planet", and ", offering peace" → "and
  offers peace".
- Chaos Mode rewrites more of everything: every hand-checked word swap that fits, every optional
  opener, most filler openers ("Moreover,", "In conclusion,") left out entirely, empty intensifiers
  always cut, phrases moved and lists reordered wherever they fit, more contractions in the standard
  tone, and long sentences also split before a closing relative clause ("proposed a new scheme that
  would offer…" → "proposed a new scheme. The new scheme would offer…"). The sentence templates are
  also applied to sentences Deep Rewrite wrote. On its own the gain is modest: a rule only fires
  where it fits, and on most sentences only a few fit, in any mode. Most of Chaos Mode's extra
  reach comes from Deep Rewrite. Combined with Deep Rewrite, it also asks the models for more
  rewrites, including fresh ones that may not reuse any three words in a row of the sentence (where
  the meaning check is installed), prefers the one keeping the fewest of the sentence's words in a
  row even among short stretches, and tries more model-checked synonym swaps, nouns included. In
  the editor, Chaos Mode is part of Ultimate Humanized Mode. The API offers it on its own, so
  `deep_mode` alone stays fast: it uses the rules that need no model.
- Input is cleaned first: zero-width and other invisible characters, control characters, odd spaces
  and look-alike letters from other alphabets (often left by copy-pasting from chat tools) are removed,
  and old-style line breaks become ordinary ones, so none of them reach the output.
- A chat assistant's own lines around the text are dropped: a lead-in such as "Sure! Here's a short
  paragraph about bees:" and a closing offer such as "Would you like me to make it longer?". Only
  short lines at the very start or end that talk about the text itself count, so an email's "Let me
  know if you have any questions." stays. The editor says what was removed, and the API returns it
  as `removed_lines`.
- spaCy (`en_core_web_sm`) for tags, entities and the dependency parse; lemminflect for word forms.
- Data built offline with NLTK: a WordNet synonym table that keeps only senses both words are
  mainly used in (SemCor counts, `scripts/build_synonyms.py`), and Brown corpus word pairs that
  check a synonym fits its neighbours (`scripts/build_collocations.py`), plus action nouns and
  their verbs (`scripts/build_nominalizations.py`), the main kind of each noun that some swaps
  depend on, so "reduce the cream" in a recipe never becomes "cut the cream" (also built by
  `scripts/build_synonyms.py`), and nouns that name a person (`scripts/build_person_nouns.py`).
  Together about 13 MB in memory, so the app fits Render's 512 MB free tier.
- Names, numbers, dates, acronyms and citations are never changed, and nothing inside quotation
  marks is rewritten (someone's exact words), in straight, curly, „low-high“ or «angle» quotes,
  even when a quotation is wrapped over two lines. Code stays as written too (inline code, ``` and
  ~~~ fences, indented code blocks), and so do HTML tags, attributes and comments. Headings and
  list items that are not sentences ("• Better sleep habits") only get word-level edits, verse gets
  no contractions, and a paragraph that isn't in English is left as written.
- List items and labelled lines are rewritten like any other sentence. The bullet or number and a
  short label before a colon ("• Mood and focus:", "- **Better memory:**", "Step 2:") are set
  aside, every layer and Deep Rewrite work on the sentence after them, and the prefix goes back on
  the same line, so bullets, numbers, bold labels and line breaks stay as they were. A label gets
  light edits only (two items swapped: "Mood and focus" → "Focus and mood"); one with a name, a
  number or a fixed pair ("pros and cons") stays. A line that introduces the list ("Here are some
  key strategies to help you make the most of your day:") is rewritten too and keeps its colon.
  Measured on 40 ChatGPT-style answers with bullets, numbered steps and bold labels that played no
  part in development: with the rules alone (3 runs each), Standard now changes about 12% of the
  words (6% before) and the share of list lines left word for word fell from 66% to 32%; with
  Chaos Mode + Deep Rewrite (one run each) it changes about 21% (9% before), the longest unchanged
  run fell from 56 to 27 words, and list lines left word for word from 51% to 22%. More of the text
  is rewritten, so more of it can go wrong: in a blind review of those 40 texts, two reviewers
  flagged 67 sentences changed in meaning and 94 awkward ones in the new Chaos Mode + Deep Rewrite
  output, against 17 and 34 in the previous version's, which left most list lines as written. The
  rule mistakes behind several of them were fixed afterwards (a list reordered where the parser had
  misread the sentence, a phrase moved away from its ", which …" clause, "whole grain" →
  "entire grain", "demanding tasks" → "calling for tasks"); most of the rest come from the models.
  On plain paragraphs little changes: on the 60 held-out paragraphs Chaos Mode + Deep Rewrite
  changes about 21% of the words, as before, and in a blind review two reviewers ranked it first a
  little more often than the previous version (57 times of 120, against 51) and flagged about as
  many sentences changed in meaning (94, against 87; one run each, and most of the difference comes
  from the models choosing other rewrites).
- Deep Rewrite runs a T5 paraphraser in 8-bit with CTranslate2 (`paraphraser.py`) and, when
  installed, back-translation through French with OPUS-MT models trained on human translations,
  whose wording is plainer than the T5's (which learned from ChatGPT paraphrases), and a meaning
  check with an entailment model (a small MiniLM cross-encoder trained to tell whether one sentence
  implies another). For each sentence it gathers several kinds of rewrite: the T5's usual ones and
  the back-translation, then bolder samples (without the meaning check, only for sentences with no
  safe rewrite yet, so a bolder one never replaces a safe one), then, with the meaning check
  installed, rewrites made to open with a phrase from elsewhere in the sentence so the sentence is
  rebuilt around it ("Most adults need … to function at their best" → "To function at their best,
  …"), and in Chaos Mode fresh rewrites that may not reuse any three words in a row of the sentence
  (names and numbers apart).
  Each further kind runs only while the time budget allows, and goes first to the sentences still
  keeping the most of their wording, so a slow server does fewer of them rather than taking longer.
  Every candidate must keep each name, number and date (and how many of each), the topic's nouns and
  the sentence's subject (in each part, if it splits the sentence), the key describing words ("remote
  work", "on an empty stomach", "is efficient"), who does what to whom (including who gives and who
  receives), the negations and what they apply to ("prevents", "unable to" and "avoid" count too),
  what the sentence claims ("must" vs "should", "can" vs "may", "studies suggest" vs "studies show",
  "some studies", "tended to", "often", who said it, no new hedges such as "purportedly", the same
  quantities and bounds such as "most", "up to" or "longer than", the same tense, done or still going
  on: "we have applied a discount" doesn't become "we're offering a discount", the same ranking: "one
  of the fastest-growing" doesn't become "a fast-growing") and its point of view. It may add no
  new details or definitions, no stronger claims ("completely", "renowned", "optimal", a
  superlative), no opposites ("began" → "ended", "frequent" → "rare"), no new causes, links or
  connectives ("resulting in", "As part of a deal", "However,"), no correlation turned into a cause,
  and no guess at who "they" or "it" is; it must not turn an expectation into an outcome ("analysts
  expected higher earnings" → "expectations were met"), must be a whole, grammatical sentence (a main
  verb, agreeing subject and verb, no dropped article), may not be a near-copy that only swaps one
  word for another sense or half of a hyphenated word for another ("fastest-growing" →
  "fastest-evolving"), may use no made-up words or punctuation, and must pass three checks with
  the T5 (a round trip back to the original, the single least likely word, and a forward
  plausibility check). With the meaning check installed, the rewrite used must also pass it both
  ways: the sentence must imply the rewrite and the rewrite the sentence. In a blind review of 186
  rewrites that had passed all the other checks, two reviewers (who agreed on 94% of them) found over
  a third wrong in meaning; the meaning check refused half of those, and 2 of the 64 that both found
  fine. Without it, the steered and fresh rewrites are not asked for: in that review, 6 in 10 of
  them were wrong in meaning, more than any other kind.
  Of the rewrites that are about as faithful as the best one, the one keeping the fewest of the
  sentence's words in a row is used (under 7 words, the most changed), ranked well down if it adds
  AI-style phrasing ("vital", "landscape", "numerous"), and somewhat down if it turns the sentence
  passive. A rewrite that changes under a quarter of the words counts as the writer's sentence and
  goes through all the layers; the other sentences it rewrites get word-level edits and, in Chaos
  Mode, the sentence templates. A word swapped in one sentence keeps its replacement when it comes
  again ("employees … employees" → "workers … workers"). After the layers, a second pass sends the
  sentences still holding the longest stretches of the input back to the models (at most 40% as many
  sentences as the first pass, with the same checks) and keeps a rewrite only if it shortens the
  stretch: the layers have often split or reworded the sentence by then, and the models take the new
  one more readily. A text over 2,500 characters goes to the models 2,500 characters at a time.
  A sentence with an acronym in brackets ("artificial intelligence (AI)") or a short aside of up to
  three words ("Deep (slow-wave) sleep") goes to the models without it, and each rewrite gets it back
  after the word it followed (a rewrite that drops that word is not used); other brackets, quotation
  marks and colons inside a sentence still keep it from the models (a list label's colon doesn't: the
  label is set aside first). A word the tagger takes for a name only counts as one if it looks like
  one (a capital other than the sentence's first letter, all capitals, a digit, or an uncommon first
  word), so "clears metabolic" no longer stops a rewrite; a common word opening the sentence ("Brain",
  "Smart") must still be in the rewrite, a noun there may only lose its capital as the subject, and a
  name the tagger missed ("Pfizer announced …") must stay too. A
  definition may be turned around ("X refers to Y" → "Y is known as X"), a semicolon a rewrite brings
  in becomes a full stop, a split rewrite's second sentence may open with "It" or "Also", and close
  synonyms of the describing words AI text leans on ("complex" → "intricate", "a wide range of" → "a
  variety of") count as keeping them. On the 60 held-out paragraphs (326 sentences) this let Deep
  Rewrite rewrite 6 more sentences in Chaos Mode and 8 more in Standard; in a blind review the added
  rewrites were wrong in meaning no more often than the others (2 of 14, one of them a garbled word
  the made-up-word check now refuses, against 7 of 40).
  Measured on 16 new AI-written paragraphs that played no part in development (3 runs each), it
  now changes about 26% of the words in Standard (the previous version 22%) and 30% in Chaos Mode
  (27%); the longest unchanged run averages about 15 and 14 words (17 and 15), and the share of the
  text still in stretches of 8 or more words fell from 47% to 35% in Standard and from 36% to 34% in
  Chaos Mode. In a blind review of one run of the same paragraphs, both reviewers found a change of
  meaning in 14 of 98 sentences in Chaos Mode (the previous version 20) and 14 of 96 in Standard (15
  of 97), and both found 22 and 16 sentences awkward (20 and 16): both versions still need a careful
  read.
  Together the models need about 530 MB more memory (the meaning check about 110 MB of it).
  Deep Rewrite is slower than before: on an 8-core PC a 2,462-character text took about 55 seconds
  in Chaos Mode and 40–43 in Standard (the previous version 26 and 20), and a 5,776-character one
  111 seconds. The time budget (`DEEP_REWRITE_SECONDS`) keeps a slower server from taking much
  longer; it fits in fewer of the extra kinds of rewrite instead.
- Text is processed in memory and never stored or logged.

**Developer API**
- `POST /humanize` for one text (with `ultimate` for Ultimate Humanized Mode) and `POST /humanize/batch` for up to 25 texts per call.
- Background jobs: `"background": true` answers at once with a job to poll at `GET /humanize/jobs/<id>`, for slow
  Deep Rewrites behind proxies that cut long requests.
- `GET /api/quota`, share links (`/api/shares`), ratings (`/api/feedback`) and the two free tools
  (`/api/tools/ai-phrases`, `/api/tools/text-stats`, no key needed) with an API key too.
- Machine-readable error `code`s, an OpenAPI 3.1 file at `/openapi.json`, and the full guide at `/docs`.
- API keys stored as hashes, rate limits per key, quota headers on every response.
- Dashboard with usage charts (requests per day and per key), recent activity and key management.

**Billing**
- Regional prices by World Bank income group: rupees in India, US dollars elsewhere.
- 30-day and yearly plans (12 months for the price of 10), and top-ups that never expire.
- Optional auto-renewal with Razorpay Subscriptions (UPI AutoPay or card, rupee prices).
- Coupon codes and a referral program (free requests for both sides on a friend's first purchase).
- GST invoices as PDF: CGST + SGST or IGST, zero-rated exports, gapless numbering per financial year.
- Emails for receipts, an 80% quota warning and a reminder before a plan ends.

**Accounts and security**
- Email and password sign-up with Cloudflare Turnstile bot protection, or Google and GitHub sign-in.
  Emails are matched without regard to case.
- Email confirmation by a 6-digit code (valid for 15 minutes, 5 tries, stored only as a hash) or the
  link in the same email. Until it's confirmed, an account can't open the editor, the dashboard or the
  API; sign-in and sign-up lead to the code page instead. This is on whenever email sending is
  configured (see `REQUIRE_EMAIL_VERIFICATION`).
- Passwords hashed with scrypt, account lockout after repeated failures, password reset by emailed code.
- Content Security Policy and other security headers, cross-site request checks, rate limits.
- Admin panel for looking up users and payments, issuing refunds, granting plans and bonus words and
  managing coupons, with an audit log. Admins can suspend an account (signed out at once, API keys stop
  working, auto-renewal cancelled) and reinstate it, or delete it: an account with payments is
  anonymized so its invoices stay on record; one without is removed. The Ratings tab shows result
  ratings, and the Email tab shows whether email is set up, the last send or error, and sends a test.

**Site**
- Landing, pricing, docs, terms, privacy, refund and contact pages.
- SEO: canonical links, sitemap, robots.txt, structured data and social preview images.

## Tech stack

| Area | Used |
|---|---|
| Web | Python 3.11, Flask 3, Jinja templates, plain CSS and JavaScript, gunicorn |
| NLP | spaCy 3.8, lemminflect; NLTK only for building the synonym table; CTranslate2 and sentencepiece for Deep Rewrite |
| Data | SQLite locally, PostgreSQL in production (psycopg 3 with a connection pool) |
| Payments | Razorpay Orders, Subscriptions and Refunds over its REST API |
| Other | Authlib (OAuth), fpdf2 (invoice PDFs), DB-IP country database (regional pricing), Cloudflare Turnstile |

## Project structure

```
app.py               Routes, auth, API endpoints, security headers, database schema
humanizer.py         Rewriting engine and diff metrics
paraphraser.py       Deep Rewrite model runner: T5 paraphraser, back-translation and the meaning check (optional)
billing.py           Plans, prices, credits, coupons, referrals, Razorpay orders and subscriptions
invoices.py          GST calculation, invoice numbering and PDF rendering
admin.py             Admin panel (Flask blueprint)
engage.py            Free daily words, invite words, dashboard stats, ratings, share links, free tools,
                     the app's service worker and offline page (Flask blueprint)
mailer.py            Transactional email over SMTP or Brevo's HTTPS API
db.py                SQLite / PostgreSQL access layer
templates/           Pages, partials and email templates
static/              CSS, JavaScript and images
data/                Lexicon and phrase table (lexicon10.json, phrases10.json), synonym, word-pair,
                     action-noun, noun-kind and person-noun tables, WordNet licence (GeoIP and the
                     Deep Rewrite models are downloaded or uploaded separately)
scripts/             build_synonyms.py (also builds the noun kinds), build_collocations.py,
                     build_nominalizations.py, build_person_nouns.py, fetch_geoip.py,
                     build_paraphraser.py, fetch_paraphraser.py
.github/workflows/   Daily job that sends plan-expiry reminders
start.py             Production start command for hosts such as Botkeep (python start.py)
gunicorn.conf.py     Server settings tuned for small instances
render.yaml          Render Blueprint
```

## Run it locally

Requires Python 3.11.

```bash
python -m venv venv
venv\Scripts\activate          # Windows
# source venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
python scripts/fetch_geoip.py  # country database for regional pricing
```

Create a `.env` file in the project folder (it is git-ignored). The minimum is:

```
SECRET_KEY=any-long-random-string
```

Then start the app and open http://localhost:5001:

```bash
python app.py
```

Without `DATABASE_URL` the app uses a local SQLite file (`humanizer.db`). To test regional pricing
locally, set `GEO_DEFAULT_COUNTRY=IN` (or another country code).

## Configuration

All settings are environment variables, read from `.env` locally or from the host's settings in
production. Leaving an optional value empty turns that feature off.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Signs sessions and email links. Required in production. |
| `DATABASE_URL` | PostgreSQL connection string (e.g. a free Neon database). Required in production. |
| `SITE_URL` | Public address, e.g. `https://your-domain.com`, for links, the sitemap and emails. |
| `SENDER_EMAIL`, `SENDER_PASSWORD` | SMTP account for emails (for Gmail, an app password). |
| `SMTP_SERVER`, `SMTP_PORT` | SMTP host and port (default `smtp.gmail.com` and 587 with STARTTLS; port 465 uses SSL). |
| `BREVO_API_KEY` | Sends email through Brevo's HTTPS API instead of SMTP (with `SENDER_EMAIL` as a verified sender). Use it when the host blocks outgoing SMTP ports. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google sign-in. |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | GitHub sign-in. |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Razorpay API keys. Payments stay off without them. |
| `RAZORPAY_WEBHOOK_SECRET` | Secret for the webhook at `/api/billing/webhook`. |
| `RAZORPAY_AUTOPAY` | `1` to offer auto-renewal (Subscriptions must be enabled on the Razorpay account). |
| `API_TRIAL_REQUESTS` | Free API requests per new account (default 50, `0` to disable). |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile on the sign-up form. |
| `REQUIRE_EMAIL_VERIFICATION` | `1` or `0`. Empty: on whenever email sending is configured. With `1` but no working email, new accounts can't get their code. The server log and the admin panel's Email tab show whether email works. |
| `FREE_DAILY_WORDS` | Free editor words per account per day (default 5,000; `0` for no limit). |
| `EDITOR_UNLIMITED_WITH_PLAN` | `1` (default): accounts with an active paid API plan have no editor limit. |
| `REFERRER_BONUS_WORDS`, `REFERRED_BONUS_WORDS` | Bonus words when an invited friend confirms their email (defaults 5,000 and 2,000). |
| `REFERRAL_WORDS_LIMIT` | Most friends an account earns invite words for (default 50). |
| `SHARE_DAYS` | Days a share link works (default 30). |
| `ADMIN_EMAILS` | Comma-separated emails of verified accounts that can open `/admin`. |
| `CRON_SECRET` | Shared secret for `POST /internal/tasks`, called by the daily GitHub Action. |
| `BUSINESS_NAME`, `BUSINESS_ADDRESS`, `CONTACT_EMAIL`, `CONTACT_PHONE` | Shown on legal pages, emails and invoices. |
| `GRIEVANCE_OFFICER`, `JURISDICTION_CITY` | Named in the privacy policy and terms. |
| `BUSINESS_GSTIN` | Your GSTIN for tax invoices. Empty: plain receipts. |
| `GST_SAC_CODE`, `INVOICE_PREFIX`, `GST_LUT_ARN` | Optional invoice details (SAC code, number prefix, LUT for exports). |
| `GEO_DEFAULT_COUNTRY` | Country used for pricing when the visitor's location is unknown. |
| `SECURE_COOKIES` | `1` on any HTTPS site (automatic on Render) so login cookies are only sent over HTTPS. |
| `TRUST_PROXY` | `1` when a proxy such as Cloudflare sits in front (automatic on Render), so the app sees the visitor's IP and HTTPS. |
| `PARAPHRASER_URL`, `BACKTRANSLATE_URL`, `ENTAILMENT_URL` | Download links for `paraphraser.zip`, `backtranslate.zip` and `entailment.zip`; `start.py` installs a missing model from them. |
| `HUMANIZER_CORE` | `planner` (default) or `legacy`: the previous rule engine, kept for one release as a fallback. |
| `PARAPHRASER_DIR`, `BACKTRANSLATE_DIR`, `ENTAILMENT_DIR` | Where the models live, if not in `data/` (the installer uses them too). |
| `DEEP_REWRITE_MAX_CHARS` | Longest text Deep Rewrite accepts (default 6,000 characters). In the editor a text over 2,500 characters runs as a background job; the API waits for the result, so give API clients a timeout of about 4 minutes. |
| `DEEP_REWRITE_SECONDS` | Time a Deep Rewrite aims to stay within for each 2,500 characters (default 45), and its second pass within half as much again. It is not a hard cap: back-translation is skipped once 40% of it has gone, the bolder, steered and fresh rewrites once they would take it past 80%, and the second pass once all of it has gone; with two Deep Rewrites running at once, both skip back-translation and those extra rewrites. Lower it (say to 30) if your host's proxy cuts off requests after 60 seconds. |
| `DEEP_REWRITE_QUEUE` | Deep Rewrite requests allowed at once, running or waiting (default 2); more get a 503 at once. |
| `PARAPHRASER_THREADS` | CPU threads for each model (default 2 on a server with at least 2 CPUs, otherwise 1). |
| `GUNICORN_TIMEOUT` | Seconds a worker may go silent before gunicorn restarts it (default 120). It doesn't cut off a long request; the proxy's or client's timeout does, so give Deep Rewrite clients a long one. |

Empty or malformed numbers in these settings fall back to the default, with a warning in the log.

## Deploy on Botkeep

One Botkeep server with 2 GB of RAM and 1.5 vCPU fits the app with all three Deep Rewrite models.
Measured in December 2026 (Windows working set, close to Linux RSS): about 880 MB in use with the
models loaded and about 1.2 GB at the peak of an Ultimate Humanized Mode rewrite, so with the system
and gunicorn around it about 0.4 GB stays free. Add about 1 GB of swap as a safety net. Without
back-translation it is about 200 MB less, but it supplies about a quarter of the rewrites chosen, so
keep it.
Keep one gunicorn worker (`WEB_CONCURRENCY`, default 1): a second worker is a second full copy and
doesn't fit in 2 GB, and the editor's background Deep Rewrites and the rate limits are kept in that
worker's memory.
On 1–1.5 CPU cores, an Ultimate rewrite of about 1,000 characters took 46–52 seconds and one of about
5,800 characters 2.5–3 minutes (Deep Rewrite's time budget sets most of that wait; a slower CPU makes
fewer extra rewrites rather than a much longer wait). `PARAPHRASER_THREADS=2` was about 10% faster but
competes with web requests; `DEEP_REWRITE_SECONDS=25` cut the waits by about a third for slightly less
change (measured on only 4 texts).
Larger local models were tried as rewrite sources (Qwen2.5 0.5B and 1.5B, SmolLM2 360M and 1.7B,
quantized to 8 or 4 bits): none fits beside the current models in 2 GB, each is about 7 to 30 times slower than the current model
per sentence, and the one that came closest (Qwen2.5 0.5B, 630 MB) passed the meaning checks more often
only because it changed less, so adding it lowered the amount of change. None is used.
The packages and models take about 1.0 GB of disk, and about 1.2 GB while uploaded model zips are
being unpacked.

1. **Create the server** from GitHub (this repo, branch `main`) with Python 3.12, and give it most
   of your plan's RAM, CPU and storage.
2. **Start command:** `python start.py`, not `python app.py` (that's the development server).
   `start.py` downloads the country database, installs the Deep Rewrite model if it was uploaded,
   then starts gunicorn on `0.0.0.0` and the port Botkeep assigns (`SERVER_PORT`).
3. **Environment:** the same values as on Render (keep `DATABASE_URL`, so nothing needs migrating),
   plus `SITE_URL=https://your-domain`, `SECURE_COOKIES=1` and `TRUST_PROXY=1`. Botkeep writes these
   to `.env`, which the app loads.
4. **Domains:** add your domain, create the DNS records the panel shows, and wait for it to verify
   and issue the HTTPS certificate. With Cloudflare DNS, keep the records "DNS only" (grey cloud).
5. **Deep Rewrite (optional):** upload `paraphraser.zip` (built below) into the `data` folder and
   restart: it's unpacked into `data/paraphraser/` and the zip is deleted. Alternatively, set
   `PARAPHRASER_URL` to a download link for the zip. The Console then shows `Deep Rewrite: available`.
   For the second, back-translation source, upload `backtranslate.zip` the same way (or set
   `BACKTRANSLATE_URL`); the Console then also shows `Back-translation loaded: fr`. For the meaning
   check, upload `entailment.zip` the same way (or set `ENTAILMENT_URL`); the Console then shows
   `Deep Rewrite meaning check: available`. Without it Deep Rewrite still works, but without the
   check, without the steered and fresh rewrites, which need it, and with bolder samples only for
   sentences it found no safe rewrite for. Files over 4 MB go up by SFTP (the panel's
   SFTP page has the address and temporary credentials): `sftp -P <port> <user>@<host>`, then
   `cd data`, `put entailment.zip` and `bye`.
6. **Point outside services at the new address:** Google and GitHub sign-in callback URLs
   (`/login/google/callback`, `/login/github/callback`), the Razorpay webhook, the Turnstile
   hostname and the `SITE_URL` secret in GitHub Actions. Then test sign-in, the editor and a payment
   before switching the old host off.

### Building the Deep Rewrite models

The server only needs the converted models; converting them needs PyTorch, so do it once on your
own computer (a few GB of free disk):

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install "transformers<5" ctranslate2 sentencepiece
python scripts/build_paraphraser.py --backtranslate --entailment --zip
# writes data/paraphraser/ (~225 MB) + paraphraser.zip, data/backtranslate/ (~160 MB) + backtranslate.zip
# and data/entailment/ (~88 MB) + entailment.zip (~78 MB)
python scripts/build_paraphraser.py --skip-t5 --entailment --zip     # only the meaning check
```

All are git-ignored. The T5 model is
[humarin/chatgpt_paraphraser_on_T5_base](https://huggingface.co/humarin/chatgpt_paraphraser_on_T5_base),
licensed under OpenRAIL: its use restrictions apply to anyone who runs or shares it. The
back-translation models are OPUS-MT's `opus-mt-en-fr` and `opus-mt-fr-en`, licensed under CC BY 4.0,
which requires crediting the authors (see Credits). The meaning check is
[cross-encoder/nli-MiniLM2-L6-H768](https://huggingface.co/cross-encoder/nli-MiniLM2-L6-H768), licensed
under Apache 2.0; its tokenizer is reimplemented in `paraphraser.py`, so the server needs no extra package.
`MODEL_LICENSE.txt` in each folder has the terms.

## Deploy on Render

1. Push this repository to GitHub, then in Render choose **New → Blueprint** and select it.
   `render.yaml` creates a free web service built from the `Dockerfile` and asks for the secrets.
2. Set `DATABASE_URL` to a PostgreSQL database. The free tier's disk is wiped on every restart, so
   SQLite is only for local use.
3. In Razorpay, add a webhook to `https://your-domain/api/billing/webhook` with the events
   `order.paid` and, for auto-renewal, the `subscription.*` events listed in `render.yaml`.
4. For plan-expiry reminders, add `SITE_URL` and `CRON_SECRET` as GitHub Actions secrets
   (Settings → Secrets and variables → Actions). The workflow runs daily at 09:00 IST.

The image build installs the spaCy model and downloads the DB-IP country database. Memory use stays
around 200 MB, within the free tier's 512 MB; that leaves no room for Deep Rewrite, so it stays off
there. The same image runs on any Docker host:

```bash
docker build -t ai-humanizer .
docker run -p 10000:10000 --env-file .env ai-humanizer
```

## API quick start

Create a key on the dashboard, then:

```bash
curl -X POST https://your-domain.com/humanize \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -d '{"text": "Your text here", "tone": "professional"}'
```

Optional switches: `"ultimate": true` for Ultimate Humanized Mode (Chaos Mode and Maximum change, plus Deep
Rewrite where the models are installed; read its results before use), or one at a time: `"deep_mode": true` for
Chaos Mode, `"deep_rewrite": true` for Deep Rewrite and `"max_change": true` for Maximum change.

Slow rewrites (Deep Rewrite, Ultimate) can run in the background: send `"background": true`, get `202` with a
`status_url`, and poll it with the same key until `"status"` is `"done"` (one job per account at a time; a failed
job gives the request back):

```bash
curl -X POST https://your-domain.com/humanize \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -d '{"text": "Your text here", "ultimate": true, "background": true}'
curl https://your-domain.com/humanize/jobs/JOB_ID -H "X-API-Key: YOUR_API_KEY"
```

Batch requests send `items`, a list of strings or objects with `text`, `tone`, `deep_mode`,
`max_change` and `id` (batches use the rules only, so `deep_rewrite` and `ultimate` are refused there):

```bash
curl -X POST https://your-domain.com/humanize/batch \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -d '{"items": ["First text", {"id": "faq-2", "text": "Second text", "tone": "casual"}]}'
```

Responses include `X-Quota-Limit`, `X-Quota-Remaining` and `X-Credits-Remaining`; `GET /api/quota` returns
the same without using a request. Other endpoints that take the key, all free: share links (`POST`/`GET
/api/shares`, `DELETE /api/shares/<id>`), ratings (`POST /api/feedback`), and the free tools
(`POST /api/tools/ai-phrases`, `POST /api/tools/text-stats`), which also work without a key. Errors carry a
`code` such as `invalid_api_key`, `plan_required`, `rate_limited` or `job_running`. The full reference, with
examples in several languages, is at `/docs` on the running site, and an OpenAPI 3.1 file at `/openapi.json`
(import it into Postman or Insomnia).

## Credits

- Synonym data derived from [WordNet](https://wordnet.princeton.edu/) (licence in `data/WORDNET_LICENSE.txt`).
- IP to country data by [DB-IP](https://db-ip.com), licensed under CC BY 4.0.
- Deep Rewrite model: [humarin/chatgpt_paraphraser_on_T5_base](https://huggingface.co/humarin/chatgpt_paraphraser_on_T5_base) (OpenRAIL).
- Back-translation models: [OPUS-MT](https://github.com/Helsinki-NLP/Opus-MT) `opus-mt-en-fr` and
  `opus-mt-fr-en` by the Language Technology Research Group, University of Helsinki (Tiedemann &
  Thottingal, EAMT 2020), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/);
  converted to CTranslate2 8-bit, otherwise unchanged.
- Meaning check model: [cross-encoder/nli-MiniLM2-L6-H768](https://huggingface.co/cross-encoder/nli-MiniLM2-L6-H768)
  by the sentence-transformers project (Apache 2.0); converted to CTranslate2 8-bit, otherwise unchanged.

Developed by Prithwiraj Das.
