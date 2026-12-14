# Development and verification

The runtime uses the Python environment in
[Music Assistant 2.10.16](https://github.com/music-assistant/server/tree/2.10.16).
The digest in `deploy/image` pins that image. The installer itself uses the
host's standard library. Use uv and Python 3.14 for development.

## Run the checks

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run playwright install chromium
uv run python tests/browser_preview.py
./deploy/check-container
```

Use `CHROMIUM_BIN` to select an existing Chromium executable and skip the
browser download. Set `SYNC_TEST_ARTIFACTS` to a directory to retain synthetic
screenshots. Use the resulting `dashboard.png` for documentation. The browser
test intercepts requests and uses sample catalogs. Never sign in during a test.

The last command needs rootless Podman and pasta. It pulls the pinned image
if needed and runs two checks. A network-disabled container drives the real
provider clients against a local catalog fixture. A second check provisions
a disposable instance and verifies an authenticated startup with no published
ports, no user accounts linked and sync disabled. Set `SYNC_TEST_STORAGE` to
an existing Podman data root to reuse the pinned image. Temporary test data
is separate from a regular installation.

## Where to work

- `music_sync/plugin.py` registers the local assets and the admin command.
  `runner.py` serializes the preview, approval, pause and scheduled scans.
- `engine.py`, `matching.py`, `pairing.py` and `store.py` implement planning,
  matching, duplicate protection and recovery.
- `spotify.py` and `apple.py` use Music Assistant's authenticated clients.
  Add fixture coverage for provider response changes. Preserve rate limits
  and avoid blind retries of non-idempotent requests.
- `deploy/manage.py` installs the plugin and the systemd user unit. Review
  provider method signatures, the setup flow, Python site-packages path and
  image pin together during an upgrade.

Use only synthetic data for test writes. Keep changes additive and ensure
no mutation occurs before an approved preview. Run the container check before
publishing any provider or deployment change.
