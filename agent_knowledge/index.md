# Music Sync knowledge index

- [Installation and sign-in](../README.md#quick-start) covers a private local instance.
- [Sync behavior](../README.md#what-gets-synced) covers matching, exclusions and recovery.
- [Operations](../README.md#manage-the-service) covers the user unit, paths and command line.
- [Development](../CONTRIBUTING.md) covers the pinned image, fixtures and verification.
- [Privacy](../SECURITY.md) covers credentials, reports and the release boundary.

`music_sync/plugin.py` registers the dashboard and admin-only command within
Music Assistant. `runner.py` owns the timer and activation state. `engine.py`,
`pairing.py` and `matching.py` plan and apply changes through the adapters in
`apple.py` and `spotify.py`. `store.py` owns the persistent ledger and write
journal. The installer and test harness use separate disposable setup containers.

Spotify can count a playlist position that is absent from a page, then return
an earlier playlist ID when queried for that position. The adapter narrows
the affected range using numeric offsets, verifies the original page again and
coalesces only identical repeats. A missing slot shows a dashboard warning.
Do not accept a changed total, snapshot, ordering or a partial track page.
See the sparse playlist fixtures in `tests/test_spotify.py`.

Apple Music can return HTTP 400 for a comma-separated group of song IDs on
`POST me/favorites` even when the same account can favorite songs individually.
Keep the one-song boundary in `Engine.apply` so each request has a separate
journal entry. Playlist appends still use batches. An accepted favorite may
appear later. Keep an unresolved star separate from the verified ledger and
reserve that recording while other stars proceed. The pinned client fixture
in `tests/container_contract.py` rejects grouped favorites.

Only an interrupted, unacknowledged single star can be retried once, when it
is the only pending favorites request, between five minutes and one day old.
An enabled scan checks the original Spotify track and ISRC, reads Apple's
personalized `inFavorites` flag alongside a known favorite, then rereads the
playlist. The catalog client normally omits the user header, so this check
uses the provider's personalized headers on the fixed Apple HTTPS origin
with redirects disabled. A missing flag, a failed check or an accepted write
leaves the hold in place. See `tests/test_apple.py` and `tests/test_engine.py`.
