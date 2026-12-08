# Deploying to Cloud Run

**English** | [日本語](README.ja.md)

Runs the MCP server on Cloud Run over HTTP (MCP streamable-http). There are two modes:

| MODE | Exposure | Auth | Use |
|---|---|---|---|
| `private` (default) | IAM-private | Cloud Run IAM | From a local MCP client through `gcloud run services proxy` |
| `connector` | Public URL | **App-level OAuth 2.1** (DCR + PKCE, owner passphrase) | claude.ai custom connector (web / iPhone / CarPlay voice mode) |

> ⚠️ This server can **write to a real car's navigation** with `send_route_to_car confirm=true`.
> Only ever expose it with `MODE=connector` (with OAuth). There is deliberately no way to expose it without OAuth.

## How it works

- The container uses the same `Dockerfile`. With `MCP_TRANSPORT=streamable-http` it serves `/mcp` on `0.0.0.0:$PORT`,
  stateless (locally it stays on the default stdio).
- `porsche.session` (OAuth tokens) lives in **Secret Manager**. The server reads `PORSCHE_SECRET=projects/<p>/secrets/<s>` and
  **reads and writes it directly through the Secret Manager API**, authenticating as the Cloud Run runtime service account
  (metadata-server token); no key file is needed. Tokens never enter the repository, the image or the build context
  (excluded by `.gcloudignore`).
- **Token write-back**: when the access token expires the library refreshes it with the refresh token. The refreshed tokens are
  **saved as a new Secret version**, and older versions are destroyed except the newest two (so the next start reads the latest
  even if Porsche rotates the refresh token). Broken tokens from a failed refresh are not saved.
- Inside the process, tokens are kept in memory and the connection is reused. `--max-instances 1` prevents two instances from
  refreshing with the same refresh token at once.

## Prerequisites

- `gcloud` CLI logged in, with billing enabled on the target GCP project.
- A `porsche.session` **dedicated to Cloud Run** (see "Keep separate tokens" below).

### Keep separate tokens (important)

Cloud Run refreshes its tokens and writes them back to Secret Manager. If your local `porschecli` / local MCP use tokens from the
same file, a refresh on one side invalidates the other side's refresh token (on rotation; reuse detection may even revoke both).
**Use a separately logged-in file for Cloud Run**, and don't use it locally after registering it:

```bash
porschecli --sessionfile porsche.cloudrun.session   # log in just for Cloud Run (*.session is ignored)
```

(Do any CAPTCHA that comes with re-login on your own machine.)

## Steps

### 1. Register the token in Secret Manager

```bash
PROJECT=your-gcp-project ./deploy/setup-secret.sh porsche.cloudrun.session
```

This creates the Secret `porsche-session` (or adds a new version if it exists) and grants the Cloud Run runtime service account
(Compute default SA by default) `secretAccessor` (read) and `secretVersionManager` (write-back, destroying old versions),
scoped to this Secret only. To use another SA, add `RUNTIME_SA=...`.

> Rerun it **only when the token has expired and you logged in again locally**. Re-registering an old file while the service is
> running makes that older token the latest, ahead of the newer one the server wrote back.

### 2. Deploy (default = private)

```bash
PROJECT=your-gcp-project ./deploy/deploy.sh
```

Cloud Build builds the image from `--source .` and deploys it to Cloud Run. The default is `--no-allow-unauthenticated`
(IAM-private). Region and names can be changed with `REGION` / `SERVICE` / `SECRET`
(defaults `asia-northeast1` / `porsche-connect-mcp` / `porsche-session`).

### 3. Use it privately (tunnel from your machine)

```bash
gcloud run services proxy porsche-connect-mcp --project your-gcp-project \
  --region asia-northeast1 --port 8080
```

`gcloud` opens a tunnel with your Google credentials, and `http://localhost:8080/mcp` reaches the MCP server on Cloud Run.
Point your local MCP client at it. (This is for a PC that can run gcloud; it does not work from Claude on iPhone.)

## Known caveats

- **Whether tokens rotate**: write-back handles both cases. Locally, refresh tokens were observed to rotate; on Cloud Run it is not
  yet confirmed that a refreshed token is written back as a new Secret version. After the first deploy, wait more than an hour,
  call it a few times, and check that the Secret gains versions.
- **The refresh token itself expiring** (e.g. after a long time unused): log in again locally and re-register with
  `setup-secret.sh`. The server holds no password, so it cannot log in again by itself.
- **If write-back fails**: the server keeps running on the in-memory tokens and retries saving after the next call. If the instance
  stops in the meantime, the refreshed tokens are lost (an error appears in the logs).
- **Cold start**: it scales from zero, so the first response can take a few seconds.
- Real sends to the car are still done only with the user's approval.

