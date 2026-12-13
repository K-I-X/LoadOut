# Loadout

A mod manager for the Steam games on your Windows PC.

- Shows your installed Steam games. Pick one and Loadout finds it on the mod sites.
- One search across GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub.
- One-click install from GameBanana and Thunderstore, dependencies included. BepInEx is set up for you for Thunderstore games.
- Mods from anywhere else (Nexus, ModDB, CurseForge, ...) are added from the file you downloaded.
- Every game file a mod overwrites is backed up. Turn a mod off and the originals come back.

Loadout runs locally and opens in your browser. Close its console window to quit.

## Run it

Download `Loadout.exe` from the [latest release](https://github.com/K-I-X/loadout/releases/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: choose **More info**, then **Run anyway**.

## Build and test

`build/` holds the launcher and packing script that turn `modmanager.py` into `Loadout.exe`, and `test_modmanager.py` holds the tests.

Your games, mods and backups live in `%APPDATA%\ModManager`.
