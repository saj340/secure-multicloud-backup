# Security review (Task 42)

Date: 23 December 2026. Code reviewed: commit 904daa9 (807 tests), plus the two fixes made in
this review (F1, F2; 811 tests). Reviewer: the project team, with automated tools and hands-on tests.
[SECURITY.md](SECURITY.md) describes the threats and the defences by design; this document records
what was **checked, found and fixed** in the finished code.

## 1. Scope and method

| Check | How | Result |
|---|---|---|
| Known vulnerabilities in pinned packages | `pip-audit` (PyPI advisory data) on `requirements.txt` and `requirements-dev.txt` | 21 found, **fixed** (F1) |
| Static scan of our code | `bandit` over `accounts backups providers protection monitoring config client tools` (tests and migrations excluded), 8,576 lines | 11 findings, none real (F5) |
| Django's own deployment check | `check --deploy`; a test (`config/test_hardening.py`) runs it against the production settings | clean in production mode |
| Access control, by reading | every view's permission class and every database lookup | sound (section 3) |
| Behaviour, by experiment | throw-away servers and in-memory databases (nothing touched the real database) | F2 confirmed; upload limit holds |

Not covered: a penetration test by an outside party, fuzzing of the parsers, the security of the
machines the program runs on, and a review of the cloud providers themselves.

## 2. Findings

| ID | Finding | Severity | Status |
|---|---|---|---|
| F1 | Known vulnerabilities in four pinned packages | High | **Fixed** (commit 43e3359) |
| F2 | The Django admin login bypasses two-factor and rate limiting | High (for staff accounts) | **Fixed**: admin served in development only |
| F3 | Endpoint check and connection resolve the host separately (DNS rebinding) | Low | Open: accepted, documented |
| F4 | Registration reveals which emails have an account | Low | Open: accepted |
| F5 | Static scanner reports (11) | Informational | No action |

### F1. Known vulnerabilities in pinned packages (fixed)

`pip-audit` reported 21 advisories: Django 5.2.17 (17), djangorestframework 3.18.1 (3),
sqlparse 0.6.0 (1) and certifi 2026.7.22 (1, a revoked root certificate still trusted).

Relevance, advisory by advisory: most Django advisories concern parts we do not use (GeoDjango,
cache middleware, formsets, `JSONField` lookups, the `TokenProxy` delete path; we revoke tokens
with a queryset delete). Three reach **every endpoint before login** and are what made the upgrade
worth doing at once: quadratic-time header parsing (Django, DRF content negotiation) and memory
amplification through the charset parameter (DRF). The certifi fix matters because the server
uses that bundle when it connects to real cloud providers.

Fix: Django 5.2.20, djangorestframework 3.18.3, sqlparse 0.6.1, certifi 2026.11.20. Afterwards
`pip-audit` reports no known vulnerabilities, `check` and `makemigrations --check` are clean, and
all 807 tests pass. Re-run `pip-audit -r requirements.txt` before the final submission; new
advisories appear continually.

### F2. The admin site bypasses two-factor login and rate limiting (fixed)

Django's admin has its own login page, `/admin/login/`, separate from our API. It is always
mounted (`config/urls.py`), also in production. Tested in memory with a staff account that has
two-factor turned on:

| Request | Result |
|---|---|
| API login with the password only | 401, "two-factor required" (correct) |
| `/admin/login/` with the same password only | 302 to `/admin/`, then the user list opens (200) |
| 40 wrong passwords to the API | throttled (429) |
| 40 wrong passwords to `/admin/login/` | never throttled (all 200) |

Effect: for any staff or superuser account, the admin page removes both protections described in
SECURITY.md §5b (two-factor) and §5 (rate limits). An attacker with a guessed or leaked password could log in there without
the second factor, with unlimited guesses, and the admin can change any user's password and
permissions and read the activity log. Ordinary users are not affected (they are not staff), and
the exposure exists only where the server is reachable by an attacker.

Options that were considered:
- **A. Mount the admin only in development.** Smallest change and removes the surface; production
  administration then uses `manage.py` commands and the shell. **Chosen.**
- **B. Keep it but protect it:** a custom admin login that requires the same two-factor code and the
  same rate limits. Keeps the web admin, but is more code that must itself be tested and maintained.
- **C. Remove the admin entirely.** Least surface, but loses the convenient inspection used in development.

**Fix:** a setting `ENABLE_ADMIN` (equal to `DEBUG`) and `config/urls.py` adds the admin route only when it
is on. Verified by `config/test_admin_exposure.py`, which starts a real production-mode process and asks
whether `/admin/`, `/admin/login/` and an admin page exist (they do not), that the API routes still do,
and that in development the admin is still there. The production test failed before the fix; three
deliberate breakages (admin always on, never on, API route dropped) are each caught by the intended test.

### F3. DNS rebinding window on provider endpoints (open, accepted)

`providers/endpoints.py` refuses an endpoint unless every address it resolves to is public, and it
runs each time an adapter is built. The connection itself resolves the name again a moment later,
so a hostile DNS server that answers "public" and then "private" in quick succession could still
steer a request. Only a user who can add an S3-compatible provider can try this, the answer must
change within milliseconds, and the server runs on the user's own computer in this project.
Closing it fully means connecting to the address that was checked, or an outbound firewall.
Recorded as a limitation.

### F4. Registration reveals existing emails (open, accepted)

Registering an existing email says so, while password reset deliberately gives the same answer
either way. Registration is rate limited per address. This is the usual behaviour of sign-up forms;
removing it would mean confirming sign-ups by email, which is not built.

### F5. Static scanner reports

Eleven findings in 8,576 lines: seven "hardcoded password" reports on display labels such as
"Password changed" and on `totp_secret = ""` when two-factor is turned off; three "SQL injection"
reports on error messages containing the words "delete from"; one `try/except/continue` in the
New Backup screen, which deliberately skips a provider whose Object Lock check failed. None is a real
issue; no change.

## 3. Checked and found sound

- **Default deny.** Every endpoint requires a login (`IsAuthenticated` by default); only registration,
  login and the two password-reset steps are open, and each of those is rate limited.
- **Object ownership.** Every lookup of a job, file, version, recovery, provider, schedule or set is
  filtered by the logged-in user (`get_object_or_404(..., user=request.user)`), so another user's
  object is a plain 404.
- **Path safety.** The local-folder adapter resolves every path and refuses anything outside its
  folder; the client does the same on restore (`safe_target`).
- **Upload size.** The limit is enforced before the body is read (413). A request without a declared
  length (chunked) is refused too (400), tested with a 5 MB body against a 1 MB limit, so the limit
  cannot be bypassed that way.
- **Password reset.** Same reply whether or not the account exists, per-email and per-IP limits,
  codes that stop working once the password changes, and all sessions ended on success.
- **Secrets.** Cloud credentials are encrypted with the master key and never returned by the API; the
  client keeps its login token in memory only; no log statement writes a password, key or token.
- **Production settings.** HTTPS redirect, secure cookies and HSTS are on whenever `DEBUG` is off.

## 4. Before submission

1. Re-run `pip-audit -r requirements.txt` and `check --deploy` with production settings.
2. Add F3 and F4 to the limitations list in ARCHITECTURE.md if they are to be stated to examiners.
