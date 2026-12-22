# 🎵 Ainulindale

> *"There was Eru, the One [...] and he made first the Ainur [...] and they sang before him, and he was glad."*  
> — J.R.R. Tolkien, The Silmarillion

A fully self-hosted, automated music discovery and streaming system.  
No Spotify. No YouTube Music. No ads. Just your music, your server, your rules.

**Site:** [quinta0.github.io/Ainulindale](https://quinta0.github.io/Ainulindale/) · **Image:** `ghcr.io/quinta0/ainulindale`

---

## What This Stack Does

- **Streams** your library to any device through Navidrome
- **Discovers** new music from ListenBrainz: its own Weekly Exploration, plus **our own discovery mixes** (daily, weekly, monthly) built from ListenBrainz data with our own rules. The slower the mix, the further it wanders from what you already play
- **Explains itself**: every pick carries the route that found it (*Joji ★5 → Shlohmo → D33J*), shown under each track in the web UI and summed up in the Navidrome playlist's comment, which phone clients display. Star or rate tracks (1-5) in any Subsonic client and the next mixes follow
- **Downloads** the discoveries from Soulseek at high quality (FLAC/WAV preferred, 320 kbps minimum), through a VPN
- **Keeps only this week and last week** of discoveries. Older playlists and their files are removed, except tracks you starred or added to a playlist of your own
- **Heals itself**: a Soulseek session that drops is reconnected, and a stuck slskd is restarted, without you noticing
- **One container.** `ghcr.io/quinta0/ainulindale` runs the VPN, slskd and the discovery schedule together, and downloads slskd and Explo itself on first start

## Components

Everything except Navidrome runs in **one container**:

| Inside the container | Role |
|---|---|
| **gluetun** | The base image. VPN tunnel + kill switch; all traffic exits via ProtonVPN |
| **slskd** | Soulseek client, downloaded on first start (`SLSKD_VERSION`), watched and restarted by `start.sh` |
| **Explo** | Searches slskd, downloads, builds the Navidrome playlist (downloaded, `EXPLO_VERSION`) |
| **discover.py** | Decides *what* Explo imports and *when*; builds the discovery mixes, handles outages and retention |
| **yt-dlp** | YouTube fallback, updated every night |

**Navidrome** is installed separately (e.g. Unraid Community Apps).

Updating slskd or Explo is a version bump in `.env`/compose and a restart; the new binary is fetched through the VPN, the old one is deleted. Updating the image (`docker compose pull`) brings a new gluetun and new scripts.

## Web UI

`http://your-nas:7288`, logged in with the slskd web username and password:

- **Status**: VPN address and forwarded port, Soulseek login, whether a tick is running, the last tick's outcome per source
- **Run a tick now** and **preview pruning** (a dry run)
- **Playlists** tab: every discovery playlist in Navidrome as a card, grouped by source, with its cover; open one for the track list (★ marks starred tracks, which survive pruning) or jump to it in Navidrome
- **Search Soulseek**: best quality first, then free upload slots and short queues; download one file or the whole folder into `music/slskd/`. A peer that refuses or is offline is skipped for the next one sharing the same track, every peer in your format first, then the other formats; it gives up only when no one is left. A search that finds nothing runs once more with each word's first letter wildcarded (*\*eezer*), past names the Soulseek server filters
- **Radio** tab: search your Navidrome library, pick one to five songs, and get a playlist around them: your songs, one more by each of their artists, then a track each by their closest neighbours on ListenBrainz (`RADIO_TRACKS`, 30). Songs you own are used as they are, the rest is downloaded. Radios are named *Radio: <song>*, are never pruned, and making the same one again replaces it. The artists need MusicBrainz tags in your files for the neighbours to be found
- **Downloads** in progress, and the **discovery log**

Explo's own web UI, when `EXPLO_WEB_UI=true`, moved to port 7289.

## How Discovery Works

Once a day (`DISCOVERY_SCHEDULE`, default 00:15) the orchestrator runs a **tick**. A tick only does work that is still missing, so it is safe at any frequency and after any restart:

```
tick
 ├─ ListenBrainz: is there a Weekly Exploration playlist I have not imported yet?
 │     yes → check slskd is logged in → Explo imports it → "Weekly-Exploration-2026-Week38"
 │     no  → nothing to do            LB down → note it, try again next tick
 ├─ Mixes: does today's / this week's / this month's playlist exist yet?
 │     no  → walk similar artists → pick tracks → hand them to Explo → "Discovery-Weekly-2026-Week38"
 └─ Prune: keep the newest KEEP_WEEKS per source, remove the rest
```

Things worth knowing:

- **ListenBrainz is tracked by playlist ID, not by calendar.** If ListenBrainz publishes late, or is down on Tuesday, the playlist is simply picked up on the first tick after it appears. If it never appears, last week's playlist is *not* re-imported under a new name. A playlist that keeps failing is attempted 3 times, then left alone.
- **Discovery mixes** are built here, not by a service. Seeds are artists from your ListenBrainz stats, plus the artists you star or rate highly in Navidrome or any Subsonic client (a star counts as 5; an artist's ratings are averaged and 3 is neutral). Artists you rate 1-2 pull less and artists similar to them sink, the more of their songs you rated low the further; from them the mix walks through ListenBrainz's similar-artist graph, drops everyone you have listened to or have in Navidrome, and takes a track per new artist from ListenBrainz's popularity data. The slower the mix, the deeper it goes:

  | `DISCOVERY_MIXES` | Every | Tracks | Seeds from | Distance from your artists | Tracks taken | Whole albums |
  |---|---|---|---|---|---|---|
  | `daily` | day | 15 | last week | 1 step | the hits | – |
  | `weekly` | week | 30 | last month | 1–2 steps | top 10 | 1 |
  | `monthly` | month | 40 | last 6 months | 2–3 steps | deep cuts (top 3 skipped) | 2 |

  Two more mixes stay with artists you already play, one connects them, and one starts from songs instead of artists:

  | `DISCOVERY_MIXES` | Every | Tracks | What |
  |---|---|---|---|
  | `fresh` | week | 40 | Releases from the last two weeks by your artists (ListenBrainz fresh releases), whole, the artists you play most first. Compilations, releases you already have and ones it already gave you are skipped; a quiet week just gives no playlist. |
  | `deepcuts` | month | 25 | One popular track per artist you love that you have never played (your top 1000 ListenBrainz recordings) and do not own (searched in Navidrome). |
  | `bridges` | week | 20 | Artists that sit between two parts of your taste that never meet: similar to two of your top 40 (or highly rated) artists whose own 100 nearest neighbours barely overlap, like your game soundtracks and your post-punk. One per pair of your artists, the reason reads *Sawano Hiroyuki ← Boris → Joy Division*. |
  | `echoes` | week | 25 | Songs, not artists: what ListenBrainz hears in the same listening sessions as the songs you played last week (else last month) and the ones you rated 4-5, by artists you do not know. One per artist; a song like several of yours ranks first, and the reason reads *plays like Atmosphere (Joy Division)*. Leans towards well-known songs. |

  Turn on any combination (`daily,weekly,monthly,fresh,deepcuts,bridges,echoes`); `weekly:40` changes a mix's track count. Seeds and picks are drawn at random, weighted by how much you play them and how similar they are, so two runs never look alike. The faster the mix, the closer it keeps to the best matches. Artists everyone plays are held back (`DISCOVERY_POPULARITY_PENALTY`, 0.3, 0 turns it off), or every taste would lead to Radiohead. Two weeks after a pick the mix looks whether you came back to the artist (more plays than tracks it gave you, or a rating above 3): seeds whose picks land pull up to twice as hard, the others down to half, and the Playlists tab shows the count per mix. An artist similar to several of your seeds ranks above one close to just one, and no single seed may supply more than about twice its share of a mix. A recommended artist rests for `DISCOVERY_ARTIST_COOLDOWN_DAYS` (90), gets one second chance after that, and is dropped for good if you skip them twice (a pick that never downloaded does not count as skipped); a track is never recommended twice. When the nearby artists run out, a mix walks up to two hops further instead of coming out short. `DISCOVERY_AVOID_TAGS` / `DISCOVERY_PREFER_TAGS` filter and steer the daily, weekly and monthly mixes by MusicBrainz genres (`metal` also matches `black metal`); the avoid tags also apply to `bridges` and `echoes`, and an artist whose tags cannot be looked up is left out. `LISTENBRAINZ_USER_TOKEN` is required.
- **Why this track.** The walk remembers how it reached each artist: the seed it started from (marked ★ when it is there because you rated it) and every similar artist in between. The web UI's Playlists tab shows that route under each track, `Preview picks` prints it, and each mix's Navidrome playlist gets a comment naming its main seeds. `deepcuts` and `fresh` say which of your artists the track is by.
- **Lookups are cached** in `config/explo/ainulindale.db` (SQLite): similar artists and popular tracks for 30 days, albums for a year, your stats for a day. Calls to each service are spaced a second apart as ListenBrainz and MusicBrainz ask, so the first run of a mix takes a few minutes and later runs are nearly free. If ListenBrainz is down, the cached copy is used.
- **slskd preflight.** Before Explo starts, the orchestrator checks that slskd is really logged in to Soulseek and nudges it if not. If it stays down, the run is postponed to the next tick. Without this, one bad night means fifty YouTube rips instead of fifty FLACs.
- **Rescue.** Explo asks one peer per track and drops the track if that peer refuses. After Explo, a mix or radio that came out short is retried: every peer with the track in your first format (`EXTENSIONS` order), then the other formats, files of the right length first and never one more than 30 seconds off, for up to `RESCUE_MINUTES` (45, 0 turns it off). A track no one has under *artist title* is searched again without its version (*- 2009 Remaster*), with the artist wildcarded (*\*eezer*, past names the Soulseek server drops from searches), then by album. Every file that arrives is decoded once with frame checksums on, and a damaged copy is thrown away for the next peer, as is a lossless file made from an MP3: one that is `LOSSLESS_CLIFF_DB` (30, 0 turns it off) quieter above 20.5 kHz than above 16 kHz, the lowpass an MP3 leaves behind. The playlist is then rebuilt with what arrived. With YouTube in `DOWNLOAD_SERVICES`, Explo's YouTube fallback comes first, so only what YouTube missed too is retried. The ListenBrainz weekly import is only rescued by hand: **Fill gaps** on a playlist card in the web UI runs the same rescue on a mix made earlier (until it is pruned) or on the current ListenBrainz week. A radio cannot be filled later; make it again.
- **No jams.** Weekly Jams and Daily Jams are gone. `PRUNE_LEGACY_JAMS=true` cleans up what the old setup left behind.

### Retention

With `KEEP_WEEKS=2` you always have the newest two playlists per source: two weeks of Weekly Exploration and of the weekly mix, two days of the daily mix, two months of the monthly one (and of `deepcuts`), two weeks of `fresh`, `bridges` and `echoes`. Star what you want to keep from them. On each tick, anything older goes: the Navidrome playlist and the matching folder under `music/explo/`.

Before a folder is deleted, every file in it is checked against your **starred tracks and every playlist that is staying**. Tracks you rated 4 or 5 count too. Matches are moved to `music/explo/Keepers/` instead of deleted, so starring or rating a track is how you say "keep this one". Only folders the pipeline created (`Weekly-Exploration-*`, `Custom-Daily-*`, `Custom-Weekly-*`, `Custom-Monthly-*`) are ever touched.

Preview it first:

```bash
docker exec ainulindale sh /run/ainulindale-py prune --dry-run
```

`PRUNE_FILES=false` removes old playlists but leaves all files on disk.

## Why slskd Stays Connected

1. **The health check looks at Soulseek, not at the web server.** Every minute `slskd/healthcheck.sh` asks slskd whether it is logged in. On a drop it first asks slskd to reconnect; only three failed checks in a row restart slskd. This used to be the job of the separate autoheal container.
2. **No more stranded network namespace.** slskd used to borrow gluetun's network from a second container, and a gluetun restart left it holding a dead one. In one container there is only one network; if gluetun exits, the whole container exits and Docker's restart policy brings everything back together.
3. **slskd knows about the VPN.** Its native gluetun integration drops the Soulseek session when the tunnel drops, logs in again when it is back, and applies the forwarded port by itself when port forwarding is on.

When the tunnel itself is down, the check stays green on purpose: restarting slskd cannot fix a VPN, and gluetun repairs its own tunnel.

One thing no check can fix: **do not log in with the same Soulseek account anywhere else** (Nicotine+, SoulseekQt on a desktop). The server kicks the older session, and the two clients will keep throwing each other out.

---

## Setup

### Unraid: the template (recommended)

Managed by Unraid like any other container: update button, icon, autostart.

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-ainulindale.xml \
  https://raw.githubusercontent.com/Quinta0/Ainulindale/main/unraid/ainulindale.xml
```

Docker tab → Add Container → Template: `ainulindale`. Fill in the fields (the advanced view has the rest), Apply. Then follow step 2 (folders) below. New releases show up as "update ready".

### Or: docker compose


### 1. Two files

```bash
mkdir -p /mnt/user/appdata/Ainulindale && cd /mnt/user/appdata/Ainulindale
wget https://raw.githubusercontent.com/Quinta0/Ainulindale/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/Quinta0/Ainulindale/main/.env.example
```

Fill in `.env`: VPN key, Soulseek login, Navidrome login, ListenBrainz name and token. The internal API keys are generated for you. Give `NAVIDROME_URL` as an **IP address**: all traffic goes through the VPN's firewall, which is opened for exactly that address.

### 2. Folders

```bash
MUSIC_PATH=/mnt/user/Music    # same as in .env: the folder Navidrome reads as its library
mkdir -p $MUSIC_PATH/{explo,slskd/incomplete}
touch $MUSIC_PATH/slskd/incomplete/.ndignore     # Navidrome skips half-downloaded files
```

```
./config/                      ← created on first start
├── gluetun/
├── slskd/slskd.yml            ← tuning only, no secrets (seeded on first start)
├── explo/                     ← Explo cache + ainulindale-state.json (must persist)
└── bin/                       ← downloaded slskd, Explo, yt-dlp

$MUSIC_PATH/
├── slskd/                     ← slskd downloads (manual ones show up in Navidrome from here)
│   └── incomplete/
├── explo/
│   ├── Weekly-Exploration-2026-Week38/
│   ├── Custom-Weekly-2026-38/
│   └── Keepers/               ← rescued favourites
└── (your library)
```

### 3. ProtonVPN key

[account.proton.me](https://account.proton.me) → VPN → Downloads → WireGuard, pick a P2P server, copy `PrivateKey` into `.env`. With `PORT_FORWARDING=true`, switch on **NAT-PMP (Port Forwarding)** before you download the config: a key made without it gets `connection refused` on port 5351 from Proton.

### 4. Navidrome

| Variable | Value |
|---|---|
| `ND_LISTENBRAINZ_ENABLED` | `true` |
| `ND_SCANSCHEDULE` | `1m` |

Link ListenBrainz in Navidrome's user settings: everything the mixes and Weekly Exploration know about you comes from those scrobbles.

### 5. Start and verify

```bash
docker compose up -d
docker logs -f ainulindale                # VPN is up → downloading slskd → discovery tick scheduled
docker exec ainulindale sh /run/ainulindale-py status         # runs as PUID, like the nightly tick
docker exec ainulindale sh /run/ainulindale-py preview weekly   # what a mix would pick now; nothing is downloaded
docker exec ainulindale sh /run/ainulindale-py run            # a full tick now, instead of waiting for 00:15
```

## Migrating From the Multi-Container Stack

The state of the old gluetun, slskd and explo containers moves into one folder; nothing is re-downloaded or re-imported.

```bash
cd /mnt/user/appdata/Ainulindale
docker compose down                       # stops gluetun, slskd, explo, autoheal (and lidarr, see below)
APPDATA_PATH=/mnt/user/appdata            # as in your old .env
mkdir -p config
mv $APPDATA_PATH/gluetun      config/gluetun
mv $APPDATA_PATH/slskd        config/slskd
mv $APPDATA_PATH/explo/config config/explo
git pull                                  # or fetch the new docker-compose.yml
docker compose up -d
```

- `.env` keeps working as is. `GLUETUN_API_KEY` is no longer needed; `VPN_PORT_FORWARDING` is still understood, `PORT_FORWARDING` is the new name.
- If `NAVIDROME_URL` used a hostname, change it to the IP (or set `FIREWALL_OUTBOUND_SUBNETS`).
- `SLSKD_DOWNLOADS_PATH` is gone: slskd downloads to `$MUSIC_PATH/slskd`.
- **Lidarr** is not part of Ainulindale any more. If you use it, install it from Community Apps (`lscr.io/linuxserver/lidarr`, `/config` → `appdata/lidarr`, `/music` → your library) and its data is picked up where it was.
- `discovery/` and `slskd/healthcheck.sh` are inside the image now; the checked-out copies are no longer mounted.

## Troubleshooting

**slskd keeps restarting.** `docker logs ainulindale | grep 'slskd check failed'` shows what the check saw. "cannot read Soulseek state" means `SLSKD_API_KEY` is not the key slskd is using (old `slskd.yml` still in place?). "logged out of Soulseek" every time, with the log mentioning another client, means the account is in use elsewhere.

**slskd exits right after start.** It validates its settings and exits on the first bad one; `docker logs ainulindale --tail 60` names it. Usual causes: a missing `music/slskd/incomplete` folder, an `SLSKD_API_KEY` under 16 characters.

**slskd never logs in, log says it is waiting for the VPN.** `PORT_FORWARDING=true` on a Proton plan/server without port forwarding.

**Explo cannot reach Navidrome.** The VPN firewall blocks the LAN except `NAVIDROME_URL`'s IP. With a hostname, set `FIREWALL_OUTBOUND_SUBNETS=192.168.1.0/24` (your LAN).

**Tick says "slskd did not log in ... Skipping this run".** Working as intended; it retries on the next tick. `REQUIRE_SLSKD=false` lets runs go ahead on YouTube alone.

**A mix gives 0 tracks.** "no artist statistics" means ListenBrainz has not computed your stats yet (new accounts: give it a day of scrobbles). "HTTP 401" means `LISTENBRAINZ_USER_TOKEN` is missing or wrong. Few "new artists in reach" means your avoid tags are strict, or the cooldown has used up the neighbourhood; the monthly mix reaches further.

**YouTube fallback fails with "Sign in to confirm you're not a bot".** YouTube blocks the VPN's address for downloads (searching still works, so `YOUTUBE_API_KEY` does not help). Either set `DOWNLOAD_SERVICES=slskd` to skip YouTube, or export cookies from a browser logged into a **throwaway** YouTube account ([how](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies)) to `config/explo/cookies.txt`. Cookies expire, so expect to refresh them now and then.

**Downloads never show up in Navidrome.** `MUSIC_PATH` must be the folder Navidrome reads as its library. Compare with `docker inspect navidrome ainulindale --format '{{.Name}}: {{range .Mounts}}{{.Source}} -> {{.Destination}}  {{end}}'`.

**Prune says it could not remove a folder.** Files from the old root-owned setup while Explo now runs with `PUID`/`PGID`. `chown -R` the `music/explo` folder.

**Upgrading Explo.** The mixes write Explo's playlist cache (`config/cache/custom-*.json`), an internal format. It is pinned with `EXPLO_VERSION=v1.2.0`; after bumping, run `discover.py run` once and watch the log.

## Tips

- **ListenBrainz needs a few weeks** of scrobbles before Weekly Exploration appears. The mixes only need your artist stats, which come after about a day, so they bridge the gap.
- **Upgrading from Last.fm (2.0):** the old `Lastfm-Recommended-*` playlists and `Custom-Lastfm-*` folders are removed on the first tick. Star what you want to keep first; `discover.py prune --dry-run` shows what goes. `LASTFM_*` settings can be deleted.
- **Manual downloads**: search in the slskd UI at `http://your-nas-ip:5030`; results land in `music/slskd/`.
- **Sharing**: slskd shares your library back. The more you share, the better your queue position with other peers.
- **Port forwarding** noticeably improves Soulseek results. If your Proton plan has it, set `PORT_FORWARDING=true` (one switch for gluetun and slskd).

---

## License

GNU GPL v3 — see [LICENSE](LICENSE). Copyright (c) 2026 Quintavalle Pietro.
