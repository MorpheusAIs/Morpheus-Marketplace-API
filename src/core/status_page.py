"""Server-rendered status page for GET/HEAD `/`.

Scaffold only. Behavior is added after the page design is approved.

Planned contract:
- 200 when database and Redis checks pass, 503 otherwise.
- Static HTML, no inline script, nothing from the request in the output.
- Strict response headers (CSP, nosniff, frame deny, referrer policy).
- Health result cached for a few seconds.
"""
