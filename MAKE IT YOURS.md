# Make it yours (for Claude)

The person will ask for changes in their own words: "funnier", "shorter", "less shouty captions", "I do cooking, not gaming". Your job is to find the smallest change that gives them that, in this order:

1. **A setting in the app.** No risk, instant. Always try this first.
2. **`house.json`.** One small file of personal values. Needs only a restart of the app.
3. **The code.** Real changes to how the app writes, cuts or looks. Needs tests and a rebuild.

**Level 3 and updates do not mix by themselves.** The app's **Install update** button replaces the installed app with the standard version from GitHub, which throws away code changes made here. Once you change the code for someone, tell them plainly: from now on they should not press Install update. To get a new version, you fetch the new source from `https://github.com/KingRicharddd/shorts-pipeline`, re-apply their changes to it, test, and rebuild. Keep a short list of what you changed and why in a file `MY CHANGES.md` in this folder so that can be done. Levels 1 and 2 are safe with updates.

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

3. Raise the version number in three places, to the same new value: `package.json` ("version"), `package-lock.json` (the two "version" lines at the top that belong to "shorts-pipeline"), and `engine\__init__.py`. The build refuses to overwrite a version it has already built.

4. Build the installer:

   ```powershell
   npm run dist
   ```

   The installer appears in `app\releases\<version>\`.

5. Ask the person to quit the app from the tray (right-click its icon near the clock, Quit), then run the new installer. Their jobs and settings are kept.

6. Run the check, then make one Short to prove the change did what they asked.

Keep a copy of the folder as it was before your first change, so there is always a known-good version to go back to. If this folder is not under git, make it so (`git init`, commit) before the first edit and commit after every working change.
