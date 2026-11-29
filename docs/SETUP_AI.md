# Connect the AI

The clipper uses Claude to judge each candidate moment, choose where the clip starts and ends, and write the title, description and on-screen text. Choose one of two ways to connect it in Settings > AI.

## Option 1: Claude Code

Uses your own Claude Code login. Usage counts against the limits of your own Claude plan.

1. Install Node.js if you do not have it, then run `npm install -g @anthropic-ai/claude-code`.
2. Run `claude` once in a terminal and sign in.
3. In the clipper, open Settings > AI and choose Claude Code. `python -m clipper doctor` also reports whether the `claude` command was found.

## Option 2: Anthropic API key

Paste your own key from https://console.anthropic.com/ into Settings > AI and press Save. Usage is billed per use by Anthropic, to your key. The key is stored in your operating system keychain (or a restricted file if there is no keychain) and is never shown again. Set a spending limit in the Anthropic console if you want a hard cap.

The "How the clipper talks to the AI" control has four choices: Auto (Anthropic key -> Vultr key -> Claude Code), Claude Code, API key (Anthropic), and Vultr. Pick the model for the API key there too: Opus 5.5 is recommended, Sonnet 5.5 and Haiku 5.5 cost less. Press Test AI to make one tiny call and see that it works. You can also set the `ANTHROPIC_API_KEY` environment variable instead; the clipper only reads it.

## Option 3: Vultr Serverless Inference API key

Paste your Vultr Serverless Inference key from the Vultr customer portal into **Settings > AI > Vultr Serverless Inference API key** and press **Save & fetch models**. The clipper verifies the key against `https://api.vultrinference.com/v1/models`, loads all available chat models on your account automatically into the **Model for Vultr** dropdown, and switches the AI backend to Vultr. You can also pass `VULTR_INFERENCE_API_KEY` via environment variable. If a selected Vultr model is text-only and rejects image inputs, the clipper automatically falls back to text-only analysis (transcript, chat, and audio/sensor timeline).

## What gets sent

For each candidate moment the clipper sends text such as the stream title, category, a chat summary, a transcript with timestamps and a sensor timeline, plus a contact sheet of frames when frames are enabled. It does not send your keys or tokens.

## If the AI is unavailable

If the AI is off, fails or times out, the clipper falls back to a heuristic range and templated text instead of losing the moment. You can review and edit those clips as usual.

## Keeping usage under control

- Watch fewer streams at a time, and use the niche pack that fits each stream.
- Raise the minimum number of chat messages for a spike on very large chats.
- Turn frames off if you want smaller requests.
- For past streams, use `--max-clips` and a time range.

## Playbook

The playbook is a plain text file inserted into the AI prompt as "what is working now". The daily trend research rewrites it, and you can edit it by hand in Settings > AI. Older versions are backed up first. See [NICHES.md](NICHES.md).
