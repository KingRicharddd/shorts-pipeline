# Shorts Pipeline on a Mac (for Claude)

The installer in this folder and on GitHub is Windows only. On a Mac you do not port or package that app. You run the same engine and the same interface straight from the source in `app/`, and you build one small thing: a **launcher**, published as a Claude artifact in this person's own account and installed as a Mac app. The launcher starts and stops the engine and opens the interface in their browser.

**Read this first, and tell the person in plain words:** the app was written and tested on Windows, and nobody has set it up on a Mac yet. What is known to work, on Windows: the engine started from the source, and the built interface opened in a plain browser against it with the access token on. The Mac parts (Keychain, Homebrew paths, the launcher) are untested. Check each step, and when something here turns out wrong, trust what you see on the Mac over this page.

**Do not change anything inside `app/`.** Nothing on this route needs it. An untouched copy stays a standard copy, so a new version is one `git pull` (see "Updates"). Everything you create goes in `~/Library/Application Support/Shorts Pipeline/`.

The rules in `CLAUDE.md` apply unchanged, above all: never see, print or store a key.

In every guide, read Windows paths as Mac paths: `app\engine` is `app/engine`, and `%APPDATA%\Shorts Pipeline\` is `~/Library/Application Support/Shorts Pipeline/`.

---

## How it fits together

| Piece | What it is | Where |
|---|---|---|
| Engine | `python3.11 -m engine`, standard library only, answers on `127.0.0.1` | `app/engine/`, run from `app/` |
| Interface | The built web page, served to the browser from this Mac | `app/out/renderer/`, made by `npm run build` |
| Run script | Sets `PATH`, reads the keys from the Keychain, starts the engine or the check | `~/Library/Application Support/Shorts Pipeline/launcher/run.sh` |
| Launcher | A Claude artifact installed as an app: Start, Stop, Open, Check | Published in the person's own Claude account |
| Their work | Jobs, audio, video, settings | `~/Library/Application Support/Shorts Pipeline/engine/` |

An artifact page cannot call the engine's address itself, which is why the interface lives in the browser and the launcher only starts things.

---

## Step 1. Check the Mac

```bash
sw_vers -productVersion; uname -m
```

**Check:** macOS 12 or newer. `arm64` is Apple Silicon, `x86_64` is Intel.

---

## Step 2. Install the helper programs

```bash
brew --version
```

If Homebrew is missing, ask the person to open `https://brew.sh`, copy the one install command shown there into Terminal themselves, and follow its prompts (it asks for their Mac password; you never see it). Then, in a new terminal:

```bash
brew install git ffmpeg yt-dlp node python@3.11
```

**Check** (new terminal):

```bash
ffmpeg -version | head -1; ffprobe -version | head -1; yt-dlp --version; git --version; node --version; python3.11 --version; brew --prefix
```

Six version lines and the Homebrew folder (`/opt/homebrew` on Apple Silicon, `/usr/local` on Intel). You need that folder in step 5.

Then do "Make this folder a git copy (once)" from `SETUP.md`, step 2. The git commands there work as written in the Mac terminal.

---

## Step 3. Build the interface

```bash
cd app && npm ci && npm run build
```

**Check:** `app/out/renderer/index.html` exists. The `out` and `node_modules` folders are ignored by git, so the folder still counts as unchanged.

---

## Step 4. Keys go in the Keychain

On Windows the keys are user environment variables. On a Mac they go in the **macOS Keychain**, and the run script hands them to the engine when it starts. They never pass through you or through the launcher page.

Do the accounts from `SETUP.md` first: step 4, items 1 to 3 (OpenRouter), and step 5 (the voice choice; for ElevenLabs, 5A items 1 to 5). Suggest ElevenLabs on a Mac unless they want Higgsfield for other things: it needs no extra tool.

Where `SETUP.md` opens the Windows box for a key, the person instead types this in their own Terminal window (not through you), once per key:

```bash
security add-generic-password -U -a "$USER" -s OPENROUTER_API_KEY -w
```

```bash
security add-generic-password -U -a "$USER" -s ELEVENLABS_API_KEY -w
```

With `-w` last and no value after it, the command asks for the key with a hidden prompt, so it never appears on screen or in shell history. Confirm that against `security help add-generic-password` on this Mac before you rely on it. If it does not prompt, have them add the item in the **Keychain Access** app instead (new password item; the name and the account as above).

