# echo360-dl

A CLI for downloading Echo360 course lecture videos at the highest available quality, including every video source (e.g. screen capture and camera) and audio.

## Features

- **All video sources**: lectures with multiple recordings (slides + camera) are saved as separate files.
- **Lossless muxing**: audio is combined with video using `ffmpeg -c copy` — no re-encoding.
- **Resumable**: already-downloaded files are skipped on re-runs.
- **No browser automation**: reads your logged-in Echo360 session cookie directly from Chrome, Brave, Edge, Chromium, Arc, or Firefox.

## Installation

### Prerequisites:
- Requires [uv](https://docs.astral.sh/uv/getting-started/installation/) and `ffmpeg` (`brew install ffmpeg` on macOS).

### Install:
```bash
uv tool install https://github.com/proulxdev/echo360-dl/archive/refs/heads/main.zip
```
### Update:
```bash
uv tool upgrade echo360-dl
```
### Uninstall:
```bash
uv tool uninstall echo360-dl
```

## Usage

Log in to https://echo360.org in your browser first, then pass one or more course section URLs:

```bash
echo360-dl https://echo360.org/section/<uuid>/home
```

### Multiple courses:
```bash
echo360-dl <course-url-1> <course-url-2> -o ./lectures
```

### List lessons without downloading:
```bash
echo360-dl --list <course-url>
```

### Options:
- `-o, --out DIR` — output directory (default: `./lectures`; each course gets its own folder).
- `-t, --threads N` — parallel download threads (default: 16).
- `--list` — list lessons and available video sources only.
- `--browser NAME` — browser to read the session cookie from (`auto`, `chrome`, `brave`, `edge`, `chromium`, `arc`, `firefox`).
- `--cookie VALUE` — explicit cookie (`'PLAY_SESSION=...'` or path to a JSON cookie list) instead of reading the browser.
- `--no-skip` — re-download existing files.

> **Note:** Files are named `<date> - <lecture title>.mp4`, with a ` [sourceN]` suffix when a lecture has multiple video sources.

> **Note:** The session expires periodically. If you get 401/403 errors, log in to https://echo360.org again in your browser and re-run. On macOS, approve the keychain prompt the first time so the cookie can be decrypted.
