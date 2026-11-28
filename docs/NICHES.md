# Niche packs

A niche pack is a small folder that holds everything specific to one kind of clipping, so it does not live in the code. The AI examples, themes, title keyword and hashtags, caption rules, clip length limits, detection weights, the starter playbook and the trend research queries are all in the pack.

## Built-in packs

| Pack | For |
|---|---|
| `gaming` | Live streams of any game. The complete reference pack: every key a pack can set is in `niches/gaming/pack.toml`. |
| `gta6` | A sub pack of gaming for GTA 6 streams. It extends gaming and lists only what differs. |
| `irl` | Walking and travel streams, Just Chatting and street interactions. |
| `podcast` | Podcasts, interviews and talk shows, where the value is in what is said. |
| `events` | Sports, concerts, esports and conferences. |
| `custom` | A neutral starting point for anything else. |

## How a pack is chosen

- A stream or past stream job can name a niche. In Settings > Streams and Past streams the Niche dropdown does this. The default is Auto.
- With Auto, the stream's category and title are tested against each pack's `[match]` regular expressions. If nothing matches, the default niche is used. The default is set in `config.toml` under `[niche] default`, or in Settings > Niches.

## Files in a pack

```
niches/<id>/pack.toml    the settings
niches/<id>/playbook.md  the starter "what is working now" text (optional)
```

The live playbook is data, not code. It is copied to `data/playbooks/<id>.md` the first time the pack is used. The daily trend research rewrites that copy, and you can edit it in Settings > AI. The AI prompt uses only the first part of it, around 3500 characters.

## Pack sections

A pack can set these tables. Anything you leave out is inherited:

- `[pack]` id, name, description and `extends`.
- `[match]` `category_regex` and `title_regex` for auto detection.
- `[clip]` `min_seconds`, `max_seconds` and a `target` sentence the AI reads.
- `[layout]` the default layout.
- `[detect]` how much to trust chat, audio and periodic first-look windows.
- `[ai]` the persona and wording the AI uses, what counts as a good moment, what to skip, example titles and themes.
- `[seo]` the keyword, hashtags and tags put in titles and descriptions.
- `[export]` Instagram hashtags.
- `[captions]` phrases that caption line breaks never split.
- `[research]` seed search queries, topic keywords and categories for trend research.
- `[brain]` the weights of the nine scoring dimensions. They are normalised to add up to 1.
- `[senses]` the weights of the detection signals (chat, loudness, sound events, face, motion, speech).

Tables merge key by key. Lists and text replace the parent's value. Every pack is merged over a minimal built-in base, so a hand-written pack only needs the keys it wants to change.

## Make a custom pack

1. Copy `niches/custom` to `data/niches/<your-id>/`. The id may use lowercase letters, digits, dashes and underscores, up to 40 characters.
2. Edit `pack.toml`. Start with `[pack]`, `[ai]` (persona, `what_counts`, themes), `[clip]` and `[export]`. Delete the keys you do not want to change.
3. Optionally add `playbook.md` with a few lines on what works in your niche.
4. To base it on another pack, set `extends = "gaming"` (or any id) in `[pack]` and list only the differences.
5. Open Settings > Niches. Your pack appears in the list and in the Niche dropdowns. If it does not, check `data/logs/clipper.log` for a message about the pack file.

A pack in `data/niches/` with the same id as a built-in pack overrides the built-in one. `data/` is not part of the repository, so your packs stay private unless you share them.

## Tips

- Write `what_counts` as one concrete sentence a stranger would agree with. The AI follows it closely.
- Keep example titles in the voice you actually want, and vary their structure.
- Put your channel's own words in `[seo]` rather than in the code.
- Keep `seed_handles` in `[research]` to channels you are allowed and happy to study. They are only used to read public data.