**Check**, which prints only yes or no:

```bash
security find-generic-password -s OPENROUTER_API_KEY >/dev/null 2>&1 && echo yes || echo no
```

---

## Step 5. The run script

Write `~/Library/Application Support/Shorts Pipeline/launcher/run.sh` and make it executable. What it must do:

1. Put the Homebrew `bin` folder from step 2 at the front of `PATH`. An app opened from the Dock gets a bare `PATH`, and without this the engine cannot find ffmpeg or yt-dlp.
2. Export each key from the Keychain, sending errors nowhere: `export OPENROUTER_API_KEY="$(security find-generic-password -s OPENROUTER_API_KEY -w 2>/dev/null)"`, and the same for `ELEVENLABS_API_KEY`. A missing key becomes an empty value, which the engine reports in plain words.
3. If they chose Higgsfield: `export SHORTS_PIPELINE_HIGGSFIELD=` the full path of the tool's real program. After `npm install -g @higgsfield/cli`, look inside `"$(npm prefix -g)/lib/node_modules/@higgsfield/cli/vendor/"` and use the file you find there. Do not guess its name.
4. `cd` to the `app` folder of this copy (write its full path into the script).
5. Then one of two things, by its first argument:
   - `check`: `exec python3.11 -m engine.check`
   - anything else: `exec python3.11 -m engine --port 8781 --data "$HOME/Library/Application Support/Shorts Pipeline/engine"`

Never `echo` a key, never turn on `set -x`, and write no key into the file. The engine takes its access token from the environment variable `SHORTS_PIPELINE_TOKEN`, which the launcher sets (step 6); the script just passes the environment through.

**Check:**

```bash
"$HOME/Library/Application Support/Shorts Pipeline/launcher/run.sh" check
```

The last line says `READY`. Each line that is not `[OK]` carries its own cure; where a cure says "in Windows" or "Windows user settings", read "in the Keychain, step 4 of MAC.md". `[NOT SET UP]` on the voice service they did not choose is fine. The first time, macOS may ask the person to let `security` read the key: they click **Always Allow**.

Then prove the whole chain by hand before building the launcher. In one terminal:

```bash
SHORTS_PIPELINE_TOKEN=handtest "$HOME/Library/Application Support/Shorts Pipeline/launcher/run.sh"
```

It prints `READY 8781`. In a second terminal:

```bash
cd app/out/renderer && python3.11 -m http.server 5197 --bind 127.0.0.1
```

Ask the person to open `http://127.0.0.1:5197/?engine=http://127.0.0.1:8781&token=handtest` in their browser. The Shorts Pipeline board appears. Stop both with Control-C. If this works, everything after it is convenience.

---

## Step 6. The launcher artifact

Build a small artifact page and publish it **privately, in this person's own Claude account**. It must be theirs: full access to the Mac is only allowed on an artifact from the person's own account, so a launcher published by anyone else would be refused.

Before writing it, read your own artifact tool's guidance (its page rules and the `desktop` capability with its type definitions). Follow that over anything here: this section says what the launcher must do, not how the API is spelled.

**What it declares:** the `desktop` capability, with the permissions `full-access` (to start programs) and `menu-bar`.

**What it does:**

- **Start:** make a fresh random token (32 hex characters from `crypto.getRandomValues`), then start two processes: the run script with `SHORTS_PIPELINE_TOKEN` set to that token in its environment, and the static server (`python3.11 -m http.server 5197 --bind 127.0.0.1` with the `app/out/renderer` folder as its working folder). Watch the run script's output for the line `READY <port>`: that is "running". Make the first start come from the person's click, since the first call asks them to allow full access.
- **Open:** open `http://127.0.0.1:5197/?engine=http://127.0.0.1:8781&token=<token>` in their browser, by running the Mac command `open` with that address. Do it automatically once after `READY`, and from a button afterwards.
- **Stop:** end both processes. Show "stopped" only once they have exited.
- **Check:** run the script with `check` and show its lines.
- **Status:** one line that says Stopped, Starting, Running or Failed in words, plus the last twenty lines of engine output, so a failure can be read. Do not signal state by colour alone. The engine writes its log to its error output and keeps no log file of its own (on Windows the app window does that), so also append what the launcher receives to `~/Library/Application Support/Shorts Pipeline/logs/engine.log`. The engine already hides the token in its log lines.
- **Open folders:** buttons that show the finished folder and the logs folder in Finder.
- **Update:** a button that runs `git fetch` in this folder and says whether a newer version is out. It only reports; you do the update (see "Updates").
- A menu bar item with Open and Stop, and an icon of its own.

