What to check by hand after a `deploy-dev` labeled deployment goes live, beyond the automated tile requests in `scripts/test_deployment.py`. All examples use `API_URL` for the deployed endpoint.

While the `deploy-dev` label is on the PR, **every later push redeploys**. Re-resolve `API_URL` and re-run from the top after any push you make mid-session.

## Find the endpoint

The deploy job prints it: open the workflow run for "CDK Deploy Dev Workflow", expand the "Smoke-test deployed Icechunk tiles" step, and the first line resolves `API_URL` from `cdk-outputs.json`. It is also the `Endpoint` output on the CloudFormation stack (`<stack-name>-<stage>` in the dev account).

```bash
export API_URL=https://<api-id>.execute-api.us-west-2.amazonaws.com
```

## Baseline

```bash
curl -sf "$API_URL/healthz"
uv run python scripts/test_deployment.py --api-url "$API_URL"
```

The script requests one tile from each of:

- native MUR Icechunk
- virtual MUR Icechunk
- virtual NLDAS Icechunk
- virtual TEMPO HCHO Icechunk (the Earthdata path)
- MUR SST Zarr
- MUR SST Zarr with a `where=mask==1` filter

If it passes, most of what follows is confirmation and poking at the parts a single tile can't show.

The interactive API docs live at `$API_URL/api.html`.

## The earthdata path (TEMPO)

TEMPO is the one store that exercises the full credential chain: Secrets Manager secret → EDL login → identity probe → `s3credentials` exchange → virtual chunk reads from `asdc-prod-protected`. Test it in this order; each step needs strictly more of the chain working than the one before.

HCHO and NO2 are separate Icechunk repositories with independent time axes and different variable sets. `scripts/test_deployment.py` requests a tile from HCHO only, so NO2 is checked only by hand. The walkthrough below is parameterized: set one of these blocks and run the steps, then set the other and run them again.

```bash
# HCHO (total column)
TEMPO="s3://airquality-data-store-develop/tempo/hcho/v04"
VAR=vertical_column
CMAP=viridis
```

```bash
# NO2 (tropospheric column) - path assumed, confirm before use
TEMPO="s3://airquality-data-store-develop/tempo/no2/v04"
VAR=vertical_column_troposphere
CMAP=magma_r
```

The colormaps and the `rescale=0,3e16` used below reproduce the GIBS rendering that Worldview uses for these products (both GIBS palettes run 0→3.0e16 molecules/cm²; the HCHO ramp is viridis, the NO2 ramp is reversed magma), so tiles here and the Worldview check further down are visually comparable. Values above 3e16 clamp to the top color in both. The automated script uses `rescale=0,1.5e16`, so its tile looks brighter than these.

1. **Metadata** needs store-bucket IAM only, no EDL:

   ```bash
   curl -sf "$API_URL/variables?url=$TEMPO"
   curl -sf "$API_URL/info?url=$TEMPO&variable=$VAR" | head -c 400
   ```

   Expect `$VAR` in the variable list. A failure here is an IAM or store problem (reader role permissions on `airquality-data-store-develop`, or the store prefix has moved), not an EDL problem.

2. **Take the scan time from the store.** The time axis grows all day, so read it instead of hardcoding one:

   ```bash
   T=$(curl -sf "$API_URL/info?url=$TEMPO&variable=$VAR&show_times=true" \
     | python3 -c 'import json,sys; print(json.load(sys.stdin)["times"][-1])')
   echo "$T"
   ```

   `show_times` is single-url only. Every step below selects with `sel=time=nearest::$T`, so an approximate timestamp still resolves. Starting from the newest scan means an empty tile is a swath question, not a stale-timestamp one.

3. **A tile** needs the whole chain:

   ```bash
   TILE="url=$TEMPO&variable=$VAR&sel=time=nearest::$T&rescale=0,3e16&colormap_name=$CMAP"
   time curl -so /tmp/tempo.png -w '%{http_code} %{content_type}\n' \
     "$API_URL/tiles/WebMercatorQuad/4/3/6.png?$TILE"
   ```

   Expect `200 image/png`. The first request on a cold Lambda is the slow one (secret fetch, EDL login, identity probe).

4. **The warm path, and a second tile.** Re-run step 3 (much faster, the credential cache is warm), then a neighbouring tile, which proves chunk reads past the first manifest entry:

   ```bash
   curl -so /tmp/tempo2.png -w '%{http_code}\n' \
     "$API_URL/tiles/WebMercatorQuad/4/4/6.png?$TILE"
   ```

5. **A point value** uses the same chain through a different read path:

   ```bash
   curl -sf "$API_URL/point/-95,35?url=$TEMPO&variable=$VAR&sel=time=nearest::$T"
   ```

   A masked or NaN result means `-95,35` fell outside that scan's swath; try `-90,38`.

