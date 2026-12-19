"""
The public API as an OpenAPI 3.1 document, served at /openapi.json (app.openapi_spec) for Postman, Insomnia and
client generators. The figures (limits, tones) come from the running app, so the document matches the server. The
human-readable reference is templates/docs.html; keep the two in step.
"""

ERROR_CODES = ['unauthenticated', 'invalid_api_key', 'email_unverified', 'account_suspended', 'plan_required',
               'rate_limited', 'job_running', 'job_not_found', 'share_not_found', 'models_busy']


def _ref(name):
    return {'$ref': f'#/components/schemas/{name}'}


def _json(schema, example=None):
    body = {'schema': schema}
    if example is not None:
        body['example'] = example
    return {'content': {'application/json': body}}


def _error(description):
    return dict(_json(_ref('Error')), description=description)


def _boolean(description):
    return {'type': 'boolean', 'default': False, 'description': description}


QUOTA_HEADERS = {
    'X-Quota-Limit': {'description': "Requests in the plan's current period.", 'schema': {'type': 'integer'}},
    'X-Quota-Remaining': {'description': "Plan requests left in this period (0 once the plan has ended).",
                          'schema': {'type': 'integer'}},
    'X-Credits-Remaining': {'description': 'Top-up requests left (they never expire).', 'schema': {'type': 'integer'}},
}
RETRY_AFTER = {'Retry-After': {'description': 'Seconds to wait before trying again.', 'schema': {'type': 'integer'}}}


