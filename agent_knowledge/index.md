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
appear later, so verify by reading Favorite Songs and keep unconfirmed entries
on hold. The pinned client fixture in `tests/container_contract.py` rejects
grouped favorites. `tests/test_engine.py` covers recovery between songs.
