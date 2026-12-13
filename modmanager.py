"""Loadout for Steam games on Windows.

Pick one of your installed Steam games, search GameBanana, Thunderstore, Nexus Mods,
Steam Workshop and GitHub, and install mods with one click where the site allows it
(dependencies included). Anything else is added from the file you downloaded. Every file a mod overwrites is backed up and
put back when you turn the mod off.

Run it with a double-click or `py modmanager.py`; it opens in your browser.
"""
import html
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath

HOME = Path(os.environ.get("MODMANAGER_HOME") or Path(os.environ.get("APPDATA", "")) / "ModManager")
STATE = HOME / "state.json"
TOKEN = secrets.token_urlsafe(16)
LOCK = threading.Lock()  # installs touch game folders and the state file: one change at a time
GB, TS = "https://gamebanana.com/apiv11", "https://thunderstore.io"
NX = "https://api.nexusmods.com/v2/graphql"
ARCHIVES = (".zip", ".rar", ".7z")
q = urllib.parse.quote


class UserError(Exception):
    pass


state = json.loads(STATE.read_text()) if STATE.exists() else {"games": {}}


def save():
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)  # atomic: a crash never leaves a half-written state file


# ---------- network ----------

def open_url(url, data=None):
    if not url.startswith("https://"):
        raise UserError(f"Refusing a non-https address: {url}")
    headers = {"User-Agent": "Loadout/1.0"} | ({"Content-Type": "application/json"} if data else {})
    return urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=60)


def get(url, **params):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with open_url(url) as r:
        return json.load(r)


def gql(query, **variables):
    with open_url(NX, json.dumps({"query": query, "variables": variables}).encode()) as r:
        d = json.load(r)
    if d.get("errors"):
        raise UserError(d["errors"][0]["message"])
    return d["data"]


def download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open_url(url) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


# ---------- files (Windows refuses to delete read-only files, and game folders are full of them) ----------

def unlink(p):
    try:
        p.unlink(missing_ok=True)
    except PermissionError:
        os.chmod(p, stat.S_IWRITE)
        p.unlink()


def force(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree_quiet(p):
    try:
        shutil.rmtree(p, onexc=force)
    except OSError:
        pass


def unpack(archive, dest):
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)  # zipfile strips ../ and absolute paths
        return
    dest.mkdir(parents=True, exist_ok=True)
    # Windows' own tar.exe (bsdtar) reads .rar and .7z and refuses ../ paths; Git's tar on PATH can't
    tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    r = subprocess.run([str(tar), "-xf", str(archive), "-C", str(dest)], capture_output=True, text=True)
    if r.returncode:
        raise UserError(f"Couldn't unpack {archive.name}: {r.stderr.strip()}\n"
                        "Extract it with 7-Zip and add the folder instead.")


def place(path, dest):
    """Archives are unpacked; single mod files (.jar, .pak, .asi, ...) are kept as they are."""
    if path.suffix.lower() in ARCHIVES:
        unpack(path, dest)
    else:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest / path.name)


# ---------- turning mods on and off ----------

def lib(gid, key=""):
    return HOME / "library" / gid / key


def files_of(d):
    return sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file())


def undo(root, bak, rec):
    backed = set(rec["backed_up"])
    for f in rec["files"]:
        unlink(root / f)
        if f in backed:
            shutil.copy2(bak / f, root / f)
    for d in reversed(rec["dirs"]):
        try:
            (root / d).rmdir()
        except OSError:
            pass  # not empty: the game put its own files there, keep them
    rmtree_quiet(bak)  # best-effort: failing here must not undo the restore above


def enable(gid, key):
    g = state["games"][gid]
    root, src, bak = Path(g["folder"]), lib(gid, key), HOME / "backup" / gid / key
    files = files_of(src)
    # lower(): Windows treats Scripts\a.asi and scripts\A.asi as the same file
    owner = {f.lower(): m["name"] for m in g["mods"].values() if m["enabled"] for f in m["files"]}
    clash = [f"{f} (from {owner[f.lower()]})" for f in files if f.lower() in owner]
    if clash:
        raise UserError("It overwrites files of a mod that is on:\n" + "\n".join(clash[:10]))
    rec = {"files": [], "backed_up": [], "dirs": []}
    try:
        for f in files:
            dst, d = root / f, root
            for part in Path(f).parts[:-1]:
                d = d / part
                if not d.exists():
                    d.mkdir()
                    rec["dirs"].append(str(d.relative_to(root)))
            if dst.exists():
                (bak / f).parent.mkdir(parents=True, exist_ok=True)
                unlink(bak / f)  # stale read-only backup from an interrupted run
                shutil.copy2(dst, bak / f)
                rec["backed_up"].append(f)
            rec["files"].append(f)
            unlink(dst)
            shutil.copy2(src / f, dst)
    except BaseException:
        undo(root, bak, rec)  # leave the game folder exactly as it was
        raise
    g["mods"][key].update(rec, enabled=True)


def disable(gid, key):
    g = state["games"][gid]
    m = g["mods"][key]
    undo(Path(g["folder"]), HOME / "backup" / gid / key, m)
    m.update(enabled=False, files=[], backed_up=[], dirs=[])


def install(gid, key, fetch, notes, seen):
    """fetch(dest, tmp) fills the library folder `dest` laid out like the game folder and
    returns (name, [(source, id), ...dependencies])."""
    key = re.sub(r"[^\w.-]", "_", key).rstrip(". ")
    g = state["games"][gid]
    if key in g["mods"] or key in seen:
        return
    seen.add(key)
    dest = lib(gid, key)
    rmtree_quiet(dest)  # leftover from an install that crashed
    dest.mkdir(parents=True)
    try:
        with tempfile.TemporaryDirectory(dir=HOME) as tmp:
            name, deps = fetch(dest, Path(tmp))
    except BaseException:
        rmtree_quiet(dest)
        raise
    g["mods"][key] = {"name": name, "enabled": False, "files": [], "backed_up": [], "dirs": []}
    save()
    try:
        enable(gid, key)
        save()
    except UserError as e:
        notes.append(f"{name} was downloaded but is off. {e}")
    for source, pid in deps:
        try:
            install(gid, f"{source}-{pid}", lambda d, t, s=source, p=pid: FETCH[s](g, p, d, t), notes, seen)
        except Exception as e:
            notes.append(f"Couldn't install the dependency {pid}: {e}")