def build(base_url, *, tones, max_text, max_batch_items, max_batch_chars, deep_rewrite_max, deep_rewrite_available,
          rate_limits, job_lifetime, tools_max, stats_max, share_days, feedback_reasons):
    per_minute = rate_limits['humanize'][0]
    deep_per_minute = rate_limits['deep_rewrite'][0]
    common_errors = {
        '401': _error('No credentials, or a wrong or revoked key (also the key of a suspended account).'),
        '403': _error("The account's email address isn't verified yet (code email_unverified)."),
        '429': dict(_error('Rate limit reached.'), headers=RETRY_AFTER),
    }
    rewrite_fields = {
        'humanized': {'type': 'string', 'description': 'The rewritten text, with line breaks kept.'},
        'removed_lines': {'type': 'array', 'items': {'type': 'string'},
                          'description': "A chat assistant's intro or sign-off lines that were taken off, not rewritten."},
        'longest_unchanged': {'type': 'string', 'description': 'The longest run of words left as in the input, or "None".'},
        'structural_changes': {'type': 'string', 'description': 'How different the word sequence is, e.g. "64.2%".'},
        'changed_words': {'type': 'integer'},
        'new_words': {'type': 'integer'},
        'moved_words': {'type': 'integer'},
        'restructured_sentences': {'type': 'integer'},
    }
    deep_note = '' if deep_rewrite_available else ' Not installed on this server at the moment.'
    schemas = {
        'Error': {
            'type': 'object', 'required': ['error'],
            'properties': {
                'error': {'type': 'string', 'description': 'What went wrong, in plain words.'},
                'code': {'type': 'string', 'enum': ERROR_CODES,
                         'description': 'Present on errors a client may want to handle differently.'},
            },
        },
        'HumanizeRequest': {
            'type': 'object', 'required': ['text'],
            'properties': {
                'text': {'type': 'string', 'maxLength': max_text, 'description': 'The text to rewrite.'},
                'tone': {'type': 'string', 'enum': tones, 'default': 'standard'},
                'ultimate': _boolean('Ultimate Humanized Mode, as in the editor: deep_mode and max_change, plus '
                                     'deep_rewrite where it is installed (then up to '
                                     f'{deep_rewrite_max:,} characters). Overrides those three. It can change '
                                     'what a sentence says, so read the result.'),
                'deep_mode': _boolean('Chaos Mode: a much stronger rule-based rewrite.'),
                'deep_rewrite': _boolean(f'Deep Rewrite: models reword whole sentences first. Up to {deep_rewrite_max:,} '
                                         f'characters, {deep_per_minute} a minute; slow, so allow 4 minutes or use '
                                         f'background.{deep_note}'),
                'max_change': _boolean('Maximum change: rewrites much more, together with deep_rewrite. Changes the '
                                       'meaning far more often.'),
                'background': _boolean('Return 202 at once with a job to poll at GET /humanize/jobs/{job}, '
                                       'instead of waiting for the result. One job per account at a time.'),
            },
        },
        'HumanizeResult': {
            'type': 'object',
            'properties': dict({'original': {'type': 'string'}}, **rewrite_fields, diff_html={
                'type': 'string', 'description': 'The output as escaped HTML, each run of words in a span of class '
                                                 'added, moved or unchanged (the longest also has class longest).'}),
        },
        'Job': {
            'type': 'object', 'required': ['job', 'status', 'status_url'],
            'properties': {
                'job': {'type': 'string', 'description': 'The job id.'},
                'status': {'type': 'string', 'enum': ['running']},
                'status_url': {'type': 'string', 'format': 'uri', 'description': 'Where to poll (also in Location).'},
            },
        },
        'JobStatus': {
            'oneOf': [
                {'type': 'object', 'required': ['status', 'progress'], 'properties': {
                    'status': {'type': 'string', 'enum': ['running']},
                    'progress': {'type': 'number', 'minimum': 0, 'maximum': 1}}},
                {'allOf': [_ref('HumanizeResult'), {'type': 'object', 'properties': {
                    'status': {'type': 'string', 'enum': ['done']}}}]},
            ],
        },
        'BatchItem': {
            'oneOf': [
                {'type': 'string', 'maxLength': max_text},
                {'type': 'object', 'required': ['text'], 'properties': {
                    'text': {'type': 'string', 'maxLength': max_text},
                    'tone': {'type': 'string', 'enum': tones},
                    'deep_mode': {'type': 'boolean'},
                    'max_change': {'type': 'boolean'},
                    'id': {'oneOf': [{'type': 'string', 'maxLength': 100}, {'type': 'integer'}],
                           'description': 'Echoed back with the result.'}}},
            ],
        },
        'BatchRequest': {
            'type': 'object', 'required': ['items'],
            'properties': {
                'items': {'type': 'array', 'minItems': 1, 'maxItems': max_batch_items, 'items': _ref('BatchItem'),
                          'description': f'Up to {max_batch_items} texts, {max_batch_chars:,} characters in all.'},
                'tone': {'type': 'string', 'enum': tones, 'default': 'standard', 'description': 'Default for items.'},
                'deep_mode': {'type': 'boolean', 'default': False, 'description': 'Default for items.'},
                'max_change': {'type': 'boolean', 'default': False, 'description': 'Default for items.'},
            },
        },
        'BatchResult': {
            'type': 'object',
            'properties': {
                'count': {'type': 'integer'}, 'succeeded': {'type': 'integer'}, 'processing_ms': {'type': 'number'},
                'results': {'type': 'array', 'items': {'type': 'object', 'properties': dict(
                    {'index': {'type': 'integer'}, 'id': {'oneOf': [{'type': 'string'}, {'type': 'integer'}]},
                     'error': {'type': 'string'}}, **rewrite_fields)}},
            },
        },
        'Quota': {
            'type': 'object',
            'properties': {
                'api': {'type': 'object', 'properties': {
                    'plan': {'type': ['object', 'null'], 'properties': {
                        'id': {'type': 'string'}, 'name': {'type': 'string'}, 'cycle': {'type': 'string'},
                        'requests_limit': {'type': 'integer'}, 'requests_used': {'type': 'integer'},
                        'requests_remaining': {'type': 'integer'},
                        'period_end': {'type': ['string', 'null'], 'description': 'UTC, "YYYY-MM-DD HH:MM:SS".'},
                        'active': {'type': 'boolean'}}},
                    'credits': {'type': 'integer', 'description': 'Top-up requests.'},
                    'requests_available': {'type': 'integer', 'description': 'What the next requests can use: '
                                                                             'the active plan\'s requests plus credits.'}}},
                'editor': {'type': 'object', 'description': "The web editor's words (not used by the API).",
                           'properties': {
                               'unlimited': {'type': 'boolean'}, 'daily_limit': {'type': 'integer'},
                               'used_today': {'type': 'integer'}, 'daily_left': {'type': 'integer'},
                               'bonus': {'type': 'integer'}, 'left': {'type': ['integer', 'null']},
                               'resets_in': {'type': 'integer', 'description': 'Seconds to midnight UTC.'}}},
            },
        },
        'ShareRequest': {
            'type': 'object', 'required': ['input', 'output'],
            'properties': {
                'input': {'type': 'string', 'maxLength': max_text, 'description': 'The original text.'},
                'output': {'type': 'string', 'maxLength': max_text, 'description': 'Its rewrite.'},
                'tone': {'type': 'string', 'enum': tones},
                'ultimate': {'type': 'boolean', 'description': 'Show it was made in Ultimate Humanized Mode.'},
            },
        },
        'Share': {
            'type': 'object',
            'properties': {
                'id': {'type': 'string'}, 'url': {'type': 'string', 'format': 'uri'},
                'created_at': {'type': 'string'}, 'expires_at': {'type': 'string'},
                'views': {'type': 'integer'}, 'preview': {'type': 'string'},
            },
        },
        'FeedbackRequest': {
            'type': 'object', 'required': ['rating'],
            'properties': {
                'rating': {'type': 'string', 'enum': ['up', 'down']},
                'reasons': {'type': 'array', 'items': {'type': 'string', 'enum': feedback_reasons}},
                'comment': {'type': 'string', 'maxLength': 500},
                'tone': {'type': 'string', 'enum': tones},
                'ultimate': {'type': 'boolean'},
                'include_text': {'type': 'boolean', 'default': False,
                                 'description': 'Keep input and output with the rating (for 180 days); otherwise they '
                                                'are not stored.'},
                'input': {'type': 'string', 'maxLength': max_text},
                'output': {'type': 'string', 'maxLength': max_text},
            },
        },
        'PhraseReport': {
            'type': 'object',
            'properties': {
                'total': {'type': 'integer'}, 'words': {'type': 'integer'}, 'per_100_words': {'type': 'number'},
                'level': {'type': 'string', 'enum': ['low', 'medium', 'high']},
                'counts': {'type': 'array', 'items': {'type': 'object', 'properties': {
                    'kind': {'type': 'string'}, 'label': {'type': 'string'}, 'count': {'type': 'integer'}}}},
                'segments': {'type': 'array', 'description': 'The text in order; flagged parts carry kind, label, '
                                                             'tip and suggestions.',
                             'items': {'type': 'object', 'required': ['text'], 'properties': {
                                 'text': {'type': 'string'}, 'kind': {'type': 'string'}, 'label': {'type': 'string'},
                                 'tip': {'type': 'string'},
                                 'suggestions': {'type': 'array', 'items': {'type': 'string'}}}}},
            },
        },
        'TextStats': {
            'type': 'object',
            'properties': dict(
                {k: {'type': 'integer'} for k in ('words', 'characters', 'characters_no_spaces', 'sentences',
                                                   'paragraphs', 'unique_words', 'reading_time_seconds',
                                                   'speaking_time_seconds', 'reading_wpm', 'speaking_wpm')},
                reading_time={'type': 'string', 'example': '2 min 5 sec'},
                speaking_time={'type': 'string'},
                average_sentence_words={'type': ['number', 'null']},
                longest_sentence_words={'type': ['integer', 'null']},
                average_word_letters={'type': ['number', 'null']},
                readability={'type': ['object', 'null'], 'description': 'From 10 words up.', 'properties': {
                    'flesch_reading_ease': {'type': 'number'}, 'grade_level': {'type': 'number'},
                    'label': {'type': 'string'}}},
                keywords={'type': 'object', 'properties': {
                    k: {'type': 'array', 'items': {'type': 'object', 'properties': {
                        'keyword': {'type': 'string'}, 'count': {'type': 'integer'},
                        'density': {'type': 'number', 'description': 'Percent of all words.'}}}}
                    for k in ('words', 'two_word_phrases', 'three_word_phrases')}},
            ),
        },
    }

    text_only = {'type': 'object', 'required': ['text'], 'properties': {'text': {'type': 'string'}}}
    key_or_session = [{'ApiKey': []}]
    optional_key = [{}, {'ApiKey': []}]
    paths = {
        '/humanize': {'post': {
            'operationId': 'humanize', 'summary': 'Rewrite a text', 'tags': ['Rewrite'],
            'description': f'Uses one request from your plan (then top-ups). {per_minute} requests a minute per key.',
            'requestBody': dict(_json(_ref('HumanizeRequest'), {'text': 'Your text here', 'tone': 'professional',
                                                                'deep_mode': True}), required=True),
            'responses': dict({
                '200': dict(_json(_ref('HumanizeResult')), description='The rewrite.', headers=QUOTA_HEADERS),
                '202': dict(_json(_ref('Job')), description='Started in the background (background: true).',
                            headers=dict(QUOTA_HEADERS, Location={'schema': {'type': 'string'}})),
                '400': _error('Invalid parameters, a text too long, or Deep Rewrite not installed.'),
                '402': _error('No API plan or top-up requests left (code plan_required).'),
                '409': _error('Another background job of this account is still running (code job_running).'),
                '500': _error('Processing failed (the request is given back).'),
                '503': dict(_error('The rewriting models are busy (code models_busy; not charged).'), headers=RETRY_AFTER),
            }, **common_errors),
        }},
        '/humanize/jobs/{job}': {'get': {
            'operationId': 'getJob', 'summary': 'Poll a background rewrite', 'tags': ['Rewrite'],
            'description': f'"running" with progress, then the result, handed out once. A finished result waits '
                           f'{job_lifetime // 60} minutes. {rate_limits["job_status"][0]} polls a minute per key.',
            'parameters': [{'name': 'job', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}],
            'responses': dict({
                '200': dict(_json(_ref('JobStatus')), description='Still running, or done with the result.'),
                '404': _error('Unknown, already fetched or expired (code job_not_found).'),
                '500': _error('The rewrite failed (status "failed"; the request is given back).'),
            }, **common_errors),
        }},
        '/humanize/batch': {'post': {
            'operationId': 'humanizeBatch', 'summary': 'Rewrite several texts', 'tags': ['Rewrite'],
            'description': 'Each item uses one request; items that fail on our side are given back. No Deep Rewrite '
                           'or Ultimate Humanized Mode. API key only.',
            'requestBody': dict(_json(_ref('BatchRequest'), {'tone': 'professional', 'items': [
                'First paragraph.', {'id': 'faq-2', 'text': 'Second paragraph.', 'tone': 'casual'}]}), required=True),
            'responses': dict({
                '200': dict(_json(_ref('BatchResult')), description='Results in the same order.', headers=QUOTA_HEADERS),
                '400': _error('An invalid item (named in the message); nothing is charged.'),
                '402': _error('Not enough requests left for every item (code plan_required).'),
            }, **common_errors),
        }},
        '/api/quota': {'get': {
            'operationId': 'getQuota', 'summary': "What's left", 'tags': ['Account'],
            'description': f'Plan requests, top-up requests and the editor\'s words. Free; '
                           f'{rate_limits["account_api"][0]} a minute.',
            'responses': dict({'200': dict(_json(_ref('Quota')), description='The account\'s quota.')}, **common_errors),
        }},
        '/api/shares': {
            'post': {
                'operationId': 'createShare', 'summary': 'Create a share link', 'tags': ['Share links'],
                'description': f'A public page showing the original and the rewrite side by side, for {share_days} '
                               'days. Up to 50 live links per account. Free.',
                'requestBody': dict(_json(_ref('ShareRequest')), required=True),
                'responses': dict({
                    '200': dict(_json(_ref('Share')), description='The new link.'),
                    '400': _error('Missing text, or 50 live links already.'),
                }, **common_errors),
            },
            'get': {
                'operationId': 'listShares', 'summary': 'List your live share links', 'tags': ['Share links'],
                'responses': dict({'200': dict(_json({'type': 'object', 'properties': {
                    'shares': {'type': 'array', 'items': _ref('Share')}}}), description='Newest first.')},
                    **common_errors),
            },
        },
        '/api/shares/{id}': {'delete': {
            'operationId': 'deleteShare', 'summary': 'Delete a share link', 'tags': ['Share links'],
            'parameters': [{'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}],
            'responses': dict({
                '200': dict(_json({'type': 'object', 'properties': {'success': {'type': 'boolean'}}}),
                            description='Deleted; the page is gone at once.'),
                '404': _error('Not one of your links (code share_not_found).'),
            }, **common_errors),
        }},
        '/api/feedback': {'post': {
            'operationId': 'rateResult', 'summary': 'Rate a result', 'tags': ['Ratings'],
            'description': 'Good or bad, with optional reasons; helps improve the rewrites. Free.',
            'requestBody': dict(_json(_ref('FeedbackRequest'), {'rating': 'down', 'reasons': ['meaning'],
                                                                'tone': 'standard'}), required=True),
            'responses': dict({
                '200': dict(_json({'type': 'object', 'properties': {'success': {'type': 'boolean'},
                                                                     'message': {'type': 'string'}}}),
                            description='Saved.'),
                '400': _error('Invalid rating, reasons or comment.'),
            }, **common_errors),
        }},
        '/api/tools/ai-phrases': {'post': {
            'operationId': 'checkAiPhrases', 'summary': 'Find AI-sounding phrases', 'tags': ['Free tools'],
            'description': f'Flags wording AI drafts overuse, with suggestions. A style check, not an AI detector. '
                           f'Free; no key needed (40 a minute per address, or 60 per key). Up to {tools_max:,} '
                           f'characters.',
            'security': optional_key,
            'requestBody': dict(_json(text_only, {'text': 'Moreover, it is important to note that…'}), required=True),
            'responses': {
                '200': dict(_json(_ref('PhraseReport')), description='The findings.'),
                '400': _error('No text, or too long.'),
                '401': _error('A key was sent but is wrong or revoked.'),
                '429': dict(_error('Rate limit reached.'), headers=RETRY_AFTER),
            },
        }},
        '/api/tools/text-stats': {'post': {
            'operationId': 'textStats', 'summary': 'Count words and more', 'tags': ['Free tools'],
            'description': f'Words, characters, sentences, reading and speaking time, readability and keyword '
                           f'frequency, as the word counter page shows them. Free; no key needed. Up to '
                           f'{stats_max:,} characters.',
            'security': optional_key,
            'requestBody': dict(_json(text_only, {'text': 'Paste a draft here.'}), required=True),
            'responses': {
                '200': dict(_json(_ref('TextStats')), description='The figures.'),
                '400': _error('No text, or too long.'),
                '401': _error('A key was sent but is wrong or revoked.'),
                '429': dict(_error('Rate limit reached.'), headers=RETRY_AFTER),
            },
        }},
    }
    return {
        'openapi': '3.1.0',
        'info': {
            'title': 'AI Humanizer API',
            'version': '2026-12-19',
            'description': 'Rewrite text with the same engine as the editor, plus share links, ratings and two free '
                           f'tools. Full guide: {base_url}/docs',
        },
        'servers': [{'url': base_url}],
        'security': key_or_session,
        'tags': [{'name': n} for n in ('Rewrite', 'Account', 'Share links', 'Ratings', 'Free tools')],
        'paths': paths,
        'components': {
            'securitySchemes': {'ApiKey': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key',
                                           'description': 'Create a key on your dashboard.'}},
            'schemas': schemas,
        },
    }
