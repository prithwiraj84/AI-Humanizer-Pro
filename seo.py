"""
What search engines and AI assistants read about the site: schema.org data (JSON-LD), the robots.txt rules for AI
crawlers, and /llms.txt (a plain summary of the site for language models).

Templates call these through the `seo` global: {{ seo.ld(seo.web_application(...), seo.faq_page(...)) }}. Every FAQ
given to faq_page() must also be shown on the page, word for word (search engines check).
"""
import json

from markupsafe import Markup

# Crawlers of AI assistants and AI search. robots.txt gives them their own group, so a crawler that obeys only its own
# group still gets the private paths; the site's "Let AI assistants read the site" switch turns them all away.
AI_CRAWLERS = ['GPTBot', 'OAI-SearchBot', 'ChatGPT-User', 'ClaudeBot', 'Claude-User', 'Claude-SearchBot', 'anthropic-ai',
               'PerplexityBot', 'Perplexity-User', 'Google-Extended', 'Applebot-Extended', 'CCBot', 'Meta-ExternalAgent',
               'Amazonbot', 'DuckAssistBot', 'MistralAI-User']
CREATOR = 'Prithwiraj Das'


def ld(*nodes):
    """One <script type="application/ld+json"> holding the nodes (None ones skipped) in a single @graph."""
    nodes = [n for n in nodes if n]
    if not nodes:
        return Markup('')
    data = {'@context': 'https://schema.org', '@graph': nodes}
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    # Inside <script>, "</script>" or "<!--" in a value would end the block early: escape the characters
    text = text.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return Markup(f'<script type="application/ld+json">{text}</script>')


def org_id(site_url):
    return f'{site_url}/#organization'


def website_id(site_url):
    return f'{site_url}/#website'


def organization(site_url, name, *, logo, email=None, phone=None, legal_name=None, same_as=(), description=None):
    node = {'@type': 'Organization', '@id': org_id(site_url), 'name': name, 'url': f'{site_url}/',
            'logo': {'@type': 'ImageObject', 'url': logo, 'width': 512, 'height': 512},
            'founder': {'@type': 'Person', 'name': CREATOR}}
    if legal_name and legal_name != name:
        node['legalName'] = legal_name
    if description:
        node['description'] = description
    if email or phone:
        point = {'@type': 'ContactPoint', 'contactType': 'customer support', 'availableLanguage': ['English'],
                 'url': f'{site_url}/contact'}
        if email:
            point['email'] = email
            node['email'] = email
        if phone:
            point['telephone'] = phone
        node['contactPoint'] = [point]
    same_as = [u for u in same_as if u]
    if same_as:
        node['sameAs'] = same_as
    return node


def website(site_url, name, description=None):
    node = {'@type': 'WebSite', '@id': website_id(site_url), 'url': f'{site_url}/', 'name': name, 'inLanguage': 'en',
            'publisher': {'@id': org_id(site_url)}}
    if description:
        node['description'] = description
    return node


def breadcrumbs(site_url, *trail):
    """trail: (name, path) pairs after Home, e.g. ('AI detector', '/ai-detector')."""
    items = [('Home', '/')] + list(trail)
    return {'@type': 'BreadcrumbList', '@id': f'{site_url}{items[-1][1]}#breadcrumb',
            'itemListElement': [{'@type': 'ListItem', 'position': k + 1, 'name': name, 'item': f'{site_url}{path}'}
                                for k, (name, path) in enumerate(items)]}


def faq_page(site_url, path, faqs):
    """faqs: [{'q': ..., 'a': ...}] exactly as shown on the page."""
    if not faqs:
        return None
    return {'@type': 'FAQPage', '@id': f'{site_url}{path}#faq', 'url': f'{site_url}{path}',
            'mainEntity': [{'@type': 'Question', 'name': f['q'], 'acceptedAnswer': {'@type': 'Answer', 'text': f['a']}}
                           for f in faqs]}


def web_application(site_url, path, name, description, *, features=(), free=True, category='UtilitiesApplication'):
    node = {'@type': 'WebApplication', '@id': f'{site_url}{path}#app', 'name': name, 'url': f'{site_url}{path}',
            'description': description, 'applicationCategory': category, 'operatingSystem': 'Any',
            'browserRequirements': 'Requires JavaScript', 'inLanguage': 'en',
            'publisher': {'@id': org_id(site_url)}, 'isPartOf': {'@id': website_id(site_url)}}
    if free:
        node['isAccessibleForFree'] = True
        node['offers'] = {'@type': 'Offer', 'price': '0', 'priceCurrency': 'USD'}
    if features:
        node['featureList'] = list(features)
    return node


def web_page(site_url, path, name, description=None, kind='WebPage'):
    node = {'@type': kind, '@id': f'{site_url}{path}#page', 'url': f'{site_url}{path}', 'name': name, 'inLanguage': 'en',
            'isPartOf': {'@id': website_id(site_url)}, 'publisher': {'@id': org_id(site_url)}}
    if description:
        node['description'] = description
    return node


def robots_lines(private_paths, allow_ai):
    """The robots.txt groups after the one for every crawler: AI crawlers get the same rules, or none of the site."""
    lines = ['', '# AI assistants and AI search: ' + ('the same rules as above' if allow_ai else 'not allowed (site settings)')]
    lines += [f'User-agent: {bot}' for bot in AI_CRAWLERS]
    if allow_ai:
        lines += ['Allow: /'] + [f'Disallow: {path}' for path in private_paths]
    else:
        lines += ['Disallow: /']
    return lines


def llms_txt(*, site_url, name, summary, tools, pages, facts, contact_email=None):
    """/llms.txt: a short Markdown map of the site for language models (llmstxt.org)."""
    out = [f'# {name}', '', f'> {summary}', '']
    out += facts + ['']
    if tools:
        out += ['## Tools', '']
        out += [f'- [{t["name"]}]({site_url}{t["href"]}): {t["desc"]}' for t in tools]
        out += ['']
    for title, links in pages:
        out += [f'## {title}', '']
        out += [f'- [{label}]({site_url}{path}): {desc}' for label, path, desc in links]
        out += ['']
    if contact_email:
        out += ['## Contact', '', f'- Email: {contact_email}', f'- [Contact page]({site_url}/contact)', '']
    return '\n'.join(out).rstrip() + '\n'
