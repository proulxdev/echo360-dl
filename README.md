# echo360-dl

Download lecture videos from Echo360 course sections you have access to, at the
highest available quality, with every video source (e.g. screen capture + camera)
saved as its own MP4 with audio.

## Requirements

- Python 3.10+ and [uv](https://docs.astral.sh/uv/)
- `ffmpeg` and `ffprobe` (used only to mux audio/video with `-c copy`, never to re-encode)
  - macOS: `brew install ffmpeg`
  - Debian/Ubuntu: `sudo apt install ffmpeg`

## Install

```sh
uv tool install . --with cryptography
```

(The package itself only depends on `requests`; `cryptography` is optional and
only needed to decrypt the `PLAY_SESSION` cookie from Chrome/Brave on macOS.)

If you want to install straight from this repo:

```sh
uv tool install "git+https://github.com/<you>/echo360-dl.git" --with cryptography
```

## Usage

1. Log in to https://echo360.org in Chrome, Brave, Edge, or Firefox so the
   browser holds a valid `PLAY_SESSION` cookie.
2. Run the command with one or more course section URLs (the URL from your
   browser's address bar, e.g. `https://echo360.org/section/<uuid>/home`):

```sh
echo360-dl https://echo360.org/section/0a0dff30-18de-4150-9a16-1c0bab862935/home
```

Pass multiple course URLs to download several courses in one run:

```sh
echo360-dl \
  https://echo360.org/section/0a0dff30-18de-4150-9a16-1c0bab862935/home \
  https://echo360.org/section/ab87715f-9824-4e2f-9fba-e4522f40a6fc/home \
  -o ./lectures
```

### Options

| Option | Description |
| --- | --- |
| `-o, --out DIR` | Output directory (default: `./lectures`). Each course gets a subfolder named `COURSE - Title`. |
| `-t, --threads N` | Parallel segment download threads (default: 16). |
| `--list` | List lessons and their available video sources without downloading. |
| `--browser NAME` | Browser to read the Echo360 cookie from: `auto`, `chrome`, `brave`, `edge`, `chromium`, `arc`, `firefox` (default: `auto`). |
| `--cookie VALUE` | Explicit cookie instead of reading the browser: a raw header such as `'PLAY_SESSION=...'`, or a path to a JSON list of `{name, value}` cookies. You can also set the `ECHO360_PLAY_SESSION` environment variable, or save the raw header in `~/.config/echo360-dl/cookie`. |
| `--no-skip` | Re-download files that already exist. |
| `--version` | Show the version. |

### Output layout

```
lectures/
  COMPSCI 589 - Machine Learning/
    2026-09-08 - Lecture 01 - Introduction to ML. Syllabus [source1].mp4
    2026-09-08 - Lecture 01 - Introduction to ML. Syllabus [source2].mp4
    ...
```

- When a lecture has two video sources (for example a slide capture and a room
  camera), each source is saved as a separate file with a `[sourceN]` suffix.
- Audio is downloaded once per lecture from Echo360's shared audio rendition and
  muxed into every source with `ffmpeg -c copy` (no re-encoding).
- Already-downloaded files are skipped on re-runs; files missing an audio track
  are remuxed in place.

## How it works

Echo360's web player loads the lecture metadata as a JSON payload in the
`/lesson/<id>/classroom` page (`video.playableMedias`). The tool reads that
payload, picks the highest-resolution HLS variant for every source, and
downloads the fragmented MP4 byte ranges in parallel using HTTP Range requests
on the signed CDN URLs. No browser automation is needed — only the logged-in
session cookie.

## Notes / limitations

- The login session expires periodically; if requests start failing with 401/403
  or "player payload not found", log in to echo360.org again in your browser
  and re-run.
- On macOS, reading the browser cookie requires approving a keychain prompt the
  first time your terminal runs the command. If you deny it (or the browser
  isn't decrypted automatically), pass the session cookie explicitly with
  `--cookie 'PLAY_SESSION=...'`, `ECHO360_PLAY_SESSION=...`, or
  `~/.config/echo360-dl/cookie`.
- Only sections your account can access are downloadable.
- Cookies are read locally from your own browser profile and are only sent to
  `echo360.org` and its `content.echo360.org` CDN.
- `--list` is handy to check which lectures/sources exist before starting a long
  download.