## Using it as a claude.ai custom connector (MODE=connector)

### How authentication works

claude.ai custom connectors connect with OAuth (Dynamic Client Registration + PKCE S256, callback
`https://claude.ai/api/mcp/auth_callback`). The server puts an owner-only provider (`porsche_connect_mcp/oauth.py`) on top of the
MCP SDK's OAuth authorization-server support:

- `/mcp` requires a Bearer token. Without one it returns 401 with `WWW-Authenticate: Bearer resource_metadata=...`.
- `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-authorization-server`, `/register`, `/authorize` and `/token`
  are provided by the SDK.
- **Only claude.ai's callback can be registered as a redirect URI** (configurable with `OAUTH_ALLOWED_REDIRECT_URIS`).
- `/authorize` sends you to `/oauth/login`, and an authorization code is issued only after the **owner passphrase** is entered.
  Five failures lock it for 15 minutes.
- Client registrations, authorization codes, and access/refresh tokens are all HMAC-signed, and the server keeps no state
  (connections survive restarts after scale-to-zero). Access tokens last 1 hour, refresh tokens 90 days.
- **Revoking all tokens** means replacing the signing key: `ROTATE_KEY=true ./deploy/setup-oauth.sh` → redeploy → reconnect the
  connector in claude.ai. Individual tokens cannot be revoked.

### Steps

```bash
PROJECT=your-gcp-project ./deploy/setup-secret.sh porsche.cloudrun.session   # Porsche token (above)
PROJECT=your-gcp-project ./deploy/setup-oauth.sh                             # signing key + owner passphrase
PROJECT=your-gcp-project ./deploy/setup-places.sh                            # optional: Google Places key
PROJECT=your-gcp-project MODE=connector ./deploy/deploy.sh
```

`setup-places.sh` is optional. It enables Places API (New) in your project, creates an API key restricted to
it, and stores the key in Secret Manager as `google-places-key`; `deploy.sh` injects it as `GOOGLE_PLACES_API_KEY`
when that secret exists. Place names are then looked up with Google Places, like the official app (real hotel
names, Japanese block addresses). Places is billed per request beyond Google's free tier. Without it, the server
uses OpenStreetMap.

A new project has no Compute default SA yet, so the Secret grants and the build fail. The reliable route is a dedicated runtime SA,
passing the same `RUNTIME_SA` to all three scripts (enable the Compute API so the default SA exists for the build):

```bash
gcloud services enable compute.googleapis.com --project your-gcp-project
gcloud iam service-accounts create porsche-mcp-runner --project your-gcp-project
export RUNTIME_SA=porsche-mcp-runner@your-gcp-project.iam.gserviceaccount.com
```

Note the `https://<service>-<project-number>.<region>.run.app/mcp` printed at the end. (The `...-xx.a.run.app` from `status.url`
serves the same service, but the OAuth metadata is issued for `PUBLIC_URL`, so register the `PUBLIC_URL` one with claude.ai.
`/healthz` is reserved by Cloud Run and returns 404 from outside.)
If `curl -si <URL>/mcp -X POST | head -5` returns 401 and a `WWW-Authenticate` header, it's working.

### Registering it with claude.ai (once, on the web)

1. Open https://claude.ai/customize/connectors in a desktop browser (left menu **Customize → Connectors**).
2. **+ Add** → **Add custom connector**. Enter a name (e.g. Porsche) and the URL (the `.../mcp` above).
   Sign-in method: OAuth **Automatic registration (DCR)** (the default). Leave client ID/secret empty.
3. **Connect** → this server's login page opens; enter the **owner passphrase** and allow access.
4. Once connected, it is available in the Claude app on iPhone with the same account.
   Check in each conversation ("+" → connectors) that it is enabled.

(On Team/Enterprise plans an owner adds it under Organization settings → Connectors.)

### Using it in voice mode

- "Show me a route with charging to Munich central station" → the model calls `send_route_to_car` (dry-run), reads the `speech`
  aloud (distance, travel time including charging, arrival time, each charging stop and its duration, arrival charge) and asks
  whether to send it.
- Only when you answer "send it" does it call `confirm=true` with the dry-run's `plan_token` and send it to the car.
  The server refuses to send if the `plan_token` is missing, expired (15 minutes) or the destination changed.
- The language of `speech` is set by `SPEECH_LANG` (default `ja`).

### Known caveats (connector)

- `PUBLIC_URL` uses Cloud Run's deterministic URL. For a custom domain, set `PUBLIC_URL=` yourself.
- In projects whose org policy (domain-restricted sharing) forbids `allUsers` as invoker, `--allow-unauthenticated` fails.
  Use a personal project in that case.
- Cold starts can delay the first connection or call by a few seconds (avoid with `MIN_INSTANCES=1`, which is always billed).
