# Misa Misa pin converter

Turns a Pinterest video pin into a GIF so the Background tab can play it live. Python 3 standard library
plus ffmpeg, no pip packages.

## Endpoints

| Path | Answer |
|---|---|
| `GET /health` | `ok` |
| `GET /convert?url=<pin link>` | `image/gif`, or a plain-text error with a status code |

Status codes: 400 link not allowed, 404 no video on the pin, 413 too large, 429 rate limit,
502 source or ffmpeg failed, 503 server busy, 504 conversion timed out.

## What it protects itself with

- Only `https` links on pinterest, pin.it and pinimg.com. Every redirect hop is re-checked, and a host that
  resolves to a private or loopback address is refused.
- Rate limit per client IP (`RATE_PER_MIN`, default 10), at most `MAX_JOBS` ffmpeg runs at once,
  size caps on the page, the source video and the GIF, and timeouts on every network call and on ffmpeg.
- Finished GIFs are cached by pin id, so each pin is converted once. The cache is trimmed to
  `CACHE_MAX_MB`, oldest first.

## Run it

Docker (any VPS or container host):

    docker compose up -d --build

Without Docker (needs Python 3.9+ and ffmpeg on PATH):

    python server.py

### Free hosts (Koyeb, Render)

Both build the `Dockerfile` from a GitHub repo. Put the contents of this folder at the root of the repo:

    cd converter
    git init
    git add .
    git commit -m "pin converter"
    git branch -M main
    git remote add origin https://github.com/<you>/<repo>.git
    git push -u origin main

Koyeb: new Web Service, GitHub source, builder Dockerfile, instance Free, port 8080 (HTTP), health check path
`/health`. Environment: `MAX_JOBS=1`, `FFMPEG_TIMEOUT=240`, `TRUST_PROXY=1`.

Render: new Web Service, GitHub repo, language Docker, instance type Free. Render sets its own `PORT`, which
the server reads. Environment: `MAX_JOBS=1`, `FFMPEG_TIMEOUT=240`. Health check path `/health`.

A free service has no persistent disk, so the cache starts empty after every restart. Render's free service
also sleeps after 15 idle minutes and takes about a minute to wake.

Put it behind HTTPS (Caddy, nginx, or your host's TLS proxy). Roblox executors can usually call plain http,
but a public service should be https. Behind a proxy keep `TRUST_PROXY=1`, so the rate limit sees the
real client address. Without a proxy set it to `0`, or anyone can dodge the limit with a forged header.

All settings are environment variables, listed at the top of `server.py`.

## Point the script at it

In `MisaMisa.lua`, set `CONVERTER_URL` (search for `FILL:`) to your address, for example
`https://pins.example.com`, before you publish. Users can also paste a server into the Background tab's
Converter box, which overrides it.

Order the script tries for a video pin: the converter, then the Pin Helper on the user's own PC, then the
still preview with a status line saying why.

## Check it

    curl https://pins.example.com/health
    curl -o t.gif "https://pins.example.com/convert?url=https%3A%2F%2Fwww.pinterest.com%2Fpin%2F<id>%2F"
