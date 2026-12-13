# Loadout

A mod manager for the Steam games on your Windows PC.

- Your Steam games as a library with their cover art. Pick one and Loadout finds it on the mod sites.
- Play with mods or without: a clean run takes every mod out, and the next Play with mods puts them back.
- One search across GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub that keeps loading as you scroll, sorted by popular, newest or recently updated, with an install button on every result:
  - GameBanana, Thunderstore and GitHub install with one click. Dependencies come along, and BepInEx is set up for Thunderstore games.
  - Nexus Mods: connect your account in Settings with your personal API key. Premium members install straight from search; free accounts click Mod Manager Download on the mod's page and Loadout installs it, like Vortex does.
  - Steam Workshop: Subscribe opens the mod in Steam, which downloads it and keeps it updated.
- Files go where the game expects them: Bethesda games get their Data folder, FOMOD installers are run with their default options, BepInEx plugins land in BepInEx.
- Mods from anywhere else (ModDB, CurseForge, ...) are added from the file you downloaded.
- Every game file a mod overwrites is backed up. Turn a mod off and the originals come back.
- Each game's menu changes which mod-site pages it's matched to, opens its folder, or removes it from Loadout with its original files put back.

Loadout is a Windows app with its own window. Close the window to quit. It draws its window with Microsoft Edge WebView2, which comes with Windows 11 and updated Windows 10; if it's missing, Loadout offers the download.

## Run it

Download `Loadout.exe` from the [latest release](https://github.com/K-I-X/loadout/releases/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: choose **More info**, then **Run anyway**.

## Build and test

`build/` holds the launcher and packing script that turn `modmanager.py` into `Loadout.exe`, and `test_modmanager.py` holds the tests.

Your games, mods and backups live in `%APPDATA%\ModManager`.
