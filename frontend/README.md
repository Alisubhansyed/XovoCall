# RapidX AI Next.js frontend

This folder contains the React/Next.js version of the UI that was embedded in `ui_server.py` and `auth.py`. The existing FastAPI service remains the backend for authentication, configuration, analytics, calls, bookings, contacts, phone purchases, and demo links.

## Local development

1. Start the Python backend from the repository root:

   ```powershell
   uvicorn ui_server:app --reload --port 8000
   ```

2. In another terminal, start Next.js:

   ```powershell
   cd frontend
   npm install
   npm run dev
   ```

3. Open `http://localhost:3000`.

Next.js proxies `/api/*`, `/auth/*`, and `/health` to `BACKEND_URL`, which defaults to `http://127.0.0.1:8000`. Copy `.env.example` to `.env.local` to use another backend URL.

## Production

Deploy this folder as the frontend (for example on Vercel) and set `BACKEND_URL` to the public HTTPS URL of the FastAPI service. Keep all provider secrets on the backend; `BACKEND_URL` is deliberately server-only.
