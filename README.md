# plex-playlists

Export playlists from Plex to files, and import them back, on the same server or a different one.

It's a single Python script. It needs Python 3.9 or newer and no extra packages.

## Setup

Tell the script where your server is. In PowerShell:

```powershell
$env:PLEX_URL = "https://192.168.1.10:32400"
$env:PLEX_TOKEN = "your-token"   # only if your server asks for one
```

On macOS or Linux, use `export PLEX_URL=...` and `python3` instead of `py`.

- If you get `Remote end closed connection without response`, the server only accepts secure connections: use `https://`.
- If you connect to an IP address over `https://`, add `--insecure` straight after the script name. The connection is still encrypted, but the certificate isn't checked, so only do this on a network you trust.
- If you get a 401 error, the server needs a token. See [Finding an authentication token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). Treat it like a password.

## Use

```powershell
py plex_playlists.py list
py plex_playlists.py export                       # all playlists, to .\playlists
py plex_playlists.py export "Road Trip" -f m3u    # one playlist, as .m3u8
py plex_playlists.py import playlists --dry-run   # preview, changes nothing
py plex_playlists.py import playlists             # a folder of files
py plex_playlists.py import "My Mix.m3u8" --name "New Name"
```

JSON (the default) is best for backups and moving between servers. M3U is for other players. Import accepts `.json` files made by this script, plus `.m3u` and `.m3u8`.

## If the playlist already exists

Choose what happens with `--if-exists`:

| Option | Effect |
|---|---|
| `skip` | Leave the existing playlist alone (default) |
| `merge` | Add only the items it doesn't have yet |
| `append` | Add everything to the end, including repeats |
| `replace` | Swap it for the one in the file |
| `duplicate` | Create a second playlist with the same name |

`replace` deletes the old playlist only after checking the new one. It stops if any items can't be found, unless you add `--allow-missing`.

## Good to know

- Importing doesn't add media to Plex. Items must already be in your library.
- Items are matched by file path, Plex ID, then details such as artist, album and title. Anything not found is listed as `missing:`, and looser matches are marked `check:`.
- Smart playlists are saved as their current contents and come back as regular playlists. Use `export --no-smart` to leave them out.
- Exported files include the file paths on your server, so look before you share them.