**What it must never do:** read a key, show the token on screen, keep the token anywhere (a new one every start), or delete anything.

Things to know while building it:

- Paths with spaces (`Application Support`) need care in every command.
- Processes end when the launcher's window closes or the page reloads. Tell the person: closing the launcher stops the engine, and a Short in the middle of a stage waits until they start it again.
- If port 8781 or 5197 is taken, say so in words; do not pick another silently, because the address the browser opens must match.
- Outside the installed app the page has no access to the Mac. There it should show one button that installs it, or a line saying it only works as an installed app.

Then ask the person to install it: the artifact's menu in the Claude desktop app, **Install as app**. On first Start, macOS and Claude ask them to allow it. They read the warning and click Allow.

**Check:** they press Start in the launcher, the browser opens on the Shorts Pipeline board, and Stop ends it (the browser page then says the engine is not answering).

**If artifacts or "Install as app" are not available to this person:** skip the launcher. Write two files they can double-click, `Start Shorts Pipeline.command` and `Stop Shorts Pipeline.command`, in the launcher folder, doing the same start, open and stop. It is less pretty and works the same.

---

## Step 7. First settings and first Short

Follow `SETUP.md`, steps 7 and 8, in the browser page, with these differences:

| `SETUP.md` | On the Mac |
|---|---|
| "Open Shorts Pipeline from the Start menu" | Open the launcher, press Start |
| Step 7, the finished folder | `mkdir -p ~/Movies/"Shorts Pipeline"`, then type that folder's full path into the box. The **Browse** and **Show in folder** buttons only work in the Windows app; on the Mac, paths are typed and the launcher opens folders |
| "close the app fully (right-click its icon near the clock, Quit)" | Stop, then Start, in the launcher |
| "After setup", the **Install update** button | Not shown in the browser. The launcher's Update button reports a new version |

The header says "dev build" and the version shows as "browser". That is how the interface labels itself in a browser, not a fault.

Leave these Settings boxes empty on a Mac: **Local voice program** and **Word check program**. They are for a Windows PC with an NVIDIA graphics card. Renders use the processor instead of that card, so the Assemble stage is slower than on a gaming PC.

---

## Updates

When the launcher says a newer version is out, with the engine stopped:

```bash
git status --short --branch
```

On `main` with nothing changed:

```bash
git pull --ff-only && cd app && npm ci && npm run build
```

Then Start again. Their Shorts, settings and keys are outside this folder and are kept. Read `MAC.md` again after a pull, in case it changed.

If the person later wants the code changed for them (`MAKE IT YOURS.md`, level 3), that works the same as on Windows up to the rebuild: on a Mac the rebuild is `npm run build` and a restart from the launcher, never the Windows installer build.

---

## When something does not work

- **A stage fails with "ffmpeg not found" or "yt-dlp not found", but the terminal check passes:** the `PATH` line in the run script is missing or has the wrong Homebrew folder.
- **"No OpenRouter key found":** the Keychain item's name is not exactly `OPENROUTER_API_KEY`, or the person clicked Deny when macOS asked. Open Keychain Access, find the item, check its name and its Access Control.
- **The browser says "The engine is not answering":** the engine is stopped, still starting, or the page was opened from an old bookmark. The token changes on every start, so the page must always be opened from the launcher.
- **Start fails at once:** read the launcher's last lines. "Address already in use" means an engine from an earlier start is still running: stop it in Activity Monitor (search "python"), then Start.
- Everything else: `TROUBLESHOOTING.md`, reading its Windows paths as Mac paths. The log is the file the launcher writes (step 6); the problem reports are in the reports folder shown in the app's Settings.

Keep a short file, `~/Library/Application Support/Shorts Pipeline/launcher/NOTES.md`, of anything in this guide that turned out wrong and the fix that worked. The person can pass it back to whoever gave them the app, so the next Mac setup is shorter.
