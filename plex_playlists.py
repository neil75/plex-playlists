#!/usr/bin/env python3
"""Export and import Plex playlists. Needs only Python 3.9+, no packages.

Set the server once per terminal (PowerShell):

    $env:PLEX_URL   = "http://192.168.1.10:32400"
    $env:PLEX_TOKEN = "your-token"    # only if the server asks for one

Then:

    py plex_playlists.py list
    py plex_playlists.py export                        # everything -> .\\playlists\\*.json
    py plex_playlists.py export "Road Trip" -f m3u     # one playlist, as .m3u8
    py plex_playlists.py import playlists --dry-run    # show what would match
    py plex_playlists.py import playlists              # do it

JSON is the format to use for backups and moving between servers: it keeps the
IDs and metadata needed to find each item again. M3U is for other players.
"""

import argparse
import json
import os
import re
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

PAGE = 500          # items fetched per request
BATCH = 100         # items added per request (keeps URLs short)
FORMAT_VERSION = 1

# playlist type -> [(library section type, Plex metadata type number)]
SECTION_TYPES = {
    "audio": [("artist", 10)],
    "video": [("movie", 1), ("show", 4)],
    "photo": [("photo", 13)],
}
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wma",
             ".alac", ".aif", ".aiff", ".ape", ".dsf", ".dff", ".wv", ".mka", ".m4b"}
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".tif", ".tiff", ".bmp", ".webp"}


class PlexError(Exception):
    pass


# ---------------------------------------------------------------- Plex API

