# Security and privacy

## Trust boundary

This service is for a single user on a trusted Linux computer. The container
runs as that user. The host publishes the Music Assistant dashboard on
`127.0.0.1:8095` and a Spotify playback callback on `127.0.0.1:5588`. Other
processes on the same computer can reach loopback. Avoid port forwarding,
public reverse proxies and shared desktop sessions.

The plugin runs inside Music Assistant with access to its provider clients.
It can change both libraries after activation. Catalog searches send
recording metadata to the destination service. Music Assistant and its
providers also make their own network requests.

## Private files

Treat the entire `~/.spotify-apple-music-sync/` directory as sensitive.

- `local-login` and the generated `Music-Sync.html` contain the local
  administrator login. Keep both owner-only. The file in `deploy/launcher.html`
  is a template with placeholders.
- `data/` contains provider configuration, caches, logs and the SQLite
  history of account bindings, playlists, song matches and pending writes.
- `share/` contains the dedicated rootless container storage.

Stop the service before making a protected backup. Uninstall preserves
private data for recovery. To retire the installation, pause sync, disconnect
the providers in Music Assistant, revoke their access in both accounts and
uninstall the user service. Remove the private directory only when you are
sure you no longer need its history. Deleting it loses duplicate protection.

## Reports and releases

Send security reports privately to the repository owner. Use a private
vulnerability report if available. Never post an authorization URL, launcher,
password, token, real library response, database or unredacted log in an
issue. Use sample playlists to demonstrate unexpected behavior.

Build release archives from the tracked Git tree. Review filenames, author
metadata and the history that will be shared. Keep user files and local
installation state outside the repository.
