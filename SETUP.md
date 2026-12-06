# Setup, step by step (for Claude)

This file is for a Windows PC. On a Mac, follow `MAC.md` instead: it sends you back here for the parts that are the same.

Follow these in order. Each step has **Do**, **Check** and **If it fails**. Do not start a step until the one before it has passed its check. Tell the person where they are ("Step 3 of 8") so they can see the end coming.

Assume the person has Claude and nothing else: no OpenRouter, no ElevenLabs, no Higgsfield, no helper programs. Every account they need is created inside these steps, with the link to open. Give one link and one instruction at a time, and wait for "done" before the next.

Before step 1, tell them in two sentences what will happen and what it will cost: two paid accounts (OpenRouter, about $5 to start, and a voice service they choose in step 5), about an hour, and you will ask for one thing at a time.

Read `CLAUDE.md` in this folder first if you have not. Its rules about keys apply to every step here.

---

## Step 1. Check the PC

**Do** (you, in PowerShell):

```powershell
(Get-CimInstance Win32_OperatingSystem).Caption; [Environment]::Is64BitOperatingSystem; winget --version
```

**Check:** Windows 10 or 11, `True`, and a winget version number.

**If it fails:** No winget: ask them to open the Microsoft Store, search "App Installer", install or update it, then try again. Not 64-bit Windows 10 or 11: stop, the installer cannot run here. On a Mac, follow `MAC.md` instead of this file.

---

## Step 2. Install the helper programs

The app uses ffmpeg (makes the video) and yt-dlp (finds and fetches footage). Git keeps this folder in step with the app's GitHub page, so you always have the newest guides and can carry the person's own changes onto new versions. All three are free.

**Do** (you):

```powershell
winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements
```

```powershell
winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
```

```powershell
winget install --id yt-dlp.yt-dlp -e --accept-source-agreements --accept-package-agreements
```

Windows may ask the person to allow the install. Tell them to click Yes.

**Check** (in a NEW terminal, so it sees the new programs):

```powershell
ffmpeg -version | Select-Object -First 1; ffprobe -version | Select-Object -First 1; yt-dlp --version; git --version
```

Four version lines.

**If it fails:** "not recognized" in a new terminal means the PATH did not update: have them sign out of Windows and back in, then check again.

### Make this folder a git copy (once)

From this folder (the one holding `START HERE.md`):

```powershell
git rev-parse --is-inside-work-tree
```

`true` means it already is one. Bring it up to date and go on to step 3:

```powershell
git pull --ff-only
```

If it is not (an error instead of `true`), connect it to the app's GitHub page. This is only for a fresh folder nobody has changed yet. If `MY CHANGES.md` exists here, stop and read `MAKE IT YOURS.md` instead.

```powershell
git init -b main; git remote add origin https://github.com/KingRicharddd/shorts-pipeline.git; git fetch origin --tags
```

```powershell
git reset --hard origin/main; git branch --set-upstream-to=origin/main
```

That last command replaces the guides and source in this folder with the newest ones from GitHub. It leaves the installer file alone. Read `SETUP.md` again from this point afterwards, in case it changed.

**Check:** `git status` says the branch is up to date with `origin/main` and there is nothing to commit.

---

## Step 3. Install the app

**Do:** First get the newest installer into this folder. This downloads it from the app's GitHub releases (about 150 MB) and is safe to run even if an older installer is already here:

```powershell
$r = Invoke-RestMethod https://api.github.com/repos/KingRicharddd/shorts-pipeline/releases/latest; $a = $r.assets | Where-Object name -like '*Setup*.exe' | Select-Object -First 1; Invoke-WebRequest $a.browser_download_url -OutFile $a.name; $a.name
```

It prints the file's name. Then ask the person to double-click that `Shorts.Pipeline-Setup-...exe` file in this folder (the newest version number, if there are two). Warn them first: Windows will say "Windows protected your PC" because this is a private app. They click **More info**, then **Run anyway**, then Next through the installer. Tell them not to open the app yet, or to close it if it opens.

**Check** (you):

```powershell
Test-Path "$env:LOCALAPPDATA\Programs\Shorts Pipeline\resources\engine\check.py"
```

`True`.

**If it fails:** If they chose a different install folder, ask where, and use that path in every later command. If the installer would not run at all, see `TROUBLESHOOTING.md`, "The installer will not run".

---

## Step 4. OpenRouter (writes the scripts, and can make the covers)

Everyone needs this one, whichever voice they choose. OpenRouter is one pay-as-you-go account that gives the app the AI models that break down and rewrite scripts. It also sells picture models, and the app uses one of them for cover pictures when Higgsfield is not installed. There is no subscription: they add credit and it is used up a few cents at a time.