6. **Look at it.** Open the map viewer in a browser (the quotes matter: an unquoted `&` is a shell operator):

   ```bash
   echo "$API_URL/WebMercatorQuad/map.html?$TILE"        # print the URL, or
   open "$API_URL/WebMercatorQuad/map.html?$TILE"        # open it (macOS)
   ```

   TEMPO covers North America; pan there. Tiles outside the scan's swath are transparent. That is data coverage, not an error.

### Filtering with `where`

`where` masks the selected variable by numeric conditions on any variable of the same dataset. Let curl encode the values: `<` and `>` are not accepted as-is by every proxy, and a `+` in an exponent is read as a space.

```bash
curl -G -so /tmp/tempo-filtered.png -w '%{http_code}\n' \
  "$API_URL/tiles/WebMercatorQuad/4/3/6.png" \
  --data-urlencode "url=$TEMPO" \
  --data-urlencode "variable=$VAR" \
  --data-urlencode "sel=time=nearest::$T" \
  --data-urlencode "rescale=0,3e16" \
  --data-urlencode "colormap_name=$CMAP" \
  --data-urlencode "where=main_data_quality_flag==0" \
  --data-urlencode "where=eff_cloud_fraction<0.2"
```

Expect `200` and a tile with fewer valid pixels than step 3. Things to know:

- Conditions are ANDed, and the condition variables are sliced with the same `sel`.
- Each distinct condition variable adds its own chunk reads, so a filtered tile is slower than an unfiltered one.
- A malformed condition returns `400`.
- `where` converts an integer variable to float. Set `rescale` or `colormap_name` to keep an integer variable's colors unchanged.

### Sanity-check against Worldview

NASA Worldview renders the same products from GIBS and is the stable reference for "should this tile have data here?". Layer IDs:

- HCHO: `TEMPO_L3_Formaldehyde_Vertical_Column`
- NO2: `TEMPO_L3_NO2_Vertical_Column_Troposphere`

Build a permalink for the scan you tested (swap the layer ID for NO2):

```bash
WV_TIME=$(python3 -c "import sys; print(sys.argv[1][:19] + 'Z')" "$T")
open "https://worldview.earthdata.nasa.gov/?v=-135,15,-55,55&l=TEMPO_L3_Formaldehyde_Vertical_Column,Coastlines_15m,BlueMarble_NextGeneration&t=$WV_TIME"
```

Compare swath position and spatial patterns, not exact pixels:

- Worldview may serve the near-real-time stream while the store holds standard processing, so scan times and values can differ slightly.
- GIBS imagery is quality-filtered (clouds, `main_data_quality_flag`). The unfiltered column shows data in noisy areas where Worldview shows gaps. The `where` request above closes most of the visual difference. GIBS's exact filter recipe isn't published; flag==0 plus a cloud cap is a close approximation.
- If Worldview shows data where a tile is empty **for the same scan hour**, that's a real finding.

The instrument team's quicklooks at <https://tempo.si.edu/> are a second reference for recent scans.

### TileJSON for frontends

Everything a map client needs comes from the `tilejson.json` endpoint, with the same query parameters as a tile request:

```bash
curl -sf "$API_URL/WebMercatorQuad/tilejson.json?$TILE"
```

which returns (bounds and zooms come from the store):

```json
{
  "tilejson": "3.0.0",
  "version": "1.0.0",
  "scheme": "xyz",
  "tiles": [
    "https://<api-id>.execute-api.us-west-2.amazonaws.com/tiles/WebMercatorQuad/{z}/{x}/{y}?url=s3%3A%2F%2Fairquality-data-store-develop%2Ftempo%2Fhcho%2Fv04&variable=vertical_column&sel=time%3Dnearest%3A%3A2026-08-31T16%3A38%3A59&rescale=0%2C3e16&colormap_name=viridis&tilesize=512"
  ],
  "minzoom": 0,
  "maxzoom": 5,
  "bounds": [...],
  "center": [...],
  "band_descriptions": [["b1", "..."]],
  "data_type": "float32"
}
```

Hand the `tilejson.json` URL itself to frontend developers. Mapbox GL / MapLibre (`addSource` with `"url"`), Leaflet and OpenLayers all consume it directly, and the `tiles` template inside carries every query parameter, including `where`. Two things to flag to them:

- The `sel` time is baked into the URL. A dashboard that should follow the growing time axis must re-resolve the newest scan (step 2) and rebuild the URL, or drop `sel` to always serve the store's default slice.
- The tile template is only valid while the store prefix exists. A moved prefix will fail every tile.

### Credential refresh (the one failure only time reveals)

The DAAC `s3credentials` exchange returns hourly credentials, and Icechunk re-invokes the refresh callable at chunk-read time as they near expiry. A fresh deploy never exercises that: every step above runs inside the first credentials' lifetime.

