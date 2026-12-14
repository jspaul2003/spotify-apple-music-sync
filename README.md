# Spotify ↔ Apple Music Sync

Keep **Spotify Liked Songs**, **Apple Music Favorite Songs** and your personal
playlists in sync from a Linux desktop. Preview the matches, choose the
collections and let a local service copy new additions in both directions.
Your music stays on the streaming services.

**Beta · Linux · Self-hosted** — This independent project runs as a plugin in
a dedicated [Music Assistant](https://www.music-assistant.io/) container.
Provider access and catalog availability can change. Start with a small
playlist and review the proposed changes before enabling sync.

<details>
<summary>See the dashboard with sample playlists</summary>

![Example preview showing additions in both directions, two new private playlists and one skipped song](docs/dashboard.png)

</details>

## Quick start

Use a normal Linux desktop account with a running systemd user session.
You need Bash, Python 3.10+ at `/usr/bin/python3`, rootless Podman at
`/usr/bin/podman`, the `pasta` network helper from `passt` and a web browser.
The reference environment is Fedora Workstation on x86-64. Both
`127.0.0.1:8095` and `127.0.0.1:5588` must be free. The installer creates
its own instance. Leave an existing Music Assistant installation in place
and resolve any port conflicts before proceeding.

You also need [Spotify Premium](https://www.music-assistant.io/music-providers/spotify/)
and an [Apple Music subscription](https://www.music-assistant.io/music-providers/apple-music/)
with Sync Library enabled. The setup uses Music Assistant's account flows.
Playback setup can require a second Spotify approval even though sync only
uses metadata.

From the root of a clone or extracted release, run these commands without sudo.

```bash
./music-sync check
./music-sync install
./music-sync open
```

The installer downloads a pinned Music Assistant image, initializes a local
administrator before exposing the loopback ports and starts a systemd user
service. The last command opens a private shortcut on this computer. If your
desktop lacks `xdg-open`, open the file shown in the terminal.

1. Choose **Open music sync** and connect each service. Sign in only through
   the official account screens. Keep authorization codes and callback
   addresses private.
2. Choose **Preview sync**. If prompted, choose Apple's system Favorite Songs
   playlist. Large libraries can take time because the providers limit API
   traffic. The preview can finish while the browser is closed.
3. Review the matches and uncheck any collections you want to leave alone.
   Check both the name and visibility of each paired list. **Enable two-way
   sync** starts the first import. A changed plan needs a new review.

The service normally checks for additions every 15 minutes while online.
Scans never overlap. **Sync now** requests an extra scan. **Pause** stops
writes after the current request and lets you revise the selection.
**Sign out** ends the dashboard session while enabled sync continues.

## What gets synced

| Change | Result |
| --- | --- |
| Like or favorite a song | Adds the matched recording to the other service's favorites |
| Add tracks to a selected playlist | Appends missing recordings in source order |
| Create a new private personal playlist | Automatically pairs it or creates a private copy |
| Make a playlist public | Requires explicit review for the changed visibility |
| Remove a track, unlike, rename, reorder or delete | Leaves the change local to that service |

- The first sync combines the selected collections. Unique playlist names
  match after normalizing case and whitespace. Links then follow playlist
  IDs. Duplicate names, collaborative lists and followed playlists are
  skipped. A missing linked playlist pauses its link.
- Recording matches prefer an ISRC. When one is missing, a single candidate
  must match the title, artist and duration within two seconds. Known clean
  and explicit versions stay separate. Regional restrictions, uploads and
  ambiguous editions can prevent a match.
- The worker records an intent before each write and checks the result by
  reading the destination. It remembers previous matches so a removed song
  stays removed. A lost reply or asynchronous addition can leave a batch on
  hold to prevent accidental duplicates.
- The dashboard lists skipped items, unavailable Spotify entries and held
  changes. Changes already accepted by the providers cannot be undone by
  pausing or uninstalling.

## Manage the service

Run these commands from the repository as the user who installed the service.

| Command | Effect |
| --- | --- |
| `./music-sync check` | Check host dependencies and port availability |
| `./music-sync install` | Install or update the plugin and start the service |
| `./music-sync open` | Open the private launcher for the dashboard or Music Assistant |
| `./music-sync status` | Show connection states and pending counts without song names |
| `./music-sync stop` | Stop the service and disable automatic startup |
| `./music-sync start` | Start the service and restore automatic startup |
| `./music-sync uninstall` | Remove the unit and shortcut, retaining private data and history |

The unit is `spotify-apple-music-sync.service`. The service starts with the
systemd user manager. Starting at boot without a desktop login also requires
user lingering. The activation state survives restarts. Pause in the dashboard
before an update if you want to prevent automatic writes after startup.

Keep `~/.spotify-apple-music-sync/` private. It contains the administrator
shortcut, account state, matching history, logs and dedicated Podman storage.
The shortcut grants administrator access. Never share it. See
[security and privacy](SECURITY.md) for backup and removal precautions.

## Troubleshooting

- **Spotify sign-in.** Use the same account for both prompts. If the browser
  callback times out, paste the full local address into the dashboard's
  callback field only. For accounts requiring Soloist, use the launcher's
  **Music Assistant** button and its music source settings. Review
  [Spotify setup requirements](https://www.music-assistant.io/music-providers/spotify/)
  before choosing a backend.
- **Apple Music favorites.** Look under **Library → Playlists → Favorite Songs**.
  If the system playlist is missing, favorite a song and allow Sync Library to
  update. The service submits favorites one by one and checks the playlist
  afterward. Large imports can take several minutes.
- **Interrupted imports.** An HTTP 400 request error can occur with a valid
  login. Leave sync enabled for the next check or use **Sync now**. The
  service rechecks existing songs before resuming. If Apple Music rejects
  access, pause sync, reconnect Apple Music and review a fresh preview.
- **A missing favorite.** One unconfirmed favorite can wait while other songs
  sync. If Apple didn't acknowledge the request, the service can retry it
  once after five minutes and within a day. It checks the original Spotify
  like, the recording code, Apple's [favorite status](https://developer.apple.com/documentation/applemusicapi/songs/attributes-data.dictionary)
  and the latest playlist first. Accepted requests stay on hold until
  confirmed. This retry never applies to playlist creation or appends.
- **Incomplete lists.** A missing Spotify playlist entry triggers a narrower
  recheck. The preview flags unresolved gaps. A changing list or an incomplete
  song page stops that scan. Let edits settle and refresh the preview.
- **Unconfirmed changes.** Allow a later scan to check the batch. If it stays
  on hold, check both apps, pause, preview and choose **Clear holds and
  preview** only after both libraries have settled. Review again before
  enabling. Clearing a hold early can cause duplicates.
- **Startup issues.** Run `./music-sync check`, `./music-sync status` and
  `systemctl --user is-active spotify-apple-music-sync.service`. Check that
  rootless Podman and pasta work under your account. Keep logs local.
  Rerun `./music-sync install` from a known working revision to restore
  the plugin. Never reset the data directory to fix a sign-in issue.

See [development and verification](CONTRIBUTING.md) for the test suite,
container contract and sample dashboard. Spotify, Apple Music and Music
Assistant are independent services and projects. This tool is unaffiliated.
