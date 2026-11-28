# Watermarks

A watermark is a short line of text burned into the clip at the moment it is posted. It exists so people can find the account that made the clip.

## How it works

- The watermark is applied at post time, per account. The master clip file is never changed.
- For each post the clipper renders a copy of the clip with the text and uploads that copy. The copy is cached next to the clip in a `wm` folder, so posting the same clip again with the same settings does not render it twice.
- Because it is applied per account, the same clip can carry one name on YouTube and another on Instagram.

## Settings

Open Settings > Watermark. The same keys exist in `config.toml` under `[watermark]`.

| Setting | Meaning |
|---|---|
| Enabled | Turns watermarking on or off. It is off by default. |
| Text | The default text for accounts without their own. Empty means use the account handle. |
| YouTube text, Instagram text | Text for every account of that platform that has no text of its own. |
| Style | `drift` moves slowly through the middle band of the frame, `center` stays fixed, `low` sits lower, just above the usual caption area. |
| Opacity | 0.1 to 0.6. |
| Size | small, medium or large. |

Each account can also have its own text or have the watermark switched off in its account settings. The page shows what each account will show.

## Which text an account gets

The first of these that is not empty:

1. The account's own text.
2. The text set for its platform.
3. Its handle.
4. The default text.
5. The account name.

The text is cut at 40 characters.

## Where it sits

The watermark is placed in the middle band of the vertical frame, below the hook text and above the captions, and away from the bottom area that Instagram and YouTube cover with their own buttons and captions.

## Notes

- Use your own name or handle. Do not put another person's name or a promotional link in it.
- Each watermarked copy is a full re-encode of the clip. With many accounts this adds some render time.
- The cached copies can be deleted at any time. They are rebuilt when needed.
