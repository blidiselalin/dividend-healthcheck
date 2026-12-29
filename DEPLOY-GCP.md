# Deploy DividendScope on Google Cloud

For a local install, follow the [README](README.md). For hosting, use a dedicated Ubuntu Compute Engine VM with a persistent disk, Docker Compose, and a DNS record for the VM. Allow HTTP and HTTPS for Caddy and connect to the VM through your usual SSH route.

## First deployment

On the VM, run the bootstrap script to install Docker and clone the project.

```bash
curl -fsSL https://raw.githubusercontent.com/blidiselalin/dividend-healthcheck/main/deploy/gcp/vm-bootstrap.sh -o /tmp/dividendscope-bootstrap.sh
bash /tmp/dividendscope-bootstrap.sh
```

Reconnect to apply Docker group membership. In the checkout, copy the configuration examples.

```bash
cd ~/dividend-healthcheck
cp -n .env.example .env
cp -n .streamlit/secrets.toml.example .streamlit/secrets.toml
```

1. Set a unique URL-safe `POSTGRES_PASSWORD` in `.env`. Use the existing role password for an initialized database.
2. Configure Google OAuth and the invite/admin lists in `.streamlit/secrets.toml`. Use `https://app.example.com/oauth2callback` in both Google and the file, replacing `app.example.com` with your domain. Keep `DIVIDENDSCOPE_AUTH_DISABLE=0`.
3. Start the app, configure Caddy for your domain, and check HTTPS.

```bash
./scripts/update_cloud_docker.sh --no-pull
sudo DOMAIN=app.example.com ./deploy/gcp/setup-https-caddy.sh
curl -fsS https://app.example.com/_stcore/health
```

Caddy serves HTTPS on port 443. Compose binds Streamlit and PostgreSQL to the VM loopback interface.

## Updates

On the VM, `./scripts/update_cloud_docker.sh` pulls `origin/main` with a fast-forward update. `--no-pull` uses the checkout already on the VM. The updater backs up PostgreSQL and verifies migrations and app health.

To deploy from another computer, configure [deploy.env.example](deploy.env.example) as `deploy.env` with `SSH_HOST` or the GCP connection fields.

| Source | Command |
| --- | --- |
| GitHub `main` | `./scripts/deploy_from_local.sh --git` |
| Local working tree | `./scripts/deploy_from_local.sh --rsync` |
| Prepared patch | `./scripts/deploy_from_local.sh --patch release.patch` |

For GitHub Actions, set `GCP_PROJECT_ID`, `GCP_INSTANCE`, and `GCP_ZONE`. `GCP_SSH_USER` and `GCP_REMOTE_APP_PATH` are optional. The workflow uses its configured Workload Identity provider. [Deploy workflow](.github/workflows/deploy-gcp.yml)

## Data and operations

- The `dividendscope-persistent-data` volume holds PostgreSQL. `docker compose stop` pauses the stack. `docker compose down -v` deletes the volume.
- The updater stores database dumps in `~/dividendscope-backups`. Use `./scripts/docker_volume_status.sh` to inspect the volume.
- Use `./scripts/update_cloud_docker.sh --no-pull --ingest` to populate the shared library, or `--migrate-files` to import legacy data placed under `/data`. [Storage and migrations](.cursor/docs/agents/storage.md)
- PostgreSQL deployments already run a price and history scheduler. Remove any older five-minute or 30-minute price-refresh crontab entries when upgrading. The optional `./scripts/install_hourly_cron.sh` also re-enriches stale market documents.
- For startup issues, run `docker compose ps` and `docker compose logs --tail=100 postgres dividendscope`. For public access, check DNS, Caddy, and the exact Google OAuth redirect.
