# Troubleshooting (for Claude)

Work in this order every time. Do not skip to guessing.

1. **Get the exact words.** Ask the person to read out or screenshot the message on the job card or the banner. The app writes its errors in plain sentences that usually name the cure.
2. **Run the check.** It finds most setup problems in ten seconds and costs nothing:

   ```powershell
   Set-Location "$env:LOCALAPPDATA\Programs\Shorts Pipeline\resources"; & ".\python\python.exe" -m engine.check
   ```

3. **Read the problem report.** Every failed stage writes a report file to the reports folder shown in Settings. It has the stage, the job, the error and what was tried.
4. **Read the log** if the report is not enough: the newest file in `%APPDATA%\Shorts Pipeline\logs\`.
5. Only then form a theory, and test it before telling the person it is fixed.

A key never appears in the check, the reports or the logs. If you ever see one, tell the person to make a new key and delete the old one.

---

## Setup problems

**The installer will not run.** "Windows protected your PC": click More info, then Run anyway. If there is no More info link, their antivirus or a work or school policy is blocking it; a managed PC may not allow it at all. If the file is marked as blocked: right-click the installer, Properties, tick Unblock, OK.

**A key was set but the check says MISSING.** Programs only see keys that existed when they started. Open a new terminal and restart the app. Still missing: open the Windows box (`rundll32 sysdm.cpl,EditEnvironmentVariables`) and check the name is exactly `OPENROUTER_API_KEY` or `ELEVENLABS_API_KEY`, in the top half, with no spaces around the value.

**"OpenRouter rejected the key."** The key was copied with a piece missing, or was deleted on the site. Make a new key, replace the value, restart the app.

**"The OpenRouter account is out of credit."** They add credit on openrouter.ai, then press Retry on the job.

**"ElevenLabs rejected the key."** Same cure as OpenRouter. Also check the key's permissions include Text to Speech and read access to Voices and User.

**"The ElevenLabs account has no characters left this month."** Their plan's monthly allowance is used. It resets on their billing date, or they move up a plan.

**"ElevenLabs has no voice with that ID on this account."** The voice ID in Settings is wrong: often a name was pasted instead of the ID, or a voice from another account. Copy the ID again from their voice list.

**"No cloned voice is chosen yet."** Settings, Voice: the voice ID box under the chosen service is empty.

**"The Higgsfield tool is not installed" / "The Higgsfield sign-in has expired."** Run `npm install -g @higgsfield/cli`, or `higgsfield auth login`, then restart the app.

**The top bar says "not connected".** The app cannot read the voice service's balance. Run the check; its voice line says why.

---

## Problems making a Short

**Scan finds nothing.** Not an error. It only lists Shorts doing at least twice a channel's usual views in the last week. Add more channels, or use Find Shorts with a topic.

**"Could not check" a channel.** The @handle is wrong or the channel has no Shorts. Click the channel in the list, press **Remove channel**, confirm, then add it again with the handle copied from the channel's YouTube page.

**Breakdown or Script fails once, then works on Retry.** A model had a bad moment. The app retries by itself; this is normal.

**Breakdown or Script fails every time on one Short.** Some Shorts cannot be used (for example one with no speech to work from). The message on the card says why. Remove that job and pick another.

**Voice sounds flat or robotic.** That is the recording, not the app. A clone copies the energy of what it was given. Re-record with the energy they want, make a new clone, paste the new voice ID in Settings.

**Voice mispronounces a name.** They open the job at Script or Voice, change the spelling of that word to how it sounds, and regenerate that one chunk.

**A take "sounds cut short".** The app flags a take that is too short for its words. They listen; if it is cut off they regenerate that chunk.

**"quoted ... credits for one chunk, above the ... ceiling".** A single paragraph is far too long. Split it into two paragraphs in the script.

**The daily voice cap was reached.** Raise the cap with the plus button in the top bar, or wait until tomorrow.

**Footage is of the wrong game or the wrong thing.** At Review they can swap any shot for another option. If it keeps happening for one game, use Start again on the job and put a note or a YouTube link to the right footage in the box.

**Footage stage fails: yt-dlp errors, "Sign in to confirm", 403.** YouTube changes often and yt-dlp must keep up. Update it, then Retry:

```powershell
winget upgrade --id yt-dlp.yt-dlp -e
```

**Assemble (the render) fails or is very slow.** Check free disk space first (a render needs a few GB). Update the graphics driver. Update ffmpeg (`winget upgrade --id Gyan.FFmpeg -e`). Close games and other heavy programs while it renders.

**No cover picture was made.** The reason is written at the top of the job's Cover section. Covers are bought from Higgsfield when its tool is installed and from OpenRouter otherwise (the check's "Cover pictures are made by" line says which). On OpenRouter the usual causes are no credit left (add credit, then Make again) or the picture model refusing the frame (Make again, or type a direction in the box first). On Higgsfield: signed out or out of credits.

**The cover's words sit on top of the picture, not behind the subject.** That is how covers made through OpenRouter look. Words behind the subject need Higgsfield.

**They set up Higgsfield later and covers still come from OpenRouter.** The app looks for the Higgsfield tool each time it makes a cover. Run the check: its Higgsfield line must say `[OK]`. If it says `[NOT SET UP]`, the tool is not installed for this Windows user.

---

## The app itself

**The window is gone but it is still running.** Closing the window sends it to the tray, near the clock. Click its icon there. Right-click it to quit fully.

**The app opens to an error screen or a blank window.** Read the newest log. If the engine could not start, the log's first error line says why. Reinstalling over the top (run the installer again) is safe: it does not touch their jobs or settings.

**Everything is stuck on "working" and nothing moves.** Check the Start switch in the top bar is on. If it is, quit from the tray and reopen: jobs pick up where they stopped.

**Updates.** The app asks its GitHub page (`https://github.com/KingRicharddd/shorts-pipeline/releases`) for a newer version when it opens, and when they press **Check for updates** in Settings. **Install update** downloads the installer and checks it against the checksum GitHub publishes; **Restart to finish update** closes the app, installs it without questions and opens the app again.

- "Could not reach GitHub": no internet, or a firewall blocks github.com. Not urgent; the app works without updating.
- "GitHub is limiting requests": too many checks from that connection in an hour. Wait and press the button again.
- "The download did not match": a broken download. Press Install update again.
- The app did not come back after the restart: open it from the Start menu. If it is still the old version, download the newest installer from the GitHub page above and run it by hand (More info, Run anyway). Their data is kept either way.
- An update replaces the installed app with the standard one from GitHub. Settings and personal values in `house.json` are kept (the app keeps its own copy in `%APPDATA%\Shorts Pipeline\engine\house.json`).
- "Version ... is out · ask your Claude" instead of an Install button: this is a custom copy (built from this folder with `MY CHANGES.md` present, or with code that differs from the release). It is never replaced by the button, so their changes cannot be lost. Do "Bringing in a new version" in `MAKE IT YOURS.md`.
- A custom copy shows the Install button after all: it was built without `MY CHANGES.md` in the folder. Tell them not to press it, put the file back, and rebuild.

**They want to start completely fresh.** Their jobs, audio, video and settings are in `%APPDATA%\Shorts Pipeline\`. Renaming that folder (with the app fully quit) gives a factory-new app and keeps the old data as a backup. Say exactly what will be lost from view and get a clear yes first. Never delete it.

---

## When you cannot fix it

Say so plainly. Collect: the app version (title bar), the exact message, the problem report file and the last 50 lines of the newest log. Check none of it contains a key. Give that to the person to send to whoever shared the app with them.