class Plex:
    def __init__(self, url, token, insecure=False):
        if "://" not in url:
            url = "http://" + url
        self.url = url.rstrip("/")
        self.token = token
        self.ctx = ssl._create_unverified_context() if insecure else None
        self._machine_id = None

    def request(self, method, path, params=None, headers=None):
        url = self.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method, headers={
            "Accept": "application/json",
            "X-Plex-Client-Identifier": "plex-playlists-script",
            "X-Plex-Product": "plex_playlists.py",
            **({"X-Plex-Token": self.token} if self.token else {}),
            **(headers or {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=120, context=self.ctx) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise PlexError(
                    "Plex rejected the token (401). Check PLEX_TOKEN." if self.token else
                    "this server requires a token (401). Set PLEX_TOKEN, or allow this PC's "
                    "IP address without auth in Plex under Settings > Network.") from None
            raise PlexError(f"{method} {path} failed: HTTP {e.code} {e.reason}") from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            hint = ""
            if isinstance(reason, ssl.SSLError):
                hint = " (for a self-signed certificate, add --insecure)"
            raise PlexError(f"Can't reach {self.url}: {reason}{hint}") from None
        if not body.strip():
            return {}
        try:
            return json.loads(body).get("MediaContainer", {})
        except (ValueError, AttributeError):
            raise PlexError(f"{self.url} did not answer like a Plex server.") from None

    def paged(self, path, params=None):
        start = 0
        while True:
            c = self.request("GET", path, params, {
                "X-Plex-Container-Start": str(start),
                "X-Plex-Container-Size": str(PAGE),
            })
            items = c.get("Metadata", [])
            yield from items
            start += len(items)
            if not items or start >= int(c.get("totalSize", c.get("size", 0))):
                return

    @property
    def machine_id(self):
        if self._machine_id is None:
            self._machine_id = self.request("GET", "/identity").get("machineIdentifier")
            if not self._machine_id:
                raise PlexError("The server did not report its machine identifier.")
        return self._machine_id

    def playlists(self):
        return list(self.paged("/playlists"))

    def playlist_items(self, key):
        return list(self.paged(f"/playlists/{key}/items", {"includeGuids": 1}))

    def sections(self):
        return self.request("GET", "/library/sections").get("Directory", [])

    def _uri(self, keys):
        return (f"server://{self.machine_id}/com.plexapp.plugins.library"
                f"/library/metadata/{','.join(keys)}")

    def add_items(self, playlist_key, keys):
        for batch in batches(keys):
            self.request("PUT", f"/playlists/{playlist_key}/items", {"uri": self._uri(batch)})

    def create_playlist(self, title, kind, keys):
        first, *rest = batches(keys)
        made = self.request("POST", "/playlists", {
            "type": kind, "title": title, "smart": 0, "uri": self._uri(first)})
        try:
            key = made["Metadata"][0]["ratingKey"]
        except (KeyError, IndexError):
            raise PlexError(f"Plex did not confirm creating '{title}'.") from None
        for batch in rest:
            self.add_items(key, batch)
        return key

    def delete_playlist(self, key):
        self.request("DELETE", f"/playlists/{key}")


def batches(keys):
    """Split into requests, never repeating an item within one request.

    Repeats inside a single request could be collapsed by the server, which
    would lose tracks that are deliberately in a playlist twice.
    """
    out, cur = [], []
    for k in keys:
        if len(cur) >= BATCH or k in cur:
            out.append(cur)
            cur = []
        cur.append(k)
    if cur:
        out.append(cur)
    return out


# ---------------------------------------------------------------- helpers

def norm(s):
    return " ".join(unicodedata.normalize("NFC", str(s or "")).casefold().split())


def norm_path(p):
    return unicodedata.normalize("NFC", str(p or "")).replace("\\", "/").casefold()


def path_parts(p):
    return [x for x in norm_path(p).split("/") if x not in ("", ".", "..")]


def common_tail(a, b):
    n = 0
    for x, y in zip(reversed(a), reversed(b)):
        if x != y:
            break
        n += 1
    return n


def simplify(m):
    """Reduce a Plex metadata record to the portable fields we store."""
    files = [p["file"] for media in m.get("Media", []) for p in media.get("Part", [])
             if p.get("file")]
    item = {
        "type": m.get("type"),
        "title": m.get("title"),
        "artist": m.get("originalTitle") if m.get("type") == "track" else None,
        "parent": m.get("parentTitle"),             # album / season
        "grandparent": m.get("grandparentTitle"),   # album artist / show
        "parent_index": m.get("parentIndex"),       # disc / season number
        "index": m.get("index"),                    # track / episode number
        "year": m.get("year"),
        "duration_ms": m.get("duration"),
        "guid": m.get("guid"),
        "external_ids": [g["id"] for g in m.get("Guid", []) if g.get("id")],
        "files": files,
    }
    return {k: v for k, v in item.items() if v not in (None, [], "")}


def describe(item):
    title = item.get("title") or (item.get("files") or ["?"])[0]
    if item.get("type") == "episode":
        return (f"{item.get('grandparent', '?')} S{item.get('parent_index', '?')}"
                f"E{item.get('index', '?')} - {title}")
    who = item.get("artist") or item.get("grandparent")
    if who:
        return f"{who} - {title}"
    return f"{title} ({item['year']})" if item.get("year") else title


def safe_filename(title):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")[:150] or "playlist"
    if re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name, re.I):
        name = "_" + name
    return name


# ---------------------------------------------------------------- matching

class Library:
    """Index of one kind of media on the server, used to find playlist items."""

    def __init__(self, plex, kind):
        self.items = {}
        self.by_file, self.by_name = defaultdict(list), defaultdict(list)
        self.by_id, self.by_meta = defaultdict(list), defaultdict(list)
        self.by_artist_title = defaultdict(list)
        for section in plex.sections():
            for section_type, number in SECTION_TYPES[kind]:
                if section.get("type") != section_type:
                    continue
                print(f"  reading library '{section.get('title')}'...", file=sys.stderr)
                for m in plex.paged(f"/library/sections/{section['key']}/all",
                                    {"type": number, "includeGuids": 1}):
                    self._add(str(m["ratingKey"]), simplify(m))

    def _add(self, key, item):
        self.items[key] = item
        for f in item.get("files", []):
            self.by_file[norm_path(f)].append(key)
            self.by_name[path_parts(f)[-1]].append(key)
        for i in self._ids(item):
            self.by_id[i].append(key)
        meta = self._meta(item)
        if meta:
            self.by_meta[meta].append(key)
        for who in {norm(item.get("artist")), norm(item.get("grandparent"))} - {""}:
            self.by_artist_title[who, norm(item.get("title"))].append(key)

    @staticmethod
    def _ids(item):
        ids = [item.get("guid", "")] + item.get("external_ids", [])
        # local:// ids are only meaningful on the server that made them
        return [i for i in ids if i and not i.startswith("local://")]

    @staticmethod
    def _meta(item):
        t = item.get("type")
        if t == "track":
            key = (t, norm(item.get("grandparent")), norm(item.get("parent")),
                   norm(item.get("title")))
        elif t == "episode":
            key = (t, norm(item.get("grandparent")), item.get("parent_index"), item.get("index"))
        elif t == "movie":
            key = (t, norm(item.get("title")), item.get("year"))
        else:
            return None
        return None if any(k in (None, "") for k in key) else key

    def _best(self, keys, item):
        """Pick among equally valid candidates: closest path, then number, then length."""
        want = [path_parts(f) for f in item.get("files", [])]

        def score(key):
            c = self.items[key]
            tail = max((common_tail(w, path_parts(f)) for w in want
                        for f in c.get("files", [])), default=0)
            same_no = (item.get("index") is not None
                       and (c.get("parent_index"), c.get("index"))
                       == (item.get("parent_index"), item.get("index")))
            if item.get("duration_ms") and c.get("duration_ms"):
                gap = abs(int(item["duration_ms"]) - int(c["duration_ms"]))
            else:
                gap = float("inf")
            return (-tail, not same_no, gap)
        return min(dict.fromkeys(keys), key=score)

    def _by_path_tail(self, item):
        """Same file under a different root folder, e.g. D:\\Music vs /data/music."""
        best, winners = 0, set()
        for f in item.get("files", []):
            want = path_parts(f)
            if not want:
                continue
            for key in self.by_name.get(want[-1], []):
                cand = self.items[key]
                if item.get("title") and item.get("type") \
                        and norm(item["title"]) != norm(cand.get("title")):
                    continue
                for g in cand.get("files", []):
                    n = common_tail(want, path_parts(g))
                    if n < min(2, len(want)):
                        continue
                    if n > best:
                        best, winners = n, {key}
                    elif n == best:
                        winners.add(key)
        return winners.pop() if len(winners) == 1 else None

    def find(self, item):
        """Return (ratingKey, how it matched) or (None, None)."""
        for f in item.get("files", []):
            hits = self.by_file.get(norm_path(f))
            if hits:
                return self._best(hits, item), "file"
        for i in self._ids(item):
            hits = self.by_id.get(i)
            if hits:
                return self._best(hits, item), "id"
        hits = self.by_meta.get(self._meta(item))
        if hits:
            return self._best(hits, item), "metadata"
        key = self._by_path_tail(item)
        if key:
            return key, "path"
        for who in (item.get("artist"), item.get("grandparent")):
            hits = self.by_artist_title.get((norm(who), norm(item.get("title")))) if who else None
            if hits:
                return self._best(hits, item), "artist+title"
        return None, None


# ---------------------------------------------------------------- files

def write_json(path, playlist, items):
    data = {
        "format": "plex-playlist", "version": FORMAT_VERSION,
        "title": playlist["title"], "type": playlist["playlistType"],
        "smart": bool(int(playlist.get("smart") or 0)),
        "items": items,
    }
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_m3u(path, playlist, items):
    lines, skipped = ["#EXTM3U", f"#PLAYLIST:{playlist['title']}"], 0
    for it in items:
        if not it.get("files"):
            skipped += 1
            continue
        secs = round(int(it["duration_ms"]) / 1000) if it.get("duration_ms") else -1
        lines += [f"#EXTINF:{secs},{describe(it)}", it["files"][0]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return skipped


def read_playlist(path):
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")

    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise PlexError(f"not valid JSON: {e}") from None
        if not isinstance(data, dict) or data.get("format") != "plex-playlist":
            raise PlexError("not a playlist exported by this script")
        if data.get("version", 0) > FORMAT_VERSION:
            raise PlexError("exported by a newer version of this script")
        if data.get("type") not in SECTION_TYPES:
            raise PlexError(f"unknown playlist type {data.get('type')!r}")
        return data

    title, items, info = path.stem, [], {}
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#PLAYLIST:"):
            title = line[10:].strip() or title
        elif line.startswith("#EXTINF:"):
            secs, _, label = line[8:].partition(",")
            info = {}
            m = re.match(r"\d+", secs)
            if m and int(m[0]):
                info["duration_ms"] = int(m[0]) * 1000
            artist, dash, name = label.partition(" - ")
            if dash:
                info.update(artist=artist.strip(), title=name.strip())
            elif label.strip():
                info["title"] = label.strip()
        elif line and not line.startswith("#"):
            if line.lower().startswith("file://"):
                line = urllib.parse.unquote(urllib.parse.urlparse(line).path)
                line = re.sub(r"^/(?=[A-Za-z]:)", "", line)
            items.append({**info, "files": [line]})
            info = {}
    exts = Counter(os.path.splitext(i["files"][0])[1].lower() for i in items)
    audio = sum(n for e, n in exts.items() if e in AUDIO_EXT)
    photo = sum(n for e, n in exts.items() if e in PHOTO_EXT)
    kind = "audio" if audio * 2 >= len(items) else "photo" if photo * 2 >= len(items) else "video"
    return {"title": title, "type": kind, "items": items}


# ---------------------------------------------------------------- commands

def cmd_list(plex, args):
    rows = plex.playlists()
    for p in rows:
        smart = "smart" if int(p.get("smart") or 0) else ""
        print(f"{p.get('playlistType', '?'):6} {p.get('leafCount', 0):>6} items  "
              f"{smart:5}  {p['title']}")
    print(f"\n{len(rows)} playlist(s)")
    return 0


def cmd_export(plex, args):
    playlists = [p for p in plex.playlists() if p.get("playlistType") in SECTION_TYPES]
    status = 0
    if args.names:
        wanted = {norm(n) for n in args.names}
        for n in args.names:
            if norm(n) not in {norm(p["title"]) for p in playlists}:
                print(f"No playlist called '{n}'", file=sys.stderr)
                status = 1
        playlists = [p for p in playlists if norm(p["title"]) in wanted]
    if args.no_smart:
        playlists = [p for p in playlists if not int(p.get("smart") or 0)]

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    used = set()
    for p in playlists:
        items = [simplify(m) for m in plex.playlist_items(p["ratingKey"])]
        base = name = safe_filename(p["title"])
        n = 2
        while name.casefold() in used:
            name, n = f"{base} ({n})", n + 1
        used.add(name.casefold())
        note = " (smart: saved as its current contents)" if int(p.get("smart") or 0) else ""
        if args.format in ("json", "both"):
            write_json(out / f"{name}.json", p, items)
        if args.format in ("m3u", "both"):
            skipped = write_m3u(out / f"{name}.m3u8", p, items)
            if skipped:
                note += f" ({skipped} without a file path left out of the M3U)"
        print(f"exported {len(items):>5} items  {p['title']}{note}")
    print(f"\n{len(playlists)} playlist(s) written to {out.resolve()}")
    return status


def cmd_import(plex, args):
    files, status = [], 0
    for arg in map(Path, args.paths):
        if arg.is_dir():
            found = sorted(f for f in arg.iterdir()
                           if f.suffix.lower() in (".json", ".m3u", ".m3u8"))
            # "export -f both" writes each playlist twice; prefer the JSON
            stems = {f.stem for f in found if f.suffix.lower() == ".json"}
            files += [f for f in found if f.suffix.lower() == ".json" or f.stem not in stems]
        elif arg.is_file():
            files.append(arg)
        else:
            print(f"Not found: {arg}", file=sys.stderr)
            status = 1
    if args.name and len(files) != 1:
        raise PlexError("--name works with exactly one playlist file.")

    # Only playlists that were there before this run count as existing, so two
    # exported playlists that share a name never overwrite each other.
    existing = defaultdict(list)
    for p in plex.playlists():
        existing[p.get("playlistType"), p["title"]].append(p)
    libraries = {}

    for path in files:
        try:
            data = read_playlist(path)
        except (PlexError, OSError) as e:
            print(f"\n{path.name}: skipped, {e}", file=sys.stderr)
            status = 1
            continue
        title, kind, items = args.name or data["title"], data["type"], data["items"]
        print(f"\n{title}  [{kind}, {len(items)} items]")
        slot = existing[kind, title]
        if slot and args.if_exists == "skip":
            print("  already on the server, skipped (see --if-exists)")
            continue
        if slot and args.if_exists in ("replace", "append", "merge"):
            if len(slot) > 1:
                print("  skipped: several playlists on the server have this name")
                status = 1
                continue
            if int(slot[0].get("smart") or 0):
                print("  skipped: the one on the server is a smart playlist")
                status = 1
                continue

        if kind not in libraries:
            libraries[kind] = Library(plex, kind)
        lib = libraries[kind]
        keys, how, missing = [], Counter(), []
        for item in items:
            key, method = lib.find(item)
            if not key:
                missing.append(item)
                continue
            keys.append(key)
            how[method] += 1
            if method == "artist+title":
                print(f"  check: {describe(item)}  ->  {describe(lib.items[key])}"
                      f" [{lib.items[key].get('parent', '?')}]")
        detail = ", ".join(f"{n} by {m}" for m, n in how.most_common())
        print(f"  matched {len(keys)} of {len(items)}" + (f" ({detail})" if detail else ""))
        for item in missing:
            print(f"  missing: {describe(item)}")
        if missing:
            status = 1
        if not keys:
            print("  nothing to import")
            continue
        if missing and slot and args.if_exists == "replace" and not args.allow_missing:
            print("  not replaced, because items would be lost (add --allow-missing to do it anyway)")
            continue
        before = []
        if slot and args.if_exists in ("append", "merge"):
            before = [str(m["ratingKey"]) for m in plex.playlist_items(slot[0]["ratingKey"])]
        if slot and args.if_exists == "merge":
            found, have = len(keys), set(before)
            keys = [k for k in dict.fromkeys(keys) if k not in have]
            print(f"  {len(keys)} new, {found - len(keys)} already in the playlist or repeated")
            if not keys:
                print("  nothing to add")
                continue
        if args.dry_run:
            print("  dry run, nothing changed")
            continue

        if slot and args.if_exists in ("append", "merge"):
            key = slot[0]["ratingKey"]
            plex.add_items(key, keys)
            expected, verb = before + keys, "added to"
        else:
            key = plex.create_playlist(title, kind, keys)
            expected, verb = keys, "created"
        actual = [str(m["ratingKey"]) for m in plex.playlist_items(key)]
        if actual != expected:
            status = 1
            what = "order" if Counter(actual) == Counter(expected) else "contents"
            print(f"  warning: the {what} on the server differ from the file "
                  f"({len(actual)} items, expected {len(expected)})")
            if slot and args.if_exists == "replace":
                print("  the old playlist was kept alongside the new one")
                continue
        if slot and args.if_exists == "replace":
            plex.delete_playlist(slot[0]["ratingKey"])   # only once the new one is verified
            verb = "replaced"
            slot.clear()
        print(f"  {verb} '{title}'")
    return status


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("PLEX_URL", "http://localhost:32400"),
                    help="server address (default: PLEX_URL, else http://localhost:32400)")
    ap.add_argument("--token", default=os.environ.get("PLEX_TOKEN"),
                    help="Plex token, if the server needs one (default: PLEX_TOKEN)")
    ap.add_argument("--insecure", action="store_true", help="accept any HTTPS certificate")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="show the playlists on the server").set_defaults(run=cmd_list)

    p = sub.add_parser("export", help="save playlists to files")
    p.add_argument("names", nargs="*", help="playlist names (default: all)")
    p.add_argument("-o", "--output", default="playlists", help="folder (default: playlists)")
    p.add_argument("-f", "--format", choices=["json", "m3u", "both"], default="json")
    p.add_argument("--no-smart", action="store_true", help="leave out smart playlists")
    p.set_defaults(run=cmd_export)

    p = sub.add_parser("import", help="create playlists from files")
    p.add_argument("paths", nargs="+", help=".json/.m3u/.m3u8 files, or folders of them")
    p.add_argument("--name", help="import under a different name (one file only)")
    p.add_argument("--if-exists", choices=["skip", "replace", "append", "merge", "duplicate"],
                   default="skip", help="when the name is already taken (default: skip); append adds "
                        "everything, merge adds only what isn't there yet")
    p.add_argument("--allow-missing", action="store_true",
                   help="let 'replace' go ahead even if some items weren't found")
    p.add_argument("--dry-run", action="store_true", help="show matches, change nothing")
    p.set_defaults(run=cmd_import)

    args = ap.parse_args()
    try:
        return args.run(Plex(args.url, args.token, args.insecure), args)
    except PlexError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
