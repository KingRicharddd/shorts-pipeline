# Building Shorts Pipeline on a Mac (for Claude)

The installer in this folder and on GitHub is Windows only. On a Mac there is nothing to download and double-click: you build the app from the source in `app/`, on this Mac, for this person.

**Read this first, and tell the person in plain words:** the app was written and tested on Windows. Nobody has built it on a Mac yet. The engine (Python) was written to run on either system. The app shell and the build scripts were not, and this guide lists every place that needs a Mac version. Treat it as a map, not a proven recipe: check each step, and when something here turns out wrong, trust what you see on the Mac over this page. Expect one to two hours of your work before the first Short.

A Mac copy is a **custom copy** (see `MAKE IT YOURS.md`, level 3). That is correct and expected: the update button will say "Version X is out · ask your Claude", and you bring new versions in with "Bringing in a new version (custom copies)" in that guide, then rebuild.

The rules in `CLAUDE.md` apply here unchanged, above all: never see, print or store a key.

In every guide, read Windows paths as Mac paths: `app\engine` is `app/engine`, and `%APPDATA%\Shorts Pipeline\` is `~/Library/Application Support/Shorts Pipeline/`.

---

## Step 1. Check the Mac

```bash
sw_vers -productVersion; uname -m
```

**Check:** macOS 12 or newer. `arm64` is an Apple Silicon Mac, `x86_64` an Intel one. Remember which: step 4 needs it.

---

## Step 2. Install the helper programs

Homebrew installs the rest. Check for it:

```bash
brew --version
```

If it is missing, ask the person to open `https://brew.sh`, copy the one install command shown there into Terminal themselves, and follow its prompts (it asks for their Mac password; you never see it). Then, in a new terminal:

```bash
brew install git ffmpeg yt-dlp node python@3.11
```

**Check** (new terminal):

```bash
ffmpeg -version | head -1; ffprobe -version | head -1; yt-dlp --version; git --version; node --version; python3.11 --version
```

Six version lines. Note where Homebrew lives, you need it in step 4:

```bash
brew --prefix
```

(`/opt/homebrew` on Apple Silicon, `/usr/local` on Intel.)

### Make this folder a git copy

Do "Make this folder a git copy (once)" from `SETUP.md`, step 2. The git commands there work as written in the Mac terminal.

---

## Step 3. Start the custom copy

Do "Before the first change (once)" in `MAKE IT YOURS.md`, level 3: it puts the work on a branch called `mine` and starts `MY CHANGES.md`. Write "Mac build" as the first entry, and add each change from step 4 to it as you make it. Leave the version number alone.

Then install the build tools:

```bash
cd app && npm ci
```

---

## Step 4. The Mac changes

Every change below must leave Windows behaviour as it is: add a Mac branch (`process.platform === 'darwin'` in TypeScript, `sys.platform == "darwin"` in Python), never replace the Windows one. That keeps merges of new versions clean. Find each place by the name given, not by line number.

Do them in this order. The first group gets the engine answering, which you can check before any app window exists.

### A. Keys (engine)

On Windows the keys are user environment variables. On a Mac, an app opened from the Dock or Finder does not see variables set in the terminal, so keys go in the **macOS Keychain** instead.

- `app/engine/openrouter.py`, function `key()`, and `app/engine/voice.py`, function `eleven_key()`: each reads the environment, then the Windows registry. Add a Mac branch after the environment read that asks the Keychain:
  `security find-generic-password -s <NAME> -w`, with `<NAME>` being `OPENROUTER_API_KEY` or `ELEVENLABS_API_KEY`. Run it with a plain argument list and a short timeout, take stdout stripped, and treat a non-zero exit as "no key". Never log the output.
- The messages that say "in Windows" or "Windows user settings" (in those two files and in `app/engine/check.py`): on a Mac they should say "in the macOS Keychain (see MAC.md)".

The person stores each key themselves, in their own Terminal window, not through you. Give them this one line at a time (first OpenRouter, later ElevenLabs if they choose it):

```bash
security add-generic-password -U -a "$USER" -s OPENROUTER_API_KEY -w
```

With `-w` last and no value after it, the command asks for the key with a hidden prompt, so it never appears on screen or in shell history. Confirm that against `security help add-generic-password` on this Mac before you rely on it. If it does not prompt, have them add the item in the **Keychain Access** app instead (new password item, name and account as above). The first time the app reads a key, macOS may ask the person to allow it: they click **Always Allow**.

To test that a key is set without seeing it:

