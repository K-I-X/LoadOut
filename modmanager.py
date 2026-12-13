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
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from difflib import SequenceMatcher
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

def open_url(url, data=None, headers=None):
    if not url.startswith("https://"):
        raise UserError(f"Refusing a non-https address: {url}")
    headers = {"User-Agent": "Loadout/1.0"} | ({"Content-Type": "application/json"} if data else {}) | (headers or {})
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


DATA_DIRS = {"meshes", "textures", "scripts", "interface", "sound", "music", "skse", "f4se", "obse", "seq", "strings",
             "materials", "video", "lodsettings", "shadersfx", "grass", "nemesis_engine", "netscriptframework", "fomod"}
PLUGINS = (".esp", ".esm", ".esl", ".bsa", ".ba2")


def inside(base, rel):
    """base / rel, refusing paths that climb out of base (mod archives are untrusted)."""
    rel = PureWindowsPath(rel)
    if rel.anchor or ".." in rel.parts:
        raise UserError(f"The mod tries to write outside the game folder: {rel}")
    return base.joinpath(*rel.parts)


def copy_in(src, to):
    if src.is_dir():
        shutil.copytree(src, to, dirs_exist_ok=True)
    else:
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, to)


def fomod(root, to):
    """Install a FOMOD archive (Nexus' installer format) with its required and recommended options."""
    import xml.etree.ElementTree as ET
    cfg = next((p for p in (root / "fomod").iterdir() if p.name.lower() == "moduleconfig.xml"), None)
    if not cfg:
        return False
    x = ET.parse(cfg).getroot()
    picks = list(x.findall("requiredInstallFiles/*"))
    # shortcut: takes the defaults instead of asking; mods whose options matter need an options dialog
    for group in x.iter("group"):
        plugins = group.findall("plugins/plugin")
        chosen = [pl for pl in plugins if (pl.find("typeDescriptor/type") is not None
                                           and pl.find("typeDescriptor/type").get("name") in ("Required", "Recommended"))]
        if not chosen and group.get("type") in ("SelectExactlyOne", "SelectAtLeastOne"):
            chosen = plugins[:1]
        for pl in chosen:
            picks += pl.findall("files/*")
    for f in picks:
        src = inside(root, f.get("source", ""))
        dst = f.get("destination")
        copy_in(src, inside(to, dst if dst is not None else ("" if f.tag == "folder" else f.get("source"))))
    return True


def arrange(src, dest, game_root, name):
    """Copy an unpacked mod from src into dest (laid out like the game folder), working out where it goes."""
    root = src
    while True:  # "SomeMod-1.2/" wrapper folders around the real files
        kids = list(root.iterdir())
        if len(kids) == 1 and kids[0].is_dir() and not (game_root / kids[0].name).exists() \
                and kids[0].name.lower() not in DATA_DIRS:
            root = kids[0]
        else:
            break
    names = {p.name.lower() for p in root.iterdir()}
    game = {p.name.lower(): p.name for p in game_root.iterdir()} if game_root.is_dir() else {}
    data = game.get("data") if (game_root / game.get("data", "-")).is_dir() else None
    if "fomod" in names and fomod(root, dest / data if data else dest):
        return
    if names & game.keys():
        to = dest  # already laid out like the game folder
    elif data and (names & DATA_DIRS or any(n.endswith(PLUGINS) for n in names)):
        to = dest / data  # Bethesda games: meshes, textures and .esp files go into Data
    elif "bepinex" in game and any(n.endswith(".dll") for n in names):
        to = dest / "BepInEx" / "plugins" / re.sub(r"[^\w.-]", "_", name)
    else:
        # shortcut: anything unrecognised goes into the game folder itself; it shows under Installed and can be removed
        to = dest
    for p in root.iterdir():
        copy_in(p, to / p.name)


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

NAMES = {"gamebanana": "GameBanana", "thunderstore": "Thunderstore", "nexus": "Nexus Mods", "steam": "Steam Workshop", "github": "GitHub"}


def clean_name(name):
    """Steam names carry marks the mod sites don't: "EA SPORTS FC™ 27" -> "EA SPORTS FC 27"."""
    return " ".join(re.sub(r"[™®©:]", " ", name).split())


def gb_search(g, text, page, sort):
    if text:  # only the feed endpoint searches by name: 15 a page
        d = get(f"{GB}/Game/{int(g['gamebanana'])}/Subfeed", _nPage=page, _sName=text, _csvModelInclusions="Mod",
                _sSort={"newest": "new", "updated": "updated"}.get(sort, "default"))
    else:
        d = get(f"{GB}/Mod/Index", _nPage=page, _nPerpage=50, **{"_aFilters[Generic_Game]": int(g["gamebanana"])},
                _sSort={"newest": "Generic_Newest", "updated": "Generic_LatestUpdated"}.get(sort, "Generic_MostDownloaded"))
    out = []
    for r in d["_aRecords"]:
        img = (r.get("_aPreviewMedia", {}).get("_aImages") or [{}])[0]
        out.append({"id": str(r["_idRow"]), "name": r["_sName"], "url": r["_sProfileUrl"], "desc": "",
                    "author": r.get("_aSubmitter", {}).get("_sName", ""), "likes": r.get("_nLikeCount"), "views": r.get("_nViewCount"),
                    "icon": img and f"{img['_sBaseUrl']}/{img.get('_sFile220', img.get('_sFile100', img['_sFile']))}"})
    meta = d["_aMetadata"]
    return out, not meta["_bIsComplete"], meta["_nRecordCount"]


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


def ts_search(g, text, page, sort):
    c = g["thunderstore"]
    d = get(f"{TS}/api/cyberstorm/listing/{q(c)}/", q=text, page=page,
            ordering={"newest": "newest", "updated": "last-updated"}.get(sort, "most-downloaded"))
    return [{"id": f"{r['namespace']}/{r['name']}", "name": r["name"].replace("_", " "), "desc": r["description"],
             "author": r["namespace"], "downloads": r["download_count"], "likes": r["rating_count"],
             "icon": r["icon_url"], "url": f"{TS}/c/{q(c)}/p/{q(r['namespace'])}/{q(r['name'])}/"}
            for r in d["results"] if not r.get("is_deprecated")], bool(d["next"]), d["count"]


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


def install_file(path, dest, tmp, g, name):
    if path.suffix.lower() in ARCHIVES:
        unpack(path, tmp / "x")
    else:
        (tmp / "x").mkdir()
        shutil.copy2(path, tmp / "x" / path.name)
    arrange(tmp / "x", dest, Path(g["folder"]), name)


def gh_fetch(g, pid, dest, tmp):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", pid):
        raise UserError("Invalid GitHub project.")
    try:
        rel = get(f"https://api.github.com/repos/{pid}/releases/latest")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):  # GitHub allows 60 anonymous API calls an hour
            raise UserError("GitHub is limiting downloads right now. Try again in an hour.") from e
        if e.code != 404:
            raise
        raise UserError(f"{pid} has no release to download. Open its page for how to install it.") from e
    usable = [a for a in rel["assets"] if a["name"].lower().endswith(ARCHIVES + (".dll", ".asi", ".pak", ".esp", ".esm"))]
    if not usable:
        raise UserError(f"{pid}'s latest release has no mod file. Open its page for how to install it.")
    a = max(usable, key=lambda a: (a["name"].lower().endswith(ARCHIVES), a["download_count"]))
    download(a["browser_download_url"], tmp / a["name"])
    install_file(tmp / a["name"], dest, tmp, g, pid.split("/")[1])
    return pid.split("/")[1], []


