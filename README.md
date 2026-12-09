# porsche-connect-mcp

**English** | [日本語](README.ja.md)

> **⚠️ Disclaimer**
>
> - This is an **unofficial tool**. It is **not affiliated with, endorsed by, or connected to Porsche AG** or its affiliates.
>   "Porsche", "Porsche Connect", "Taycan" and similar names are trademarks of their respective owners and are used here
>   only to describe the service this tool talks to (no logos or brand marks are used).
> - Provided **"as is", without warranty** (see [LICENSE](LICENSE)). Use it **at your own risk**, only with **your own Porsche account**
>   and **your own self-hosted deployment**.
> - The tool includes an operation that **writes to a real vehicle's navigation** (`send_route_to_car`). Use it only if you understand
>   the risks: sending the wrong route, operating it while driving, or misbehaviour after API changes.
> - It is based on analysis of a non-public API and may stop working without notice. Whether your use complies with the terms of service is your own call.

An **MCP server** (unofficial, for personal use) for Porsche Connect (the new API at `api.ppa.porsche.com/app`).
From Claude or any other MCP client, against your own car (verified with a Taycan 4S Cross Turismo, 2025), you can:

- check the vehicle status (battery, location, range)
- calculate a route with an EV charging plan (`ROUTE_CALCULATE`)
- search for charging stations
- resolve a destination to an address (external geocoder)
- **send the route and charging plan to the car's navigation (`GUIDANCE_START`, dry-run by default)**

