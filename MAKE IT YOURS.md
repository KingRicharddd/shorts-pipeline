# Make it yours (for Claude)

The person will ask for changes in their own words: "funnier", "shorter", "less shouty captions", "I do cooking, not gaming". Your job is to find the smallest change that gives them that, in this order:

1. **A setting in the app.** No risk, instant. Always try this first.
2. **`house.json`.** One small file of personal values. Needs only a restart of the app.
3. **The code.** Real changes to how the app writes, cuts or looks. Needs tests and a rebuild.

**How this fits with updates.** Levels 1 and 2 live in the app's data folder, so the **Install update** button never touches them. Level 3 changes the app itself, so a copy with code changes is built as a "custom copy": its update button does not install anything. It only says a new version is out and tells the person to ask you. You then bring the new version in underneath their changes (see "Bringing in a new version" at the end). Tell the person this once, in one sentence, before the first level 3 change: "After this, new versions take me a few minutes to merge in instead of one click, and your changes are kept."

Before 3, tell them in one sentence what will change and that you will rebuild and reinstall the app (about 15 minutes, their jobs and settings are kept). Get a yes. Change one thing at a time, make one Short, and let them judge it before changing the next.

---

## Level 1: settings and per-job controls (no rebuild)

| They want | Where |
|---|---|
| A different voice, or a re-cloned one | Settings, Voice: the service and the voice ID |
| To read every script before paying for voice | Settings: "Stop for my OK on each script" |
| Faster or slower pacing between lines | Settings: the pause between beats |
| Smarter (or cheaper) writing | Settings: the model for each thinking stage. The recommended ones are the tested ones |
| Different channels to learn from | Channels: Add channel, switch one off, or remove it |
| A cap on daily voice spend | Top bar: the plus and minus beside the voice spend |
| One Short written differently | On the job: Start again, with a note in the box ("open with the price", "drop the joke at the end") |
| Specific footage for one Short | On the job: Start again, with YouTube links in the box |
| A different cover picture | On the job, Cover section: type the direction in the box, then Make again |
| A wrong shot fixed | At Review: swap that shot for another option, trim it, or split it |
| Their own gameplay recordings as footage | Settings: "Your own footage". The index folder has to be built first: read `app\engine\own.py` and `app\engine\README.md` |

---

## Level 2: `house.json` (no rebuild, just a restart)

This file is "whose app is this". It holds no keys. The copy that counts is the one in the app's data folder, and it survives updates:

```powershell
notepad "$env:APPDATA\Shorts Pipeline\engine\house.json"
```

If it does not exist yet, create it there with the fields below (copy the shape from `app\engine\house.json` in this folder), then have them quit the app from the tray and open it again. Fields:

- `owner`: their first name. Shown in labels.
- `brand`: their channel name. Shown small in the title bar.
- `higgsfield_voice`, `elevenlabs_voice`: the voice IDs a fresh install starts with. The Settings screen overrides these, so most people never need them here.
- `channels`: the channels a brand-new install starts with. Each row is `[name, "@handle", channel id, subscribers as text, "script" or "footage"]`. Only matters for a fresh install; an existing one keeps its own list.
- `cover`: `accent` is the cover's accent colour as `0xRRGGBB`. `brush_font` is the file name of a display font placed in `%APPDATA%\Shorts Pipeline\engine\fonts\` (an `.otf`; make the folder if it is missing), used for cover lines made only of letters. Empty means every line is set in Montserrat Black. Only use a font they have the right to use.
- `local_voice`: paths for an optional free voice that runs on a strong graphics card. Advanced. Leave empty unless they ask, then read `app\engine\localvoice.py`.

---

## Level 3: the code

### Before the first change (once)

This folder is a git copy of `https://github.com/KingRicharddd/shorts-pipeline` (if `git status` says it is not, do "Make this folder a git copy" in `SETUP.md`, step 2, first). Their changes live on their own branch, so the standard version and theirs never get mixed up:

```powershell
git switch -c mine
```

Create `MY CHANGES.md` in this folder (beside `START HERE.md`). It is two things at once: the list of what you changed and why, in plain words the person can read, and the marker that makes every build from this folder a custom copy. Never delete it while their changes exist.

### Every change

1. Make the change. One thing at a time.
2. Add a line to `MY CHANGES.md`: what they asked for, which file and value you changed, from what to what.
3. Rebuild and install (next section), make one Short, let them judge it.
4. When they are happy, commit it so it can be carried onto future versions:

   ```powershell
   git add -A; git commit -m "what changed, in a few words"
   ```

If they do not like it, undo it (`git restore .` before committing, `git revert` after) and remove its line.

### Where things are

Read the file's own opening comment before touching it. Every engine file starts with a plain description of what it does and why. The constants at the top of each file are the dials; most carry a comment saying what they do and how the value was chosen.

