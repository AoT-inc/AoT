"""Strict CSP in report-only mode, next to the enforced (permissive) policy.

The enforced policy in `app.py` allows `*`, `'unsafe-inline'` and `'unsafe-eval'`
for legacy widgets, so it does not stop XSS. Tightening it blind would break
pages, so this module first sends the target policy as
`Content-Security-Policy-Report-Only`: browsers block nothing, they only POST
what *would* have been blocked to `/csp-report`. Each distinct violation is
logged once per process (`[CSP-RO]` lines), which is the list of things to fix
before the policy can be enforced.

Cost control (2026-11-23: one login page load sent 98 report POSTs, mostly one
per Google Fonts subset file):
- `Reporting-Endpoints` + `report-to` lets Chromium batch a page's reports into
  one POST; `report-uri` stays for browsers without the Reporting API.
- The header is attached only to the first `SAMPLE_PER_ENDPOINT` HTML responses
  per endpoint per `SAMPLE_WINDOW_S` in each process. The server dedupes
  anyway, so later page loads would only repeat known reports.
- Cross-origin blocked URLs are deduped by origin, not by file.

Off switch: `AOT_CSP_REPORT_ONLY=0`.
"""
import json
import logging
import os
import threading
import time
from urllib.parse import urlsplit

from flask import request

logger = logging.getLogger(__name__)

REPORT_PATH = '/csp-report'

# Target policy. Inline styles stay allowed (low XSS value, very noisy);
# everything that can run code is limited to this origin.
POLICY = '; '.join((
    "default-src 'self'",
    "script-src 'self' 'report-sample'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "connect-src 'self'",
    "media-src 'self' blob:",
    "worker-src 'self' blob:",
    "frame-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'self'",
    f"report-uri {REPORT_PATH}",
    "report-to csp",
))
REPORTING_ENDPOINTS = f'csp="{REPORT_PATH}"'

SAMPLE_PER_ENDPOINT = 3
SAMPLE_WINDOW_S = 6 * 3600
_sent = {}               # endpoint -> (window_start, count)
_sent_lock = threading.Lock()

MAX_BODY = 16 * 1024
MAX_DISTINCT = 500       # bounded memory and log volume per process
_FIELD_MAX = 200

_seen = set()
_seen_lock = threading.Lock()


def enabled():
    return os.environ.get('AOT_CSP_REPORT_ONLY', '1') != '0'


def _clean(value):
    """One-line, bounded text — report bodies are attacker-controlled."""
    text = str(value or '')
    text = ''.join(ch if ch.isprintable() else ' ' for ch in text)
    return text[:_FIELD_MAX]


def _strip_query(url):
    """Keep scheme://host/path; drop query/fragment (may hold tokens)."""
    text = str(url or '')
    if '://' not in text:
        return text          # 'inline', 'eval', 'data', 'self' ...
    parts = urlsplit(text)
    return f'{parts.scheme}://{parts.netloc}{parts.path}'


def _blocked_key(blocked, document):
    """Cross-origin blocked URL -> its origin (one line per CDN, not per file)."""
    text = _strip_query(blocked)
    if '://' not in text:
        return text
    parts = urlsplit(text)
    doc = urlsplit(str(document or ''))
    if doc.netloc and parts.netloc == doc.netloc:
        return text
    return f'{parts.scheme}://{parts.netloc}'


def should_attach(endpoint, now=None):
    """True for the first SAMPLE_PER_ENDPOINT responses per endpoint per window."""
    now = time.monotonic() if now is None else now
    key = endpoint or '-'
    with _sent_lock:
        start, count = _sent.get(key, (now, 0))
        if now - start >= SAMPLE_WINDOW_S:
            start, count = now, 0
        if count >= SAMPLE_PER_ENDPOINT:
            _sent[key] = (start, count)
            return False
        _sent[key] = (start, count + 1)
        return True


def parse_reports(raw):
    """Return a list of violation dicts from either report format.

    `application/csp-report`: {"csp-report": {...}} (report-uri, kebab-case keys)
    `application/reports+json`: [{"type": "csp-violation", "body": {...}}] (Reporting API)
    """
    try:
        data = json.loads(raw or b'')
    except (ValueError, UnicodeDecodeError):
        return []
    items = []
    if isinstance(data, dict) and isinstance(data.get('csp-report'), dict):
        r = data['csp-report']
        items.append({
            'directive': r.get('effective-directive') or r.get('violated-directive'),
            'blocked': r.get('blocked-uri'),
            'source': r.get('source-file'),
            'line': r.get('line-number'),
            'document': r.get('document-uri'),
            'sample': r.get('script-sample'),
        })
    elif isinstance(data, list):
        for entry in data:
            body = entry.get('body') if isinstance(entry, dict) else None
            if not isinstance(body, dict):
                continue
            items.append({
                'directive': body.get('effectiveDirective'),
                'blocked': body.get('blockedURL'),
                'source': body.get('sourceFile'),
                'line': body.get('lineNumber'),
                'document': body.get('documentURL'),
                'sample': body.get('sample'),
            })
    return items


def record(items):
    """Log each distinct violation once; return how many were new."""
    new = 0
    for item in items:
        directive = _clean(item.get('directive'))
        blocked = _clean(_blocked_key(item.get('blocked'), item.get('document')))
        source = _clean(_strip_query(item.get('source')))
        line = _clean(item.get('line'))
        key = (directive, blocked, source, line)
        with _seen_lock:
            if key in _seen or len(_seen) >= MAX_DISTINCT:
                continue
            _seen.add(key)
        new += 1
        logger.warning('[CSP-RO] directive=%s blocked=%s source=%s:%s page=%s sample=%s',
                       directive, blocked, source, line,
                       _clean(urlsplit(str(item.get('document') or '')).path),
                       _clean(item.get('sample'))[:80])
    return new


def _has_own_csp(app):
    """Views that set their own CSP (sandboxed inbox files/artifacts) are skipped."""
    view = app.view_functions.get(request.endpoint) if request.endpoint else None
    opts = getattr(view, 'talisman_view_options', None) or {}
    return 'content_security_policy' in opts


def install(app, csrf=None):
    if not enabled():
        return

    def csp_report():
        raw = request.get_data(cache=False)
        if len(raw) <= MAX_BODY:
            record(parse_reports(raw))
        return '', 204

    app.add_url_rule(REPORT_PATH, 'csp_report', csp_report, methods=['POST'])
    if csrf is not None:
        csrf.exempt(csp_report)

    @app.after_request
    def _add_report_only(resp):
        if (resp.mimetype == 'text/html'
                and 'Content-Security-Policy-Report-Only' not in resp.headers
                and not _has_own_csp(app)
                and should_attach(request.endpoint)):
            resp.headers['Content-Security-Policy-Report-Only'] = POLICY
            resp.headers['Reporting-Endpoints'] = REPORTING_ENDPOINTS
        return resp