```bash
security find-generic-password -s OPENROUTER_API_KEY >/dev/null 2>&1 && echo yes || echo no
```

### B. The Higgsfield tool (engine, only if they choose Higgsfield)

`app/engine/voice.py`, function `find_program()`, looks for the tool's real program beside the `higgsfield` command, which is how npm lays it out on Windows. On a Mac the command is a link in `<prefix>/bin` and the package is in `<prefix>/lib/node_modules`. Add a Mac branch that also looks in `<npm prefix>/lib/node_modules/@higgsfield/cli/vendor/` (resolve the link with `Path(shim).resolve()` and walk up, or ask `npm prefix -g`). Check what the folder really holds on this Mac before writing the path.

### Check A and B

```bash
cd app && python3.11 -m engine.check
```

Every line is `[OK]` or has a cure, and the OpenRouter line is `[OK]` once the person has stored that key (do `SETUP.md`, step 4, items 1 to 3 for the account, then the Keychain line above in place of item 4).

Then run the engine's own tests:

```bash
python3.11 -m unittest discover -s engine/tests -t .
```

It takes about ten minutes. Some tests were written around Windows paths and Windows-only parts and may fail on a Mac for that reason alone. Read each failure: one that is about `.exe` names, drive letters or the Windows blur helper is not a problem with your changes. One in the code you touched is.

### C. The app shell

All in `app/src/main/`.

1. **`engine.ts`, `killTree()`** stops the engine with the Windows program `taskkill`. Mac branch: `process.kill(pid, 'SIGKILL')` inside a try/catch, then resolve.
2. **`engine.ts`, where the engine is started (`spawn` with `env`)**: an app opened from the Dock gets a bare `PATH` that does not include Homebrew, so the engine would not find ffmpeg or yt-dlp. On Mac, put `/opt/homebrew/bin` and `/usr/local/bin` at the front of `PATH` in that `env`.
3. **`index.ts`, `engineLaunch()`**: the bundled Python is `python/python.exe`. Mac branch: `python/bin/python3` (see D).
4. **`index.ts`, `resolveWorkingPython()`**: it asks the Windows `py` launcher for Python 3.11. Mac branch: use `python3.11` from the Homebrew prefix when the override `SHORTS_PIPELINE_PYTHON` is not set.
5. **`index.ts`, `attachBlur()`**: it starts a Windows-only helper (`engine/winblur.py`) for the frosted-glass look. On Mac return at once. Also make the window opaque on Mac: in `createWindow()`, treat `glass` as off. Electron's own `vibrancy` option can bring a glass look back later; it is not needed to make Shorts.
6. **`index.ts`, `createTray()`**: a 32-pixel icon is right for the Windows tray and too big for the Mac menu bar. Mac branch: resize to 18. The menu bar icon is how the person reopens and quits the app, so check it shows.
7. **`install.ts`, `isInstalled()`**: it looks for the Windows uninstaller. Mac branch: packaged, and the app's path starts with `/Applications/` or the person's `~/Applications/`. This matters: a copy that is not "installed" calls itself a dev build and keeps its data in a different folder.
8. **`update.ts`**: no change. It only accepts a Windows installer, and a custom copy never downloads one.

The window has no system title bar on purpose (`frame: false`) and draws its own buttons. Leave that; just check the buttons work on the Mac.

Check that it still compiles:

```bash
npm run typecheck
```

### D. The build

1. **A Python to ship inside the app.** `scripts/build-runtime.ps1` fetches a Windows-only Python. Write `scripts/build-runtime-mac.sh` that does the same job for the Mac: download a relocatable CPython 3.11 for this Mac's chip (the "install_only" builds from the python-build-standalone project on GitHub are made for this), verify the download against the SHA-256 that project publishes for that exact file, and unpack it to `build/runtime/python` so that `build/runtime/python/bin/python3` exists. Look up the current file name and checksum yourself; do not use one from memory. End the script with the same proof the Windows one has: from a folder holding `python/` and a tiny `engine/` package, `./python/bin/python3 -m engine` must print its line. The engine uses only the standard library, so nothing is pip-installed.
2. **`electron-builder.yml`**: add a `mac:` section with `target: dir` (an `.app` folder is all that is needed; no disk image, no notarising) and `category: public.app-category.video`. The `extraResources` list stays as it is. The icon in `build/icon.png` is 256 pixels and the Mac wants 512 or more: either leave the icon out of the `mac:` section (the app gets the plain Electron icon) or make a larger one by raising the size in `scripts/make-icons.mjs`.
3. **`package.json`**: add scripts beside the Windows ones, for example `"runtime:mac": "bash scripts/build-runtime-mac.sh"` and `"dist:mac": "npm run build && npm run runtime:mac && node scripts/build-info.mjs && electron-builder --mac"`. Do not run `scripts/stash-release.mjs` on the Mac: it expects the Windows installer.
4. **Signing.** The app is not signed with an Apple developer account. An app built on the same Mac it runs on is not blocked by Gatekeeper, because it was never downloaded. On Apple Silicon the app still needs an ad-hoc signature to start; electron-builder normally applies one by itself. If the built app refuses to open or is "damaged", sign it yourself: `codesign --force --deep --sign - "dist/mac-arm64/Shorts Pipeline.app"` and try again.