| Taste | File | What to look at |
|---|---|---|
| The writing voice: tone, humour, attitude, what the host never says | `app\engine\rewrite.py` | `HEAD` (who the host is), `VOICE_RULES`, `PROMPT`, `METHOD` |
| How long a Short runs | `app\engine\rewrite.py` | `HOUSE_FLOOR_SECONDS`, `HOUSE_CEILING_SECONDS`, `TARGET_SECONDS` |
| How far the rewrite may drift from the source | `app\engine\rewrite.py` | `BEAT_SLACK`, `TOTAL_SLACK` |
| How fast the cuts are | `app\engine\shots.py` | `TARGET_SHOT_SECONDS`, `MIN_SHOT_SECONDS`, `BLOCK_SHOT_SECONDS` |
| What the shot planner asks for | `app\engine\shots.py` | `PROMPT` |
| Where footage comes from and which results count as official | `app\engine\footage.py` | the opening comment lists the sources in order |
| Captions: font, size, position, one word at a time | `app\engine\assemble.py` | `CAPTION_FACE`, `CAPTION_BELOW`, `ASS_HEAD` |
| The on-screen credit for other creators' footage | `app\engine\assemble.py`, `app\engine\footage.py` | `credit_lines`, `credit` |
| Loudness and the gap between lines | `app\engine\master.py` | `TARGET_LUFS`, `DEFAULT_PAUSE` |
| Voice steadiness and likeness | `app\engine\voice.py` | `STABILITY`, `SIMILARITY`, and for ElevenLabs the model in Settings |
| Which Shorts get flagged as worth copying | `app\engine\scan.py` | `FLAG_MULTIPLE`, `MAX_AGE_DAYS` |
| Titles, description, hashtags, cover wording and layout | `app\engine\publish.py` | the opening comment explains the cover rules |
| The app's colours and look | `app\src\renderer\src\styles.css` | the variables at the top |

### A different subject than gaming

Be honest with them: the app was built and tuned for gaming news. Three parts assume games:

- **The writing** (`rewrite.py`): the host is described as a gaming reviewer. Rewriting `HEAD` and `VOICE_RULES` for their subject is an afternoon of trial Shorts, and it is the easy part.
- **The shot plan** (`shots.py`): it sorts what is on screen into game, hardware, company, person, general. Other subjects need their own kinds.
- **The footage** (`footage.py`): it looks for official game trailers and gameplay on YouTube. A cooking or sports channel needs a different idea of what "official footage" is, and of what they are allowed to use. This is the hard part, and for some subjects their own recordings ("Your own footage") are the only honest source.

Offer it as a project with steps, not a switch. Do the writing first, since they can judge that from the script alone, before any video is made.

---

## Rebuilding the app after a change to the code

One-time tools:

```powershell
winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements
```

```powershell
winget install --id Python.Python.3.11 -e --accept-source-agreements --accept-package-agreements
```

Then, in a NEW terminal, from the `app` folder:

1. Install the build's own parts (first time only, a few minutes):

   ```powershell
   npm ci
   ```

2. Run the tests. About 10 minutes. They use no network and spend nothing. All must pass; if a test fails because of your change, either the change is wrong or the test describes the old behaviour and needs updating to the new one. Decide which, do not delete the test.

   ```powershell
   python -m unittest discover -s engine/tests -t .
   ```

3. Leave the version number alone. A custom copy keeps the number of the standard version it is built on, so the app can still tell when a newer standard version is out. The build refuses to overwrite a version it has already built, so if `app\releases\<version>\` exists from an earlier build, rename that folder first (add `-old1`, `-old2`).

4. Build the installer:

   ```powershell
   npm run dist
   ```

   Near the end it prints `build-info: CUSTOM copy`. If it prints `standard copy` while their changes are in the code, `MY CHANGES.md` is missing from this folder: put it back and build again. The installer appears in `app\releases\<version>\`.

5. Ask the person to quit the app from the tray (right-click its icon near the clock, Quit), then run the new installer. Their jobs and settings are kept.

6. Run the check, then make one Short to prove the change did what they asked.

There is always a known-good version to go back to: the standard installer of their version is on `https://github.com/KingRicharddd/shorts-pipeline/releases`, and `git switch main` puts this folder back to the standard source.

---

## Bringing in a new version (custom copies)

The person will say the app told them a new version is out, or ask for it. Their changes are kept; you put the new version underneath them.

1. Make sure nothing is half-done: `git status` must be clean on the `mine` branch. Commit or undo anything loose first.
2. Fetch the new version and read what changed:

   ```powershell
   git fetch origin --tags
   ```

   ```powershell
   git log --oneline mine..origin/main
   ```

3. Merge the newest release into their branch (use the newest `v...` tag that `git tag --sort=-v:refname` lists first):

   ```powershell
   git merge v0.00.0
   ```

4. If git reports conflicts, each one is a place where the new version and one of their changes touch the same lines. Open the file, read both sides, and keep the new version's code with their change re-applied on top. `MY CHANGES.md` says what each change was for: use it to decide. If a new version has made one of their changes unnecessary (it now does what they asked), drop the change and its line and tell them. Never resolve a conflict by throwing away the new version's side wholesale.
5. `npm ci`, run the tests, build and install exactly as in "Rebuilding the app" above. The version number comes from the merge; do not edit it.
6. Make one Short. Tell the person in two sentences what the new version brought and that their changes are still in.

If the merge goes badly, `git merge --abort` puts everything back as it was and their installed app is untouched. Say so, and try again with a plan for the conflicting file.

**Going back to standard.** If they decide they no longer want their changes: `git switch main`, `git pull`, delete `MY CHANGES.md`, and have them install the newest standard installer from the releases page. Their `mine` branch stays in the folder in case they change their mind.