def nx_api(path, **params):
    if not state.get("nexus_key"):
        raise UserError("Connect your Nexus Mods account in Settings first.")
    url = f"https://api.nexusmods.com/v1/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    with open_url(url, headers={"apikey": state["nexus_key"]}) as r:
        return json.load(r)


def nx_fetch(g, mod, dest, tmp, link=None):
    """link: file id, key and expiry from a Mod Manager Download button (free accounts); without it, Premium picks the main file."""
    base = f"games/{g['nexus']}/mods/{int(mod)}"
    if link:
        file_id, extra = link["file"], {"key": link["key"], "expires": link["expires"]}
    else:
        if not state.get("nexus_user", {}).get("premium"):
            raise UserError("Nexus Mods only allows direct installs for Premium members. "
                            "Use Mod Manager Download on the mod's Files tab instead.")
        files = nx_api(f"{base}/files.json", category="main")["files"] or nx_api(f"{base}/files.json")["files"]
        if not files:
            raise UserError("This mod has no files to download.")
        file_id, extra = max(files, key=lambda f: (f.get("is_primary", False), f["uploaded_timestamp"]))["file_id"], {}
    links = nx_api(f"{base}/files/{int(file_id)}/download_link.json", **extra)
    name = nx_api(f"{base}.json")["name"]
    path = tmp / Path(urllib.parse.urlparse(links[0]["URI"]).path).name
    download(links[0]["URI"], path)
    install_file(path, dest, tmp, g, name)
    return name, []


FETCH = {"gamebanana": gb_fetch, "thunderstore": ts_fetch, "github": gh_fetch, "nexus": nx_fetch}


def nx_search(g, text, page, sort):
    f = {"gameDomainName": [{"value": g["nexus"], "op": "EQUALS"}]}
    if text:
        f["name"] = [{"value": text, "op": "WILDCARD"}]
    key = {"newest": "createdAt", "updated": "updatedAt"}.get(sort, "downloads")
    d = gql("query($f: ModsFilter, $s: [ModsSort!], $o: Int) { mods(filter: $f, sort: $s, count: 50, offset: $o) "
            "{ totalCount nodes { name summary modId thumbnailUrl downloads endorsements uploader { name } } } }",
            f=f, s=[{key: {"direction": "DESC"}}], o=(page - 1) * 50)["mods"]
    return [{"id": str(m["modId"]), "name": m["name"], "desc": m["summary"], "icon": m["thumbnailUrl"],
             "author": (m.get("uploader") or {}).get("name", ""), "downloads": m["downloads"], "likes": m["endorsements"],
             "url": f"https://www.nexusmods.com/{g['nexus']}/mods/{m['modId']}"} for m in d["nodes"]], page * 50 < d["totalCount"], d["totalCount"]


def steam_search(g, text, page, sort):
    sort = "textsearch" if text else {"newest": "mostrecent", "updated": "lastupdated"}.get(sort, "trend")
    url = "https://steamcommunity.com/workshop/browse/?" + urllib.parse.urlencode(
        {"appid": g["steam"], "searchtext": text, "browsesort": sort, "section": "readytouseitems", "p": page, "numperpage": 30})
    with open_url(url) as r:
        page_html = r.read().decode("utf-8", "replace")
    # shortcut: Steam has no keyless Workshop API, so this reads the web page; if Steam redesigns it, results go empty until updated
    out = {}
    for i, img, title in re.findall(r'filedetails/\?id=(\d+)"[^>]*><img src="([^"]+)" alt="([^"]*)"', page_html):
        out.setdefault(i, {"id": i, "name": html.unescape(title), "desc": "", "icon": html.unescape(img),
                           "url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={i}"})
    total = re.search(r"of ([\d,]+) entries", page_html)
    return list(out.values()), len(out) >= 30, int(total[1].replace(",", "")) if total else None


def gh_search(g, text, page, sort):
    d = get("https://api.github.com/search/repositories", q=f"{clean_name(g['name'])} mod {text}".strip(), per_page=30, page=page,
            **({"sort": "updated"} if sort in ("newest", "updated") else {}))
    return [{"id": r["full_name"], "name": r["full_name"], "desc": r["description"] or "", "author": r["owner"]["login"],
             "likes": r["stargazers_count"], "icon": r["owner"]["avatar_url"], "url": r["html_url"]}
            for r in d["items"]], page * 30 < min(d["total_count"], 1000), d["total_count"]  # GitHub serves the first 1000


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
    return {**state, "nexus_key": bool(state.get("nexus_key"))}  # the page never needs the key itself


def register_nxm():
    """Make Nexus' Mod Manager Download buttons open Loadout.exe (as Vortex and Mod Organizer do)."""
    exe = os.environ.get("LOADOUT_EXE")
    if os.name != "nt" or not exe:
        return
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\nxm") as k:
        winreg.SetValueEx(k, None, 0, winreg.REG_SZ, "URL:NXM Protocol")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(k, r"shell\open\command") as c:
            winreg.SetValueEx(c, None, 0, winreg.REG_SZ, f'"{exe}" "%1"')


def api_nexus_key(key):
    key = key.strip()
    if not key:
        state.pop("nexus_key", None), state.pop("nexus_user", None)
        save()
        return {}
    try:
        with open_url("https://api.nexusmods.com/v1/users/validate.json", headers={"apikey": key}) as r:
            u = json.load(r)
    except urllib.error.HTTPError as e:
        raise UserError("Nexus Mods didn't accept that key. Copy it again from your Nexus account settings.") from e
    state["nexus_key"], state["nexus_user"] = key, {"name": u["name"], "premium": bool(u["is_premium"])}
    save()
    register_nxm()
    return state["nexus_user"]


def api_nxm(link):
    """A Mod Manager Download link: nxm://<game>/mods/<mod>/files/<file>?key=...&expires=..."""
    u = urllib.parse.urlparse(link)
    m = re.fullmatch(r"/mods/(\d+)/files/(\d+)", u.path)
    qs = dict(urllib.parse.parse_qsl(u.query))
    if u.scheme != "nxm" or not m or not re.fullmatch(r"[a-z0-9]+", u.netloc) or "key" not in qs:
        raise UserError("That isn't a Nexus Mods download link.")
    gid = next((i for i, g in state["games"].items() if g.get("nexus") == u.netloc), None)
    if not gid:
        raise UserError(f"Add the game first: no game in Loadout is linked to Nexus Mods' {u.netloc}.")
    g, key, notes = state["games"][gid], f"nexus-{m[1]}", []
    if key in g["mods"]:  # a newer file of a mod you have: replace it
        api_delete(gid, key)
    link = {"file": m[2], "key": qs["key"], "expires": qs.get("expires", "")}
    install(gid, key, lambda d, t: nx_fetch(g, m[1], d, t, link), notes, set())
    return {"game": gid, "name": g["mods"][key]["name"], "notes": notes}


def api_subscribe(id):
    os.startfile(f"steam://url/CommunityFilePage/{int(id)}")  # Steam's own page: Subscribe there and Steam installs it
    return {}


