# Loadout

A mod manager for the Steam games on your Windows PC.

- Shows your installed Steam games. Pick one and Loadout finds it on the mod sites.
- One search across GameBanana, Thunderstore, Nexus Mods, Steam Workshop and GitHub.
- One-click install from GameBanana and Thunderstore, dependencies included. BepInEx is set up for you for Thunderstore games.
- Mods from anywhere else (Nexus, ModDB, CurseForge, ...) are added from the file you downloaded.
- Every game file a mod overwrites is backed up. Turn a mod off and the originals come back.

Loadout runs locally and opens in your browser. Close its console window to quit.

## Run it

Download `Loadout.exe` from the releases and double-click it. Windows SmartScreen may warn because the exe isn't signed: choose **More info**, then **Run anyway**.

Or, with Python 3.12+ installed:

```
py modmanager.py
```

## Build Loadout.exe

The exe is a small launcher with the official Windows Python and `modmanager.py` appended. It unpacks itself to `%LOCALAPPDATA%\ModManager` on first start. You can build it on Linux:

```
x86_64-w64-mingw32-gcc -O2 -municode -o build/launcher.exe build/launcher.c -luser32 -s
# Windows Python from nuget, same minor version as the python3 running pack.py (3.13 here)
curl -L -o python.nupkg https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg
unzip -q python.nupkg -d python-win
python3 build/pack.py python-win/tools build/launcher.exe dist/Loadout.exe
python3 build/pack.py --check dist/Loadout.exe
```

## Tests

```
python3 -m unittest test_modmanager
MODMANAGER_LIVE=1 python3 -m unittest test_modmanager   # also hits the real mod sites
```

Your games, mods and backups live in `%APPDATA%\ModManager`.
