# Security policy

## Reporting a vulnerability

Please report security problems privately by email to reach@theoperatorlogs.com (subject: Security). Do not open a public issue for a vulnerability.

Include what you found, how to reproduce it, and the version or commit. You should get a reply within a few days. We will fix confirmed problems as fast as we reasonably can and credit you if you want to be named.

## Never post secrets

Do not put any of these in an issue, pull request, chat or screenshot:

- access tokens (Instagram, Meta), API keys (Anthropic, YouTube) or Google client JSON files
- the contents of `data/secrets`, `config.toml` if you added secrets to it, or the review page access key (`data/ui_key`, or links that end in `?key=`)
- doctor output you have not read through first

If you posted a secret by mistake, revoke it at once at the provider (Meta, Google Cloud, Anthropic) and make a new one.

## How secrets are handled

Secrets are stored in the operating system keychain (macOS Keychain, Windows Credential Manager), with a restricted local file fallback. The review page listens on 127.0.0.1 only and requires a local access key. Error messages and logs mask known secret values.

## Scope

This policy covers the code in this repository. Problems in YouTube, Instagram, Meta, Google, Anthropic, Twitch or Kick should be reported to those companies.
