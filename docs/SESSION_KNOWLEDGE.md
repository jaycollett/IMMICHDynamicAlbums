# Session knowledge

Dated, non-obvious learnings. Newest first. Correct entries in place when they turn out wrong.

## 2026-12-20: Immich v4.0.0 API changes (verified against the live server's /api/spec.json)

### Search paging and filters

- `POST /search/metadata` now pages with a `cursor`. The response's `assets.nextCursor` goes back as `cursor` in the next request, and a null `nextCursor` means you're on the last page.
- The old top-level filters (`takenAfter`, `takenBefore`, `createdAfter`, `createdBefore`, `isFavorite`, `make`, `model`, `personIds`, `page`, ...) are deprecated, not removed. A request that uses them still validates and still pages with `nextPage`, but `nextCursor` is always null. Sending one of them together with `cursor` gets a 400: "Deprecated field takenBefore cannot be combined with cursor". A loop that only follows `nextCursor` while still sending the old fields silently stops after the first page.
- The new form puts everything under `filter`:
  - `takenAt: {gte, lte}` and `createdAt: {gte, lte}`. `gte`/`lte` match the old inclusive `takenAfter`/`takenBefore`; an asset at the exact boundary timestamp is included both ways.
  - `isFavorite: {eq: bool}`, `make: {eq}`, `model: {eq}`.
  - `personIds: {all: [...]}` keeps the old AND semantics. `{any: [...]}` gives OR.
  - `albumIds: {any: [albumId]}` lists an album's assets.
  - `type: {eq: "IMAGE"}` or `{in: [...]}` is available. The app still filters types client-side.
- The new `filter` search does NOT exclude trash. The legacy builder adds `deletedAt IS NULL` unless `withDeleted` is set (server database.ts `searchAssetBuilderLegacy`); the v4 builder (`searchAssetBuilder`) adds nothing. Send `trashedAt: {eq: null}` to exclude trash; the client now adds it to every search unless the caller sets `trashedAt`. Corrected 2026-12-20: an earlier note here said trash handling did not change. That came from comparing old and new queries on the live library (up to 81,138 assets across 82 pages) while the trash held 0 assets, so the comparison could not show the difference.
- Default visibility does match: neither path filters `hidden` (live photo video parts), and both exclude `locked` for other users.
- `size` is capped at 1000 and larger values get a 400. Dates must be ISO 8601 with a zone (`Z` or `+00:00`). A naive `2024-07-04T00:00:00` is rejected by both the old and new fields.
- Form-encoded bodies get a 400 ("expected object"), so JSON is required.
- `PUT /albums/{id}/assets` answers 200 with one `{id, success, error}` per ID. Failures (`not_found`, `no_permission`, ...) do not fail the request, so the client records only IDs with `success` or `error: "duplicate"` (already in the album).

### Other response changes that bit this app

- `GET /albums/{id}` no longer includes `assets`. Use the search above with `albumIds` to get album membership. `assetCount` is still there.
- `GET /people` is paginated: 500 per page by default, `size` up to 1000, with `hasNextPage` and `total` in the response. This library has 2,089 people, so reading only the first page dropped most of them. That predates v4, but v4 is when we noticed.
- `UpdateAlbumDto` (PATCH /albums/{id}) has no `albumUsers`. The key is stripped silently, so a PATCH that tries to change sharing does nothing. Sharing changes go through `PUT /albums/{id}/users` (add), `PUT /albums/{id}/user/{userId}` (role), and `DELETE /albums/{id}/user/{userId}` (remove). These need the `albumUser.create`, `albumUser.update`, and `albumUser.delete` API key permissions.
- `GET /assets/{id}/thumbnail?size=original` is gone. `preview`, `thumbnail`, and `fullsize` remain.

### 429s from photos.collett.us (HAProxy, not Immich)

- The 117-byte 429 body is HAProxy's built-in "429 Too Many Requests" page. The `www` frontend tracks every source IP and denies anything over 300 requests in 10s (`acl http_abuse sc1_http_req_rate gt 300` in /etc/haproxy/haproxy.cfg). Immich itself returned no 429s in a 120-request burst on the LAN port.
- On the VM, photos.collett.us resolves to the HAProxy VIP 192.168.0.200, so the container's traffic counts against that limit. The app used to send 100 to 160 requests per second and tripped the limit about 400 requests into each hourly cycle. Denied requests count too, so every later rule in that cycle failed instantly.
- The fix in the app: every request waits on a shared limiter (`IMMICH_MAX_REQUESTS_PER_SECOND`, default 25), and a 429 is retried up to 5 times with 0, 4, 8, 16, 32s backoff, or `Retry-After` when present. HAProxy's 429 sends no `Retry-After`.
- Stock urllib3 retries the first time with no wait and treats `Retry-After: 0` as absent. The client's `_PacedRetry` waits at least 4s when there is no `Retry-After`, caps `Retry-After` at 60s, and queues retried requests on the same rate limiter.
- `requests` passes `timeout=None` to the adapter when the caller sets none, so `kwargs.setdefault("timeout", ...)` in `HTTPAdapter.send` never applies. The adapter replaces `None` with (10, 120).
- Pointing `IMMICH_BASE_URL` at `http://192.168.0.106:2283/api` skips the edge entirely. Both URLs serve the same v4 API.

### Deployment notes

- Before this change the running container was an old image on Python 3.11 (tracebacks show /usr/local/lib/python3.11), even though the Dockerfile on main builds Python 3.13. `latest` only moves when a GitHub release is published.
- The screenshots rule fetches `GET /assets/{id}` for every image uploaded since 2026-01-04 (3,881 on 2026-12-20) on every cycle. At 25 req/s that adds about 2.5 minutes per hourly run. Search can return `width`/`height` (and `exifInfo` with `withExif: true`), which would remove those per-asset calls if this ever needs to go faster.
- Immich allows several people with the same name (unmerged face clusters). Rules match photos of ANY same-named person; the startup log lists duplicates. On 2026-12-20 this library had 29 named people and no duplicates.
- Person face counts are not in `GET /people`; they need `GET /people/{id}/statistics` and the `person.statistics` permission, which is why duplicate names are ORed instead of picking the biggest cluster.
