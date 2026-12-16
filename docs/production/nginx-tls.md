# AOS Nginx and TLS deployment

## Public DNS

Create A/AAAA records pointing to the Hetzner server:

- `AOS_API_DOMAIN`
- `AOS_MAPS_DOMAIN`
- `AOS_LIVEKIT_DOMAIN`
- `AOS_MINIO_DOMAIN`

Do not expose Nominatim, Valhalla, Qdrant, translation, or the MinIO console publicly.

## Firewall

Allow:

- TCP 22 for SSH, restricted where possible
- TCP 80 and 443 for Nginx and certificate issuance
- TCP 7881 for LiveKit RTC fallback
- UDP 7882 for LiveKit media

Keep Docker service ports 6333, 8002, 8080, 8081, 8100, 9100, and 9101 bound to `127.0.0.1`.

## Install packages

```bash
sudo apt update
sudo apt install -y nginx certbot gettext-base
```

## Configure

```bash
cp .env.example .env
nano .env
chmod +x infra/nginx/*.sh
```

Set real domains, secrets, server IP, image digests, and `/home/aos/frappe-bench` path.

## Start internal services

```bash
docker compose config
docker compose up -d
```

Confirm local upstreams:

```bash
curl -f http://127.0.0.1:8080/styles/aos/style.json
curl -f http://127.0.0.1:7880
curl -f http://127.0.0.1:9100/minio/health/live
curl -f http://127.0.0.1:8002/status
curl -f 'http://127.0.0.1:8081/status?format=json'
```

## Issue certificates

Ensure DNS has propagated and ports 80/443 are reachable:

```bash
./infra/nginx/issue-certificates.sh
```

## Install Nginx configs

```bash
./infra/nginx/install.sh
```

## Verify

```bash
curl -f https://${AOS_MAPS_DOMAIN}/healthz
curl -I https://${AOS_API_DOMAIN}/api/method/ping
curl -f https://${AOS_MINIO_DOMAIN}/minio/health/live
openssl s_client -connect ${AOS_LIVEKIT_DOMAIN}:443 -servername ${AOS_LIVEKIT_DOMAIN} </dev/null
```

## Automatic renewal

Certbot normally installs a systemd timer. Confirm it:

```bash
systemctl list-timers | grep certbot
sudo certbot renew --dry-run
```

Add a deploy hook if Nginx is not automatically reloaded:

```bash
sudo install -d /etc/letsencrypt/renewal-hooks/deploy
printf '#!/bin/sh\nsystemctl reload nginx\n' | sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
```

## LiveKit client URL

Use:

```text
wss://<AOS_LIVEKIT_DOMAIN>
```

The TCP fallback port `7881` and configured UDP range bypass Nginx and must remain open in the firewall.

### Browser CORS ownership

The AOS Maps origin serves immutable PMTiles and the small basemap publication pointer from private object storage. The Maps Nginx origin strips any upstream `Access-Control-Allow-Origin` header and emits one canonical wildcard header. Do not remove `proxy_hide_header Access-Control-Allow-Origin;` from the `/basemap/` proxy location; duplicate wildcard headers are accepted by `curl` but rejected by browsers.

## API access-log privacy

The API HTTP and HTTPS virtual hosts write structured JSON to `/var/log/nginx/aos-api.access.log` using `aos_api_private`. The HTTP-context policy is installed as `/etc/nginx/conf.d/aos-api-access-log.conf`. It records generated request IDs, bounded operation and method labels, timestamps, status, bytes and timing. It does not record raw paths, query strings, request lines, bodies, referrers, user-agent strings, client IP addresses, forwarded identities or credentials. Unknown operations are classified with fixed fallback labels. ACME challenge access logging remains disabled; other virtual hosts are unchanged. Rate limiting and proxy headers are unchanged.

Verify `nginx -t`, controlled reload, application health, and synthetic query/path/header markers absent from access logs while the expected operation records remain present. Restrict log access and retention. Existing logs are not rewritten or deleted by this change. Nginx error logs, malformed requests handled before API virtual-host selection, framework/provider logs and external proxy/CDN logs require separate privacy review; this access-log format is not a guarantee about those surfaces. Do not disable diagnostic error logging indiscriminately.
