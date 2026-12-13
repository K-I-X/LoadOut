import json
import shutil
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

os.environ["MODMANAGER_HOME"] = tempfile.mkdtemp()
import modmanager as mm  # noqa: E402  (must load after MODMANAGER_HOME is set)


FOMOD = """<config><moduleName>Mod</moduleName>
<requiredInstallFiles><folder source="core" destination="" /></requiredInstallFiles>
<installSteps><installStep name="Pick"><optionalFileGroups><group name="Look" type="SelectExactlyOne"><plugins>
<plugin name="A"><files><folder source="opt\\a" destination="" /></files><typeDescriptor><type name="Optional"/></typeDescriptor></plugin>
<plugin name="B"><files><folder source="opt\\b" destination="" /></files><typeDescriptor><type name="Optional"/></typeDescriptor></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.game = self.tmp / "game"
        self.game.mkdir()
        (self.game / "orig.dll").write_text("original")
        (self.game / "orig.dll").chmod(0o444)  # game installs often ship read-only files
        self.gid = mm.api_add_game("Test Game", str(self.game), "1")["id"]

    def tearDown(self):
        if self.gid in mm.state["games"]:
            mm.api_remove_game(self.gid)

    def mod_dir(self, name, files):
        d = self.tmp / name
        for rel, text in files.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text)
        return d


class Offline(Base):
    def test_add_toggle_delete_restores_game(self):
        mod = self.mod_dir("Trainer", {"orig.dll": "patched", "scripts/t.asi": "asi"})
        mm.api_add_file(self.gid, f'"{mod}"')  # pasted "Copy as path" keeps quotes
        orig = self.game / "orig.dll"
        self.assertEqual(orig.read_text(), "patched")
        for _ in range(2):  # off and on twice: leftovers from the first round must not break the second
            mm.api_toggle(self.gid, "file-Trainer")
            self.assertEqual(orig.read_text(), "original")
            self.assertFalse((self.game / "scripts").exists())
            mm.api_toggle(self.gid, "file-Trainer")
            self.assertEqual(orig.read_text(), "patched")
        mm.api_delete(self.gid, "file-Trainer")
        self.assertEqual(sorted(p.name for p in self.game.iterdir()), ["orig.dll"])
        self.assertEqual(orig.read_text(), "original")

    def test_conflict_is_case_insensitive_and_leaves_mod_off(self):
        mm.api_add_file(self.gid, str(self.mod_dir("a", {"Scripts/x.asi": "a"})))
        notes = mm.api_add_file(self.gid, str(self.mod_dir("b", {"scripts/X.asi": "b"})))["notes"]
        self.assertIn("is off", notes[0])
        self.assertFalse(mm.state["games"][self.gid]["mods"]["file-b"]["enabled"])
        self.assertEqual((self.game / "Scripts" / "x.asi").read_text(), "a")

    def test_zip_unpacks_into_subfolder_and_bad_subfolder_is_refused(self):
        z = self.tmp / "pack.zip"
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("a.jar", "jar")
        mm.api_add_file(self.gid, str(z), subfolder="mods")
        self.assertTrue((self.game / "mods" / "a.jar").exists())
        with self.assertRaises(mm.UserError):
            mm.api_add_file(self.gid, str(z), subfolder="..\\..")
        with self.assertRaises(mm.UserError):
            mm.api_add_file(self.gid, str(z), subfolder="\\Windows")

    def test_remove_game_restores_originals(self):
        mm.api_add_file(self.gid, str(self.mod_dir("m", {"orig.dll": "patched"})))
        mm.api_remove_game(self.gid)
        self.assertEqual((self.game / "orig.dll").read_text(), "original")

    def test_play_without_mods_then_with_mods(self):
        mm.api_add_file(self.gid, str(self.mod_dir("a", {"orig.dll": "patched"})))
        mm.api_add_file(self.gid, str(self.mod_dir("b", {"b.txt": "b"})))
        mm.api_toggle(self.gid, "file-b")  # b is off by choice and must stay off
        launched, real = [], mm.launch
        mm.launch = launched.append
        try:
            mm.api_play(self.gid, mods=False)
            self.assertEqual((self.game / "orig.dll").read_text(), "original")
            self.assertEqual(mm.state["games"][self.gid]["paused"], ["file-a"])
            mm.api_play(self.gid, mods=False)  # twice in a row keeps the list
            mm.api_play(self.gid)
        finally:
            mm.launch = real
        self.assertEqual((self.game / "orig.dll").read_text(), "patched")
        self.assertFalse((self.game / "b.txt").exists())
        self.assertEqual(mm.state["games"][self.gid]["paused"], [])
        self.assertEqual(launched, ["1", "1", "1"])

    def test_thunderstore_layout_and_dependencies(self):
        packages = {  # zip layouts seen on Thunderstore
            "BepInEx/BepInExPack": {"BepInExPack/winhttp.dll": "", "BepInExPack/BepInEx/core/BepInEx.dll": "", "icon.png": ""},
            "a/Ready": {"BepInEx/plugins/Ready.dll": "", "manifest.json": ""},
            "b/Loose": {"Loose.dll": "", "config/Loose.cfg": "", "plugins/Extra.dll": ""},
        }
        deps = {"a/Ready": ["BepInEx-BepInExPack-5.4.2100", "b-Loose-1.0.0"]}
        real_get, real_download = mm.get, mm.download

        def fake_get(url, **_):
            pid = "/".join(url.rstrip("/").split("/")[-2:])
            return {"latest": {"name": pid.split("/")[1], "download_url": pid, "dependencies": deps.get(pid, []), "version_number": "1.0.0"}}

        def fake_download(pid, dest):
            with zipfile.ZipFile(dest, "w") as z:
                for name, text in packages[pid].items():
                    z.writestr(name, text)

        mm.get, mm.download = fake_get, fake_download
        try:
            notes = mm.api_install(self.gid, "thunderstore", "a/Ready")["notes"]
        finally:
            mm.get, mm.download = real_get, real_download
        self.assertEqual(notes, [])
        for f in ["winhttp.dll", "BepInEx/core/BepInEx.dll", "BepInEx/plugins/Ready.dll",
                  "BepInEx/plugins/b-Loose/Loose.dll", "BepInEx/plugins/b-Loose/Extra.dll", "BepInEx/config/Loose.cfg"]:
            self.assertTrue((self.game / f).exists(), f)
        self.assertEqual(len(mm.state["games"][self.gid]["mods"]), 3)

    def test_layouts_are_worked_out(self):
        (self.game / "Data").mkdir()
        cases = [  # what's in the download -> where it must land in the game folder
            ({"Cool-1.2/meshes/a.nif": "", "Cool-1.2/Cool.esp": ""}, ["Data/meshes/a.nif", "Data/Cool.esp"]),
            ({"Data/textures/t.dds": ""}, ["Data/textures/t.dds"]),
            ({"tool/readme.txt": "", "tool/orig.dll": "new"}, ["readme.txt", "orig.dll"]),
            ({"Mod/fomod/ModuleConfig.xml": FOMOD, "Mod/core/Core.esp": "", "Mod/opt/a/A.esp": "", "Mod/opt/b/B.esp": ""},
             ["Data/Core.esp", "Data/A.esp"]),
        ]
        for i, (files, expect) in enumerate(cases):
            src, dest = self.tmp / f"src{i}", self.tmp / f"dest{i}"
            for rel, text in files.items():
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text)
            mm.arrange(src, dest, self.game, "Cool")
            self.assertEqual(sorted(mm.files_of(dest)), sorted(str(Path(e)) for e in expect), files)

    def test_update_swaps_files_and_a_failed_one_keeps_the_old(self):
        version = {"v": "1.0.0"}
        real_get, real_download = mm.get, mm.download
        mm.get = lambda url, **_: {"latest": {"name": "Ready", "download_url": "x", "dependencies": [], "version_number": version["v"]}}

        def fake_download(url, dest):
            if version["v"] == "broken":
                raise OSError("connection lost")
            with zipfile.ZipFile(dest, "w") as z:
                z.writestr("BepInEx/plugins/Ready.dll", version["v"])

        mm.download = fake_download
        dll = self.game / "BepInEx/plugins/Ready.dll"
        try:
            mm.api_install(self.gid, "thunderstore", "a/Ready")
            m = mm.state["games"][self.gid]["mods"]["thunderstore-a_Ready"]
            self.assertEqual((m["source"], m["id"], m["version"]), ("thunderstore", "a/Ready", "1.0.0"))
            self.assertEqual(mm.api_updates(self.gid), {"updates": {}, "checked": 1})
            version["v"] = "1.1.0"
            self.assertEqual(mm.api_updates(self.gid)["updates"], {"thunderstore-a_Ready": "1.1.0"})
            mm.api_update(self.gid, "thunderstore-a_Ready")
            self.assertEqual((dll.read_text(), m["version"], m["enabled"]), ("1.1.0", "1.1.0", True))
            version["v"] = "broken"
            with self.assertRaises(OSError):
                mm.api_update(self.gid, "thunderstore-a_Ready")
            self.assertEqual((dll.read_text(), m["version"], m["enabled"]), ("1.1.0", "1.1.0", True))
        finally:
            mm.get, mm.download = real_get, real_download

    def test_each_engine_gets_mods_where_it_loads_them(self):
        cases = [  # (the game's folder, what's in the download) -> where it must land
            (["Pal/Content/Paks/Pal-Windows.pak", "Engine/Binaries/x.dll", "Pal/Binaries/Win64/ue4ss/Mods/mods.txt"],
             {"Better Pals v2/BetterPals_P.pak": "", "Better Pals v2/readme.txt": ""}, ["Pal/Content/Paks/~mods/BetterPals_P.pak"]),
            (["Pal/Content/Paks/Pal-Windows.pak", "Pal/Binaries/Win64/ue4ss/Mods/mods.txt"],
             {"FastTravel/Scripts/main.lua": ""}, ["Pal/Binaries/Win64/ue4ss/Mods/FastTravel/Scripts/main.lua",
                                                   "Pal/Binaries/Win64/ue4ss/Mods/FastTravel/enabled.txt"]),
            (["MelonLoader/net6/MelonLoader.dll", "Mods/.keep"], {"Cool/Cool.dll": ""}, ["Mods/Cool.dll"]),
            (["archive/pc/content/basegame.archive", "r6/cache/x", "bin/x64/Cyberpunk2077.exe"],
             {"Neon Jackets/NeonJackets.archive": "", "Neon Jackets/NeonJackets.xl": ""},
             ["archive/pc/mod/NeonJackets.archive", "archive/pc/mod/NeonJackets.xl"]),
            (["tf/gameinfo.txt", "tf/custom/readme.txt", "hl2/x"], {"hud.vpk": ""}, ["tf/custom/hud.vpk"]),
            (["left4dead2/gameinfo.txt", "left4dead2/addons/x.vpk"], {"Tank Skin/tank.vpk": ""}, ["left4dead2/addons/tank.vpk"]),
            (["tf/gameinfo.txt", "tf/custom/x"], {"Cool/materials/a.vmt": ""}, ["tf/custom/Cool/materials/a.vmt"]),
            (["Mods/.keep", "StardewModdingAPI.exe"], {"pack/A/manifest.json": "", "pack/A/a.dll": "", "pack/B/manifest.json": ""},
             ["Mods/A/manifest.json", "Mods/A/a.dll", "Mods/B/manifest.json"]),
            (["Mods/Core/About/About.xml", "RimWorldWin64.exe"], {"Hair-1.5/About/About.xml": "", "Hair-1.5/Textures/h.png": ""},
             ["Mods/Hair-1.5/About/About.xml", "Mods/Hair-1.5/Textures/h.png"]),
            (["Modules/Native/SubModule.xml", "bin/x"], {"Diplomacy/SubModule.xml": "", "Diplomacy/bin/d.dll": ""},
             ["Modules/Diplomacy/SubModule.xml", "Modules/Diplomacy/bin/d.dll"]),
            (["content/content0/x", "bin/x64/witcher3.exe"], {"modHD/content/textures.cache": ""}, ["mods/modHD/content/textures.cache"]),
            (["FC27.exe", "Data/Win32/x", "Data/x.txt"], {"TCO v4/TCO.fifamod": "", "TCO v4/readme.txt": "", "TCO v4/le/career.lua": ""},
             ["Loadout FC mods/TCO.fifamod", "Loadout FC mods/career.lua"]),
            (["readme.txt", "game.exe"], {"readme.txt": "", "sweetfx/a.fx": ""}, ["readme.txt", "sweetfx/a.fx"]),  # no rule: as before
        ]
        for i, (game_files, files, expect) in enumerate(cases):
            game, src, dest = self.tmp / f"g{i}", self.tmp / f"s{i}", self.tmp / f"d{i}"
            for rel in game_files:
                (game / rel).parent.mkdir(parents=True, exist_ok=True)
                (game / rel).write_text("")
            for rel, text in files.items():
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text)
            mm.arrange(src, dest, game, "Cool")
            self.assertEqual(sorted(mm.files_of(dest)), sorted(str(Path(e)) for e in expect), (game_files, files))

    def test_mods_from_before_a_layout_rule_are_moved_once(self):
        (self.game / "Pal" / "Content" / "Paks").mkdir(parents=True)
        mm.api_add_file(self.gid, str(self.mod_dir("hand", {"x.pak": ""})), unpack_archives=False)  # by hand: stays
        src = self.mod_dir("site", {"Cool_P.pak": ""})
        mm.install(self.gid, "gamebanana-1", lambda d, t: (shutil.copytree(src, d, dirs_exist_ok=True), ("Cool", []))[1],
                   [], set(), ("gamebanana", "1"))
        m = mm.state["games"][self.gid]["mods"]["gamebanana-1"]
        self.assertTrue((self.game / "Cool_P.pak").exists())  # the old rule's spot (fetch here skips arrange)
        del m["layout"]
        mm.RELAID.discard(self.gid)
        mm.api_state()
        self.assertTrue((self.game / "Pal/Content/Paks/~mods/Cool_P.pak").exists())
        self.assertFalse((self.game / "Cool_P.pak").exists())
        self.assertTrue(m["enabled"])
        self.assertEqual(m["layout"], mm.LAYOUT)
        self.assertTrue((self.game / "x.pak").exists())

    def test_bad_fomod_path_is_refused(self):
        src = self.mod_dir("evil", {"fomod/ModuleConfig.xml": FOMOD.replace('source="core"', 'source="..\\..\\x"')})
        with self.assertRaises(mm.UserError):
            mm.arrange(src, self.tmp / "out", self.game, "evil")

    def test_deadlock_mods_go_to_addons_and_gameinfo_lists_them(self):
        citadel = self.game / "game" / "citadel"
        citadel.mkdir(parents=True)
        original = "SearchPaths\r\n\t\t{\r\n\t\t\tMod\t\t\t\tcitadel\r\n\t\t\tGame\t\t\t\tcitadel\r\n\t\t}\r\n"
        (citadel / "gameinfo.gi").write_text(original, newline="")
        addons, gi = citadel / "addons", citadel / "gameinfo.gi"

        def add(zipname, files):
            with zipfile.ZipFile(self.tmp / zipname, "w") as z:
                for rel in files:
                    z.writestr(rel, rel)
            mm.api_add_file(self.gid, str(self.tmp / zipname))

        # installed by an older Loadout, which left it in the game folder's root
        (self.tmp / "old").mkdir()
        (self.tmp / "old" / "pak01_dir.vpk").write_text("old")
        mm.api_add_file(self.gid, str(self.tmp / "old"), unpack_archives=False)
        self.assertTrue((self.game / "pak01_dir.vpk").exists())
        del mm.state["games"][self.gid]["mods"]["file-old"]["layout"]  # from a version before layouts were versioned
        mm.RELAID.discard(self.gid)
        mm.api_state()  # moves it where Deadlock looks
        self.assertEqual((addons / "pak01_dir.vpk").read_text(), "old")
        self.assertFalse((self.game / "pak01_dir.vpk").exists())
        mm.api_delete(self.gid, "file-old")

        add("hud.zip", ["Cool HUD/pak01_dir.vpk"])
        add("skin.zip", ["pak01_dir.vpk", "readme.txt"])  # same name as the first: gets the next number
        self.assertEqual(sorted(p.name for p in addons.iterdir()), ["pak01_dir.vpk", "pak02_dir.vpk"])
        self.assertEqual((addons / "pak01_dir.vpk").read_text(), "Cool HUD/pak01_dir.vpk")
        text = gi.read_bytes().decode()
        self.assertEqual(text.count("citadel/addons"), 1)
        self.assertTrue(text.startswith("SearchPaths\r\n\t\t{\r\n\t\t\tGame\t\t\t\tcitadel/addons"), text)  # first: mods win
        self.assertNotIn("\n\n", text.replace("\r\n", "\n").replace("\r", ""))

        gi.write_text(original, newline="")  # a Steam update put the original back
        real = mm.launch
        mm.launch = lambda appid: None
        try:
            mm.api_play(self.gid)
        finally:
            mm.launch = real
        self.assertIn("citadel/addons", gi.read_text())

        hud = next(k for k, m in mm.state["games"][self.gid]["mods"].items() if "hud" in k)
        mm.api_toggle(self.gid, hud)  # off: its pak01 is still its own when it comes back on
        add("map.zip", ["big_dir.vpk", "big_000.vpk"])  # a mod in parts keeps the parts together
        self.assertEqual(sorted(p.name for p in addons.iterdir()), ["pak02_dir.vpk", "pak03_000.vpk", "pak03_dir.vpk"])
        mm.api_toggle(self.gid, hud)
        self.assertTrue((addons / "pak01_dir.vpk").exists())

        mm.api_remove_game(self.gid)
        self.assertEqual(gi.read_bytes().decode(), original)
        self.assertFalse(any(addons.iterdir()))

    def test_fc_mods_are_gathered_for_fifa_mod_manager(self):
        (self.game / "FC27.exe").write_text("")
        r = mm.api_add_file(self.gid, str(self.mod_dir("tco", {"TCO.fifamod": "m"})))
        self.assertEqual((self.game / mm.FC_DIR / "TCO.fifamod").read_text(), "m")
        self.assertIn(mm.FC_NOTE, r["notes"])

    def test_github_is_not_a_source(self):
        with self.assertRaises(mm.UserError):
            mm.api_install(self.gid, "github", "someone/Tool")

    def test_nexus_download_link(self):
        mm.state["games"][self.gid]["nexus"] = "testgame"
        calls, real_api, real_download = [], mm.nx_api, mm.download

        def fake_api(path, **params):
            calls.append((path, params))
            return {"name": "Big Mod"} if path.endswith("/mods/7.json") else [{"URI": "https://cdn.example/f/Big.zip?x=1"}]

        def fake_download(url, dest):
            self.assertEqual(dest.name, "Big.zip")
            with zipfile.ZipFile(dest, "w") as z:
                z.writestr("Big.txt", "big")

        mm.nx_api, mm.download = fake_api, fake_download
        try:
            r = mm.api_nxm("nxm://testgame/mods/7/files/42?key=K&expires=99&user_id=1")
            mm.api_nxm("nxm://testgame/mods/7/files/43?key=K&expires=99")  # a newer file replaces the old one
            for bad in ["nxm://other/mods/7/files/42?key=K", "nxm://testgame/mods/7/files/42", "https://testgame/mods/7/files/42?key=K"]:
                with self.assertRaises(mm.UserError, msg=bad):
                    mm.api_nxm(bad)
        finally:
            mm.nx_api, mm.download = real_api, real_download
        self.assertEqual((r["game"], r["name"]), (self.gid, "Big Mod"))
        self.assertIn(("games/testgame/mods/7/files/42/download_link.json", {"key": "K", "expires": "99"}), calls)
        self.assertEqual((self.game / "Big.txt").read_text(), "big")
        self.assertEqual(list(mm.state["games"][self.gid]["mods"]), ["nexus-7"])

    def test_steam_library_detection(self):
        root, other = self.tmp / "Steam", self.tmp / "D" / "SteamLibrary"
        apps = [(root, "620", "Portal 2", "Portal 2"), (other, "892970", "Valheim", "Valheim"),
                (root, "228980", "Steamworks Common Redistributables", "Steamworks Shared"),  # not a game
                (other, "70", "Half-Life", "Half-Life")]  # manifest left behind, folder gone: not installed
        for lib, appid, name, folder in apps:
            (lib / "steamapps").mkdir(parents=True, exist_ok=True)
            (lib / "steamapps" / f"appmanifest_{appid}.acf").write_text(
                f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"name"\t\t"{name}"\n\t"installdir"\t\t"{folder}"\n}}\n')
            if appid != "70":
                (lib / "steamapps" / "common" / folder).mkdir(parents=True)
        (root / "steamapps" / "libraryfolders.vdf").write_text(
            f'"libraryfolders"\n{{\n\t"0"\n\t{{\n\t\t"path"\t\t"{root}"\n\t}}\n\t"1"\n\t{{\n\t\t"path"\t\t"{other}"\n\t}}\n}}\n')
        games = mm.steam_games(root)
        self.assertEqual([(g["id"], g["name"]) for g in games], [("620", "Portal 2"), ("892970", "Valheim")])
        self.assertEqual(games[1]["folder"], str(other / "steamapps" / "common" / "Valheim"))
        self.assertEqual(mm.vdf_values('"path"\t\t"D:\\\\SteamLibrary"', "path"), ["D:\\SteamLibrary"])
        with self.assertRaises(mm.UserError):
            mm.api_add_game("Not on Steam", str(self.game), "")

    def test_steam_page_parsing(self):
        page = ('<a href="https://steamcommunity.com/sharedfiles/filedetails/?id=42" class="x"><img src="https://img/a?b=1&amp;c=2" '
                'alt="Road &amp; Rail" loading="lazy"/></a>' * 2).encode()  # Steam repeats each item; keep one
        real = mm.open_url
        mm.open_url = lambda url, data=None: __import__("io").BytesIO(page)
        try:
            hits, more, total = mm.steam_search({"steam": "255710"}, "road", 1, "popular")
        finally:
            mm.open_url = real
        self.assertEqual(hits, [{"id": "42", "name": "Road & Rail", "desc": "", "icon": "https://img/a?b=1&c=2",
                                 "url": "https://steamcommunity.com/sharedfiles/filedetails/?id=42"}])
        self.assertEqual((more, total), (False, None))

    def test_game_matching_survives_trademarks_and_missing_sequels(self):
        sites = {"EA SPORTS FC": [{"_idRow": 1, "_sName": "EA Sports FC 24"}, {"_idRow": 2, "_sName": "EA Sports FC 26"}]}
        asked, real = [], (mm.get, mm.gql, mm.ts_communities)
        mm.get = lambda url, _sName: asked.append(_sName) or {"_aRecords": sites.get(_sName, [])}
        mm.gql = lambda q, f: {"games": {"nodes": [{"name": "EA Sports FC 27", "domainName": "easportsfc27"}] if f["name"][0]["value"] == "EA SPORTS FC 27" else []}}
        mm.ts_communities = lambda: [{"id": "lethal-company", "name": "Lethal Company"}]
        try:
            r = mm.api_find_game("EA SPORTS FC™ 27")
        finally:
            mm.get, mm.gql, mm.ts_communities = real
        self.assertEqual(asked[:2], ["EA SPORTS FC 27", "EA SPORTS FC"])
        self.assertEqual([x["id"] for x in r["gamebanana"]], ["2", "1"])  # the newest of the series first
        self.assertEqual(r["nexus"], [{"id": "easportsfc27", "name": "EA Sports FC 27"}])
        self.assertEqual(r["thunderstore"], [])

    def test_search_pages_mix_sites_and_load_more(self):
        g = mm.state["games"][self.gid]
        g.update(gamebanana="5", thunderstore="tc", steam="")  # steam="": no live Workshop request
        fake = lambda tag, n, more: lambda g, text, page, sort: ([{"id": f"{tag}{page}-{i}", "name": "m"} for i in range(n)], more, 99)
        real = mm.gb_search, mm.ts_search
        mm.gb_search, mm.ts_search = fake("g", 3, True), fake("t", 2, False)
        try:
            first = mm.api_search(self.gid)
            more = mm.api_search(self.gid, page=2, sources=["gamebanana"])
        finally:
            mm.gb_search, mm.ts_search = real
        self.assertEqual([r["id"] for r in first["results"]], ["g1-0", "t1-0", "g1-1", "t1-1", "g1-2"])
        self.assertEqual(first["more"], {"gamebanana": True, "thunderstore": False})
        self.assertEqual({r["source"] for r in more["results"]}, {"gamebanana"})
        with self.assertRaises(mm.UserError):
            mm.api_set_sites(self.gid, nexus="../x")
        mm.api_set_sites(self.gid, gamebanana="26647", nexus="easportsfc27")
        self.assertEqual((g["gamebanana"], g["nexus"], g["thunderstore"]), ("26647", "easportsfc27", ""))


class Server(unittest.TestCase):
    def test_token_required(self):
        srv = mm.ThreadingHTTPServer(("127.0.0.1", 0), mm.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"

        def call(path, headers=None, data=None):
            try:
                with urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=headers or {})) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, b""

        self.assertEqual(call("/")[0], 403)
        self.assertEqual(call(f"/?t={mm.TOKEN}")[0], 200)
        self.assertEqual(call("/api/state", data=b"{}")[0], 403)
        self.assertEqual(call("/api/state", {"X-Token": "wrong"}, b"{}")[0], 403)
        code, body = call("/api/state", {"X-Token": mm.TOKEN}, b"{}")
        self.assertEqual(code, 200)
        self.assertIn("games", json.loads(body))
        self.assertIs(json.loads(body)["nexus_key"], False)  # the page learns whether a key is set, never the key
        # game art: Steam's cache (new hashed layout), else a redirect to its CDN; only known names
        os.environ["ProgramFiles(x86)"] = tempfile.mkdtemp()  # steam_root() falls back here without the registry
        cache = mm.steam_root() / "appcache" / "librarycache" / "1422450" / "ab12"
        cache.mkdir(parents=True)
        (cache / "logo.png").write_bytes(b"PNG")
        self.assertEqual(call(f"/art/1422450/logo.png?t={mm.TOKEN}"), (200, b"PNG"))
        self.assertEqual(call("/art/1422450/logo.png")[0], 403)
        self.assertEqual(call(f"/art/1422450/..%2Fx?t={mm.TOKEN}")[0], 404)
        self.assertEqual(call(f"/art/1422450/secret.txt?t={mm.TOKEN}")[0], 404)
        no_redirect = type("NoRedirect", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *a: None})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.build_opener(no_redirect).open(f"{base}/art/620/header.jpg?t={mm.TOKEN}")
        self.assertEqual((e.exception.code, e.exception.headers["Location"]), (302, "https://cdn.cloudflare.steamstatic.com/steam/apps/620/header.jpg"))
        srv.shutdown()

    def test_second_start_finds_the_running_copy(self):
        mm.HOME.mkdir(parents=True, exist_ok=True)
        (mm.HOME / "instance.json").write_text('{"port": 9, "token": "x"}')  # left over from a crash
        self.assertIsNone(mm.running_instance())
        srv = mm.ThreadingHTTPServer(("127.0.0.1", 0), mm.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        (mm.HOME / "instance.json").write_text(json.dumps({"port": srv.server_port, "token": mm.TOKEN}))
        self.assertEqual(mm.running_instance(), f"http://127.0.0.1:{srv.server_port}/?t={mm.TOKEN}")
        srv.shutdown()


@unittest.skipUnless(os.environ.get("MODMANAGER_LIVE"), "set MODMANAGER_LIVE=1 to test against the real mod sites")
class Live(Base):
    def test_thunderstore(self):
        mm.state["games"][self.gid]["thunderstore"] = "lethal-company"
        hit = next(r for r in mm.api_search(self.gid, "MoreCompany")["results"] if r["id"] == "notnotnotswipez/MoreCompany")
        self.assertEqual(mm.api_install(self.gid, "thunderstore", hit["id"])["notes"], [])
        self.assertTrue((self.game / "BepInEx/plugins/MoreCompany.dll").exists())
        self.assertTrue((self.game / "winhttp.dll").exists())  # BepInEx itself, pulled in as a dependency

    def test_gamebanana(self):
        found = mm.api_find_game("Friday Night Funkin")
        mm.state["games"][self.gid]["gamebanana"] = found["gamebanana"][0]["id"]
        self.assertTrue(mm.api_search(self.gid, "skin")["results"])
        # downloads come from numbered mirrors (filecacheNN.gamebanana.com), so this stops at the file record
        f = mm.get(f"{mm.GB}/Mod/349736", _csvProperties="_sName,_aFiles")["_aFiles"][0]
        self.assertTrue(f["_sDownloadUrl"].startswith("https://") and f["_sFile"].endswith(".zip"))

    def test_search_only_sources(self):
        g = mm.state["games"][self.gid]
        g.update(name="Skyrim", nexus="skyrimspecialedition", steam="255710")
        r = mm.api_search(self.gid, "dragon")
        self.assertEqual(r["notes"], [])
        got = {x["source"] for x in r["results"]}
        self.assertEqual(got, {"nexus", "steam"}, got)
        nx = next(x for x in r["results"] if x["source"] == "nexus")
        self.assertTrue(nx["url"].startswith("https://www.nexusmods.com/skyrimspecialedition/mods/"))
        with self.assertRaises(mm.UserError):
            mm.api_add_game("x", str(self.game), "1", nexus="../evil")


if __name__ == "__main__":
    unittest.main()