# ---------- sources ----------

def gb_search(g, text):
    d = get(f"{GB}/Game/{g['gamebanana']}/Subfeed", _nPage=1, _sSort="default",
            _csvModelInclusions="Mod", **({"_sName": text} if text else {}))
    out = []
    for r in d["_aRecords"]:
        img = (r.get("_aPreviewMedia", {}).get("_aImages") or [{}])[0]
        out.append({"id": str(r["_idRow"]), "name": r["_sName"], "url": r["_sProfileUrl"],
                    "desc": "by " + r.get("_aSubmitter", {}).get("_sName", "?"),
                    "icon": img and f"{img['_sBaseUrl']}/{img.get('_sFile100', img['_sFile'])}"})
    return out


def gb_fetch(g, pid, dest, tmp):
    d = get(f"{GB}/Mod/{int(pid)}", _csvProperties="_sName,_aFiles")
    if not d.get("_aFiles"):
        raise UserError("This mod has no direct download. Open its page and download it there.")
    # shortcut: takes the newest file; mods offering several variants need a file picker
    f = max(d["_aFiles"], key=lambda f: f["_tsDateAdded"])
    path = tmp / Path(f["_sFile"]).name
    download(f["_sDownloadUrl"], path)
    place(path, dest)
    return d["_sName"], []


def ts_search(g, text):
    c = g["thunderstore"]
    d = get(f"{TS}/api/cyberstorm/listing/{q(c)}/", q=text, ordering="most-downloaded")
    return [{"id": f"{r['namespace']}/{r['name']}", "name": r["name"].replace("_", " "), "desc": r["description"],
             "icon": r["icon_url"], "url": f"{TS}/c/{q(c)}/p/{q(r['namespace'])}/{q(r['name'])}/"}
            for r in d["results"]]


def ts_fetch(g, pid, dest, tmp):
    ns, name = pid.split("/")
    v = get(f"{TS}/api/experimental/package/{q(ns)}/{q(name)}/")["latest"]
    download(v["download_url"], tmp / "pkg.zip")
    unpack(tmp / "pkg.zip", tmp / "x")
    pkg = f"{ns}-{name}"
    # shortcut: BepInEx layout only (what most Thunderstore games use); MelonLoader and other loaders need their own rules
    for p in (tmp / "x").iterdir():
        n = p.name.lower()
        if p.is_dir() and n.startswith("bepinexpack"):
            to = dest  # the mod loader itself goes straight into the game folder
        elif p.is_dir() and n == "bepinex":
            to = dest / "BepInEx"
        elif p.is_dir() and n in ("plugins", "patchers"):
            to = dest / "BepInEx" / p.name / pkg
        elif p.is_dir() and n == "config":
            to = dest / "BepInEx" / "config"
        else:
            to = dest / "BepInEx" / "plugins" / pkg / p.name
        if p.is_dir():
            shutil.copytree(p, to, dirs_exist_ok=True)
        else:
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, to)
    # shortcut: dependencies install at their latest version, not the exact one pinned
    deps = [("thunderstore", "/".join(d.split("-")[:2])) for d in v["dependencies"]]
    return v["name"].replace("_", " "), deps


FETCH = {"gamebanana": gb_fetch, "thunderstore": ts_fetch}


# Search-only sources: downloading needs Nexus Premium, Steam itself, or each project's own releases.

def nx_search(g, text):
    f = {"gameDomainName": [{"value": g["nexus"], "op": "EQUALS"}]}
    if text:
        f["name"] = [{"value": text, "op": "WILDCARD"}]
    d = gql("query($f: ModsFilter, $s: [ModsSort!]) { mods(filter: $f, sort: $s, count: 20) "
            "{ nodes { name summary modId thumbnailUrl } } }", f=f, s=[{"downloads": {"direction": "DESC"}}])
    return [{"id": str(m["modId"]), "name": m["name"], "desc": m["summary"], "icon": m["thumbnailUrl"],
             "url": f"https://www.nexusmods.com/{g['nexus']}/mods/{m['modId']}"} for m in d["mods"]["nodes"]]


def steam_search(g, text):
    url = "https://steamcommunity.com/workshop/browse/?" + urllib.parse.urlencode(
        {"appid": g["steam"], "searchtext": text, "browsesort": "textsearch" if text else "trend", "section": "readytouseitems"})
    with open_url(url) as r:
        page = r.read().decode("utf-8", "replace")
    # shortcut: Steam has no keyless Workshop API, so this reads the web page; if Steam redesigns it, results go empty until updated
    out = {}
    for i, img, title in re.findall(r'filedetails/\?id=(\d+)"[^>]*><img src="([^"]+)" alt="([^"]*)"', page):
        out.setdefault(i, {"id": i, "name": html.unescape(title), "desc": "", "icon": html.unescape(img),
                           "url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={i}"})
    return list(out.values())[:20]


def gh_search(g, text):
    d = get("https://api.github.com/search/repositories", q=f"{g['name']} mod {text}".strip(), per_page=10)
    return [{"id": r["full_name"], "name": r["full_name"], "desc": r["description"] or "",
             "icon": r["owner"]["avatar_url"], "url": r["html_url"]} for r in d["items"]]


@cache
def ts_communities():
    out, url = [], f"{TS}/api/experimental/community/"
    while url:
        d = get(url)
        out += [{"id": c["identifier"], "name": c["name"]} for c in d["results"]]
        url = d["pagination"]["next_link"]
    return out


# ---------- installed Steam games ----------

def steam_root():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return Path(winreg.QueryValueEx(k, "SteamPath")[0])
    except (ImportError, OSError):
        return Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam"


def vdf_values(text, key):
    """Values of "key"  "value" lines in Steam's .vdf / .acf files (they escape backslashes)."""
    return [v.replace("\\\\", "\\") for v in re.findall(rf'"{key}"\s+"((?:[^"\\]|\\.)*)"', text)]


def steam_games(root):
    vdf = root / "steamapps" / "libraryfolders.vdf"
    libs = [root] + ([Path(p) for p in vdf_values(vdf.read_text("utf-8", "replace"), "path")] if vdf.exists() else [])
    games = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            t = acf.read_text("utf-8", "replace")
            v = {k: (vdf_values(t, k) or [""])[0] for k in ("appid", "name", "installdir")}
            folder = lib / "steamapps" / "common" / v["installdir"]
            # 228980 is Steamworks Common Redistributables, not a game
            if v["appid"].isdigit() and v["installdir"] and v["appid"] != "228980" and folder.is_dir():
                games[v["appid"]] = {"id": v["appid"], "name": v["name"], "folder": str(folder)}
    return sorted(games.values(), key=lambda g: g["name"].lower())


