# titiler-multidim

[![CI](https://github.com/developmentseed/titiler-multidim/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/developmentseed/titiler-multidim/actions/workflows/ci.yml?query=branch%3Amain)
[![License](https://img.shields.io/github/license/developmentseed/titiler-multidim.svg)](https://github.com/developmentseed/titiler-multidim/blob/main/LICENSE)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/developmentseed/titiler-multidim/badge)](https://scorecard.dev/viewer/?uri=github.com/developmentseed/titiler-multidim)

Example of application built with `titiler.xarray` [package](https://developmentseed.org/titiler/packages/xarray/)

---

**Source Code**: <a href="https://github.com/developmentseed/titiler-multidim" target="_blank">https://github.com/developmentseed/titiler-multidim</a>

---

## Running Locally

```bash
# It's recommended to install dependencies in a virtual environment
uv sync --dev
uv run uvicorn titiler.multidim.main:app --reload
```

To access the docs, visit <http://127.0.0.1:8000/api.html> or see a live example here: <https://staging.openveda.cloud/api/titiler-multidim/api.html>.

When reading S3 datasets locally, set `AWS_DEFAULT_REGION` to the bucket's
region (not only `AWS_REGION`). The check that decides whether a URL is a
NetCDF file, a Zarr store, or an Icechunk repository takes its region from
boto3, which reads `AWS_DEFAULT_REGION` and your AWS profile but not
`AWS_REGION`. If the region is wrong, requests fail with a 500 error that says
`Received redirect without LOCATION`.

```bash
AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2 \
  uv run uvicorn titiler.multidim.main:app --reload
```

Icechunk virtual chunks behind [NASA Earthdata access](#nasa-earthdata-access)
can only be read from AWS `us-west-2`, because Earthdata's temporary S3
credentials are region-locked. Outside `us-west-2`, for example on a laptop,
the store opens and Earthdata login succeeds, but tile requests fail with
`AccessDenied ... explicit deny in an identity-based policy`. To test those
datasets, run the service on a machine in `us-west-2` or use a dev deployment.

### With Docker Compose

`docker-compose.yml` runs the API next to [RustFS](https://github.com/rustfs/rustfs),
an S3-compatible server, so you can work with `s3://` datasets without an AWS
account:

```bash
docker compose up --build
```

| Service | URL |
| --- | --- |
| API docs | <http://localhost:8000/api.html> |
| RustFS S3 API | <http://localhost:9000> |
| RustFS console | <http://localhost:9001> (user `rustfsadmin`, password `rustfsadmin`) |

On startup a `seed` job creates the bucket `titiler-multidim-local` and uploads
`tests/fixtures` to it. Each fixture keeps its name, for example
`s3://titiler-multidim-local/zarr_store_v3.zarr`:

```bash
curl "http://localhost:8000/info?url=s3://titiler-multidim-local/zarr_store_v3.zarr&variable=CDD0&decode_times=false&sel=time=0"
```

The API container mounts `./src` and reloads when you edit the code. To add
your own data, upload it with any S3 client:

```bash
AWS_ACCESS_KEY_ID=rustfsadmin AWS_SECRET_ACCESS_KEY=rustfsadmin \
  aws --endpoint-url http://localhost:9000 \
  s3 cp --recursive my_store.zarr s3://titiler-multidim-local/my_store.zarr
```

Uploaded data is kept in the `rustfs-data` volume between runs. Run
`docker compose run --rm seed` to upload the fixtures again, or
`docker compose down -v` to delete everything.

Things to know:

- While the stack runs, the API sends every `s3://` URL to RustFS, so datasets
  in real AWS buckets can't be read. That includes the
  `icechunk_virtual_accessible` fixture, whose chunks live in a NASA bucket.
- The API still needs internet access, because the Zarr reader asks AWS which
  region a bucket is in before it opens the store.
- RustFS has the fixed address `10.250.0.10`, because Icechunk only reaches an
  S3 emulator by IP address (with a hostname it looks up `<bucket>.<host>`,
  which doesn't exist). If `10.250.0.0/24` overlaps a network you use, set
  `RUSTFS_SUBNET` and `RUSTFS_IP`, for example
  `RUSTFS_SUBNET=10.99.0.0/24 RUSTFS_IP=10.99.0.10 docker compose up`.

## Mosaic requests

Every Xarray data endpoint accepts one to twenty ordered `url` query values. Reuse the same `variable`, `group`, `decode_times`, and `sel` parameters for each source; no MosaicJSON or STAC manifest is needed. Overlapping valid pixels use the first URL by default (set `pixel_selection` to another supported rio-tiler strategy when needed).

```bash
curl 'http://127.0.0.1:8000/tiles/WebMercatorQuad/0/0/0.png?url=https%3A%2F%2Fexample.com%2Fpriority.zarr&url=https%3A%2F%2Fexample.com%2Ffallback.zarr&variable=temperature&sel=time%3D0'
```

All sources must expose compatible selected data.

## TiTiler 2 migration

TiTiler 2 is a breaking API upgrade:

- Use `tilesize` (pixels) instead of `tile_scale`; TileJSON defaults to `tilesize=512`, while the map viewer defaults to `tilesize=256`.
- Tile URLs no longer include an `@{scale}x` suffix.
- Set a selector method on the selector itself, for example `sel=time=nearest::2020-01-06`, instead of using `sel_method`.
- TileJSON now includes additional raster metadata fields.

## Filtering with `where`

Every data endpoint accepts a repeatable `where` parameter that masks the
selected variable by numeric conditions on any variable of the same
dataset — `{variable}{op}{number}` with op one of `==`, `!=`, `<`, `<=`,
`>`, `>=`. Conditions are ANDed; pixels failing any condition render as
nodata (transparent tiles, `null` from `/point`). The condition variables
are sliced with the same `sel` as the main variable, and each distinct
condition variable adds its chunk reads to the request. `where` converts an
integer variable to float, because masked pixels are stored as NaN, which
integers cannot represent. By default, TiTiler renders float values
differently from integer values, so to keep an integer variable's colors
unchanged when filtering it, set `rescale` or `colormap_name`.

```bash
curl "$API_URL/tiles/WebMercatorQuad/4/3/6.png?url=...&variable=vertical_column&where=main_data_quality_flag==0&where=eff_cloud_fraction<0.2&rescale=0,3e16&colormap_name=viridis"
```

URL-encode `where` values when you write a URL by hand. In a URL, `+`
means a space, so `where=x>1e+5` is read as `x>1e 5` and the request fails
with a 400. Write `1e5`, or write `+` as `%2B`. Also write `<` as `%3C` and
`>` as `%3E`, because some clients and proxies do not accept them as-is.
curl can encode the values for you. Here's an example:

```bash
curl -G "$API_URL/tiles/WebMercatorQuad/4/3/6.png" \
  --data-urlencode "url=..." --data-urlencode "variable=vertical_column" \
  --data-urlencode "where=vertical_column<1e+17" \
  --data-urlencode "rescale=0,3e16" --data-urlencode "colormap_name=viridis"
```

`tilejson.json` forwards `where` into its tile template, so filtered
TileJSON URLs work in map clients unchanged.

## Custom colormaps

Besides rio-tiler's built-in colormaps, this service registers every
`src/titiler/multidim/cmap_data/<name>.json` file as colormap `<name>`. Each
file records its `source`, a `reference` URL, any `notes` on its limits, and
either color `stops` at data values or `breakpoints` onto another file's stops;
`colormaps.py` interpolates it into a 256-row table. titiler applies that table **after**
`rescale` stretches the data to 0-255, so each colormap is only meaningful with
the `rescale` listed below.

| `colormap_name` | What it is | Use with |
|---|---|---|
| [`worldview_rainbow_4`](src/titiler/multidim/cmap_data/worldview_rainbow_4.json) | NASA Worldview's "Rainbow 4" palette | the value range you would set in Worldview, e.g. `rescale=0,2e16` for TEMPO NO2 tropospheric column in molecules/cm² |
| [`naqfc_o3`](src/titiler/multidim/cmap_data/naqfc_o3.json) | NOAA Air Quality Forecast Guidance Viewer ozone ramp | `rescale=0,200` for data in ppb, `rescale=0,0.2` for ppm |
| [`naqfc_pm25`](src/titiler/multidim/cmap_data/naqfc_pm25.json) | the ozone ramp, stretched so each EPA PM2.5 AQI category gets its ozone category's colors | `rescale=0,225.4` for data in µg/m³ |

Every custom colormap places category boundaries to the nearest 1/255 of the
`rescale` range (0.8 ppb for ozone, 0.9 µg/m³ for PM2.5), and gives values
above the `rescale` maximum the top color and values below the minimum the
bottom color.

```bash
curl -G "$API_URL/tiles/WebMercatorQuad/4/3/6.png" \
  --data-urlencode "url=..." --data-urlencode "variable=vertical_column" \
  --data-urlencode "rescale=0,2e16" --data-urlencode "colormap_name=worldview_rainbow_4"
```

## Authorizing icechunk virtual chunk access

Icechunk datasets can reference "virtual chunks" stored outside the repository (for example NetCDF files in another bucket). Access to those locations is denied unless each container URL prefix is explicitly authorized via the `TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS` setting, a JSON object mapping prefixes to access options:

```bash
export TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS='{
  "s3://nasa-waterinsight/NLDAS3/": {"anonymous": true},
  "s3://podaac-ops-cumulus-protected/MUR-JPL-L4-GLOB-v4.1/": {"from_env": true}
}'
```

> [!WARNING]
> Authorizing a prefix effectively publishes the data under it: any client that can reach this service can craft an icechunk repository whose virtual chunks point at arbitrary byte ranges of any object under an authorized prefix, and read the values back through the tile, point, and statistics endpoints using the service's credentials. Only authorize prefixes whose contents you are willing to expose to every user of the deployment, and keep each prefix as narrow as possible.

The URL scheme of each prefix selects how its options are interpreted:

| Scheme | Options | Credentials used |
| --- | --- | --- |
| `s3://` | `anonymous`, `from_env`, `access_key_id`, `secret_access_key`, `session_token`, `earthdata` (set fields are passed to [`icechunk.s3_credentials`](https://icechunk.io/en/latest/icechunk-python/reference/#icechunk.s3_credentials); `earthdata` instead fetches refreshable credentials from NASA Earthdata for the entry's registered bucket, see [NASA Earthdata access](#nasa-earthdata-access)) | S3 |
| `gs://` or `gcs://` | `anonymous`, `from_env`, `service_account_file`, `service_account_key`, `application_credentials`, `bearer_token` (passed to `icechunk.gcs_credentials`) | Google Cloud Storage |
| `az://` or `azure://` | `from_env`, `access_key`, `sas_token`, `bearer_token` (passed to `icechunk.azure_credentials`) | Azure Blob Storage |

The options for each entry are validated against a typed model for its scheme: an option outside the table above (including icechunk builder arguments that are not JSON-expressible, such as `get_credentials`) is rejected when the configuration is parsed. Credential use is opt-in for every scheme: each entry must select an access mode explicitly (`anonymous`, `from_env`, `earthdata` (s3 only), or explicit credential fields), so an empty entry `{}` is rejected rather than falling back to the service's own ambient credentials.

Icechunk attaches credentials to a container by exact string match against the `url_prefix` the dataset writer declared. The configured prefixes must reproduce the dataset's container prefixes character for character (`gs://` vs. `gcs://` and `az://` vs. `azure://` likewise follow the dataset's spelling). Two spellings are rejected when the configuration is parsed so that a misconfiguration fails at startup rather than silently at request time: a prefix without a trailing slash (`s3://bucket/prefix` must be written `s3://bucket/prefix/`), and a scheme that is not lowercase (`S3://...`).

Notes:

- The configuration is validated at application startup: an unsupported scheme or an unrecognized option fails the deploy instead of surfacing as request-time errors.
- icechunk has no anonymous Azure credential variant, so `anonymous` is only accepted for `s3://` and `gs://`/`gcs://` entries.
- `file://` prefixes are rejected: virtual chunks must never read the server's local filesystem, which would let any client craft a repository that exfiltrates server files.

## NASA Earthdata access

To serve an icechunk dataset whose virtual chunks live in a protected
NASA Earthdata bucket, add an entry for that container prefix with
`"earthdata": true`:

```bash
TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS='{
  "s3://asdc-prod-protected/": {"earthdata": true}
}'
```

The service exchanges its Earthdata Login identity for the DAAC's
temporary S3 credentials and refreshes them as they expire. The bucket
must appear in [earthaccess-auth]'s CMR-derived registry (checked at
startup), and each entry is an explicit per-prefix grant — see the
authorization warning above for what granting one publishes. Earthdata
credentials apply to virtual chunk containers only: the icechunk store
itself and zarr/NetCDF sources are read with the service's own ambient
credentials.

Requirements:

- An EDL identity: `EARTHDATA_TOKEN` or
  `EARTHDATA_USERNAME`/`EARTHDATA_PASSWORD` in the environment, a
  `.netrc` entry for `urs.earthdata.nasa.gov`, or — recommended for
  deployments — `TITILER_MULTIDIM_EARTHDATA_SECRET_ARN` pointing at a
  Secrets Manager secret holding either shape (a plain token string, or
  JSON with `EARTHDATA_*` keys). The secret is resolved lazily at first
  earthdata use (SnapStart-safe) and re-read periodically, so rotating
  it — EDL tokens expire after ~60 days — needs no redeploy. Usable
  ambient `EARTHDATA_*` variables take precedence over the secret. The
  service's IAM role must allow `secretsmanager:GetSecretValue` on the
  ARN (a plain secret name is also accepted and resolved in the default
  region).
- The EDL profile must have accepted the relevant DAAC EULAs; rejected
  requests surface as HTTP 403 with the EULA URLs in the message.
- Deployment must run in `us-west-2` (Earthdata's S3 credentials are
  region-locked).

For the CDK deployment, set `earthdata_secret_arn` in the stack's
`AppSettings`.

[earthaccess-auth]: https://github.com/earthaccess-dev/earthaccess-auth

## Development

Tests use data generated locally by using `tests/fixtures/generate_test_*.py` scripts.

Install the package using [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with all development dependencies:

```bash
uv sync
uv run pre-commit install
```

To run all the tests:

```bash
uv run pytest
```

To run just one test:

```bash
uv run pytest tests/test_app.py::test_get_info 
```

## VEDA Deployment

* **Production deployments** are handled in the [NASA-IMPACT/veda-deploy](https://github.com/NASA-IMPACT/veda-deploy) repository.
* **Test/dev stack deployments** can be triggered by applying the `deploy-dev` label to a pull request in this repository. Each deployment requests a tile from the public native MUR, virtual MUR, and virtual NLDAS Icechunk stores.
* The Lambda runs outside a VPC, using standard outbound networking to reach S3 buckets in any AWS region. It continues to use the imported reader IAM role; the role's IAM policy and each bucket policy still govern S3 access.
* **CDK synth checks** run automatically on pull requests, including pull requests from forks. The filter fails closed: only pull requests limited to documentation, tests, markdown, and unrelated workflows report the check as skipped (which still satisfies the required status check on `main`); anything else — including application source, which the CDK app imports and the Lambda image bundles — runs the full check. The check is fully anonymous: `cdk synth` runs with a dummy reader role ARN that is parsed but never resolved and no AWS credentials, validating the synthesized template and Lambda asset sizes without access to any AWS account.

To run the same deployment smoke test manually:

```bash
uv run python scripts/test_deployment.py --api-url https://your-api.execute-api.us-west-2.amazonaws.com
```

For manual checks beyond the automated tiles — the TEMPO earthdata path,
its failure modes, and the map viewer — see
[docs/manual-smoke-testing.md](docs/manual-smoke-testing.md).

The RASI historical Icechunk store is intentionally excluded because its source data are corrupted.

## Local CDK deployment runbook

Deployments require Python 3.12+, [`uv`](https://docs.astral.sh/uv/), Node.js/npm, Docker, and the AWS CLI configured with credentials that can bootstrap and deploy the stack. The Lambda image is built by Docker during CDK synthesis.

From a fresh checkout:

```bash
git clone https://github.com/developmentseed/titiler-multidim.git
cd titiler-multidim

# Select the AWS account, region, deployment stage, and existing reader role.
# Run `aws configure --profile myprofile` first if this profile is not configured.
export AWS_PROFILE=myprofile
export AWS_DEFAULT_REGION=us-west-2
export STAGE=testing
export TITILER_MULTIDIM_READER_ROLE_ARN=arn:aws:iam::123456789012:role/reader

aws sts get-caller-identity
uv sync --group deployment
uv run npm --prefix infrastructure/aws ci
```

Bootstrap the CDK toolkit once for each account and region:

```bash
uv run npm --prefix infrastructure/aws run cdk -- bootstrap
```

Deploy the stack:

```bash
uv run npm --prefix infrastructure/aws run cdk -- deploy --all \\
  --require-approval never \\
  --outputs-file "$HOME/cdk-outputs.json"
```

The Lambda runs outside a VPC and uses standard outbound networking, so S3 buckets in any AWS region are reachable without VPC configuration. The CDK stack imports the reader IAM role rather than changing it. The role's IAM policy and each bucket policy must permit the required S3 access.

The Python `aws-cdk-lib` dependency in `pyproject.toml` is the construct library used by `infrastructure/aws/cdk/app.py`. The npm `aws-cdk` dependency in `infrastructure/aws/package.json` provides the pinned `cdk` CLI. Always invoke CDK through `npm --prefix infrastructure/aws run cdk -- ...` so synth and deploy use the same local CLI version.

