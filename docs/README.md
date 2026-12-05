# Demo viewer

A single-page MapLibre app that renders several icechunk datasets through a
deployed titiler-multidim API. It is plain HTML with no build step.

```bash
python3 -m http.server 8765 --directory docs
# open http://127.0.0.1:8765/
```

By default the page uses `https://syonjbeb09.execute-api.us-west-2.amazonaws.com`.
To use another deployment, add `?api=<API_URL>` to the page URL. To open a
specific dataset, add `#<dataset-id>`, for example `#mur-sst`.

| Dataset | Variable | Store |
| --- | --- | --- |
| TEMPO NO₂ (`tempo-no2`) | `vertical_column_troposphere` | `s3://us-west-2.opendata.source.coop/pangeo/tempo-virtual-icechunk/tempo/no2/v04` |
| GPM IMERG (`gpm-imerg`) | `precipitation` | `s3://nasa-eodc-public/icechunk/gpmimerg_hh_07/` |
| NAQFC ozone (`naqfc-o3`) | `ozcon` | not set yet |
| MUR SST (`mur-sst`) | `analysed_sst` | `s3://nasa-eodc-public/icechunk/MUR-JPL-L4-GLOB-v4.1-virtual-v2-p2` |
| NLDAS-3 (`nldas-tair`) | `Tair` | `s3://nasa-waterinsight/virtual-zarr-store/NLDAS-3-icechunk/` |

The deployment must list each dataset's virtual chunk prefix in
`TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS`. TEMPO and GPM read chunks from
NASA Earthdata buckets, so they use `{"earthdata": true}` entries and only work
when the API runs in `us-west-2`.

To add a dataset, add an entry to the `DATASETS` array in `index.html`. Each
entry sets the store URL, the variable, `rescale`, the colormap, the time range
and step, and the initial map view.

## Publishing with GitHub Pages

This folder is ready to publish as is. In the repository's Settings → Pages,
set the source to "Deploy from a branch", branch `main`, folder `/docs`. The
site is then served at `https://developmentseed.github.io/titiler-multidim/`.
`.nojekyll` tells Pages to serve the files without running Jekyll.

Before publishing, make sure the default API in `index.html` is an endpoint
approved for public use. Anyone who opens the page sends requests to it, and it
serves the earthdata-backed datasets with the deployment's credentials.
