# Loadout

A mod manager for the Steam games on your Windows PC.

- Your Steam games as a library with their cover art. Pick one and Loadout finds it on the mod sites.
- Play with mods or without: a clean run takes every mod out, and the next Play with mods puts them back.
- One search across GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub.
- One-click install from GameBanana and Thunderstore, dependencies included. BepInEx is set up for you for Thunderstore games.
- Mods from anywhere else (Nexus, ModDB, CurseForge, ...) are added from the file you downloaded.
- Every game file a mod overwrites is backed up. Turn a mod off and the originals come back.

Loadout opens in its own window. Close the window to quit. It uses Microsoft Edge's app mode, which comes with Windows 10 and 11.

## Run it

Download `Loadout.exe` from the [latest release](https://github.com/K-I-X/loadout/releases/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: choose **More info**, then **Run anyway**.

## Build and test

`build/` holds the launcher and packing script that turn `modmanager.py` into `Loadout.exe`, and `test_modmanager.py` holds the tests.

Your games, mods and backups live in `%APPDATA%\ModManager`.
