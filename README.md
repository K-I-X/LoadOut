# Loadout

A mod manager for the Steam games on your Windows PC.

- Your Steam games as a library with their own art, taken from Steam. Hover a game to bring it up front, sort by recent, name or mod count, and pick one: Loadout finds it on the mod sites.
- Play with mods or without: a clean run takes every mod out, and the next Play with mods puts them back.
- One search across GameBanana, Thunderstore, Nexus Mods and Steam Workshop that keeps loading as you scroll, sorted by popular, newest or recently updated, with an install button on every result:
  - GameBanana and Thunderstore install with one click, with live progress. Dependencies come along, and BepInEx is set up for Thunderstore games.
  - Nexus Mods: connect your account in Settings with your personal API key. Premium members install straight from search; free accounts click Mod Manager Download on the mod's page and Loadout installs it, like Vortex does.
  - Steam Workshop: Subscribe opens the mod in Steam, which downloads it and keeps it updated.
- Files go where the game loads them, worked out from the game's own folder:
  - Unreal Engine games: `.pak` mods in `Content\Paks\~mods`, UE4SS script mods in its Mods folder, turned on
  - Deadlock: `game\citadel\addons` with free `pakNN` numbers, and `gameinfo.gi` kept pointing at it (Steam updates undo it)
  - Source games (Team Fortress 2, Left 4 Dead 2, Garry's Mod, ...): `addons` or `custom`
  - Cyberpunk 2077: `archive\pc\mod` and `r6\scripts`
  - Bethesda games: the Data folder; FOMOD installers run with their default options
  - BepInEx and MelonLoader games: their plugins and Mods folders
  - EA Sports FC / FIFA: `.fifamod`, `.fbmod` and Live Editor scripts are gathered in the game's `Loadout FC mods` folder to add in FIFA Mod Manager, which is what runs them
  - Games with a Mods or Modules folder (Stardew Valley, RimWorld, Mount & Blade II, ...) and The Witcher 3: one folder per mod
  - Mods installed by an older Loadout are moved to the right place once, on the next start
- Mods from anywhere else (ModDB, CurseForge, ...) are added from the file you downloaded.
- Every mod has its own page with pictures, downloads, version, files and description.
- Loadout checks your mods for updates; one click updates one or all of them.
- Every game file a mod overwrites is backed up. Turn a mod off and the originals come back.
- Each game's menu changes which mod-site pages it's matched to, opens its folder, or removes it from Loadout with its original files put back.

Loadout is a Windows app with its own window, which opens where you left it. Close the window to quit. It draws its window with Microsoft Edge WebView2, which comes with Windows 11 and updated Windows 10; if it's missing, Loadout offers the download.

## Run it

Download `LoadoutSetup.exe` from the [latest release](https://github.com/K-I-X/loadout/releases/latest) and run it. It installs Loadout for you only (no administrator rights), adds it to the Start menu, and lists it in Settings > Apps for uninstalling. Uninstalling keeps your mods and library.

Or download `Loadout.exe` from the same release to run it without installing.

Windows SmartScreen may warn because the files aren't signed: choose **More info**, then **Run anyway**.

## Build and test

`build/` holds the launcher and packing script that turn `modmanager.py` into `Loadout.exe`, and the installer script (`installer.nsi`, built with NSIS) for `LoadoutSetup.exe`. `test_modmanager.py` holds the tests.

Your games, mods and backups live in `%APPDATA%\ModManager`.