# ---------- API used by the page (every api_* function is reachable as POST /api/<name>) ----------

def api_state():
    return state


def api_steam_games():
    return steam_games(steam_root())


def api_find_game(name):
    def gb():
        return [{"id": str(r["_idRow"]), "name": r["_sName"]}
                for r in get(f"{GB}/Util/Game/NameMatch", _sName=name)["_aRecords"]]

    def ts():
        return [c for c in ts_communities() if name.lower() in c["name"].lower()]

    def nx():
        d = gql("query($f: GamesSearchFilter) { games(filter: $f, count: 10) { nodes { name domainName } } }",
                f={"name": [{"value": name, "op": "WILDCARD"}]})
        games = [{"id": n["domainName"], "name": n["name"]} for n in d["games"]["nodes"]]
        return sorted(games, key=lambda x: (x["name"].lower() != name.lower(), len(x["name"])))

    out = {}
    for k, fn in (("gamebanana", gb), ("thunderstore", ts), ("nexus", nx)):
        try:
            out[k] = fn()
        except Exception:
            out[k] = []  # a site being down shouldn't stop you adding the game
    return out


def api_add_game(name, folder, steam, gamebanana="", thunderstore="", nexus=""):
    folder = Path(os.path.expandvars(folder.strip().strip('"'))).expanduser()
    if not name.strip():
        raise UserError("Give the game a name.")
    if not str(steam).isdigit():
        raise UserError("Pick one of your Steam games.")
    if not folder.is_dir():
        raise UserError(f"Folder not found: {folder}")
    if not re.fullmatch(r"[a-z0-9]*", nexus):  # goes into Nexus page addresses
        raise UserError("Invalid Nexus game.")
    gid = re.sub(r"[^\w-]", "_", name).strip("_") or "game"
    while gid in state["games"]:
        gid += "_"
    state["games"][gid] = {"name": name.strip(), "folder": str(folder.resolve()),
                           "gamebanana": str(int(gamebanana)) if gamebanana else "",
                           "thunderstore": thunderstore, "nexus": nexus, "steam": str(steam), "mods": {}}
    save()
    return {"id": gid}


def api_remove_game(game):
    for key, m in state["games"][game]["mods"].items():
        if m["enabled"]:
            disable(game, key)
            save()
    rmtree_quiet(lib(game))
    rmtree_quiet(HOME / "backup" / game)
    del state["games"][game]
    save()
    return {}


def api_search(game, text=""):
    g = state["games"][game]
    sources = [(s, fn) for s, fn, on in (("gamebanana", gb_search, g["gamebanana"]),
                                         ("thunderstore", ts_search, g["thunderstore"]),
                                         ("nexus", nx_search, g.get("nexus")),  # .get: games added before these existed
                                         ("steam", steam_search, g.get("steam")),
                                         ("github", gh_search, True)) if on]

    def run(src):
        s, fn = src
        try:
            return [dict(r, source=s) for r in fn(g, text)], None
        except Exception as e:
            return [], f"{s} search failed: {e}"

    with ThreadPoolExecutor() as ex:
        res = list(ex.map(run, sources))
    return {"results": [r for rs, _ in res for r in rs], "notes": [n for _, n in res if n]}


def api_install(game, source, id):
    g, notes = state["games"][game], []
    install(game, f"{source}-{id}", lambda d, t: FETCH[source](g, id, d, t), notes, set())
    return {"notes": notes}


def api_add_file(game, path, subfolder="", unpack_archives=True):
    src = Path(os.path.expandvars(path.strip().strip('"'))).expanduser()
    sub = PureWindowsPath(subfolder.strip())
    if not src.exists():
        raise UserError(f"Not found: {src}")
    if sub.anchor or ".." in sub.parts:  # anchor: a drive (C:) or a leading \
        raise UserError("The subfolder must be inside the game folder, like mods or scripts.")

    def fetch(dest, tmp):
        to = dest.joinpath(*sub.parts)
        if src.is_dir():
            shutil.copytree(src, to, dirs_exist_ok=True)
        elif unpack_archives:
            place(src, to)
        else:
            to.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, to / src.name)
        return (src.name if src.is_dir() else src.stem), []

    notes = []
    install(game, f"file-{src.stem}", fetch, notes, set())
    return {"notes": notes}


def api_toggle(game, key):
    (disable if state["games"][game]["mods"][key]["enabled"] else enable)(game, key)
    save()
    return {}


def api_delete(game, key):
    if state["games"][game]["mods"][key]["enabled"]:
        disable(game, key)
    del state["games"][game]["mods"][key]
    save()
    rmtree_quiet(lib(game, key))
    return {}


