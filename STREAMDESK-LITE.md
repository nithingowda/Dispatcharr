# Streamdesk Lite

Streamdesk Lite runs the Dispatcharr fork in all-in-one mode with one uWSGI worker and one Celery execution slot by default. PostgreSQL, Redis, and Celery run inside the same container. This profile prioritizes lower baseline memory on a Raspberry Pi. Playlist refreshes, EPG imports, and DVR jobs still use the built-in worker.

## Install

```sh
git clone -b streamdesk-lite https://github.com/nithingowda/Dispatcharr.git streamdesk-lite
cd streamdesk-lite
docker compose -f docker/docker-compose.streamdesk-lite.yml up -d --build
```

Open `http://<raspberry-pi-ip>:9193`. The first build uses the fork's Dockerfile and builds its frontend. If 9193 is in use, prefix the Compose command with `STREAMDESK_PORT=9194` or set that value in this checkout's `.env` for subsequent runs. Streamdesk Lite has its own Docker project and data volume. To migrate from Dispatcharr, use its Backup and Restore interface with a compatible backup. Back up DVR files separately if your Dispatcharr backup excludes them.

## Streaming and memory

- Select **Redirect** in **Settings → Streaming → Stream Settings** for direct playback when the player can reach the provider. Redirect takes playback traffic off the Pi. Select **Proxy** when the Pi needs to relay the stream. Check channel overrides for streams that need a different profile.
- Start with one Celery execution slot. Set `CELERY_MAX_WORKERS=2` in `.env` and rerun Compose if background imports or DVR regularly wait behind other jobs. Increase `UWSGI_WORKERS` if needed for concurrent web and proxy traffic.
- Compose caps container stdout and stderr logs at two 5 MB files. Dispatcharr manages its own logs and recordings in the data volume.
- Run `docker stats --no-stream` after startup and during a guide refresh or playback. Memory varies with the sources, clients, and recording workload.
