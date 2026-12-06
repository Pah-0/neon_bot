# status-site

Small Go engine for a public bot uptime page. It serves the static page
(`static/index.html`, embedded in the binary) and proxies the bot's status API,
so the bot itself never has to be exposed.

## Requirements

The bot needs the status API enabled:

```
STATUS_API_PORT=8080
#STATUS_API_HOST=0.0.0.0
```

## Run

```bash
cd status-site
go build -o status-site .
ADDR=:8090 BOT_STATUS_URL=http://127.0.0.1:8080 ./status-site
```

With Docker it is part of `docker-compose.yml` as the optional `status`
profile, and `BOT_STATUS_URL` already points at the bot container
(`http://neon-bot:$STATUS_API_PORT`). Start it with one of the bot profiles:

```bash
docker compose --profile sqlite --profile status up -d
docker compose --profile postgres --profile status up -d
```

The page is published on `127.0.0.1:${STATUS_PAGE_PORT:-8090}`, so nginx on the
host can proxy it; a containerised nginx can target `http://neon-status:8090`
over the compose network instead.

| Variable             | Default                 | Meaning                                   |
| -------------------- | ----------------------- | ----------------------------------------- |
| `ADDR`               | `:8090`                 | Address the page listens on               |
| `BOT_STATUS_URL`     | `http://127.0.0.1:8080` | Base URL of the bot's status API          |
| `PROFILE_CACHE_TTL`  | `5m`                    | How long a pushname/picture is reused     |

## Endpoints

- `GET /` — the page
- `GET /api/status` — pass-through of the bot's `/status`
- `GET /api/profile` — pushname and profile picture (`picture` is a data URL).
  Cached for `PROFILE_CACHE_TTL`; if a refresh fails the last good copy is
  served with `X-Cache: stale`.
- `GET /health` — the bot's health status (503 while the bot is disconnected,
  502 if the bot is unreachable)

## nginx

`nginx.conf` is a ready site config for a host nginx in front of the page
(`127.0.0.1:8090`), using `qiqi.status.pah-0.online` as the server name:

```bash
sudo cp status-site/nginx.conf /etc/nginx/sites-available/status-site
sudo ln -s /etc/nginx/sites-available/status-site /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

Point a DNS `A` record (`qiqi.status` → server IP) at the host first, then add
the certificate:

```bash
sudo certbot --nginx -d qiqi.status.pah-0.online --redirect
```