API = {n[4:]: f for n, f in list(globals().items()) if n.startswith("api_")}
READ_ONLY = {"search", "find_game"}  # network-only: don't make the page wait behind an install


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # the token in the address keeps other websites from reading the page or driving the API
        if self.path != f"/?t={TOKEN}":
            return self.send_error(403)
        self.reply(200, PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")

    def do_POST(self):
        fn = API.get(self.path.removeprefix("/api/"))
        if not fn or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.send_error(403)
        try:
            args = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
            with nullcontext() if fn.__name__[4:] in READ_ONLY else LOCK:
                out, code = fn(**args), 200
        except UserError as e:
            out, code = {"error": str(e)}, 400
        except PermissionError as e:
            out, code = {"error": f"{e}\nA file is in use or protected: close the game, or run as administrator."}, 400
        except Exception as e:
            out, code = {"error": f"{type(e).__name__}: {e}"}, 500
        self.reply(code, json.dumps(out), "application/json")

    def reply(self, code, body, ctype):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def main():
    if os.name != "nt":
        sys.exit("Loadout runs on Windows only.")
    if sys.version_info < (3, 12):
        sys.exit("Loadout needs Python 3.12 or newer: https://www.python.org/downloads/")
    HOME.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{srv.server_port}/?t={TOKEN}"
    print(f"Loadout is open in your browser:\n{url}\n\nKeep this window open while you use it. Close it to quit.")
    webbrowser.open(url)
    srv.serve_forever()


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Loadout</title>
<style>
:root {
  --side:#0f0f10; --bg:#141415; --card:#19191b; --raised:#232325; --hover:#2b2b2e;
  --line:rgba(237,237,237,.08); --line2:rgba(237,237,237,.14);
  --text:#ededed; --text2:#a1a1a6; --muted:#85858b;
  --accent:#f0a43a; --accent-ink:#1c1306; --danger:#e5484d; --ok:#4cc38a;
  --ease:cubic-bezier(.22,1,.36,1);
  --sans:"Segoe UI Variable Text","Segoe UI",system-ui,sans-serif;
  --mono:"Cascadia Mono","Cascadia Code",Consolas,ui-monospace,monospace;
  color-scheme:dark;
}
* { box-sizing:border-box; }
[hidden] { display:none !important; }
html, body { margin:0; }
body { background:var(--bg); color:var(--text); font:14px/20px var(--sans); -webkit-font-smoothing:antialiased; }
button, input, select { font:inherit; color:inherit; }
a { color:inherit; }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.i { width:16px; height:16px; flex:none; fill:none; stroke:currentColor; stroke-width:1.5; stroke-linecap:round; stroke-linejoin:round; }
.mono { font-family:var(--mono); font-variant-numeric:tabular-nums; }

/* shell */
.app { display:grid; grid-template-columns:256px minmax(0,1fr); min-height:100vh; }
.side { position:sticky; top:0; height:100vh; overflow-y:auto; display:flex; flex-direction:column; padding:20px 12px; background:var(--side); border-right:1px solid var(--line); }
.brand { display:flex; align-items:center; gap:10px; height:32px; padding:0 8px; font-size:16px; font-weight:600; background:none; border:0; cursor:pointer; text-align:left; }
.brand .i { width:20px; height:20px; color:var(--accent); }
.side-label { margin:24px 8px 8px; font-size:12px; line-height:16px; color:var(--muted); }
#games { display:flex; flex-direction:column; gap:2px; }
.game { display:flex; align-items:center; gap:10px; width:100%; height:40px; padding:0 8px; border:0; border-radius:8px; background:none; text-align:left; cursor:pointer; transition:background-color .15s var(--ease); }
.game:hover { background:var(--card); }
.game[aria-current=true] { background:var(--raised); box-shadow:inset 0 1px 0 rgba(255,255,255,.06); }
.cap { width:56px; height:26px; flex:none; border-radius:4px; object-fit:cover; background:var(--raised); }
.letter { display:grid; place-items:center; color:var(--muted); font-size:12px; }
.game-name { flex:1; min-width:0; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; color:var(--text2); }
.game[aria-current=true] .game-name { color:var(--text); }
.count { font:12px/16px var(--mono); color:var(--muted); font-variant-numeric:tabular-nums; }
.side-add { color:var(--text2); margin-top:8px; }
.side-add .slot { width:56px; display:grid; place-items:center; flex:none; color:var(--muted); }
main { min-width:0; }

/* buttons */
.btn { display:inline-flex; align-items:center; justify-content:center; gap:8px; height:36px; padding:0 16px; border-radius:8px; border:1px solid var(--line); background:var(--raised); font-weight:500; white-space:nowrap; text-decoration:none; cursor:pointer;
  transition:background-color .15s var(--ease), border-color .15s var(--ease), color .15s var(--ease), transform .12s var(--ease); }
.btn:hover { background:var(--hover); border-color:var(--line2); }
.btn:active { transform:scale(.98); }
.btn:disabled { opacity:.55; cursor:default; transform:none; }
.btn.primary { background:#ededed; color:#141415; border-color:transparent; box-shadow:inset 0 1px 0 rgba(255,255,255,.6); }
.btn.primary:hover { background:#fff; }
.btn.sm { height:32px; padding:0 12px; font-size:13px; }
.btn.quiet { background:none; border-color:transparent; color:var(--text2); }
.btn.quiet:hover { background:rgba(255,255,255,.06); color:var(--text); }
.btn.quiet.danger:hover { color:var(--danger); }
.icon-btn { display:grid; place-items:center; width:32px; height:32px; flex:none; border:0; border-radius:8px; background:none; color:var(--muted); cursor:pointer; transition:background-color .15s var(--ease), color .15s var(--ease); }
.icon-btn:hover { background:var(--raised); color:var(--text); }
.icon-btn.danger:hover { color:var(--danger); }

/* game header: the game's own Steam art */
.hero { position:relative; display:flex; align-items:flex-end; justify-content:space-between; gap:16px; height:240px; padding:0 32px 24px; overflow:hidden; background:var(--card); }
.hero.plain { height:136px; background:var(--bg); }
.hero-art { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; object-position:center 30%; }
.hero:not(.plain)::after { content:""; position:absolute; inset:0; background:linear-gradient(to bottom, rgba(20,20,21,.05) 0%, rgba(20,20,21,.55) 55%, var(--bg) 100%); }
.hero > :not(.hero-art) { position:relative; z-index:1; }
.hero h1 { margin:0; font-size:32px; line-height:1.15; font-weight:600; letter-spacing:-.01em; }
.hero .meta { margin:6px 0 0; font:12px/16px var(--mono); color:var(--text2); }

/* tabs */
.tabs { position:sticky; top:0; z-index:5; display:flex; gap:4px; padding:0 32px; background:var(--bg); border-bottom:1px solid var(--line); }
.tab { position:relative; display:flex; align-items:center; gap:8px; height:44px; padding:0 12px; border:0; background:none; color:var(--text2); cursor:pointer; transition:color .15s var(--ease); }
.tab:hover, .tab[aria-selected=true] { color:var(--text); }
.tab[aria-selected=true]::after { content:""; position:absolute; left:12px; right:12px; bottom:-1px; height:2px; border-radius:2px; background:var(--accent); }
.panel { max-width:1440px; padding:24px 32px 64px; animation:rise .3s var(--ease); }

/* search */
.searchbar { display:flex; align-items:center; gap:10px; height:48px; padding:0 6px 0 16px; background:var(--card); border:1px solid var(--line); border-radius:12px; transition:border-color .15s var(--ease); }
.searchbar:focus-within { border-color:var(--line2); }
.searchbar > .i { color:var(--muted); }
.searchbar input { flex:1; min-width:0; height:100%; border:0; background:none; outline:none; font-size:15px; }
.searchbar .btn { border-radius:6px; }
.filters { display:flex; flex-wrap:wrap; gap:8px; margin-top:16px; }
.chip { display:inline-flex; align-items:center; gap:8px; height:32px; padding:0 12px; border:1px solid var(--line); border-radius:8px; background:none; color:var(--text2); cursor:pointer; transition:color .15s var(--ease), border-color .15s var(--ease), background-color .15s var(--ease); }
.chip:hover { color:var(--text); border-color:var(--line2); }
.chip[aria-pressed=true] { background:var(--raised); border-color:var(--line2); color:var(--text); }
.status { margin:16px 0 0; font-size:13px; color:var(--muted); }
.grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(232px, 1fr)); gap:16px; margin-top:16px; }
.mod { display:flex; flex-direction:column; overflow:hidden; background:var(--card); border:1px solid var(--line); border-radius:12px; transition:border-color .15s var(--ease); }
.mod:hover { border-color:var(--line2); }
.thumb { aspect-ratio:16/9; overflow:hidden; background:var(--raised); }
.thumb img { display:block; width:100%; height:100%; object-fit:cover; }
.thumb .letter { width:100%; height:100%; font-size:28px; }
.mod-body { flex:1; padding:12px 16px 0; overflow-wrap:anywhere; }
.mod-title { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; font-weight:600; text-decoration:none; }
.mod-title:hover { text-decoration:underline; text-underline-offset:2px; }
.mod-desc { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; margin:4px 0 0; font-size:13px; line-height:18px; color:var(--text2); }
.mod-foot { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:12px 16px 16px; }
.src { font:12px/16px var(--mono); color:var(--muted); }
.done { display:inline-flex; align-items:center; gap:6px; height:32px; font-size:13px; color:var(--ok); }
.more { margin:40px 0 0; font-size:13px; line-height:22px; color:var(--muted); }
.more a { color:var(--text2); text-underline-offset:2px; }
.more a:hover { color:var(--text); }

/* installed */
.list { overflow:hidden; background:var(--card); border:1px solid var(--line); border-radius:12px; }
.row { display:flex; align-items:center; gap:12px; min-height:60px; padding:8px 12px 8px 16px; border-top:1px solid var(--line); }
.row:first-child { border-top:0; }
.row-main { display:flex; align-items:center; gap:14px; flex:1; min-width:0; cursor:pointer; }
.row-text { display:flex; flex-direction:column; min-width:0; }
.row-name { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
.row-meta { font:12px/16px var(--mono); color:var(--muted); }
.switch { appearance:none; position:relative; flex:none; width:32px; height:20px; margin:0; border-radius:10px; background:var(--hover); cursor:pointer; transition:background-color .15s var(--ease); }
.switch::after { content:""; position:absolute; top:2px; left:2px; width:16px; height:16px; border-radius:8px; background:var(--text2); transition:transform .18s var(--ease), background-color .15s var(--ease); }
.switch:checked { background:var(--accent); }
.switch:checked::after { transform:translateX(12px); background:var(--accent-ink); }
.switch:disabled { opacity:.5; }
.empty { padding:48px 24px; text-align:center; color:var(--text2); background:var(--card); border:1px solid var(--line); border-radius:12px; }
.empty p { margin:0 0 16px; }

/* forms */
.form { display:grid; gap:16px; max-width:560px; }
.field { display:grid; gap:6px; }
.field > span { font-size:13px; color:var(--text2); }
.help { margin:0; font-size:12px; line-height:16px; color:var(--muted); }
.text, select { height:36px; padding:0 12px; background:var(--side); border:1px solid var(--line); border-radius:8px; transition:border-color .15s var(--ease); }
.text:focus, select:focus { border-color:var(--line2); outline:none; }
.check { display:flex; align-items:center; gap:8px; color:var(--text2); }
.check input { width:16px; height:16px; margin:0; accent-color:var(--accent); }

/* first run: the Steam library as a shelf */
.welcome { max-width:1440px; padding:64px 32px; animation:rise .4s var(--ease); }
.welcome h1 { max-width:20ch; margin:0; font-size:36px; line-height:1.15; font-weight:600; letter-spacing:-.02em; }
.welcome > p { max-width:36rem; margin:12px 0 0; font-size:16px; line-height:24px; color:var(--text2); }
.shelf-label { margin:48px 0 12px; font-size:13px; color:var(--text2); }
.shelf { display:grid; grid-template-columns:repeat(auto-fill, minmax(136px, 1fr)); gap:16px; }
.cover { position:relative; aspect-ratio:2/3; padding:0; overflow:hidden; background:var(--card); border:1px solid var(--line); border-radius:10px; cursor:pointer; transition:transform .18s var(--ease), border-color .15s var(--ease); }
.cover:hover { transform:translateY(-2px); border-color:var(--line2); }
.cover img { display:block; width:100%; height:100%; object-fit:cover; }
.cover .cover-name { position:absolute; inset:0; display:flex; align-items:flex-end; padding:12px; font-size:13px; line-height:18px; text-align:left; color:var(--text2); }
.cover .tag { position:absolute; top:8px; right:8px; padding:2px 6px; border-radius:4px; background:rgba(15,15,16,.85); font:12px/16px var(--mono); color:var(--text); }

/* dialog, toast */
dialog { width:min(480px, calc(100vw - 32px)); padding:0; background:var(--card); color:var(--text); border:1px solid var(--line2); border-radius:16px; box-shadow:0 24px 64px rgba(0,0,0,.5); }
dialog[open] { animation:rise .3s var(--ease); }
dialog::backdrop { background:rgba(0,0,0,.6); }
.dlg { display:grid; gap:16px; padding:20px 24px 24px; }
.dlg-head { display:flex; align-items:center; justify-content:space-between; }
.dlg-head h2 { margin:0; font-size:18px; line-height:24px; font-weight:600; }
.dlg-foot { display:flex; justify-content:flex-end; gap:8px; margin-top:8px; }
#toast { position:fixed; right:24px; bottom:24px; z-index:20; max-width:420px; padding:12px 16px; white-space:pre-wrap; background:var(--raised); border:1px solid var(--line2); border-radius:12px; box-shadow:0 12px 32px rgba(0,0,0,.4);
  opacity:0; transform:translateY(8px); pointer-events:none; transition:opacity .2s var(--ease), transform .2s var(--ease); }
#toast.show { opacity:1; transform:none; pointer-events:auto; }
#toast.err { border-color:rgba(229,72,77,.5); }
@keyframes rise { from { opacity:0; transform:translateY(8px); } }

@media (max-width:760px) {
  .app { grid-template-columns:1fr; }
  .side { position:static; height:auto; border-right:0; border-bottom:1px solid var(--line); }
  .hero { height:180px; padding:0 16px 16px; }
  .hero h1 { font-size:26px; }
  .tabs { padding:0 16px; overflow-x:auto; }
  .panel { padding:16px 16px 48px; }
  .welcome { padding:32px 16px; }
  .welcome h1 { font-size:28px; }
  .grid { grid-template-columns:1fr; }
}
@media (prefers-reduced-motion:reduce) { *, *::before, *::after { transition:none !important; animation:none !important; } }
</style>
</head>
<body>
<div class="app">
  <aside class="side">
    <button class="brand" id="home"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="m7.5 4.27 9 5.15"/><path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/></svg>Loadout</button>
    <div class="side-label" id="gamesLabel" hidden>Your games</div>
    <nav id="games" aria-labelledby="gamesLabel"></nav>
    <button class="game side-add" id="addGameBtn"><span class="slot"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14"/><path d="M12 5v14"/></svg></span>Add a Steam game</button>
  </aside>
  <main id="main"></main>
</div>

<dialog id="addGame">
  <form id="addGameForm" class="dlg" method="dialog">
    <div class="dlg-head">
      <h2>Add a Steam game</h2>
      <button type="button" class="icon-btn" id="closeGame" aria-label="Close"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <label class="field"><span>Game</span><select id="gSteam" required></select></label>
    <p id="gNone" class="help" hidden>No installed Steam games found. Install a game in Steam, then try again.</p>
    <div id="gMore" class="form" hidden>
      <p class="help">Matched on these mod sites. Change a match if it picked the wrong game.</p>
      <label class="field"><span>GameBanana</span><select id="gGB"></select></label>
      <label class="field"><span>Thunderstore</span><select id="gTS"></select></label>
      <label class="field"><span>Nexus Mods</span><select id="gNX"></select></label>
      <p id="gHint" class="help" hidden>Thunderstore mods need BepInEx. It's installed into the game for you with the first mod.</p>
    </div>
    <div class="dlg-foot">
      <button type="button" class="btn" id="cancelGame">Cancel</button>
      <button class="btn primary" id="saveGame" disabled>Add game</button>
    </div>
  </form>
</dialog>
<div id="toast" role="status" aria-live="polite"></div>

<script>
const T = "__TOKEN__";
const NAMES = { gamebanana: "GameBanana", thunderstore: "Thunderstore", nexus: "Nexus Mods", steam: "Steam Workshop", github: "GitHub" };
const ONE_CLICK = ["gamebanana", "thunderstore"];
// no search an app can use on these (no API, a login wall, or a key needed): web search them instead
const MORE_SITES = [["moddb.com", "ModDB"], ["curseforge.com", "CurseForge"], ["mod.io", "mod.io"], ["patreon.com", "Patreon"], ["gta5-mods.com", "GTA5-Mods"],
  ["gamemaps.com", "GameMaps"], ["overtake.gg", "Overtake / RaceDepartment"], ["modthesims.info", "Mod The Sims"], ["loverslab.com", "LoversLab"],
  ["wabbajack.org", "Wabbajack"], ["indexgg.com", "indexgg"]];
const ICONS = {  // lucide
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
  ext: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  trash: '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>',
};
const STEAM_ART = (appid, file) => `https://cdn.cloudflare.steamstatic.com/steam/apps/${appid}/${file}`;

let S = { games: {} }, cur = null, shown = null, tab = "search", results = [], notes = [], filter = "all", steamGames = null;
let heroMeta, instCount, panels = {}, tabBtns = {}, installedBox, gridBox, filtersBox, statusLine, searchInput, searchBtn;
const $ = id => document.getElementById(id);

async function api(fn, body = {}) {
  const r = await fetch("/api/" + fn, { method: "POST", headers: { "X-Token": T, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({ error: "Loadout stopped. Start it again." }));
  if (!r.ok) throw new Error(d.error);
  return d;
}
// build DOM with textContent only: names and descriptions come from mod sites
function el(tag, props = {}, ...kids) {
  const e = Object.assign(document.createElement(tag), props);
  for (const k of kids) if (k != null && k !== false) e.append(k);
  return e;
}
function icon(name) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("class", "i"); s.setAttribute("aria-hidden", "true");
  s.innerHTML = ICONS[name];
  return s;
}
// an image that tries each address in turn, then gives up to `fallback()`
function img(srcs, className, fallback) {
  const [first, ...rest] = [].concat(srcs);
  const e = el("img", { src: first, alt: "", loading: "lazy", className });
  e.onerror = () => rest.length ? (e.src = rest.shift()) : e.replaceWith(fallback());
  return e;
}
const letterTile = (name, className) => () => el("div", { className: `${className} letter`, textContent: (name || "?").trim()[0].toUpperCase() });
let toastTimer;
function toast(msg, err = false) {
  const t = $("toast");
  t.textContent = msg; t.className = "show" + (err ? " err" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.className = ""), err ? 12000 : 6000);
}
async function busy(btn, label, work) {
  const old = [...btn.childNodes]; btn.disabled = true; btn.textContent = label;
  try { return await work(); } catch (e) { toast(e.message, true); } finally { btn.disabled = false; btn.replaceChildren(...old); }
}
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const modKey = (source, id) => `${source}-${id}`.replace(/[^\w.-]/g, "_").replace(/[. ]+$/, "");  // same as install() in Python

async function refresh() {
  S = await api("state");
  if (!S.games[cur]) cur = null;
  renderSide();
  if (cur !== shown || !cur) renderMain(); else renderInstalled();
}

function renderSide() {
  const ids = Object.keys(S.games);
  $("gamesLabel").hidden = !ids.length;
  $("games").replaceChildren(...ids.map(id => {
    const g = S.games[id], n = Object.keys(g.mods).length;
    return el("button", { className: "game", ariaCurrent: String(id === cur), onclick: () => { cur = id; renderSide(); renderMain(); } },
      g.steam ? img(STEAM_ART(g.steam, "capsule_184x69.jpg"), "cap", letterTile(g.name, "cap")) : letterTile(g.name, "cap")(),
      el("span", { className: "game-name", textContent: g.name }), el("span", { className: "count", textContent: n || "" }));
  }));
}

function renderMain() {
  shown = cur; tab = "search"; results = []; notes = []; filter = "all";
  if (!cur) return renderWelcome();
  const g = S.games[cur];
  const removeGame = el("button", { className: "btn quiet danger sm", textContent: "Remove game", onclick: () => busy(removeGame, "Removing…", async () => {
    if (!confirm(`Remove ${g.name} from Loadout? Its mods are turned off and the game's original files put back.`)) return;
    await api("remove_game", { game: cur }); cur = null; await refresh();
  }) });
  const hero = el("header", { className: "hero" + (g.steam ? "" : " plain") },
    g.steam && img([STEAM_ART(g.steam, "library_hero.jpg"), STEAM_ART(g.steam, "header.jpg")], "hero-art", () => { hero.classList.add("plain"); return ""; }),
    el("div", {}, el("h1", { textContent: g.name }), heroMeta = el("p", { className: "meta" })), removeGame);

  const TABS = [["search", "Search mods"], ["installed", "Installed"], ["file", "Add a file"]];
  const tabs = el("div", { className: "tabs", role: "tablist" }, ...TABS.map(([k, label]) =>
    tabBtns[k] = el("button", { className: "tab", role: "tab", id: "tab-" + k, onclick: () => setTab(k) }, label,
      k === "installed" ? (instCount = el("span", { className: "count" })) : null)));

  searchInput = el("input", { type: "search", placeholder: `Search mods for ${g.name}`, ariaLabel: "Search mods" });
  searchBtn = el("button", { className: "btn primary", type: "submit", textContent: "Search" });
  filtersBox = el("div", { className: "filters", role: "group", ariaLabel: "Filter by site" });
  statusLine = el("p", { className: "status" }); gridBox = el("div", { className: "grid" });
  const siteLink = ([site, label]) => el("a", { href: "#", target: "_blank", rel: "noopener", textContent: label,
    onclick: e => { e.currentTarget.href = "https://www.google.com/search?q=" + encodeURIComponent(`site:${site} ${g.name} ${searchInput.value}`); } });
  panels.search = el("section", { className: "panel", role: "tabpanel" },
    el("form", { className: "searchbar", role: "search", onsubmit: e => { e.preventDefault(); runSearch(); } }, icon("search"), searchInput, searchBtn),
    filtersBox, statusLine, gridBox,
    el("p", { className: "more" }, "Also try ", ...MORE_SITES.flatMap((s, i) => [i ? " · " : "", siteLink(s)]),
      ". Download a mod there, then add it under Add a file."));

  installedBox = el("div");
  panels.installed = el("section", { className: "panel", role: "tabpanel" }, installedBox);
  panels.file = el("section", { className: "panel", role: "tabpanel" }, fileForm());

  $("main").replaceChildren(hero, tabs, panels.search, panels.installed, panels.file);
  setTab("search");
  renderInstalled();
  runSearch();
}

function setTab(k) {
  tab = k;
  for (const [name, b] of Object.entries(tabBtns)) b.ariaSelected = String(name === k);
  for (const [name, p] of Object.entries(panels)) p.hidden = name !== k;
  if (k === "search") searchInput.focus({ preventScroll: true });
}

async function runSearch() {
  const game = cur, g = S.games[game];
  const sites = [g.gamebanana && "GameBanana", g.thunderstore && "Thunderstore", g.nexus && "Nexus Mods", g.steam && "Steam Workshop", "GitHub"].filter(Boolean);
  filtersBox.hidden = true; gridBox.replaceChildren();
  statusLine.textContent = `Searching ${sites.join(", ")}…`;
  await busy(searchBtn, "Searching…", async () => {
    try {
      const r = await api("search", { game, text: searchInput.value.trim() });
      if (game !== cur) return;
      results = r.results; notes = r.notes; filter = "all";
    } catch (e) { if (game === cur) { results = []; notes = []; statusLine.textContent = e.message; } return; }
    renderResults();
  });
}

function renderResults() {
  const counts = {};
  for (const m of results) counts[m.source] = (counts[m.source] || 0) + 1;
  const chip = (k, label, n) => el("button", { className: "chip", ariaPressed: String(filter === k), onclick: () => { filter = k; renderResults(); } },
    label, el("span", { className: "count", textContent: n }));
  filtersBox.replaceChildren(chip("all", "All", results.length), ...Object.keys(counts).map(k => chip(k, NAMES[k], counts[k])));
  filtersBox.hidden = !results.length;
  statusLine.textContent = notes.join("\n") || (results.length ? "" : "No mods found. Try fewer or different words.");
  gridBox.replaceChildren(...results.filter(m => filter === "all" || m.source === filter).map(card));
}

function card(m) {
  const game = cur, link = { href: m.url, target: "_blank", rel: "noopener" };
  const done = () => el("span", { className: "done" }, icon("check"), "Installed");
  let action;
  if (!ONE_CLICK.includes(m.source)) {
    action = el("a", { ...link, className: "btn sm", title: m.source === "steam" ? "Subscribe on Steam to install" : "Download it there, then add it under Add a file" },
      "Open page", icon("ext"));
  } else if (modKey(m.source, m.id) in S.games[game].mods) {
    action = done();
  } else {
    action = el("button", { className: "btn primary sm", onclick: () => busy(action, "Installing…", async () => {
      const r = await api("install", { game, source: m.source, id: m.id });
      action.replaceWith(done());
      toast(r.notes.join("\n") || `${m.name} is installed and on.`);
      await refresh();
    }) }, icon("download"), "Install");
  }
  return el("article", { className: "mod" },
    el("div", { className: "thumb" }, m.icon ? img(m.icon, "", letterTile(m.name, "")) : letterTile(m.name, "")()),
    el("div", { className: "mod-body" }, el("a", { ...link, className: "mod-title", textContent: m.name }), m.desc && el("p", { className: "mod-desc", textContent: m.desc })),
    el("div", { className: "mod-foot" }, el("span", { className: "src", textContent: NAMES[m.source] }), action));
}

function renderInstalled() {
  const g = S.games[cur], mods = Object.entries(g.mods), on = mods.filter(([, m]) => m.enabled).length;
  heroMeta.textContent = mods.length ? `${plural(mods.length, "mod")} installed · ${on} on` : "No mods installed yet";
  instCount.textContent = mods.length || "";
  if (!mods.length) {
    return installedBox.replaceChildren(el("div", { className: "empty" }, el("p", { textContent: "No mods installed yet" }),
      el("button", { className: "btn", textContent: "Search mods", onclick: () => setTab("search") })));
  }
  installedBox.replaceChildren(el("div", { className: "list" }, ...mods.map(([key, m]) => {
    const sw = el("input", { type: "checkbox", className: "switch", checked: m.enabled, ariaLabel: `${m.name} on`, onchange: async () => {
      sw.disabled = true;
      try { await api("toggle", { game: cur, key }); } catch (e) { toast(e.message, true); }
      await refresh();
    } });
    const kept = m.backed_up.length;
    const meta = !m.enabled ? "Off · game files untouched"
      : `${plural(m.files.length, "file")} · ${kept ? `${kept} original${kept === 1 ? "" : "s"} kept` : "nothing overwritten"}`;
    const rm = el("button", { className: "icon-btn danger", ariaLabel: `Remove ${m.name}`, title: "Remove", onclick: () => busy(rm, "…", async () => {
      if (!confirm(`Remove ${m.name}? Its files are taken out of the game and the originals put back.`)) return;
      await api("delete", { game: cur, key }); await refresh();
    }) }, icon("trash"));
    return el("div", { className: "row" },
      el("label", { className: "row-main" }, sw, el("span", { className: "row-text" },
        el("span", { className: "row-name", textContent: m.name }), el("span", { className: "row-meta", textContent: meta }))), rm);
  })));
}

function fileForm() {
  const path = el("input", { className: "text", placeholder: "C:\\Users\\you\\Downloads\\some-mod.zip", required: true });
  const sub = el("input", { className: "text", placeholder: "Leave empty, or e.g. scripts" });
  const unpack = el("input", { type: "checkbox", checked: true });
  const add = el("button", { className: "btn primary", type: "submit", textContent: "Add mod" });
  return el("form", { className: "form", onsubmit: e => { e.preventDefault(); busy(add, "Adding…", async () => {
      const r = await api("add_file", { game: cur, path: path.value, subfolder: sub.value, unpack_archives: unpack.checked });
      toast(r.notes.join("\n") || "Added and turned on."); path.value = ""; await refresh(); setTab("installed");
    }); } },
    el("p", { className: "help", textContent: "For mods from Nexus Mods, ModDB and other sites: download the mod, then add it here." }),
    el("label", { className: "field" }, el("span", { textContent: "File or folder" }), path,
      el("span", { className: "help", textContent: "In File Explorer, Shift + right-click the file and choose Copy as path" })),
    el("label", { className: "field" }, el("span", { textContent: "Subfolder of the game (optional)" }), sub),
    el("label", { className: "check" }, unpack, "Unpack .zip, .rar and .7z files"), el("div", {}, add));
}

async function renderWelcome() {
  const shelf = el("div", { className: "shelf" });
  $("main").replaceChildren(el("div", { className: "welcome" },
    el("h1", { textContent: "Mods for the Steam games on this PC" }),
    el("p", { textContent: "Search GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub at once. Install with one click, and turn a mod off to get the game's original files back." }),
    el("div", { className: "shelf-label", textContent: "Pick a game to start" }), shelf));
  try {
    steamGames = await api("steam_games");
  } catch (e) { return toast(e.message, true); }
  if (!steamGames.length) return shelf.replaceWith(el("p", { className: "help", textContent: "No installed Steam games found. Install a game in Steam, then restart Loadout." }));
  const added = Object.fromEntries(Object.entries(S.games).map(([id, g]) => [g.steam, id]));
  shelf.replaceChildren(...steamGames.map(sg => el("button", { className: "cover", ariaLabel: sg.name, title: sg.name,
      onclick: () => added[sg.id] ? (cur = added[sg.id], renderSide(), renderMain()) : openAdd(sg.id) },
    img([STEAM_ART(sg.id, "library_600x900.jpg"), STEAM_ART(sg.id, "header.jpg")], "", () => el("span", { className: "cover-name", textContent: sg.name })),
    added[sg.id] && el("span", { className: "tag", textContent: "Added" }))));
}

// ---- add game dialog ----
const dlg = $("addGame");
const options = (sel, items) => sel.replaceChildren(el("option", { value: "", textContent: "None" }), ...items.map(i => el("option", { value: i.id, textContent: i.name })));
async function openAdd(appid = "") {
  $("addGameForm").reset(); $("gMore").hidden = true; $("saveGame").disabled = true;
  try { steamGames ||= await api("steam_games"); } catch (e) { return toast(e.message, true); }
  $("gSteam").replaceChildren(el("option", { value: "", textContent: "Choose a game" }), ...steamGames.map(g => el("option", { value: g.id, textContent: g.name })));
  $("gNone").hidden = steamGames.length > 0; $("gSteam").disabled = !steamGames.length;
  dlg.showModal();
  if (appid) { $("gSteam").value = appid; $("gSteam").onchange(); } else $("gSteam").focus();
}
$("addGameBtn").onclick = () => openAdd();
$("home").onclick = () => { cur = null; renderSide(); renderMain(); };
$("closeGame").onclick = $("cancelGame").onclick = () => dlg.close();
$("gSteam").onchange = () => {
  const game = steamGames.find(g => g.id === $("gSteam").value);
  $("gMore").hidden = true; $("saveGame").disabled = true;
  if (!game) return;
  busy($("saveGame"), "Finding mod sites…", async () => {
    const r = await api("find_game", { name: game.name });
    if ($("gSteam").value !== game.id) return;  // picked another game meanwhile
    for (const [id, k] of [["gGB", "gamebanana"], ["gTS", "thunderstore"], ["gNX", "nexus"]]) {
      options($(id), r[k]); $(id).selectedIndex = r[k].length ? 1 : 0;
    }
    $("gHint").hidden = !r.thunderstore.length;
    $("gMore").hidden = false;
  });
};
$("addGameForm").onsubmit = e => { e.preventDefault(); busy($("saveGame"), "Adding…", async () => {
  const game = steamGames.find(g => g.id === $("gSteam").value);
  const r = await api("add_game", { name: game.name, folder: game.folder, steam: game.id, gamebanana: $("gGB").value,
    thunderstore: $("gTS").value, nexus: $("gNX").value });
  dlg.close(); cur = r.id; await refresh();
}); };

refresh().catch(e => toast(e.message, true));
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