Build it:

```bash
npm run dist:mac
```

**Check:** `dist/mac-arm64/Shorts Pipeline.app` (or `dist/mac/` on Intel) exists, and its engine answers on the Python that ships inside it:

```bash
cd "dist/mac-arm64/Shorts Pipeline.app/Contents/Resources" && ./python/bin/python3 -m engine.check
```

Also confirm the build knows it is a custom copy: `build-info.json` in that Resources folder says `"custom": true`.

---

## Step 5. Install and open it

Ask the person to drag `Shorts Pipeline.app` from the `dist` folder into **Applications**, then open it from there. If macOS refuses to open it, they right-click the app, choose **Open**, then **Open** again.

**Check:** the window opens and the title does not say "(dev build)". If it shows nothing or closes, read the logs in `~/Library/Application Support/Shorts Pipeline/logs/` before changing anything.

---

## Step 6. Accounts, voice, settings, first Short

From here `SETUP.md` applies, with these swaps:

| `SETUP.md` | On the Mac |
|---|---|
| Step 4, item 4 and step 5A, item 6 (the Windows box for keys) | The Keychain line from step 4A above, typed by the person in their own Terminal |
| Step 5B, install Node.js | Already done in step 2. `npm install -g @higgsfield/cli` and `higgsfield auth login` are the same |
| Step 6, the full check | The check at the end of step 4D, or with the app in Applications: `cd "/Applications/Shorts Pipeline.app/Contents/Resources" && ./python/bin/python3 -m engine.check` |
| Step 7, the finished folder | `mkdir -p ~/Movies/"Shorts Pipeline"` |
| Step 7, "right-click its icon near the clock, Quit" | The app's icon in the menu bar at the top right, then Quit |
| "After setup", the Install update button | On this copy it says a new version is out and to ask Claude. See "Updates" below |

Suggest the ElevenLabs voice on a Mac unless they want Higgsfield for other things: it needs no extra tool.

Leave these Settings boxes empty on a Mac: **Local voice program** and **Word check program**. They are for a Windows PC with an NVIDIA graphics card.

Renders use the processor instead of an NVIDIA card, so the Assemble stage is slower than on a gaming PC. That is expected.

---

## Updates

When the app says a new version is out, follow "Bringing in a new version (custom copies)" in `MAKE IT YOURS.md`, then build with `npm run dist:mac`, quit the app, and replace the copy in Applications with the new one. Their Shorts, settings and keys are not in the app bundle and are kept.

A new version can add a new Windows-only spot. After each merge, search the changed files for `win32`, `os.name`, `.exe`, `taskkill`, `winreg` and `powershell`, and give anything new a Mac branch.

---

## When something does not work

- **A stage fails with "ffmpeg not found" or "yt-dlp not found" in the app, but the terminal check passes:** the `PATH` change in step 4C, item 2 is missing or has the wrong Homebrew folder.
- **"No OpenRouter key found" in the app:** the Keychain item's name is not exactly `OPENROUTER_API_KEY`, or the person clicked Deny when macOS asked. Open Keychain Access, find the item, and check its name and Access Control.
- **The app opens as "(dev build)" with none of their Shorts:** it was opened from the `dist` folder instead of Applications, or `isInstalled()` (step 4C, item 7) does not match where it sits.
- **The engine keeps running after Quit:** `killTree()` (step 4C, item 1). Stop it by hand with Activity Monitor (search "python").
- Everything else: `TROUBLESHOOTING.md`, reading its Windows paths as Mac paths.

Write down anything in this guide that turned out wrong, and the fix that worked, in `MY CHANGES.md`. The person can pass that back to whoever gave them the app, so the next Mac setup is shorter.
