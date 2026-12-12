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

## Copy existing local MySQL data to Railway

The local workspace currently contains no database dump files, local MySQL
service, or configured source/target connection variables. The migration
script discovers schemas only when run on a computer that can connect to the
local MySQL server; it does not guess credentials or create data.

Run this from PowerShell on the computer with the source database. Use Railway's
public TCP connection URL (the private `*.railway.internal` host is not
reachable from a local computer). Enter each URL at the secure prompt so
credentials are not written into command history:

```powershell
Set-Location 'D:\AMINOID AI\combined dashboard\combined-dashboard_backend'
python -m pip install PyMySQL==1.1.1

$sourceSecret = Read-Host 'Local MySQL URL' -AsSecureString
$sourcePtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sourceSecret)
try { $env:SOURCE_MYSQL_URL = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($sourcePtr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($sourcePtr) }

$targetSecret = Read-Host 'Railway public MySQL URL' -AsSecureString
$targetPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($targetSecret)
try { $env:TARGET_MYSQL_URL = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($targetPtr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($targetPtr) }

$env:MIGRATION_SOURCE_DATABASES = 'auto_resolution_platform,zivvy'
$env:AR_SOURCE_DB = 'auto_resolution_platform'
$env:SMM_SOURCE_DB = 'zivvy'
python scripts\migrate_local_to_railway.py --discover
python scripts\migrate_local_to_railway.py --dry-run
```

Review the discovered schemas and the JSON dry-run report before applying.
Adjust `MIGRATION_SOURCE_DATABASES` to include every intended local application
schema. Assign any additional schemas to `AR_SOURCE_DATABASES`,
`SMM_SOURCE_DATABASES`, or `UNIFIED_SOURCE_DATABASES`; unclassified databases
are reported as failed and are never copied. If the source user has access to
unrelated databases, explicitly exclude them rather than sending unrelated
data to Railway. Stop local app writes during backup and transfer. On Railway,
unset `SEED_SUPERADMIN_EMAIL` and `SEED_SUPERADMIN_PASSWORD` during migration
unless you intentionally want the separate first-boot admin seed; the migration
script itself never creates accounts or default plans.

Only after reviewing the dry-run, run:

```powershell
python scripts\migrate_local_to_railway.py --apply
python scripts\migrate_local_to_railway.py --verify
```

`--apply` creates a compressed backup archive containing table DDL and every
row from source and target tables under `%USERPROFILE%\AminoidMigration\backups`
before writing. Reports are saved outside the repository under
`%USERPROFILE%\AminoidMigration\reports`. The
script performs inserts only: it does not update, delete, truncate, drop, or
create tables. Exact existing rows are skipped; differing primary/unique-key
rows and schema mismatches are reported, not overwritten. Railway migrations
must have created the target tables first. A nonzero exit code means conflicts,
missing rows, or failed rows remain for review.

The source and target URLs are read only from process environment variables;
never commit them, reports, or backups. Clear the variables after migration by
closing the PowerShell window.