**Do**, one instruction at a time:

1. Ask them to open `https://openrouter.ai/sign-up` and create an account (email, or sign in with Google). They choose their own password; you never see it.
2. Ask them to open `https://openrouter.ai/settings/credits` and add credit: $5 is plenty to start. A script costs a few cents and a cover picture about 15 cents.
3. Ask them to open `https://openrouter.ai/settings/keys`, click to create a key, name it "Shorts Pipeline", and copy it. The key is shown once. Tell them: **do not paste it here.**
4. Open the Windows box where keys live:

   ```powershell
   rundll32 sysdm.cpl,EditEnvironmentVariables
   ```

   Tell them: in the TOP half ("User variables"), click **New**. Variable name: `OPENROUTER_API_KEY`. Variable value: paste the key. OK, then OK again.

**Check** (in a NEW terminal). This prints only yes or no, never the key:

```powershell
[bool][Environment]::GetEnvironmentVariable('OPENROUTER_API_KEY','User')
```

`True`. The full check in step 6 proves the key actually works.

**If it fails:** `False` means it was saved under a different name or in the bottom half. Open the box again and look at the name letter by letter.

---

## Step 5. The voice

The app reads every script in a clone of the person's own voice. Two services can do that. They pick one. Lay the choice out plainly, then let them decide; do not push either.

**Option A: ElevenLabs (with the OpenRouter account from step 4)**

- Everything works with just these two accounts: scripts, voice, video, titles and cover pictures. Covers are bought through OpenRouter (GPT Image 2, about 15 cents each).
- The cheaper way in. It is the company that makes the voice model, sold directly, with no middleman.
- The simpler setup: one more account and one more key. Nothing extra to install.
- What they give up: on a cover, the words are drawn on top of the picture. The "words tucked behind the subject" look needs Higgsfield.
- Needs a paid ElevenLabs plan that includes Instant Voice Cloning. Open `https://elevenlabs.io/pricing` together and find the cheapest plan that lists it. Do not quote a price from memory.

**Option B: Higgsfield (with the OpenRouter account from step 4)**

- One subscription with a lot in it: ElevenLabs voices are built in, plus image and video generation models they can use on the Higgsfield site for anything else they make.
- Covers are made by Higgsfield, with the words placed behind the subject.
- Costs more than option A. Open `https://higgsfield.ai/pricing` together and read the plans. Do not quote a price from memory.
- More setup: Node.js and a small command-line tool have to be installed and signed in.
- Worth it for someone who also wants to generate images or video. Not needed just to make Shorts with this app.

Tell them this is not a one-way door: they can start with A and add B later (the app switches covers to Higgsfield by itself once its tool is installed, and the voice is one click in Settings), or set up both.

If they have no preference, suggest A: it is cheaper, quicker, and does everything this app needs.

### The recording (both options)

Ask them to record 1 to 2 minutes of themselves talking the way they want the Shorts to sound: energetic, clear, no music, no background noise, phone held a hand's width away or a decent mic. Reading a script out loud in their "video voice" works well. A flat recording makes a flat clone. Have them save it as a file they can find (Voice Memos or Voice Recorder is fine).

### 5A. ElevenLabs

1. They open `https://elevenlabs.io/app/sign-up` and create an account. They choose their own password; you never see it.
2. They open `https://elevenlabs.io/pricing` and choose the plan picked above (it must include Instant Voice Cloning).
3. They open `https://elevenlabs.io/app/voice-lab` (the **Voices** page), add a new voice, choose **Instant Voice Clone**, upload the recording, name it, and confirm they have the right to clone this voice (it is their own).
4. They find the new voice in their voice list, open its menu (three dots) and choose **Copy voice ID**. This ID is not secret. They can paste it to you, or keep it for the app in step 7.
5. They open `https://elevenlabs.io/app/settings/api-keys` and create an API key. If it asks about permissions, it needs Text to Speech, plus read access to Voices and User. They copy it and **do not paste it here.**
6. Open the Windows box again:

   ```powershell
   rundll32 sysdm.cpl,EditEnvironmentVariables
   ```

   Top half, **New**. Name: `ELEVENLABS_API_KEY`. Value: the key. OK, OK.

The names of buttons on elevenlabs.io change over time. If the person cannot find something, ask what they see and guide from that. Do not insist on these exact words.

### 5B. Higgsfield

1. They open `https://higgsfield.ai`, click Sign up, and create an account. Then they open `https://higgsfield.ai/pricing` and choose the plan picked above. No key is needed for Higgsfield: the tool below signs in through their browser.
2. Install Node.js (the Higgsfield tool needs it), then the tool:

   ```powershell
   winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements
   ```

   Then, in a NEW terminal:

   ```powershell
   npm install -g @higgsfield/cli
   ```

