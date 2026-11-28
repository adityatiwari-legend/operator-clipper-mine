# Contributing

Thanks for helping. Keep changes small and focused.

1. Open an issue first for anything large, so we can agree on the approach.
2. Fork the repository and work on a branch.
3. Set up with the installer for your system (`./install.sh` or `install.bat`), then run `python -m clipper doctor`.
4. Run the tests with `python -m pytest tests -q` before you open a pull request. Add a test for a bug you fix when you can.
5. Keep it cross-platform. Do not hard-code macOS or Windows paths, and test the parts that touch ffmpeg, paths, the keychain or subprocesses on the system you use, and say which in the pull request.
6. Never commit secrets, tokens, `config.toml`, `data/`, `models/` or media you do not have the right to share.
7. Do not add promotional links to generated text, and do not add features whose purpose is to bypass a platform's rules.
8. Write plain, specific documentation. No promises about views or earnings.

By contributing you agree that your contribution is licensed under GPL-3.0, the license of this project.

Security problems go to the address in [SECURITY.md](SECURITY.md), not to a public issue.
