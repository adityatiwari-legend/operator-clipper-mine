# Command line reference

Run these from the project folder. The examples use `python` to mean the virtual environment's Python. On macOS that is `.venv/bin/python`. On Windows that is `.venv\Scripts\python`. If you activated the environment, plain `python` works.

## Start, stop and check

| What | Command |
|---|---|
| Start the watcher and the review page together, and open the browser | `python -m clipper start` (or double-click `start.command` on macOS, `start.bat` on Windows) |
| Start only the watcher | `python -m clipper watch` |
| Start only the review page | `python -m clipper review` |
| Stop it | Press Ctrl+C in its terminal and wait for "stopped cleanly" |
| What is running, who is live, what was made, queued and posted | `python -m clipper status` |
| Check your setup. It tells you exactly what is missing, with OK, WARN or FAIL and a one line fix for each | `python -m clipper doctor` (add `--ci` to skip the AI, account, stream and port checks and fail only on FAIL) |
| Download and verify the two MediaPipe models | `python -m clipper models` |
| Offline end to end check on a made-up stream: cut a clip, watermark it, build the upload bodies, open the review page. No AI, no accounts, no network | `python -m clipper selftest` |
| Watch the log | `tail -f data/logs/clipper.log` on macOS, `Get-Content data\logs\clipper.log -Wait` in PowerShell |

The review page listens on 127.0.0.1 only. The link it prints ends with `?key=...`, which holds your local access key. `python -m clipper review --rotate-key` makes a new key and ends old links. `--port 8766` changes the port and `--no-open` stops it opening the browser.

## Watching streams

| What | Command |
|---|---|
| Watch specific links instead of the configured streams | `python -m clipper watch --stream <link> --stream <link>` |
| Turn on auto posting for this run | `python -m clipper watch --autopost` |
| Check what each stream link resolves to and who is live | `python -m clipper sources` |
| See a chat's speed for two minutes | `python -m clipper test-chat <stream link> --seconds 120` |
| Try the whole pipeline on a local video file | `python -m clipper test-cut <file> --at 60 --layout stack` (layouts: stack, headline, meme, crop, blur) |

Streams are normally added in Settings > Streams, and the running clipper picks the change up within about ten seconds.

## Past streams

| What | Command |
|---|---|
| Clip a past stream (YouTube video, Twitch VOD or Kick video) | `python -m clipper vod <link> --name "Name" --lang en --start 01:10:00 --end 02:00:00 --max-clips 10` |
| Choose a niche pack for it | add `--niche podcast` (gaming, gta6, irl, podcast, events, custom, or your own) |
| Run it now instead of queueing it for the running clipper | add `--now` |
| List or cancel jobs | `python -m clipper vod --list` and `python -m clipper vod --cancel <job id>` |

## Review, post and reject

| What | Command |
|---|---|
| List every clip with status and score | `python -m clipper list` |
| Post one clip to a YouTube account | `python -m clipper post <clip id> --account <account id>` |
| Post the best waiting clips once, within each account's limits | `python -m clipper post --all` (add `--dry-run` to only look) |
| Reject a clip | `python -m clipper reject <clip id>` |

## Instagram

| What | Command |
|---|---|
| Check the token, days left and your publishing quota. It never prints the token | `python -m clipper ig-check` |
| Show what would be sent for a clip, without posting | `python -m clipper post-ig <clip id> --dry-run` |
| Post one clip as a Reel | `python -m clipper post-ig <clip id>` |
| See the autopost order and why clips are held | `python -m clipper post-ig --all --dry-run` |

## YouTube sign-in

Connecting a YouTube account is normally done in Settings > Accounts. The command line version is `python -m clipper auth`. See [SETUP_YOUTUBE.md](SETUP_YOUTUBE.md).

## Trend research

| What | Command |
|---|---|
| Run it now with Claude | `python -m clipper trends` |
| Look only, no Claude, nothing written except data files | `python -m clipper trends --no-ai` |
| Keep the new playbook as a proposal | `python -m clipper trends --review` |
| Apply or discard the pending proposal | `python -m clipper trends --apply-proposal` and `--discard-proposal` |
| Restore the newest playbook backup | `python -m clipper trends --revert` |
| Show the watchlist, pending proposal and last run | `python -m clipper trends --list` |
| Add or remove a watched channel | `python -m clipper trends --watch-add @handle` and `--watch-remove @handle` |

## Export for other apps

| What | Command |
|---|---|
| Copy clips and ready-to-paste captions to a folder | `python -m clipper export` or `python -m clipper export <id> <id>` |
| Choose the folder | add `--dest <folder>` |

## Where files live

- Settings changed in the review page are stored in `data/settings.json` and `data/streams.json`. Delete them to go back to plain `config.toml`.
- Every clip lives in `data/clips/<clip id>/clip.mp4`, next to the frames the AI saw and its analysis.
- Secrets are in the operating system keychain, not in these files.
