# Production job alerts

Archive import and weekly replay send plain-language incident emails to
`merit@tuloss.com` when a native job fails, a ranking publication is rejected,
or a match is quarantined because a playing participant has provider ID 0.
Emails explain the issue and its impact. No API calls are made by the alert command.

The native services enable `MERIT_PRODUCTION_ALERTS=True` and call
`notify_production_job` from `ExecStopPost`, including after timeouts.
Local development remains disabled. Mail defaults to the production host's
existing Postfix transport on localhost:25, from `Merit <merit@tuloss.com>`.
Standard Django SMTP environment settings and `MERIT_ALERT_EMAIL` can override these.

Persistent receipts in `ProviderSyncState` prevent duplicate emails for the same
incident. A job failing again after a successful run is a new incident.
Rejected fixtures and weeks are identified individually. Transport failures
remain retryable and are logged; they do not replace the original job result.
SMTP acceptance is not proof of inbox delivery.

An unused ID-0 squad row is discarded without creating a player. The invalid
identity percentage counts **playing rows across both teams**, not minutes,
bench entries or distinct ID values. Below **30%**, only identifiable players
are imported. At **30% or above**, the whole match stays excluded pending an
admin decision. Missing-team checks and duplicate canonical-identity checks
still apply independently of this threshold.

The immediate approval email includes **Yes / No** links:

- Yes confirms whole-match rejection.
- No imports identifiable players only from retained evidence, with no API calls.

Links require an authenticated, active staff user with the
`ingestion.change_fixtureidentityreview` permission and an explicit CSRF-protected
POST confirmation. GET requests never change data. Decisions are final and bind
the evidence checksum; newer evidence supersedes old approvals. ID-0 players
are never created. Existing public snapshots are never replaced.

Run `setup_fixture_review_admin` with production emails enabled to create the
restricted `merit-admin` staff account and send one password-setup email. The
account receives only the review-change permission, never superuser access.
An unknown random password is hashed internally; it is never printed or emailed.
The admin chooses their own password through Django's built-in reset confirmation
page. The link is one-use and expires according to `PASSWORD_RESET_TIMEOUT`
(Django's default: 72 hours). No public registration or reset-request endpoint is
added. The command will not overwrite an existing unrelated account or resend a
successfully accepted setup email.

## Weekly report

`ranked-player-stats-report.timer` sends a report to `MERIT_ALERT_EMAIL`
(currently `merit@tuloss.com`) each **Monday at 08:00 UTC**. Install its tracked
service and timer in `/etc/systemd/system`, reload systemd and enable the timer.
The report lists retained identity incidents with current excluded, partially
imported or recovered status, the invalid-row percentage, unverified names,
approval links where needed, and live season/overall match-coverage percentages.
Empty responses have no player denominator, so match coverage is clearly
distinguished from player-row percentages. Immediate alerts remain enabled.

`send_weekly_player_stats_report --dry-run` prints without emailing or writing.
The sender uses one persistent receipt per UTC calendar week, preventing duplicate
accepted reports while allowing transport failures to retry. SMTP acceptance
does not prove inbox delivery. `MERIT_PUBLIC_ORIGIN` defaults to
`https://x.tuloss.com`; Django's deployment prefix supplies `/merit/` in links.

## Local reintegration

`reintegrate_identity_fixtures --fixture-ids ID ...` is a dry run; add `--apply`
to restore below-threshold matches. It verifies retained payload checksums,
shares the archive/replay lock, skips already-usable fixtures, refuses
at/above-threshold cases, and rolls back the batch if validation fails.
It never calls the API, changes scoring rules, invents identities, or republishes
snapshots. Corrections become available to the next scheduled ranking.