Leave the deployment idle for 55+ minutes, then re-run step 3. A `500` that appears **only** here is the refresh callable failing, not the initial login; the rest of the chain already proved itself. A cold start in between hides it, since a new sandbox logs in from scratch. The test only means something against a Lambda that stayed warm.

### Reading the failure modes

The service maps credential failures deliberately; the status code tells you whose problem it is.

| Response | Meaning | Fix |
| --- | --- | --- |
| `400` on a dataset URL that is correct | `TITILER_MULTIDIM_ALLOWED_URL_PREFIXES` is set and the URL is not under one of the prefixes | Add the prefix, or use a URL under an allowed one |
| `400` on a `where` request | A condition could not be parsed, often an unencoded `+`, `<` or `>` | Use `curl -G --data-urlencode` |
| `403` with EULA and application URLs in the body | The EDL identity in the secret hasn't accepted the ASDC EULA or application terms | Log in to EDL as the service identity and accept them, then retry. No redeploy needed |
| `500` "The service's Earthdata Login credentials were rejected" | The secret's token is expired (about 60-day lifetime) or wrong | Rotate the secret. The Lambda re-reads it within about 10 minutes, or immediately on a cold start |
| `500` "Authentication with Earthdata Login failed" | EDL itself rejected the login (bad username/password secret, EDL outage) | Check the secret's contents and EDL status |
| `500` "icechunk storage error" | The store itself couldn't be read | Check reader-role S3 permissions and the store prefix |
| Metadata works but every tile fails | Chunk-read-time credential refresh is failing while store metadata (read with ambient IAM) still works | Same 403/500 triage as above; the wrapped error keeps the status distinction |
| `501` "File format identification for extension  is not implemented" (note the empty extension) | Nothing was found at the URL: `identify_storage_backend` listed the prefix, got zero objects, and fell back to treating it as a single file | Fix the URL, or check the store prefix still exists. This is never a format problem |
| `500` "no non-interactive EDL login strategy available" | The Lambda has no `TITILER_MULTIDIM_EARTHDATA_SECRET_ARN`, so credential loading is a permanent no-op, or the first secret fetch failed and this request landed in the 60 s retry window | Check the deployed env var (below). If it is set, look for `could not read the earthdata secret` in the logs and treat it as a `GetSecretValue` failure |
| `502` from API Gateway with no application log line | The Lambda was killed for running out of memory, or timed out at 30 s | See "Memory and performance" below |
| The deploy fails at synth with a virtual chunk entry error | An entry in `TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS` does not start with a lowercase scheme or does not end with `/` | Fix the prefix. Icechunk matches container prefixes exactly |

Details in the response bodies are intentionally generic. The specifics (raw DAAC responses, endpoints) are in the Lambda's CloudWatch logs.

## Memory and performance

Use this section when a change alters the Lambda's memory size, timeout or dependencies. There is no dashboard for this deployment and Lambda does not publish memory as a standard metric, so peak memory comes from the logs.

### Confirm what is deployed

```bash
aws cloudformation describe-stack-resources --stack-name <stack-name>-<stage> \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function'].PhysicalResourceId"
aws lambda get-function-configuration --function-name "$FN" --qualifier live \
  --query '[MemorySize,Timeout]'
```

### Run the same load before and after

Deploy the baseline, run the load, deploy the change, and run it again with identical arguments. Note the start and end time of each run for the log queries.

```bash
uv run scripts/benchmark.py --api-url "$API_URL" --zoom 4 --max-concurrent 20 --export-csv
```

The default dataset is MUR SST Zarr. Repeat with `--dataset-json` for each dataset the change is meant to serve. The benchmark requests tiles only, so add by hand at least one heavy request per run, such as a `statistics` request over a large area, since those read full arrays.

### Read peak memory and duration from the logs

Every invocation writes a `REPORT` line. In CloudWatch Logs Insights, on `/aws/lambda/<function-name>`, over the window of each run:

```
filter @type = "REPORT"
| stats count() as invocations,
        max(@maxMemoryUsed / 1000 / 1000) as peak_mb,
        pct(@maxMemoryUsed / 1000 / 1000, 95) as p95_mb,
        pct(@duration, 50) as p50_ms,
        pct(@duration, 95) as p95_ms,
        pct(@duration, 99) as p99_ms
```

### Look for kills and timeouts

Neither produces an application log line, so search the platform messages:

```
filter @message like /Runtime exited|signal: killed|Task timed out/
| stats count() by bin(5m)
```

### Check the error metrics

In CloudWatch, compare both runs for:

- `AWS/Lambda` `Errors`, `Throttles` and `Duration` on the function's `live` alias
- `AWS/ApiGateway` `5xx` on the HTTP API
