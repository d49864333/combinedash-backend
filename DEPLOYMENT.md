# Railway and Vercel deployment

## Railway backend

1. Create a Railway MySQL service and deploy `combined-dashboard_backend` as the
   backend service. The application and migrations currently require MySQL.
2. Provide the Railway MySQL connection values through `MYSQL_URL`, or use
   Railway's `MYSQLHOST`, `MYSQLPORT`, `MYSQLUSER`, `MYSQLPASSWORD`, and
   `MYSQLDATABASE` variables. `DATABASE_URL` is also supported if it uses a
   `mysql://` or `mysql+pymysql://` URL.
3. Set `NODE_ENV=production`, `JWT_SECRET`, and `JWT_REFRESH_SECRET` to distinct
   strong random values. Production startup fails if either JWT key is left at
   its development default.
4. Set `CORS_ORIGINS` to the exact Vercel origin(s), comma-separated if you use
   more than one (for example `https://your-app.vercel.app`). Do not include
   URL paths or a trailing slash.
5. To create the initial platform administrator, set both
   `SEED_SUPERADMIN_EMAIL` and `SEED_SUPERADMIN_PASSWORD`; optionally set
   `SEED_SUPERADMIN_NAME`. Use a unique, strong password. These values are not
   hard-coded or committed. On first startup, the account is created in both
   AR and SMM tables; later starts do not recreate or reset it. If the variables
   are absent, no administrator account is created.
6. Every backend start upgrades the schema to the latest Alembic revision,
   inserts any missing default plans, and checks database connectivity before
   starting the scheduler or accepting traffic. A migration or seed failure
   stops startup instead of reporting a healthy service.

Railway's health check uses `/health`. After deployment, `/docs` exposes the
FastAPI OpenAPI contract. The database and login endpoints require valid
Railway configuration and cannot be verified against a live database from the
local workspace.

## Vercel frontend

1. Create a Vercel project rooted at `combined-dashboard_frontend` and use the
   default Vite build (`npm run build`).
2. Set `VITE_API_BASE_URL` to the Railway backend's public origin only, such as
   `https://your-backend.up.railway.app` (no `/api` suffix).
3. The application derives the AR, SMM, and Socket.IO URLs from that base URL.
   If you override `VITE_AR_API_URL`, `VITE_SMM_API_URL`, or
   `VITE_AR_SOCKET_URL`, ensure each points to the same Railway backend.
4. Redeploy after changing Vite environment variables; they are embedded at
   build time.
