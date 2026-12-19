"""
Google AdSense: ads for visitors, free accounts and students; Pro and the old paid plans never see them.

Set on the admin page (Site -> Ads, sitesettings.py): ads on/off (off until AdSense approves the site), the publisher ID
(ca-pub- and 16 digits), two ad units ("in page" and "end of page"), which kinds of page show ads, whether students see
them, and extra ads.txt lines.

What it adds:
  - every page, once a publisher ID is set: the google-adsense-account meta tag (site verification);
  - /ads.txt with Google's line for the publisher ID (and any extra lines);
  - on pages with ads only: AdSense's script, which also runs Auto ads if they are on in AdSense, and Google's consent
    message for visitors from Europe and the UK if it is published under "Privacy & messaging";
  - fixed spots (templates/_ad.html) on the home page, the AI Humanizer, the five tools, the API docs and the dashboard:
    a medium amount, one or two per page, labelled "Advertisement", away from buttons and never inside a tool.

Pages that never show ads, and don't load Google's script: pricing and checkout, sign-in and sign-up, account pages,
admin, support, contact, legal pages, shared results, error and offline pages, and emails.

Admins see ads in AdSense's test mode (data-adtest="on"), so checking the placements never counts as views or clicks.
Pages with ads get a wider Content-Security-Policy (app.py): AdSense loads scripts, frames and images from many
Google domains that change over time, so it can't be pinned to a list.
"""
import re

from flask import g, has_request_context, session

import billing
import db
import sitesettings

CLIENT = re.compile(r'^ca-pub-\d{16}$')
SLOT = re.compile(r'^\d{6,20}$')

# active_page -> kind of page (its on/off setting is ads_<kind>) and how many fixed spots it has
PAGE_KINDS = {
    'home': 'home', 'editor': 'humanizer', 'docs': 'docs', 'dashboard': 'dashboard',
    **{tool_id: 'tools' for tool_id in sitesettings.TOOL_IDS},
}
SPOTS = {'home': 2, 'humanizer': 1, 'tools': 2, 'docs': 2, 'dashboard': 1}


def client():
    """The AdSense publisher ID (ca-pub-...), or '' if not set or not valid."""
    value = sitesettings.get('adsense_client') or ''
    return value if CLIENT.match(value) else ''


def enabled():
    return bool(sitesettings.get('ads_enabled') and client())


def slots():
    """The ad unit ids for the two kinds of fixed spot; the end-of-page spot uses the in-page unit if it has none."""
    in_page = sitesettings.get('ads_slot_in_page') or ''
    end = sitesettings.get('ads_slot_end') or in_page
    return {'in_page': in_page if SLOT.match(in_page) else '', 'end': end if SLOT.match(end) else ''}


def ads_txt():
    """The text of /ads.txt, or None when no publisher ID is set."""
    publisher = client()
    if not publisher:
        return None
    lines = [f"google.com, {publisher.removeprefix('ca-')}, DIRECT, f08c47fec0942fa0"]
    for line in (sitesettings.get('ads_txt_extra') or '').splitlines():
        line = line.strip()
        if line and line not in lines:
            lines.append(line)
    return '\n'.join(lines) + '\n'


def _viewer():
    """'none' (no ads), 'test' (an admin: test ads) or 'live', for the signed-in account or a visitor."""
    user_id = session.get('user_id')
    if not user_id:
        return 'live'
    import admin    # (imported here: admin is loaded by the app before any request)
    conn = db.connect()
    try:
        user = conn.execute('SELECT email FROM users WHERE id = ?', (user_id,)).fetchone()
        if user is None:
            return 'live'
        if (user['email'] or '').lower() in admin.admin_emails():
            return 'test'
        now = db.utcnow()
        if billing.has_paid_plan(conn, user_id, now):
            return 'none'
        if not sitesettings.get('ads_students'):
            editor = billing.editor_plan(conn, user_id, now)
            if editor and editor['source'] == 'student':
                return 'none'
        return 'live'
    finally:
        conn.close()


class Ads:
    """The template's view of ads (as `ads`). ads.show(active_page) decides once per request and records the answer
    for the security headers."""

    def show(self, active_page):
        if not has_request_context():
            return False
        if 'ads_shown' not in g:
            kind = PAGE_KINDS.get(active_page)
            g.ads_shown = bool(enabled() and kind and sitesettings.get(f'ads_{kind}') and _viewer_cached() != 'none')
        return g.ads_shown

    @property
    def on(self):
        """Ads are switched on (for texts such as "Free: shows ads"); whether this page shows them is show()."""
        return enabled()

    @property
    def client(self):
        return client()

    @property
    def test(self):
        return has_request_context() and _viewer_cached() == 'test'

    def slot(self, spot):
        return slots().get(spot, '')


def _viewer_cached():
    if 'ads_viewer' not in g:
        g.ads_viewer = _viewer()
    return g.ads_viewer


def shown():
    """Whether this response shows ads (for the Content-Security-Policy)."""
    return has_request_context() and bool(g.get('ads_shown'))


ADS = Ads()
