# ExpeditionTTS — IRL question relay bot

When a **moderator or VIP** replies to a viewer's chat message and types `!q`,
this bot posts **`<Asker> asks: <their question>`** through the ExpeditionTTS
account. Your phone runs **TT5** set to voice only ExpeditionTTS, so your
earpiece hears the clean, attributed question — nothing else.

Mods can also type `!q their question here` inline if they'd rather not reply.

You never edit the code. If it ever misbehaves, copy the red log line from the
Railway dashboard and send it over — a fix is a file swap, not a coding session.

---

## Setup — do these in order (about 30 minutes, all clicking)

### 1. Make the bot's Twitch account
Log out of your main account and create a normal free Twitch account named
**ExpeditionTTS** (or whatever you like — just remember it's the bot). Turn on
2FA for it. Then log back into your main account.

### 2. Put these files on GitHub
1. Make a free account at github.com.
2. Click **New repository** → name it `expedition-tts` → **Create**.
3. On the new repo page: **Add file → Upload files** → drag in *all* the files
   from this folder → **Commit changes**.

### 3. Deploy on Railway
1. Make an account at railway.app (sign in with GitHub — easiest).
2. **New Project → Deploy from GitHub repo →** pick `expedition-tts`.
3. It will build and start automatically.
4. Open the service → **Settings → Networking → Generate Domain.** Copy the URL
   it gives you (e.g. `https://expedition-tts-production.up.railway.app`).
   This is your **app URL**.

### 4. Register a Twitch application
1. Go to https://dev.twitch.tv/console/apps → **Register Your Application.**
   (Do this on your **main** account — it just owns the app credentials.)
2. Name: anything, e.g. `LFN ExpeditionTTS`.
3. **OAuth Redirect URLs:** your app URL from step 3 with `/auth/callback` on
   the end, e.g.
   `https://expedition-tts-production.up.railway.app/auth/callback`
4. Category: **Chat Bot**. Client Type: **Confidential**.
5. Create it. Copy the **Client ID**, then **New Secret** and copy the
   **Client Secret** (you only see the secret once).

### 5. Add the settings in Railway
In the service → **Variables** tab, add these (see `.env.example` for the list):

| Variable | Value |
|---|---|
| `TWITCH_CLIENT_ID` | from step 4 |
| `TWITCH_CLIENT_SECRET` | from step 4 |
| `TWITCH_CHANNEL` | your main channel login, lowercase |
| `TWITCH_REDIRECT_URI` | your app URL + `/auth/callback` |

Leave `TWITCH_BOT_REFRESH_TOKEN` out for now. Railway redeploys automatically.

### 6. Log the bot in (one time)
1. Open your **app URL** in a browser.
2. Click **Log in with Twitch**. **Log in as the ExpeditionTTS account** — not
   your main one. Approve.
3. You'll get a **refresh token**. Copy it.
4. Back in Railway → **Variables** → add `TWITCH_BOT_REFRESH_TOKEN` = that token.
   Railway redeploys.
5. Reload your app URL. It should now say **"ExpeditionTTS is running."**

### 7. Give the bot posting privileges
In your main channel's chat, type:
```
/mod ExpeditionTTS
```
This gives it the higher message rate limit so it never gets throttled.

---

## Set up TT5 on your iPhone
1. Install **TT5** from the App Store. Enter your channel name (no login needed).
2. Set it to voice **only ExpeditionTTS**: mute chat broadly (by role), then
   individually **unmute** the `ExpeditionTTS` nick.
3. Turn on **background mode**, pair **one** Bluetooth earbud for your ear only,
   and keep it off your broadcast mic chain.
4. Optionally enable banned-word muting as a safety net.

---

## Brief your mods
> Flag a good question by **replying** to it in chat and typing **`!q`** — you
> type nothing else, the bot grabs the question and the asker's name. Or type
> `!q their question` inline. Trickle them; don't dump ten at once. Chat and
> coordinate normally under your own names — Monte only hears the `!q` ones.

---

## If it ever goes quiet mid-stream (the fallback)
Keep a Nightbot command as a dead-simple backup that needs no server:
`!addcom !q -ul=moderator 📢 Question — $(query)` and point TT5 at Nightbot too.
Mods type `!q <question>` the old way; you lose the auto-username, nothing more.

## If it breaks
Open Railway → your service → **Deployments → View Logs**. Copy the red
`ERROR` line and send it over. To apply a fix, upload the replacement file to
your GitHub repo (**Add file → Upload files**, same name, commit) — Railway
redeploys itself. No terminal, ever.

## Admin backup
Invite your technical backup to the Railway project (**Settings → Members**) so
someone can see logs and redeploy while you're travelling.
