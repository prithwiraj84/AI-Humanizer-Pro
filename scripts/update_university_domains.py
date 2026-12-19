"""
Refresh data/university_domains.txt, the university email domains the student plan accepts (students.py), from the
Hipo university-domains-list (https://github.com/Hipo/university-domains-list, MIT licence).

    python scripts/update_university_domains.py            # download the current list
    python scripts/update_university_domains.py FILE.json  # or use a copy you downloaded

Run it on your computer and commit the result; the server never downloads the list. Domains ending in .edu,
.edu.XX or .ac.XX are accepted by rule anyway; this list adds the universities that use other domains (ethz.ch,
u-tokyo.ac.jp's sister sites, ...). Free email providers are refused before the list is consulted.
"""
import json
import os
import re
import sys
import urllib.request

URL = 'https://raw.githubusercontent.com/Hipo/university-domains-list/master/world_universities_and_domains.json'
LICENSE_URL = 'https://raw.githubusercontent.com/Hipo/university-domains-list/master/LICENSE'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'university_domains.txt')
LICENSE_OUT = os.path.join(ROOT, 'data', 'UNIVERSITY_DOMAINS_LICENSE.txt')
DOMAIN = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$')
HEADER = '''# University email domains, from the Hipo university-domains-list
# (https://github.com/Hipo/university-domains-list, MIT licence: see UNIVERSITY_DOMAINS_LICENSE.txt).
# Used by students.py; refresh with scripts/update_university_domains.py.
'''


def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'university-domains-refresh'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def domains_from(universities):
    out = set()
    for university in universities:
        for domain in university.get('domains') or []:
            domain = str(domain).strip().lower().rstrip('.')
            if domain.startswith('www.'):
                domain = domain[4:]
            if DOMAIN.match(domain) and '.' in domain:
                out.add(domain)
    return out


def main():
    if len(sys.argv) > 1:
        with open(sys.argv[1], 'rb') as f:
            raw = f.read()
        license_text = None
    else:
        print('Downloading', URL)
        raw = fetch(URL)
        license_text = fetch(LICENSE_URL).decode('utf-8')
    domains = domains_from(json.loads(raw.decode('utf-8')))
    if len(domains) < 1000:
        sys.exit(f'Only {len(domains)} domains found; not replacing {OUT}.')
    with open(OUT, 'w', encoding='utf-8', newline='\n') as f:
        f.write(HEADER)
        f.writelines(d + '\n' for d in sorted(domains))
    if license_text:
        with open(LICENSE_OUT, 'w', encoding='utf-8', newline='\n') as f:
            f.write(license_text)
    print(f'Wrote {len(domains):,} domains to {OUT}')


if __name__ == '__main__':
    main()
