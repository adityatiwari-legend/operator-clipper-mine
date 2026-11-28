# Frequently asked questions

## Is it free?

The software is free and open source under GPL-3.0. The services it uses may cost money: Anthropic usage for the AI judge, and your own platform API quotas. See the Costs section of the README.

## Can I clip any streamer?

Only if you have permission. Clip your own content, content from creators who allow it, or content you are clipping inside a clipping campaign that gives you the right to do so. The tool grants you no rights to anyone's content, and you are responsible for following the terms of YouTube, Instagram, Twitch and Kick.

## Does it post by itself?

Only if you switch an account to auto mode. New accounts start in manual mode: clips wait on the review page until you post them. Auto mode follows per-account limits for posts per day, spacing, quiet hours, maximum clip age and minimum score.

## Which platforms does it watch and post to?

It watches Twitch, YouTube and Kick, and other sites that streamlink supports with audio detection only. It posts to YouTube Shorts and Instagram Reels. You can export clips and captions for other apps with `python -m clipper export`.

## Where is my data?

On your computer, in the `data/` folder: the database, recordings, clips and your settings. Secrets (Google client, YouTube sign-ins, Instagram tokens, API keys) are in the operating system keychain. The review page listens on 127.0.0.1 only and needs a local access key.

## What leaves my computer?

Moments you send to the AI (text, transcripts, and frames if enabled) go to Anthropic through Claude Code or the API. Uploads go to YouTube and Instagram. Trend research calls the YouTube Data API and reads public channel feeds. Chat is read anonymously from the platforms. Nothing is sent to the authors of this project.

## Do I need a Claude subscription?

You need either a Claude Code login or an Anthropic API key. See [SETUP_AI.md](SETUP_AI.md).

## Why does the YouTube login stop working after a week?

Your Google OAuth app is in Testing status. Publish it to Production in the Google Cloud console and sign in again. See [SETUP_YOUTUBE.md](SETUP_YOUTUBE.md).

## What is the brain score?

Each clip is scored on nine dimensions: hook, emotion, surprise, humor, clarity, payoff, talkability, shareability and rewatch. The weights depend on the niche pack. It helps you sort clips. It is not a prediction of views.

## Why are there no links in descriptions?

By design. Generated descriptions contain no promotional links. Add your own only if the platform rules and your permissions allow it.

## Sound effects and music

The repository has no sound files. You can add your own. See `assets/sfx/README.md`.

## Does it work on Linux?

It is best effort. The main tests are on macOS and Windows. Hardware video encoding is platform specific, and the clipper falls back to software encoding when it fails.

## How do I report a bug or a security problem?

Bugs: open an issue with your operating system and the output of `python -m clipper doctor` with secrets removed. Security problems: see [SECURITY.md](../SECURITY.md), and do not post them publicly.
