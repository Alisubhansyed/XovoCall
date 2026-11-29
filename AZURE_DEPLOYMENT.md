# Deploying XovoCall to Azure App Service

XovoCall runs as one Docker container (supervisord starts `agent.py` and the
FastAPI dashboard on port 8000). The image is built by GitHub Actions and
published to GitHub Container Registry; Azure App Service pulls it and serves
it on the free `*.azurewebsites.net` domain.

## 1. Build the image
Every push to `main` runs `.github/workflows/docker-ghcr.yml`, which pushes
`ghcr.io/alisubhansyed/xovocall:latest`. After the first run, open the package
on GitHub (Profile → Packages → xovocall → Package settings) and set
visibility to **Public** so Azure can pull it without credentials.

## 2. Create the Web App
Azure Portal → Create a resource → **Web App**
- Name: `xovocall` → URL `https://xovocall.azurewebsites.net`
- Publish: **Container**, OS: **Linux**, Region: e.g. Central India
- Pricing plan: **B1** recommended (F1 Free works for the dashboard but has
  1 GB RAM, a 60 CPU-minute daily quota and no Always On, so the LiveKit
  agent worker will be unreliable)
- Container: Image source **Other container registries**, Access **Public**,
  Server `https://ghcr.io`, Image `alisubhansyed/xovocall:latest`

## 3. Configure settings
Web App → Settings → Environment variables, add:
- `WEBSITES_PORT` = `8000`
- every key from `.env.example` (LiveKit, OpenAI, Sarvam, Cal.com, Supabase,
  Telegram, VoBiz, DEFAULT_TRANSFER_NUMBER)

On B1 or higher also turn on Configuration → General settings → **Always On**.

## 4. Redeploy after code changes
Push to `main`, wait for the Action to finish, then Web App → Restart
(or enable Continuous deployment in Deployment Center).
