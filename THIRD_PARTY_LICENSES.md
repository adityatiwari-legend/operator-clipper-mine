# Third party licenses

Operator Clipper itself is licensed under GPL-3.0 (see `LICENSE`). It uses the components below. None of them is modified or redistributed in this repository except where stated. License information was checked against each package's PyPI metadata for the pinned versions in `requirements.txt`.

## Python packages (installed with pip)

| Package | Pinned version | License |
|---|---|---|
| streamlink | 8.6.3 | BSD-2-Clause |
| Pillow | 13.0.0 | MIT-CMU (the Historical Permission Notice and Disclaimer) |
| numpy | 2.5.5 | BSD-3-Clause, with parts under 0BSD, MIT, Zlib and CC0-1.0 |
| websockets | 17.4 | BSD-3-Clause |
| google-api-python-client | 2.202.0 | Apache-2.0 |
| google-auth-oauthlib | 1.5.0 | Apache-2.0 |
| google-auth-httplib2 | 0.4.4 | Apache-2.0 |
| keyring | 25.7.0 | MIT |
| mediapipe | 1.2.3 | Apache-2.0 |

These packages have their own dependencies, each under its own license. Run `pip show <package>` or `pip-licenses` in your virtual environment to list them. If `requirements.txt` changes, this list must be updated.

## Models (downloaded, not bundled)

`python -m clipper models` downloads two MediaPipe models into `models/` on your machine. They are not part of this repository.

| File | Use | License |
|---|---|---|
| `face_landmarker.task` | Face expression reading | Apache-2.0 |
| `yamnet.tflite` | Audio event detection (laughter, screams, cheers) | Apache-2.0 |

## Programs you install separately (not bundled)

| Program | Use | License |
|---|---|---|
| FFmpeg | Recording segments, cutting and rendering | LGPL-2.1 or later, or GPL-2.0 or later, depending on the build you install |
| streamlink | Reading live streams (also listed above as a Python package) | BSD-2-Clause |
| whisper.cpp (`whisper-cli`), optional | Transcripts and captions | MIT |
| Claude Code, optional | AI judging with your own login | Anthropic's terms, not open source |

The installers fetch FFmpeg from your system package manager (Homebrew or winget). Its license depends on that build. The clipper runs FFmpeg as a separate program and does not link to it.

## Fonts

The fonts in `assets/fonts` are licensed under the SIL Open Font License 1.1. The license text for each family is in the same folder.

| Files | Copyright holder | License text |
|---|---|---|
| `Anton-Regular.ttf` | The Anton Project Authors | `Anton-OFL.txt` |
| `ArchivoBlack-Regular.ttf` | The Archivo Black Project Authors | `ArchivoBlack-OFL.txt` |
| `Lato-Bold.ttf`, `Lato-BoldItalic.ttf` | tyPoland Lukasz Dziedzic (Reserved Font Name "Lato") | `Lato-OFL.txt` |

If you add or remove fonts, update this table.

## Sound and music

No sound effects or music are bundled. See `assets/sfx/README.md`. Anything you add stays under its own license.

## Services

YouTube Data API, Instagram (Meta) Graph API and the Anthropic API are used through your own accounts and are governed by their own terms of service.