def api_steam_games():
    return steam_games(steam_root())


def api_find_game(name):
    name = clean_name(name)
    words = name.split()
    # "EA SPORTS FC 27" isn't on a site yet? Then "EA SPORTS FC" finds the series, ranked by closeness
    tries = [" ".join(words[:n]) for n in range(len(words), max(len(words) - 3, 0), -1)]

    def gb(t):
        return [{"id": str(r["_idRow"]), "name": r["_sName"]} for r in get(f"{GB}/Util/Game/NameMatch", _sName=t)["_aRecords"]]

    def ts(t):
        return [c for c in ts_communities() if t.lower() in c["name"].lower()]

    def nx(t):
        d = gql("query($f: GamesSearchFilter) { games(filter: $f, count: 10) { nodes { name domainName } } }",
                f={"name": [{"value": t, "op": "WILDCARD"}]})
        return [{"id": n["domainName"], "name": n["name"]} for n in d["games"]["nodes"]]

    def closeness(x):  # ties go to the later name: "FC 26" over "FC 24"
        return SequenceMatcher(None, name.lower(), x["name"].lower()).ratio(), x["name"]

    out = {}
    for k, fn in (("gamebanana", gb), ("thunderstore", ts), ("nexus", nx)):
        out[k] = []
        for t in tries:
            try:
                found = fn(t)
            except Exception:
                break  # a site being down shouldn't stop you adding the game
            if found:
                out[k] = sorted(found, key=closeness, reverse=True)
                break
    return out


def sites(gamebanana, thunderstore, nexus):
    if not re.fullmatch(r"\d*", str(gamebanana)) or not re.fullmatch(r"[a-z0-9]*", nexus) \
            or not re.fullmatch(r"[\w-]*", thunderstore):  # these go into site addresses
        raise UserError("Invalid mod site match.")
    return {"gamebanana": str(gamebanana), "thunderstore": thunderstore, "nexus": nexus}


def api_add_game(name, folder, steam, gamebanana="", thunderstore="", nexus=""):
    folder = Path(os.path.expandvars(folder.strip().strip('"'))).expanduser()
    if not name.strip():
        raise UserError("Give the game a name.")
    if not str(steam).isdigit():
        raise UserError("Pick one of your Steam games.")
    if not folder.is_dir():
        raise UserError(f"Folder not found: {folder}")
    links = sites(gamebanana, thunderstore, nexus)
    gid = re.sub(r"[^\w-]", "_", name).strip("_") or "game"
    while gid in state["games"]:
        gid += "_"
    state["games"][gid] = {"name": name.strip(), "folder": str(folder.resolve()), **links, "steam": str(steam), "mods": {}}
    save()
    return {"id": gid}


def api_set_sites(game, gamebanana="", thunderstore="", nexus=""):
    state["games"][game].update(sites(gamebanana, thunderstore, nexus))
    save()
    return {}


def api_open_folder(game):
    os.startfile(state["games"][game]["folder"])
    return {}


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


def api_search(game, text="", page=1, sort="popular", sources=None):
    """One page from each site (or just `sources`, for loading more). Results alternate between sites."""
    g = state["games"][game]
    page = max(1, int(page))
    todo = [(s, fn) for s, fn, on in (("gamebanana", gb_search, g["gamebanana"]),
                                      ("thunderstore", ts_search, g["thunderstore"]),
                                      ("nexus", nx_search, g.get("nexus")),  # .get: games added before these existed
                                      ("steam", steam_search, g.get("steam")),
                                      ("github", gh_search, True)) if on and (sources is None or s in sources)]

    def run(src):
        s, fn = src
        try:
            rs, more, total = fn(g, text, page, sort)
            return s, [dict(r, source=s) for r in rs], more, total, None
        except urllib.error.HTTPError as e:
            busy = e.code in (403, 429)  # rate limits: GitHub and Steam allow only so many searches a minute
            return s, [], False, None, f"{NAMES[s]} is busy, try again in a minute." if busy else f"{NAMES[s]} search failed: {e}"
        except Exception as e:
            return s, [], False, None, f"{NAMES[s]} search failed: {e}"

    with ThreadPoolExecutor() as ex:
        res = list(ex.map(run, todo))
    lists = [rs for _, rs, *_ in res]
    mixed = [r for i in range(max(map(len, lists), default=0)) for rs in lists if i < len(rs) for r in [rs[i]]]
    return {"results": mixed, "notes": [n for *_, n in res if n],
            "more": {s: more for s, _, more, *_ in res}, "totals": {s: t for s, _, _, t, _ in res if t is not None}}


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
    g = state["games"][game]
    (disable if g["mods"][key]["enabled"] else enable)(game, key)
    if key in g.get("paused", []):  # you chose this one by hand now
        g["paused"].remove(key)
    save()
    return {}


def launch(appid):
    os.startfile(f"steam://rungameid/{int(appid)}")  # Steam starts the game the way its Play button does


def api_play(game, mods=True):
    """Start the game through Steam. mods=False takes every mod out of the game first and
    remembers them in "paused"; the next play with mods puts them back."""
    g, notes = state["games"][game], []
    if mods:
        for key in g.get("paused", []):
            if key in g["mods"] and not g["mods"][key]["enabled"]:
                try:
                    enable(game, key)
                except UserError as e:
                    notes.append(f"{g['mods'][key]['name']} stayed off: {e}")
        g["paused"] = []
    else:
        on = [k for k, m in g["mods"].items() if m["enabled"]]
        for key in on:
            disable(game, key)
        g["paused"] = sorted(set(g.get("paused", [])) | set(on))
    g["played"] = int(time.time())
    save()
    launch(g["steam"])
    return {"notes": notes}


def api_delete(game, key):
    if state["games"][game]["mods"][key]["enabled"]:
        disable(game, key)
    del state["games"][game]["mods"][key]
    save()
    rmtree_quiet(lib(game, key))
    return {}


API = {n[4:]: f for n, f in list(globals().items()) if n.startswith("api_")}
READ_ONLY = {"search", "find_game", "open_folder"}  # network-only: don't make the page wait behind an install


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


def alert(msg):
    import ctypes  # there's no console to print to: Loadout runs windowless
    ctypes.windll.user32.MessageBoxW(None, msg, "Loadout", 0x10)


def edge():
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        exe = Path(os.environ.get(base, "")) / "Microsoft/Edge/Application/msedge.exe"
        if os.environ.get(base) and exe.is_file():
            return exe


def open_window(url):
    """Show the page as its own app window (Edge app mode: no tabs, no address bar) and
    return the window's process, or None if Edge is missing and a browser tab was used."""
    exe = edge()
    if not exe:
        webbrowser.open(url)
        return None
    return subprocess.Popen([str(exe), f"--app={url}", f"--user-data-dir={HOME / 'window'}",
                             "--no-first-run", "--no-default-browser-check", "--window-size=1320,880"])


def running_instance():
    try:
        info = json.loads((HOME / "instance.json").read_text())
        url = f"http://127.0.0.1:{int(info['port'])}/?t={info['token']}"
        with urllib.request.urlopen(url, timeout=2):
            return url
    except Exception:
        return None


