# Deployment

Both apps deploy automatically from GitHub Actions. There's no need to build or upload zips by hand.

| App | Folder | Azure web app | Workflow |
|---|---|---|---|
| Backend (FastAPI) | `backend/` | `dataflix-pms-api` | `.github/workflows/deploy-backend.yml` |
| Frontend (React) | `frontend/` | `dataflix-pms-webui` | `.github/workflows/deploy-frontend.yml` |

Only the **dev** environment is automated for now.

## How it works

- **A push to `main` that changes `backend/`** redeploys the backend. A push that changes `frontend/` redeploys the frontend. If a push changes both, both deploy.
- **Each run, in order:**
  1. Checks the settings are present.
  2. Checks the code (the Python import check, or the TypeScript type-check).
  3. Builds.
  4. Zips.
  5. Deploys.
  6. Confirms the app is running.
- **If any step fails, nothing further happens.** If the failure comes before the "Deploy to Azure" step, the live app is left untouched.
- **The frontend is built with the values in the GitHub `dev` environment,** never with a local `.env`. The build is refused if those values point at localhost or aren't https.
- **Each deployed zip is kept for 30 days:** open the workflow run → **Artifacts**.

## Deploy manually

GitHub → **Actions** → **Deploy backend (dev)** or **Deploy frontend (dev)** → **Run workflow** → branch `main` → **Run workflow**.

## Roll back

Choose one:

- **Revert the bad commit** on `main` (`git revert <sha>`, then push). The revert deploys like any other change.
- **Redeploy a known good build:** open that run in Actions and choose **Re-run all jobs**. The re-run builds the same commit again.

## Secrets

- **Backend secrets** (`JWT_SECRET`, `COSMOS_KEY`, SendGrid and so on) live only in the backend web app's **Settings → Environment variables** in Azure. They're never in GitHub or in the zip.
- **`.env` files** are gitignored and never deployed.
- **Publish profiles** are deploy passwords. If one leaks, reset it in Azure (web app → **Overview** → **Reset publish profile**), download the new one and update the GitHub secret.

## One-time setup

### Azure Portal

1. **Both web apps:** go to **Settings → Configuration → General settings** and turn **SCM Basic Auth Publishing Credentials** on, then **Save**. Then go to **Overview → Download publish profile**.
2. **`dataflix-pms-api` → Settings → Environment variables.** Check:
   - `SCM_DO_BUILD_DURING_DEPLOYMENT` = `true`. It's needed so Azure installs `requirements.txt`.
   - `JWT_SECRET` is set, and isn't the value from a local `.env`.
   - `ENABLE_API_DOCS` is **not** set.
3. **`dataflix-pms-webui` → Settings → Environment variables:** set `API_ORIGIN` = `https://dataflix-pms-api-gthnbkasd6fvgzc3.eastus-01.azurewebsites.net`, with no trailing slash.
4. **Both apps:** `WEBSITE_RUN_FROM_PACKAGE` must be absent or `1`, not a URL.
5. **Microsoft Entra ID → App registrations → PMS app → Authentication → Single-page application:** must include `https://dataflix-pms-webui-ftf4e0hrb3dubbfa.eastus-01.azurewebsites.net/`.

### GitHub (DataflixInc/pms-poc, needs repo admin)

**Settings → Environments → New environment → `dev`:**

- **Deployment branches and tags:** Selected branches → `main`.
- **Environment secrets:** paste the whole contents of each publish profile file.

  | Name | Value |
  |---|---|
  | `AZURE_BACKEND_PUBLISH_PROFILE` | publish profile of `dataflix-pms-api` |
  | `AZURE_FRONTEND_PUBLISH_PROFILE` | publish profile of `dataflix-pms-webui` |

- **Environment variables:**

  | Name | Value |
  |---|---|
  | `AZURE_BACKEND_APP_NAME` | `dataflix-pms-api` |
  | `AZURE_FRONTEND_APP_NAME` | `dataflix-pms-webui` |
  | `REACT_APP_API_URL` | `https://dataflix-pms-api-gthnbkasd6fvgzc3.eastus-01.azurewebsites.net` |
  | `REACT_APP_AZURE_CLIENT_ID` | the app registration's client ID |
  | `REACT_APP_AZURE_TENANT_ID` | the Microsoft 365 tenant ID |
  | `REACT_APP_REDIRECT_URI` | `https://dataflix-pms-webui-ftf4e0hrb3dubbfa.eastus-01.azurewebsites.net/` (keep the trailing slash) |

Also check **Settings → Actions → General**: Actions must be allowed for this repository.

Delete the downloaded publish profile files afterwards.

## Adding production later

1. Create the production web apps and do the Azure setup above for them.
2. Create a GitHub environment `production` with the same secret and variable names, holding the production values. Add **Required reviewers** so each production deploy needs an approval.
3. Add a production trigger to the workflows, for example a release tag or a manual run with an environment choice, pointing `environment:` at `production`. The build and deploy steps stay the same.
