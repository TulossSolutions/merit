# Roadmap feedback

The roadmap keeps its existing four sections, item order, implementation notes
and struck-through completed items. Voting is for product features only; it
never changes football scores or ranking publications.

## Anonymous votes

Each item accepts one changeable up/down vote per signed browser cookie, with a
database-enforced public-IP duplicate limit. Repeated clicks do not add votes;
the original browser can change its choice. Clearing cookies does not bypass
the IP limit. Shared networks can share a vote; VPNs or different networks can
still circumvent anonymous limits. This is not verified one-person-one-vote.

Only keyed hashes of the browser identifier and normalized IP are stored in
the voting table, not raw addresses. The cookie lasts one year and is HttpOnly,
SameSite=Lax and secure in production. The initial vote's IP reservation remains
even if the original browser later changes networks. Forwarded client-IP headers
are accepted only from a Unix-socket or loopback proxy. Production Nginx already
overwrites X-Real-IP with its client address; direct visitor headers are ignored.

## Suggestions and moderation

Public visitors submit plain text, up to 500 characters. Suggestions default to
Awaiting review and are never rendered publicly before approval. There is no
public account, file upload, public comments feed or notification email.

In Django admin, open **Core → Roadmap suggestions**, select a suggestion, choose
its section, optionally add comma-separated tags, and set its status to Approved.
A section is required. Approval creates one votable item at the end of that
section. Repeated approval updates that same item; moving it to another section
preserves votes. Changing its status back to Awaiting review or Rejected hides
the item without deleting its votes. Public text and tags are HTML-escaped.

After migrations, run `grant_roadmap_moderation --username merit-admin` to grant
the existing staff account only `core.change_roadmapsuggestion`, preserving its
password, existing fixture-review permission and non-superuser status. Other
staff without this permission cannot moderate. No admin account is created.

All public writes require CSRF-protected POST requests. No API calls, player-data
repairs, ranking recalculations or schedule changes are part of this feature.