The protocol was worked out and verified against a real car in the companion analysis repo
[porsche-connect-api-probe (docs/FINDINGS.md)](https://github.com/tipo122/porsche-connect-api-probe/blob/main/docs/FINDINGS.md)
(ROUTE_CALCULATE, GUIDANCE_START, POI search, and the address requirement in §13.6).
The analysis targeted the My Porsche Android app (`com.porsche.one`) **v21.26.48**.

Because it writes to a real car's navigation, sending is dry-run by default and needs explicit confirmation.

## Verified in use (Taycan 4S Cross Turismo, 2026-12-07)

From the Claude app on iPhone / CarPlay (voice mode), **every operation works through conversation alone**, confirmed with the real car:

- reading the vehicle status (battery, range, location)
- resolving a destination's address → sending it to the car's navigation → **actually navigating** to it
- refining the destination in conversation (for example, after sending an address, just saying "the parking garage would be better" makes it resolve the garage's address and resend it, and the car navigates there)
- **real use from the CarPlay screen**

The only thing not yet confirmed is whether, on a long route, **the charging stops show up on the PCM as explicit waypoints**.

## Setup (Docker)

This project runs in Docker. It follows the same conventions as the companion
`porsche-connect-api-probe` repo: `make` detects a normal PC or an Anthropic cloud sandbox automatically.

### 1. Build the image

```bash
make build
```

To work and test inside the dev container:

```bash
make up       # start the dev container (source mounted at /app)
make test     # check imports, the stdio handshake and payload building
make shell    # shell inside the container
```

### 2. Log in (prepare the token)

This server **never handles passwords, S-PINs or CAPTCHAs**. Log in once with `porschecli`, which ships with
`pyporscheconnectapi`; the server only reads the session file (OAuth tokens) it writes.

```bash
porschecli            # log in with email + password (and a CAPTCHA if asked)
```

Put the token file written by `porschecli` at the repository root as `porsche.session` (it is in `.gitignore`).
It is mounted into the container as `/app/porsche.session`. To keep it elsewhere, set the full path in `PORSCHE_SESSION`.
Lookup order:

1. `PORSCHE_SESSION` (full path from the environment; the Docker default is `/app/porsche.session`)
2. `./porsche.session`
3. `~/.config/porsche-connect-mcp/porsche.session`
4. `~/.porsche.session`

> `porsche.session` holds access tokens. It is in `.gitignore`; **never commit it**.
> When the access token expires the library refreshes it, and **the server writes the refreshed tokens back to the same file**
> (the same behaviour as `porschecli`, so the latest refresh token is used next time even though refresh tokens rotate).
> Mount the file **writable** for that reason. You may share the file with `porschecli`, but don't use both at the same time.

### 3. Register it with your MCP client

The server talks **stdio**: the client starts the container with `docker run -i` and exchanges JSON-RPC over stdin/stdout.
Example MCP configuration (Claude Desktop and similar):

```json
{
  "mcpServers": {
    "porsche-connect": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "/Users/you/.config/porsche-connect-mcp:/data",
        "-e", "PORSCHE_SESSION=/data/porsche.session",
        "porsche-connect-mcp"
      ]
    }
  }
}
```

- The `porsche-connect-mcp` image is built by `make build` (= `docker compose build`).
- Mount the **directory** holding the token file by absolute path, **read-write** (not `:ro`). Mounting the directory makes the
  write-back atomic (temp file, then rename). Mounting the file alone also works, but then the file is overwritten in place.
- For manual debugging, `make run` (stdio start inside the dev container) is enough.

### 4. Run it on Cloud Run (optional)

[`deploy/`](deploy/README.md) has a template that runs the server on Cloud Run in HTTP mode (`MCP_TRANSPORT=streamable-http`).
Tokens go through Secret Manager, and by default the service is **IAM-private**. With `MODE=connector` it is exposed
**with OAuth 2.1 (owner passphrase)** and can be used as a claude.ai custom connector (web, iPhone, and CarPlay voice mode).
Each tool result carries a short `speech` field for reading aloud, and sending to the car only happens in this order:
dry-run → spoken approval → `confirm=true` with the `plan_token`.

## Self-hosting is assumed

This repository publishes **code only**. No shared server or instance is provided.
Everyone deploys with **their own**:

- **GCP project** (you pay for Cloud Run and Secret Manager)
- **Porsche account** (a token you obtained by logging in with `porschecli` yourself)
- **`OWNER_PASSPHRASE`** (the owner passphrase for `MODE=connector`; make it long and random)

> **🚫 Never share your Cloud Run URL or passphrase.**
> Handing someone the URL and passphrase **is the same as handing them control of your car's navigation and your location**.
> The author does not publish or share the URL or passphrase of their own instance either.
> When posting issues, screenshots or logs, hide URLs, project IDs, VINs and locations.

See [`deploy/README.md`](deploy/README.md) for the steps.

## Tools

| Tool | Kind | Description |
|---|---|---|
| `list_vehicles` | read | Vehicles on the account (VINs masked) |
| `vehicle_status` | read | Battery level, location, range, capabilities |
| `calculate_route` | read | `ROUTE_CALCULATE`: route plus charging stops (nothing is sent to the car) |
| `search_charging` | read | Charging POI search (`perimeter` = around a point / `path` = along a route) |
| `resolve_destination` | read | Resolves a place name/address ↔ coordinates with an external geocoder and builds the tokens GUIDANCE needs |
| `send_route_to_car` | **write** | `ROUTE_CALCULATE` → `GUIDANCE_START`. **Dry-run by default**; `confirm=true` actually sends |
| `vehicle_details` | read | Lock state, open doors/windows/trunks, parking brake, climate (on/off, target and outdoor °C), charging (status, power, target %), tire pressures, dashboard warnings, service due, departure timers (no stored locations) |
| `set_climate` | **write** | Start/stop climate control: target °C (checked against the car's range) and seat zones. **Sent at once** when the user asks (harmless, reversible) |
| `set_charging` | **write** | Start/stop immediate charging, or set the charge target (25–100%). **Two steps**: `confirm=false` asks, `confirm=true` + `action_token` sends |
| `lock_car` | **write** | Lock the car. Two steps. **There is no unlock tool** |
| `honk_flash` | **write** | Flash the lights (`honk=true` also sounds the horn) to find the car. Two steps |

Every tool carries MCP tool annotations (`title` / `annotations`). The six read tools are `readOnlyHint: true`,
`destructiveHint: false`. The tools that write to the car are `readOnlyHint: false`; those that need a confirmation step
(`send_route_to_car`, `set_charging`, `lock_car`, `honk_flash`) are also `destructiveHint: true`. `set_climate` is
`destructiveHint: false`. Clients can use these to ask for confirmation before sending. A confirmation token is only
valid for the same car and the same arguments (5 minutes for car controls, 15 for routes).

### Example requests (what you'd say to Claude)

- "How much charge do I have and where is the car?" → `vehicle_status`
- "Plan a route with charging from home to central Munich" → `calculate_route`
- "Send that route to the car" → `send_route_to_car` (dry-run first → review → `confirm=true`)
- "Go to Nagoya Station, stopping at Hakone-Yumoto on the way" → `send_route_to_car` with `stopover_queries`

### How `send_route_to_car` works (safety design)

1. Resolve the destination (geocode a place name/address in `destination_query`, or reverse-geocode coordinates).
   - For a place name, the default (`auto`) uses **Google Places**, the same provider the official app uses, when the
     server has your own Places API key (`GOOGLE_PLACES_API_KEY`; see `deploy/setup-places.sh`). This gives the
     place's real name (e.g. a hotel) and a full address, including Japanese block addresses. Without a key, or if
     Places fails, it falls back to OpenStreetMap Nominatim.
   - For coordinates, the default (`auto`) prefers the external geocoder (Nominatim) and only falls back to the Porsche charging-POI
     database on failure (the municipality is right, but the street number is the nearest charger's).
   - **The final destination must have complete address tokens.** A bare pin with only coordinates and a name makes
     `GUIDANCE_START` return **424 Failed Dependency** (FINDINGS §13.6). If address resolution fails, it stops before sending.
   - Stopovers (`stopover_queries`, up to 5, in driving order) are resolved the same way. This is the official app's
     "Add stopover": they go into `ROUTE_CALCULATE` as `additionalWaypoints` with `waypointType: "stopover"`.
2. Run `ROUTE_CALCULATE` (calculation only; it returns the charging stops' coordinates, operators, power and UUIDs).
   With stopovers, each route leg ends at either a charger or the next stopover, and the car gets every stop in that order.
   - The charging planner's required parameters (`currentChargeInSoC` / `minChargeAt*`) are added automatically.
     Without them you get **400 `45F01`** (FINDINGS §13.5). The car's live SoC is used by default.
3. Build the `GUIDANCE_START` payload. **With `confirm=false` (the default) it only returns a summary (`speech`) and a
   `plan_token`, and sends nothing.**
4. After reviewing, call again with `confirm=true` and the `plan_token` (valid 15 minutes, same car, destination and stopovers only).
   It then sends to the car in the same order as the official app (`ROUTE_CALCULATE` → `GUIDANCE_START`).
   A successful response is `result: "PERFORMED"`.

## About writing to the real car

- `send_route_to_car` with `confirm=true` **writes waypoints and the destination to a real car's navigation**.
  Be careful when the car is moving or someone else is driving. Always review the dry-run summary before sending.
- You can send the destination, charging waypoints and avoid/charging constraints, nothing more. There is no way to force
  arbitrary consumption figures or charging times on the car (the car/planner calculates those).

## Privacy / never commit

This repository is public. The following are in `.gitignore` and must **never be committed**:

- `porsche.session` (OAuth tokens)
- dumps containing real VINs, real GPS coordinates or real POI names (`.guidance*.json`, `.routecalc*.json`, etc.)

Tool output masks all but the last four characters of the VIN. Requests to the geocoders (Google Places with your own
key, or Nominatim) carry only the destination text (no VIN, no account data; Nominatim gets a generic User-Agent).
Never commit the Places API key: it lives in Secret Manager (Cloud Run) or an environment variable.

## Layout

```
porsche_connect_mcp/
  server.py      the MCP server (11 tools)
  controls.py    vehicle details and car controls (climate, charging, lock, honk): checks and voice text
  session.py     token loading, write-back (file / Secret Manager), connection sharing, VIN masking
  client.py      thin wrappers for /commands POST and POI search (structured errors)
  route.py       ROUTE_CALCULATE payload building and response parsing
  guidance.py    GUIDANCE_START payload building (charging POI / final destination entries)
  places.py      Google Places (New) text search adapter (optional, your own key)
  geocode.py     OpenStreetMap Nominatim adapter (fallback / reverse geocoding)
  selftest.py    offline self-check (run by make test)
Dockerfile       image definition (starts the MCP server on stdio)
compose.yaml     dev container (source mounted)
compose.cloud.yaml  override for the cloud sandbox
Makefile         shortcuts: build / up / test / shell and more
certs/           CA certificates for corporate proxies / the cloud (contents not committed)
```

## License

MIT ([LICENSE](LICENSE)). Copyright (c) 2026 Akihiro Nishiyama.
The author may change the license in the future (copies distributed before a change remain under the license that applied then).