3. Sign the tool in. This opens their browser; they approve it there:

   ```powershell
   higgsfield auth login
   ```

4. They clone their voice on the Higgsfield site from the recording, and you need that voice's ID. Run `higgsfield --help` and the help of its voice commands to find how to list their voices and IDs. Do not guess a command. If the tool cannot list voices, ask them to look for the voice's ID on the site.

**Check for step 5** is part of step 6.

---

## Step 6. Run the full check

**Do** (you, in a NEW terminal):

```powershell
Set-Location "$env:LOCALAPPDATA\Programs\Shorts Pipeline\resources"; & ".\python\python.exe" -m engine.check
```

**Check:** The last line says `READY`. That means ffmpeg, ffprobe, yt-dlp, the OpenRouter key and at least one voice service all answered. Read the person the ElevenLabs or Higgsfield line: it shows their balance, which proves the key or sign-in works. The line "Cover pictures are made by" says which service will make their covers: OpenRouter on option A, Higgsfield on option B.

**If it fails:** Each line that is not `[OK]` carries its own cure. Fix them top to bottom, open a new terminal, run it again. `[NOT SET UP]` on the voice service they did not choose is fine.

---

## Step 7. First settings in the app

Ask the person to open **Shorts Pipeline** from the Start menu. From here, ask them what they see or for a screenshot whenever you are unsure.

1. **Settings, Voice.** In the Voice list they pick the service they set up ("straight from ElevenLabs" or "through Higgsfield"). A box for the voice ID appears under it. They paste the voice ID from step 5 and save.
2. **Settings, folders.** Make them a folder for finished videos and have them choose it as the finished folder:

   ```powershell
   New-Item -ItemType Directory -Force "$env:USERPROFILE\Videos\Shorts Pipeline" | Out-Null
   ```

   The other folders can stay as they are.
3. **Settings, "Stop for my OK on each script".** Turn this ON for a beginner. Every script then waits for them to read and approve it before any voice is paid for.
4. **Channels.** The app starts with no channels. Ask which YouTube channels in their niche post Shorts that do well: three to five to start. For each, they click **Add channel** and type the channel's @handle. These are the channels whose Shorts get studied and rewritten. Then ask for one big official channel in their niche that posts trailers and gameplay (for gaming, a major outlet or publisher) and add it as **Footage only**.

**Check:** The top bar shows a balance for their voice service (not "not connected"), and the channels are listed.

**If it fails:** "not connected" after a key was just set means the app was already open when the key was added. Have them close the app fully (right-click its icon near the clock, Quit) and open it again.

---

## Step 8. The first Short

Tell them what this will cost before starting: a few cents of OpenRouter credit and roughly 1,500 voice characters (ElevenLabs) or a few credits (Higgsfield), plus the cover picture when the Short is approved (about 15 cents on OpenRouter, or about 4.5 Higgsfield credits). Get a yes.

1. They click **Scan now**. The app checks the channels and lists Shorts that are beating that channel's usual views. If nothing shows, the channels have had no stand-out Short this week: add two more channels or use **Find Shorts** with a topic.
2. They pick one. It moves through the columns left to right: Breakdown, Script.
3. At **Script** it waits. They read it. This is their Short's wording: they can edit it or approve it.
4. **Voice**, **Master**, **Shot plan**, **Footage**, **Assemble** run by themselves. This takes several minutes. The render is the slow part.
5. At **Review** they watch it. If a shot is wrong they can swap it there. When they are happy they approve, and the file lands in the finished folder from step 7. The titles, description, hashtags and the cover picture are made on approval and saved beside it.

**Check:** A video file exists in their finished folder and plays with their voice, captions and footage, with a titles file and a cover picture next to it.

**If it fails:** A job that stops shows why in plain words on its card, with a Retry. Read that message, then `TROUBLESHOOTING.md`. The app also writes a problem report file for every failure: read it before guessing.

---

## After setup

- Tell them the two things they will do every time: **Scan now**, pick a Short, approve the script, review the video.
- Show them where the cost of each job is listed (open a job, near the bottom) and the daily voice cap in the top bar.
- Tell them how updates work: the app checks for a new version each time it opens. When there is one, a button **Install update** appears in the top bar (and in Settings, where **Check for updates** also lives). They click it, wait for the download, then click **Restart to finish update**. Their Shorts and settings are kept.
- Offer the next step: "Want me to make it sound more like you?" That is `MAKE IT YOURS.md`.