def serve_app():
    """Run under Loadout.exe: it shows the page in its own window and closes our stdin when that window closes."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"http://127.0.0.1:{srv.server_port}/?t={TOKEN}", flush=True)
    stdin = sys.stdin.buffer
    sys.stdout = sys.stderr = open(HOME / "loadout.log", "w", buffering=1)  # nobody reads the pipe after the address
    if state.get("nexus_key"):
        register_nxm()  # Loadout.exe may have moved since
    stdin.read()  # returns when the window closes, or Loadout.exe is gone
    with LOCK:  # let a running install finish before quitting
        pass


def main():
    if os.name != "nt":
        sys.exit("Loadout runs on Windows only.")
    if sys.version_info < (3, 12):
        return alert("Loadout needs Python 3.12 or newer: https://www.python.org/downloads/")
    HOME.mkdir(parents=True, exist_ok=True)
    if "--app" in sys.argv:
        return serve_app()
    if url := running_instance():  # one Loadout at a time: two would overwrite each other's mod list
        open_window(url)
        return
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    (HOME / "instance.json").write_text(json.dumps({"port": srv.server_port, "token": TOKEN}))
    win = open_window(f"http://127.0.0.1:{srv.server_port}/?t={TOKEN}")
    if not win:
        return srv.serve_forever()  # shortcut: in a browser tab there's no window to watch, so it runs until sign-out
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    win.wait()  # this profile's Edge process lives until its last Loadout window closes
    with LOCK:  # let a running install finish before quitting
        pass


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
.slot { width:56px; display:grid; place-items:center; flex:none; color:var(--muted); }
.nav-lib { margin-top:20px; }
.nav-settings { margin-top:auto; }
.nav-lib[aria-current=true] .slot { color:var(--accent); }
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
.status { margin:16px 0 0; font-size:13px; color:var(--muted); white-space:pre-line; }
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

/* play */
.actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
.btn.play { background:var(--accent); color:var(--accent-ink); border-color:transparent; box-shadow:inset 0 1px 0 rgba(255,255,255,.35); }
.btn.play:hover { background:#f6b55a; }
.btn.play .i { fill:currentColor; }
.btn.lg { height:44px; padding:0 20px; font-size:15px; border-radius:10px; }
.btn.on-art { background:rgba(20,20,21,.72); border-color:var(--line2); }
.btn.on-art:hover { background:rgba(43,43,46,.9); }
.dot { width:8px; height:8px; flex:none; border-radius:4px; background:var(--muted); }
.dot.on { background:var(--accent); box-shadow:0 0 0 3px rgba(240,164,58,.18); }

/* library: spotlight on the last game played, then the cover wall */
.lib { max-width:1600px; padding-bottom:64px; animation:rise .4s var(--ease); }
.spot { position:relative; display:flex; flex-direction:column; justify-content:flex-end; align-items:flex-start; gap:16px; min-height:420px; padding:48px 32px 32px; overflow:hidden; background:var(--card); }
.spot-art { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; object-position:center 25%; }
.spot::after { content:""; position:absolute; inset:0;
  background:linear-gradient(90deg, rgba(20,20,21,.88) 0%, rgba(20,20,21,.45) 40%, rgba(20,20,21,0) 70%), linear-gradient(to bottom, rgba(20,20,21,0) 45%, var(--bg) 100%); }
.spot > :not(.spot-art) { position:relative; z-index:1; }
.spot-kicker { margin:0; font:12px/16px var(--mono); color:var(--text2); }
.spot-logo { display:block; max-width:min(380px, 80%); max-height:150px; object-fit:contain; object-position:left bottom; filter:drop-shadow(0 4px 24px rgba(0,0,0,.6)); }
.spot h1 { max-width:16ch; margin:0; font-size:44px; line-height:1.08; font-weight:600; letter-spacing:-.02em; }
.spot-meta { display:flex; align-items:center; gap:10px; font:13px/20px var(--mono); color:var(--text2); }
.lib-sec { padding:40px 32px 0; }
.lib-head { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:16px; }
.lib-head h2 { display:flex; align-items:baseline; gap:10px; margin:0; font-size:18px; line-height:24px; font-weight:600; }
.find { display:flex; align-items:center; gap:8px; width:240px; height:36px; padding:0 12px; background:var(--card); border:1px solid var(--line); border-radius:8px; color:var(--muted); }
.find:focus-within { border-color:var(--line2); }
.find input { flex:1; min-width:0; border:0; background:none; outline:none; color:var(--text); }
.tiles { display:grid; grid-template-columns:repeat(auto-fill, minmax(168px, 1fr)); gap:24px 16px; }
.tile { min-width:0; }
.tile-art { position:relative; }
.tile .cover { display:block; width:100%; }
.tile-play { position:absolute; right:10px; bottom:10px; display:grid; place-items:center; width:44px; height:44px; padding:0; border:0; border-radius:22px; background:var(--accent); color:var(--accent-ink); box-shadow:0 6px 20px rgba(0,0,0,.45); cursor:pointer;
  opacity:0; transform:translateY(4px); transition:opacity .15s var(--ease), transform .15s var(--ease), background-color .15s var(--ease); }
.tile-play .i { width:18px; height:18px; margin-left:2px; fill:currentColor; }
.tile-play:hover { background:#f6b55a; }
.tile-play:active { transform:scale(.94); }
.tile-art:hover .tile-play, .tile-play:focus-visible, .tile-play:disabled { opacity:1; transform:none; }
.tile-name { margin-top:10px; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; font-weight:500; }
.tile-meta { display:flex; align-items:center; gap:8px; margin-top:2px; font:12px/16px var(--mono); color:var(--muted); }
.tile-meta .dot { width:6px; height:6px; border-radius:3px; box-shadow:none; }
.tile.new .cover img { opacity:.5; filter:saturate(.4); transition:opacity .2s var(--ease), filter .2s var(--ease); }
.tile.new:hover .cover img, .tile.new .cover:focus-visible img { opacity:1; filter:none; }
.tile.new .tag { opacity:0; transition:opacity .15s var(--ease); }
.tile.new:hover .tag, .tile.new .cover:focus-visible .tag { opacity:1; }
@media (hover:none) { .tile-play, .tile.new .tag { opacity:1; transform:none; } }
/* search: sort, stats, paging */
.sort { height:36px; border-radius:6px; background:var(--raised); border-color:transparent; cursor:pointer; }
.mod-stats { display:flex; flex-wrap:wrap; align-items:center; gap:4px 12px; margin-top:6px; font:12px/16px var(--mono); color:var(--muted); }
.mod-stats span { display:inline-flex; align-items:center; gap:4px; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.mod-stats .i { width:12px; height:12px; }
.mod.skeleton { pointer-events:none; }
.bone { display:block; height:12px; margin-top:8px; border-radius:6px; background:var(--raised); }
.mod.skeleton .thumb { background:var(--raised); }
.sentinel { display:flex; justify-content:center; padding:24px 0 0; }
/* game menu */
.menu { position:absolute; z-index:30; min-width:208px; padding:4px; background:var(--raised); border:1px solid var(--line2); border-radius:10px; box-shadow:0 12px 32px rgba(0,0,0,.45); animation:rise .15s var(--ease); }
.menu-item { display:flex; align-items:center; gap:10px; width:100%; height:36px; padding:0 10px; border:0; border-radius:6px; background:none; color:var(--text); text-align:left; cursor:pointer; }
.menu-item:hover, .menu-item:focus-visible { background:var(--hover); outline:none; }
.menu-item .i { color:var(--text2); }
.menu-item.danger, .menu-item.danger .i { color:var(--danger); }
.icon-btn.on-art { width:36px; height:36px; background:rgba(20,20,21,.72); border:1px solid var(--line2); color:var(--text); }
.tile-more { position:absolute; top:8px; left:8px; width:32px; height:32px; opacity:0; transition:opacity .15s var(--ease); }
.tile-art:hover .tile-more, .tile-more:focus-visible { opacity:1; }
@media (hover:none) { .tile-more { opacity:1; } }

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
  .spot { min-height:340px; padding:32px 16px 24px; }
  .spot h1 { font-size:32px; }
  .lib-sec { padding:32px 16px 0; }
  .lib-head { flex-wrap:wrap; }
  .find { width:100%; }
  .tiles { grid-template-columns:repeat(auto-fill, minmax(128px, 1fr)); gap:20px 12px; }
  .grid { grid-template-columns:1fr; }
}
@media (prefers-reduced-motion:reduce) { *, *::before, *::after { transition:none !important; animation:none !important; } }
</style>
</head>
<body>
<div class="app">
  <aside class="side">
    <button class="brand" id="home"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="m7.5 4.27 9 5.15"/><path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/></svg>Loadout</button>
    <button class="game nav-lib" id="libBtn"><span class="slot"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><rect width="7" height="7" x="3" y="3" rx="1"/><rect width="7" height="7" x="14" y="3" rx="1"/><rect width="7" height="7" x="14" y="14" rx="1"/><rect width="7" height="7" x="3" y="14" rx="1"/></svg></span><span class="game-name">Library</span></button>
    <div class="side-label" id="gamesLabel" hidden>Your games</div>
    <nav id="games" aria-labelledby="gamesLabel"></nav>
    <button class="game side-add" id="addGameBtn"><span class="slot"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14"/><path d="M12 5v14"/></svg></span>Add a Steam game</button>
    <button class="game nav-settings" id="settingsBtn"><span class="slot"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7h-9"/><path d="M14 17H5"/><circle cx="17" cy="17" r="3"/><circle cx="7" cy="7" r="3"/></svg></span><span class="game-name">Settings</span></button>
  </aside>
  <main id="main"></main>
</div>

<dialog id="addGame">
  <form id="addGameForm" class="dlg" method="dialog">
    <div class="dlg-head">
      <h2 id="gTitle">Add a Steam game</h2>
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
<dialog id="settings">
  <form id="settingsForm" class="dlg" method="dialog">
    <div class="dlg-head">
      <h2>Settings</h2>
      <button type="button" class="icon-btn" id="closeSettings" aria-label="Close"><svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>
    </div>
    <p id="settingsWhy" class="help" hidden></p>
    <div class="field">
      <span>Nexus Mods</span>
      <p id="nexusStatus" class="row-meta" style="margin:0"></p>
    </div>
    <label class="field"><span>Personal API key</span><input id="nexusKey" class="text" type="password" autocomplete="off" placeholder="Paste your key">
      <span class="help">Find it on nexusmods.com under your account settings, API Keys, at the bottom of the page. Loadout then handles the site's Mod Manager Download buttons, and Premium members install straight from search.</span></label>
    <div class="dlg-foot">
      <a class="btn quiet" href="https://next.nexusmods.com/settings/api-keys" target="_blank" rel="noopener">Get my key</a>
      <button class="btn primary" id="saveSettings">Connect</button>
    </div>
  </form>
</dialog>
<div id="toast" role="status" aria-live="polite"></div>

<script>
const T = "__TOKEN__";
const NAMES = { gamebanana: "GameBanana", thunderstore: "Thunderstore", nexus: "Nexus Mods", steam: "Steam Workshop", github: "GitHub" };
const ONE_CLICK = ["gamebanana", "thunderstore", "github"];
// no search an app can use on these (no API, a login wall, or a key needed): web search them instead
const MORE_SITES = [["moddb.com", "ModDB"], ["curseforge.com", "CurseForge"], ["mod.io", "mod.io"], ["patreon.com", "Patreon"], ["gta5-mods.com", "GTA5-Mods"],
  ["gamemaps.com", "GameMaps"], ["overtake.gg", "Overtake / RaceDepartment"], ["modthesims.info", "Mod The Sims"], ["loverslab.com", "LoversLab"],
  ["wabbajack.org", "Wabbajack"], ["indexgg.com", "indexgg"]];
const ICONS = {  // lucide
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
  ext: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  play: '<polygon points="6 3 20 12 6 21 6 3"/>',
  heart: '<path d="M19 14c1.49-1.46 3-3.21 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.76 0-3 .5-4.5 2-1.5-1.5-2.74-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4.05 3 5.5l7 7Z"/>',
  star: '<path d="M11.525 2.295a.53.53 0 0 1 .95 0l2.31 4.679a2.123 2.123 0 0 0 1.595 1.16l5.166.756a.53.53 0 0 1 .294.904l-3.736 3.638a2.123 2.123 0 0 0-.611 1.878l.882 5.14a.53.53 0 0 1-.771.56l-4.618-2.428a2.122 2.122 0 0 0-1.973 0L6.396 21.01a.53.53 0 0 1-.77-.56l.881-5.139a2.122 2.122 0 0 0-.611-1.879L2.16 9.795a.53.53 0 0 1 .294-.906l5.165-.755a2.122 2.122 0 0 0 1.597-1.16z"/>',
  eye: '<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/>',
  more: '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
  folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
  sites: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
  trash: '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>',
};
const STEAM_ART = (appid, file) => `https://cdn.cloudflare.steamstatic.com/steam/apps/${appid}/${file}`;

let S = { games: {} }, cur = null, shown = null, tab = "search", results = [], notes = [], filter = "all", steamGames = null;
let pages = {}, more = {}, totals = {}, loading = false, searchSeq = 0, typeTimer, sortSel, moreBtn, sentinel, heroMenu;
let heroMeta, heroActions, instCount, panels = {}, tabBtns = {}, installedBox, gridBox, filtersBox, statusLine, searchInput, searchBtn;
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
const fmt = n => Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n);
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
  $("libBtn").ariaCurrent = String(!cur);
  $("gamesLabel").hidden = !ids.length;
  $("games").replaceChildren(...ids.map(id => {
    const g = S.games[id], n = Object.keys(g.mods).length;
    return el("button", { className: "game", ariaCurrent: String(id === cur), onclick: () => { cur = id; renderSide(); renderMain(); },
        oncontextmenu: e => { e.preventDefault(); gameMenu(e.currentTarget, id); } },
      g.steam ? img(STEAM_ART(g.steam, "capsule_184x69.jpg"), "cap", letterTile(g.name, "cap")) : letterTile(g.name, "cap")(),
      el("span", { className: "game-name", textContent: g.name }), el("span", { className: "count", textContent: n || "" }));
  }));
}

function renderMain() {
  shown = cur; tab = "search"; results = []; notes = []; filter = "all";
  if (!cur) return renderWelcome();
  const g = S.games[cur];
  const gid = cur;
  heroMenu = el("button", { className: "icon-btn on-art", ariaLabel: "More for this game", title: "More", onclick: e => gameMenu(e.currentTarget, gid) }, icon("more"));
  const hero = el("header", { className: "hero" + (g.steam ? "" : " plain") },
    g.steam && img([STEAM_ART(g.steam, "library_hero.jpg"), STEAM_ART(g.steam, "header.jpg")], "hero-art", () => { hero.classList.add("plain"); return ""; }),
    el("div", {}, el("h1", { textContent: g.name }), heroMeta = el("p", { className: "meta" })), heroActions = el("div", { className: "actions" }));

  const TABS = [["search", "Search mods"], ["installed", "Installed"], ["file", "Add a file"]];
  const tabs = el("div", { className: "tabs", role: "tablist" }, ...TABS.map(([k, label]) =>
    tabBtns[k] = el("button", { className: "tab", role: "tab", id: "tab-" + k, onclick: () => setTab(k) }, label,
      k === "installed" ? (instCount = el("span", { className: "count" })) : null)));

  searchInput = el("input", { type: "search", placeholder: `Search mods for ${g.name}`, ariaLabel: "Search mods",
    oninput: () => { clearTimeout(typeTimer); typeTimer = setTimeout(runSearch, 450); } });
  sortSel = el("select", { className: "sort", ariaLabel: "Sort by", onchange: runSearch },
    ...[["popular", "Most popular"], ["newest", "Newest"], ["updated", "Recently updated"]].map(([value, textContent]) => el("option", { value, textContent })));
  moreBtn = el("button", { className: "btn", type: "button", textContent: "Load more", onclick: loadMore });
  sentinel = el("div", { className: "sentinel" }, moreBtn);
  new IntersectionObserver(es => { if (es[0].isIntersecting && tab === "search") loadMore(); }, { rootMargin: "800px" }).observe(sentinel);
  searchBtn = el("button", { className: "btn primary", type: "submit", textContent: "Search" });
  filtersBox = el("div", { className: "filters", role: "group", ariaLabel: "Filter by site" });
  statusLine = el("p", { className: "status" }); gridBox = el("div", { className: "grid" });
  const siteLink = ([site, label]) => el("a", { href: "#", target: "_blank", rel: "noopener", textContent: label,
    onclick: e => { e.currentTarget.href = "https://www.google.com/search?q=" + encodeURIComponent(`site:${site} ${g.name} ${searchInput.value}`); } });
  panels.search = el("section", { className: "panel", role: "tabpanel" },
    el("form", { className: "searchbar", role: "search", onsubmit: e => { e.preventDefault(); runSearch(); } }, icon("search"), searchInput, sortSel, searchBtn),
    filtersBox, statusLine, gridBox, sentinel,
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

function skeleton() {
  return el("div", { className: "mod skeleton", ariaHidden: "true" }, el("div", { className: "thumb" }),
    el("div", { className: "mod-body" }, el("span", { className: "bone", style: "width:72%" }), el("span", { className: "bone", style: "width:40%" })),
    el("div", { className: "mod-foot" }, el("span", { className: "bone", style: "width:30%; margin:0" })));
}
const wanted = () => Object.keys(more).filter(k => more[k] && (filter === "all" || k === filter));

async function runSearch() {
  clearTimeout(typeTimer);
  const game = cur, seq = ++searchSeq;
  results = []; notes = []; more = {}; totals = {}; pages = {}; loading = false;
  filtersBox.hidden = true; moreBtn.hidden = true; statusLine.textContent = "";
  gridBox.replaceChildren(...Array.from({ length: 8 }, skeleton));
  try {
    const r = await api("search", { game, text: searchInput.value.trim(), sort: sortSel.value });
    if (seq !== searchSeq || game !== cur) return;
    results = r.results; notes = r.notes; more = r.more; totals = r.totals;
    for (const k in more) pages[k] = 1;
    if (filter !== "all" && !(filter in more)) filter = "all";
  } catch (e) { if (seq === searchSeq) { gridBox.replaceChildren(); statusLine.textContent = e.message; } return; }
  renderResults();
}

// the next page from every site that has one (or just the site being filtered to)
async function loadMore() {
  const want = wanted();
  if (loading || !want.length) return;
  const game = cur, seq = searchSeq, from = results.length, byPage = {};
  for (const k of want) (byPage[pages[k] + 1] ||= []).push(k);
  loading = true; moreBtn.disabled = true; moreBtn.textContent = "Loading…";
  try {
    const got = await Promise.all(Object.entries(byPage).map(([page, sources]) =>
      api("search", { game, text: searchInput.value.trim(), sort: sortSel.value, page: +page, sources }).then(r => [+page, sources, r])));
    if (seq !== searchSeq || game !== cur) return;
    const seen = new Set(results.map(m => m.source + m.id));
    for (const [page, sources, r] of got) {
      for (const k of sources) pages[k] = page;
      Object.assign(more, r.more); Object.assign(totals, r.totals); notes = r.notes;
      results.push(...r.results.filter(m => !seen.has(m.source + m.id)));
    }
  } catch (e) { toast(e.message, true); more = {}; }
  finally { if (seq === searchSeq) { loading = false; moreBtn.disabled = false; moreBtn.textContent = "Load more"; } }
  if (seq === searchSeq) renderResults(from);
}

function renderResults(from = 0) {
  const counts = {};
  for (const m of results) counts[m.source] = (counts[m.source] || 0) + 1;
  const total = k => totals[k] ?? counts[k] ?? 0;
  const chip = (k, label, n) => el("button", { className: "chip", ariaPressed: String(filter === k),
    onclick: () => { filter = k; renderResults(); if (sentinel.getBoundingClientRect().top < innerHeight + 800) loadMore(); } },
    label, el("span", { className: "count", textContent: fmt(n) }));
  const sources = Object.keys(more).filter(k => counts[k] || totals[k]);
  filtersBox.replaceChildren(chip("all", "All", sources.reduce((a, k) => a + total(k), 0)), ...sources.map(k => chip(k, NAMES[k], total(k))));
  filtersBox.hidden = !results.length;
  const shown = results.filter(m => filter === "all" || m.source === filter);
  const of = filter === "all" ? sources.reduce((a, k) => a + total(k), 0) : total(filter);
  statusLine.textContent = [results.length ? `Showing ${shown.length.toLocaleString()} of ${of.toLocaleString()} mods` : notes.length ? "" : "No mods found. Try fewer or different words.", ...notes].filter(Boolean).join("\n");
  const fresh = (from ? results.slice(from) : results).filter(m => filter === "all" || m.source === filter).map(card);
  if (from) gridBox.append(...fresh); else gridBox.replaceChildren(...fresh);
  moreBtn.hidden = !wanted().length;
  // a short page leaves the sentinel on screen, where the observer won't fire again: keep filling
  if (from && wanted().length) requestAnimationFrame(() => { if (sentinel.getBoundingClientRect().top < innerHeight + 800) loadMore(); });
}

function card(m) {
  const game = cur, link = { href: m.url, target: "_blank", rel: "noopener" };
  const done = () => el("span", { className: "done" }, icon("check"), "Installed");
  const nexusDirect = m.source === "nexus" && S.nexus_user?.premium;
  let action;
  if (modKey(m.source, m.id) in S.games[game].mods) {
    action = done();
  } else if (m.source === "steam") {
    action = el("button", { className: "btn sm", title: "Steam downloads Workshop mods and keeps them updated", onclick: () => busy(action, "Opening Steam…", async () => {
      await api("subscribe", { id: m.id });
      toast("Click Subscribe in Steam. Steam downloads the mod and keeps it updated.");
    }) }, icon("download"), "Subscribe");
  } else if (m.source === "nexus" && !nexusDirect) {
    action = el("button", { className: "btn primary sm", onclick: () => {
      if (!S.nexus_key) return openSettings("Connect Nexus Mods to install its mods.");
      window.open(m.url + "?tab=files", "_blank");
      toast("Nexus Mods opened in your browser. Click Mod Manager Download on the main file, and Loadout installs it.");
    } }, icon("download"), "Install");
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
    el("div", { className: "mod-body" }, el("a", { ...link, className: "mod-title", textContent: m.name }),
      el("div", { className: "mod-stats" }, m.author && el("span", { textContent: m.author, title: "Author" }),
        m.downloads != null && el("span", { title: "Downloads" }, icon("download"), fmt(m.downloads)),
        m.likes != null && el("span", { title: m.source === "github" ? "Stars" : "Likes" }, icon(m.source === "github" ? "star" : "heart"), fmt(m.likes)),
        m.downloads == null && m.views != null && el("span", { title: "Views" }, icon("eye"), fmt(m.views))),
      m.desc && el("p", { className: "mod-desc", textContent: m.desc })),
    el("div", { className: "mod-foot" }, el("span", { className: "src", textContent: NAMES[m.source] }), action));
}

function renderInstalled() {
  const g = S.games[cur], mods = Object.entries(g.mods), on = mods.filter(([, m]) => m.enabled).length;
  const paused = modState(g).paused;
  heroMeta.textContent = paused ? `${plural(paused, "mod")} taken out for a clean run · Play puts them back`
    : mods.length ? `${plural(mods.length, "mod")} installed · ${on} on` : "No mods installed yet";
  heroActions.replaceChildren(...playButtons(cur, false).filter(Boolean), heroMenu);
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

function modState(g) {
  const mods = Object.values(g.mods);
  return { total: mods.length, on: mods.filter(m => m.enabled).length, paused: (g.paused || []).filter(k => k in g.mods).length };
}
function statusOf(g) {
  const { total, on, paused } = modState(g);
  if (paused) return [`${plural(paused, "mod")} paused`, false];
  if (!total) return ["No mods yet", false];
  return [on ? `${plural(on, "mod")} on` : `${plural(total, "mod")}, all off`, on > 0];
}
function ago(ts) {
  const days = Math.floor((Date.now() / 1000 - ts) / 86400);
  if (days < 1) return "today";
  if (days < 2) return "yesterday";
  if (days < 14) return `${days} days ago`;
  return new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
}
function play(gid, mods, btn, label = mods ? "Starting…" : "Taking mods out…") {
  const name = S.games[gid].name;
  return busy(btn, label, async () => {
    const r = await api("play", { game: gid, mods });
    toast(r.notes.join("\n") || (mods ? `${name} is starting in Steam` : `${name} is starting without mods. Press Play with mods next time to put them back.`), r.notes.length > 0);
    await refresh();
  });
}
function playButtons(gid, big) {
  const { on, paused } = modState(S.games[gid]), size = big ? " lg" : "";
  const p = el("button", { className: "btn play" + size, onclick: () => play(gid, true, p) }, icon("play"), paused ? "Play with mods" : "Play");
  const v = on || paused ? el("button", { className: "btn on-art" + size, onclick: () => play(gid, false, v) }, "Play without mods") : null;
  return [p, v];
}
const openGame = id => { cur = id; renderSide(); renderMain(); };
const cover = (appid, name) => img([STEAM_ART(appid, "library_600x900.jpg"), STEAM_ART(appid, "header.jpg")], "", () => el("span", { className: "cover-name", textContent: name }));

let openMenu = null;
function closeMenu() { openMenu?.remove(); openMenu = null; document.removeEventListener("click", closeMenu); }
function gameMenu(anchor, id) {
  if (openMenu) return closeMenu();
  const g = S.games[id];
  const item = (ic, label, fn, danger = false) => el("button", { className: "menu-item" + (danger ? " danger" : ""), role: "menuitem",
    onclick: e => { e.stopPropagation(); closeMenu(); fn(); } }, icon(ic), label);
  const m = el("div", { className: "menu", role: "menu", ariaLabel: g.name },
    item("sites", "Change mod sites", () => openAdd(g.steam, id)),
    item("folder", "Open game folder", () => api("open_folder", { game: id }).catch(e => toast(e.message, true))),
    item("trash", "Remove from Loadout", () => removeGame(id), true));
  document.body.append(m);
  const r = anchor.getBoundingClientRect();
  m.style.top = `${r.bottom + 6 + scrollY}px`;
  m.style.left = `${Math.min(Math.max(8, r.left), innerWidth - m.offsetWidth - 8) + scrollX}px`;
  openMenu = m;
  setTimeout(() => document.addEventListener("click", closeMenu));  // any click outside closes it
  m.querySelector("button").focus();
}
document.addEventListener("keydown", e => { if (e.key === "Escape") closeMenu(); });
async function removeGame(id) {
  const g = S.games[id];
  if (!confirm(`Remove ${g.name} from Loadout?\n\nIts mods are taken out and the game's original files put back. The game itself stays installed in Steam.`)) return;
  try {
    await api("remove_game", { game: id });
    toast(`${g.name} removed from Loadout. Its files are back to how Steam installed them.`);
    if (cur === id) cur = null;
    await refresh();
  } catch (e) { toast(e.message, true); }
}

function named(name, className, ...kids) {  // data-name: what "Find a game" matches
  const t = el("div", { className }, ...kids);
  t.dataset.name = name.toLowerCase();
  return t;
}
function gameTile(id) {
  const g = S.games[id], [text, on] = statusOf(g);
  const pb = el("button", { className: "tile-play", ariaLabel: `Play ${g.name}`, title: "Play", onclick: () => play(id, true, pb, "…") }, icon("play"));
  const mb = el("button", { className: "icon-btn on-art tile-more", ariaLabel: `More for ${g.name}`, title: "More", onclick: e => gameMenu(e.currentTarget, id) }, icon("more"));
  return named(g.name, "tile",
    el("div", { className: "tile-art", oncontextmenu: e => { e.preventDefault(); gameMenu(mb, id); } },
      el("button", { className: "cover", ariaLabel: `${g.name} mods`, onclick: () => openGame(id) }, cover(g.steam, g.name)), pb, mb),
    el("div", { className: "tile-name", textContent: g.name }),
    el("div", { className: "tile-meta" }, el("span", { className: "dot" + (on ? " on" : "") }), text));
}
function newTile(sg) {
  return named(sg.name, "tile new",
    el("div", { className: "tile-art" }, el("button", { className: "cover", ariaLabel: `Add ${sg.name}`, onclick: () => openAdd(sg.id) },
      cover(sg.id, sg.name), el("span", { className: "tag", textContent: "Add" }))),
    el("div", { className: "tile-name", textContent: sg.name }),
    el("div", { className: "tile-meta", textContent: "Not added" }));
}
function section(title, n, tiles, extra) {
  return el("section", { className: "lib-sec" },
    el("div", { className: "lib-head" }, el("h2", {}, title, el("span", { className: "count", textContent: n })), extra),
    el("div", { className: "tiles" }, ...tiles));
}

async function renderWelcome() {  // the library
  const box = el("div", { className: "lib" });
  $("main").replaceChildren(box);
  try { steamGames ||= await api("steam_games"); } catch (e) { toast(e.message, true); }
  if (cur) return;  // opened a game while Steam was being read
  const ids = Object.keys(S.games).sort((a, b) => (S.games[b].played || 0) - (S.games[a].played || 0));
  const added = new Set(ids.map(id => S.games[id].steam));
  const rest = (steamGames || []).filter(sg => !added.has(sg.id));

  if (!ids.length) {
    box.className = "welcome";
    box.append(el("h1", { textContent: "Mods for the Steam games on this PC" }),
      el("p", { textContent: "Search GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub at once. Install with one click, play with or without mods, and turn a mod off to get the game's original files back." }),
      rest.length ? el("div", {}, el("div", { className: "shelf-label", textContent: "Pick a game to start" }), el("div", { className: "tiles" }, ...rest.map(newTile)))
        : el("p", { className: "help", textContent: "No installed Steam games found. Install a game in Steam, then restart Loadout." }));
    return;
  }

  const fid = ids[0], g = S.games[fid], [text, on] = statusOf(g);
  const logo = img(STEAM_ART(g.steam, "logo.png"), "spot-logo", () => el("h1", { textContent: g.name }));
  logo.alt = g.name; logo.loading = "eager";
  const manage = el("button", { className: "btn on-art lg", textContent: "Mods", onclick: () => openGame(fid) });
  box.append(el("section", { className: "spot" },
    img([STEAM_ART(g.steam, "library_hero.jpg"), STEAM_ART(g.steam, "header.jpg")], "spot-art", () => ""),
    el("p", { className: "spot-kicker", textContent: g.played ? `Last played ${ago(g.played)}` : "Ready to play" }),
    logo,
    el("div", { className: "spot-meta" }, el("span", { className: "dot" + (on ? " on" : "") }), text),
    el("div", { className: "actions" }, ...playButtons(fid, true), manage)));

  const find = el("label", { className: "find" }, icon("search"), el("input", { type: "search", placeholder: "Find a game", ariaLabel: "Find a game",
    oninput: e => { const q = e.target.value.trim().toLowerCase(); for (const t of box.querySelectorAll(".tile")) t.hidden = !t.dataset.name.includes(q); } }));
  box.append(section("Your games", ids.length, ids.map(gameTile), ids.length + rest.length > 8 && find));
  if (rest.length) box.append(section("On this PC", rest.length, rest.map(newTile)));
}

// ---- add game dialog ----
const dlg = $("addGame");
let editing = null, dlgGames = [];
function options(sel, items, site, current = "") {
  if (current && !items.some(i => i.id === current)) items = [{ id: current, name: current }, ...items];  // keep a match the search didn't return
  sel.replaceChildren(el("option", { value: "", textContent: items.length ? "None" : `Not on ${site}` }),
    ...items.map(i => el("option", { value: i.id, textContent: i.name })));
  sel.disabled = !items.length;
  sel.value = editing ? current : (items[0]?.id || "");
}
async function openAdd(appid = "", edit = null) {
  editing = edit;
  $("addGameForm").reset(); $("gMore").hidden = true; $("saveGame").disabled = true;
  $("gTitle").textContent = edit ? `Mod sites for ${S.games[edit].name}` : "Add a Steam game";
  $("saveGame").textContent = edit ? "Save" : "Add game";
  if (edit) dlgGames = [{ id: S.games[edit].steam, name: S.games[edit].name }];
  else { try { dlgGames = steamGames ||= await api("steam_games"); } catch (e) { return toast(e.message, true); } }
  $("gSteam").replaceChildren(el("option", { value: "", textContent: "Choose a game" }), ...dlgGames.map(g => el("option", { value: g.id, textContent: g.name })));
  $("gNone").hidden = dlgGames.length > 0; $("gSteam").disabled = !dlgGames.length || !!edit;
  dlg.showModal();
  if (appid) { $("gSteam").value = appid; $("gSteam").onchange(); } else $("gSteam").focus();
}
$("addGameBtn").onclick = () => openAdd();

// ---- settings: Nexus Mods account ----
function openSettings(why = "") {
  const u = S.nexus_user;
  $("settingsWhy").textContent = why; $("settingsWhy").hidden = !why;
  $("nexusStatus").textContent = u ? `Connected as ${u.name} · ${u.premium ? "Premium: installs straight from search" : "Free: installs from Mod Manager Download"}` : "Not connected";
  $("nexusKey").value = ""; $("saveSettings").textContent = u ? "Save key" : "Connect";
  $("settings").showModal(); $("nexusKey").focus();
}
$("settingsBtn").onclick = () => openSettings();
$("closeSettings").onclick = () => $("settings").close();
$("settingsForm").onsubmit = e => { e.preventDefault(); busy($("saveSettings"), "Checking…", async () => {
  const u = await api("nexus_key", { key: $("nexusKey").value });
  $("settings").close(); await refresh();
  toast(u.name ? `Connected to Nexus Mods as ${u.name}` : "Nexus Mods disconnected");
}); };

// Loadout.exe calls this with a Nexus Mods "Mod Manager Download" link
window.nxm = link => {
  toast("Installing from Nexus Mods…");
  api("nxm", { link }).then(async r => {
    toast(r.notes.join("\n") || `${r.name} is installed and on.`, r.notes.length > 0);
    cur = r.game; await refresh(); renderMain(); setTab("installed");
  }).catch(e => toast(e.message, true));
};
$("home").onclick = $("libBtn").onclick = () => { cur = null; renderSide(); renderMain(); };
$("closeGame").onclick = $("cancelGame").onclick = () => dlg.close();
$("gSteam").onchange = () => {
  const game = dlgGames.find(g => g.id === $("gSteam").value);
  $("gMore").hidden = true; $("saveGame").disabled = true;
  if (!game) return;
  busy($("saveGame"), "Finding mod sites…", async () => {
    const r = await api("find_game", { name: game.name });
    if ($("gSteam").value !== game.id) return;  // picked another game meanwhile
    for (const [id, k] of [["gGB", "gamebanana"], ["gTS", "thunderstore"], ["gNX", "nexus"]])
      options($(id), r[k], NAMES[k], editing ? S.games[editing][k] || "" : "");
    $("gHint").hidden = !r.thunderstore.length;
    $("gMore").hidden = false;
  });
};
$("addGameForm").onsubmit = e => { e.preventDefault(); busy($("saveGame"), editing ? "Saving…" : "Adding…", async () => {
  const links = { gamebanana: $("gGB").value, thunderstore: $("gTS").value, nexus: $("gNX").value };
  if (editing) {
    await api("set_sites", { game: editing, ...links });
    dlg.close(); toast("Mod sites saved"); await refresh();
    if (cur === editing) renderMain();
    return;
  }
  const game = dlgGames.find(g => g.id === $("gSteam").value);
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
    try:
        main()
    except Exception as e:
        if "--app" in sys.argv:  # Loadout.exe shows what we print
            print(f"Loadout stopped: {type(e).__name__}: {e}", flush=True)
        else:
            alert(f"Loadout stopped: {type(e).__name__}: {e}")
        raise
