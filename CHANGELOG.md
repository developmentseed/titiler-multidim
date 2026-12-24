# Changelog

## unreleased

* nothing

## [0.12.0](https://github.com/developmentseed/titiler-multidim/compare/v0.11.1...v0.12.0) (2026-12-24)


### Features

* add gpm imerg to dev deployment access ([#239](https://github.com/developmentseed/titiler-multidim/issues/239)) ([37c78e8](https://github.com/developmentseed/titiler-multidim/commit/37c78e87c322a4d51e5cd8128897eda7da92371a))
* **deploy:** cap decompressed chunk size in the Lambda ([#248](https://github.com/developmentseed/titiler-multidim/issues/248)) ([008a8ab](https://github.com/developmentseed/titiler-multidim/commit/008a8abc7b903e10a7df6221f387499192227777))
* **deploy:** forward the dataset URL allowlist to the Lambda ([#250](https://github.com/developmentseed/titiler-multidim/issues/250)) ([619599f](https://github.com/developmentseed/titiler-multidim/commit/619599fc7f9e3badf6aebb9e7c410fa8c216e189))


### Bug Fixes

* **deps:** require zarr&gt;=3.5.0 and numcodecs&gt;=0.18.0 ([#247](https://github.com/developmentseed/titiler-multidim/issues/247)) ([7a24cfd](https://github.com/developmentseed/titiler-multidim/commit/7a24cfdd40be862798a3816aad929fb5f6cbd626))

## [0.11.1](https://github.com/developmentseed/titiler-multidim/compare/v0.11.0...v0.11.1) (2026-12-01)


### Bug Fixes

* use memory from app settings and update value for deploy-dev  ([#233](https://github.com/developmentseed/titiler-multidim/issues/233)) ([0d06a65](https://github.com/developmentseed/titiler-multidim/commit/0d06a65828e5012409b627f6b45fcbaf8321a4be))

## [0.11.0](https://github.com/developmentseed/titiler-multidim/compare/v0.10.2...v0.11.0) (2026-10-20)


### Features

* add Worldview Rainbow 4 and NAQFC colormaps ([#200](https://github.com/developmentseed/titiler-multidim/issues/200)) ([304ec66](https://github.com/developmentseed/titiler-multidim/commit/304ec661501c661d2fe4ff69ccf8fc1da8fa4e07))

## [0.10.2](https://github.com/developmentseed/titiler-multidim/compare/v0.10.1...v0.10.2) (2026-10-14)


### Bug Fixes

* remove titiler-xarray reference from README ([#198](https://github.com/developmentseed/titiler-multidim/issues/198)) ([151e8fe](https://github.com/developmentseed/titiler-multidim/commit/151e8feba0665ce6f9ec70471dd28e9065b800e2))

## [0.10.1](https://github.com/developmentseed/titiler-multidim/compare/v0.10.0...v0.10.1) (2026-10-08)


### Bug Fixes

* open each dataset once per request ([#171](https://github.com/developmentseed/titiler-multidim/issues/171)) ([5755761](https://github.com/developmentseed/titiler-multidim/commit/5755761ac379fe9560986ca807d83247233784e2))


### Performance Improvements

* build the /info times list from time.values ([#194](https://github.com/developmentseed/titiler-multidim/issues/194)) ([07e71d0](https://github.com/developmentseed/titiler-multidim/commit/07e71d0630f3e0ea601d666867d234bbdc8db407))

## [0.10.0](https://github.com/developmentseed/titiler-multidim/compare/v0.9.1...v0.10.0) (2026-10-07)


### Features

* add OGC landing page at / and /conformance ([#170](https://github.com/developmentseed/titiler-multidim/issues/170)) ([3bd2832](https://github.com/developmentseed/titiler-multidim/commit/3bd2832f7916e88c387c3ce649cd709f86ca96c5))
* support filtering based on multiple variables ([#166](https://github.com/developmentseed/titiler-multidim/issues/166)) ([da2ce43](https://github.com/developmentseed/titiler-multidim/commit/da2ce432e609ccd8de53c78eb37b2dc572c75c88))
* restrict dataset urls to configured prefixes ([#169](https://github.com/developmentseed/titiler-multidim/issues/169)) ([bcdbd1a](https://github.com/developmentseed/titiler-multidim/commit/bcdbd1a64220c2d01fe54d91e4cefc0d6e8b19fe))


### Bug Fixes

* distinguish between wrong and no earthdata credentials ([#162](https://github.com/developmentseed/titiler-multidim/issues/162)) ([1a78ff8](https://github.com/developmentseed/titiler-multidim/commit/1a78ff8941fb3fa1d5a348f8e339a124a15bed18))
* prune botocore service models ([#186](https://github.com/developmentseed/titiler-multidim/issues/186)) ([8f49613](https://github.com/developmentseed/titiler-multidim/commit/8f4961319f1cd3019c9f7b3b93550aa243fc12e5))
* reject virtual chunk prefixes without a trailing slash ([#163](https://github.com/developmentseed/titiler-multidim/issues/163)) ([3e72bf2](https://github.com/developmentseed/titiler-multidim/commit/3e72bf29d8e8d300bbbf26dc4a4f33123e1feb74))

## [0.9.1](https://github.com/developmentseed/titiler-multidim/compare/v0.9.0...v0.9.1) (2026-09-22)


### Bug Fixes

* use dataset extension from titiler.extensions ([#159](https://github.com/developmentseed/titiler-multidim/issues/159)) ([a8d622b](https://github.com/developmentseed/titiler-multidim/commit/a8d622bb704dfbe336a4cd586ebba117ad08bf8b))

## [0.9.0](https://github.com/developmentseed/titiler-multidim/compare/v0.8.0...v0.9.0) (2026-09-03)


### Features

* add EDL support for Icechunk stores ([#147](https://github.com/developmentseed/titiler-multidim/issues/147)) ([f4fe3b5](https://github.com/developmentseed/titiler-multidim/commit/f4fe3b56e01ebcbe4188c9df89cf7da01759e378))
* add support for iam permissions boundary on roles created by cdk ([#155](https://github.com/developmentseed/titiler-multidim/issues/155)) ([1ba3559](https://github.com/developmentseed/titiler-multidim/commit/1ba3559aeb40173fc521cfc67763ba197230bbd6))

## [0.8.0](https://github.com/developmentseed/titiler-multidim/compare/v0.7.2...v0.8.0) (2026-08-29)


### Features

* enable multiple sources, render as a mosaic ([#140](https://github.com/developmentseed/titiler-multidim/issues/140)) ([188c724](https://github.com/developmentseed/titiler-multidim/commit/188c7249361417e02fc316c70bbbfe7282fe6152))
* remove Redis cache and VPC ([#149](https://github.com/developmentseed/titiler-multidim/issues/149)) ([b784516](https://github.com/developmentseed/titiler-multidim/commit/b7845164abd81b845c28360fa19f3d573cd9069c))
* typed, opt-in configuration for icechunk virtual chunk access ([#146](https://github.com/developmentseed/titiler-multidim/issues/146)) ([4d1c305](https://github.com/developmentseed/titiler-multidim/commit/4d1c305130b2a60a45e328da4ff52c68174ab6a7))
* upgrade to titiler 2.2 ([#137](https://github.com/developmentseed/titiler-multidim/issues/137)) ([c17dfa7](https://github.com/developmentseed/titiler-multidim/commit/c17dfa7db43d26ae3e823181fe96227a29605f9e))


### Bug Fixes

* stop CDNs from caching error responses ([#148](https://github.com/developmentseed/titiler-multidim/issues/148)) ([1798f2e](https://github.com/developmentseed/titiler-multidim/commit/1798f2e183e2a1bc5fdb9c94e2f98ce44b580628))

## [0.7.2](https://github.com/developmentseed/titiler-multidim/compare/v0.7.1...v0.7.2) (2026-05-11)


### Bug Fixes

* deploy Lambda as zip package ([#126](https://github.com/developmentseed/titiler-multidim/issues/126)) ([b06434f](https://github.com/developmentseed/titiler-multidim/commit/b06434f8ac3f7de0b35db91bd411d657676d2c7d))

## 0.7.1

* fix: actually use `sel_method` when loading the variable by @hrodmn ([#107](https://github.com/developmentseed/titiler-multidim/pull/107))

## 0.7.0

* Add support for icechunk datasets by @jbusecke ([#103](https://github.com/developmentseed/titiler-xarray/pull/103)) 
    
## 0.6.0

* Convert Lambda to a containerized function
* Enable OpenTelemetry + X-Ray tracing

## 0.5.0

* Add ipykernel and uvicorn to uv --dev by @maxrjones in https://github.com/developmentseed/titiler-multidim/pull/91
* deps: upgrade titiler, Python 3.12, boto3/botocore/aiobotocore by @hrodmn in https://github.com/developmentseed/titiler-multidim/pull/93
* chore: add action to deploy the dev stack by @hrodmn in https://github.com/developmentseed/titiler-multidim/pull/94

## 0.4.0

* add custom host + root_path config by @hrodmn in https://github.com/developmentseed/titiler-multidim/pull/87

## 0.3.1

* Upgrade to `titiler>=0.21,<0.22`
* Use default `map.html` template from `titiler.core` for the `/map` endpoint instead of a custom one

## 0.3.0

* Import `titiler.xarray` (from [`titiler repo`](https://github.com/developmentseed/titiler)) ([#72](https://github.com/developmentseed/titiler-xarray/pull/72))
* Rename the package to `titiler.multidim` ([#72](https://github.com/developmentseed/titiler-xarray/pull/72)) **breaking change**
* Drop support for kerchunk reference files ([#72](https://github.com/developmentseed/titiler-xarray/pull/72)) **breaking change**
* Drop support for experimental `multiscale` zarr group zoom level functionality ([#72](https://github.com/developmentseed/titiler-xarray/pull/72)) **breaking change**
* Remove default `WebMercatorQuad` tile matrix set in `/tiles`, `/tilesjson.json`, `/map` and `/WMTSCapabilities.xml` endpoints (with upgrade to `titiler.core>=0.19`) **breaking change**
* Use `uv` for managing dependencies [#74](https://github.com/developmentseed/titiler-xarray/pull/74)
* Slim down the Lambda asset package size [#74](https://github.com/developmentseed/titiler-xarray/pull/74)
  * run `strip` on compiled C/C++ extensions (except `numpy.libs`)

## v0.2.0

### Improved pyramid support through group parameter

* Add support for a group parameter in `/histogram` route.
* Catch `zarr.errors.GroupNotFoundError` and raise 422 in the `tiles` route. When the `multiscale` parameter is `true` but the zoom level doesn't exist as a group in the zarr hierarchy, this error is raised.

### Add metadata caching via redis cache and AWS elasticache

* Added metadata caching via redis cache and AWS elasticache.
* Use fakeredis for cache in tests.
* Remove [starlette-cramjam CompressionMiddleware](https://github.com/developmentseed/starlette-cramjam).
* Address more cases of protocol/engine combinations in reader.py#get_filesystem.
* Moved cftime and pandas requirements from Dockerfile to pyproject.toml.

## v0.1.1

Support for NetCDF and making consolidated metadata optional. See <https://github.com/developmentseed/titiler-xarray/pull/39>.

[Performance results between prod (v0.1.0) and dev (unreleased)](https://github.com/developmentseed/tile-benchmarking/blob/bd1703209bbeab501f312d99fc51fda6bd419bf9/03-e2e/compare-prod-dev.ipynb).

* Performance for supported datasets is about the same.
* Unsupported datasets in v0.1.0 (netcdf and unconsolidated metadata) reported 100% errors in prod and 0% in dev (expected).
  * NetCDF Dataset: pr_day_ACCESS-CM2_historical_r1i1p1f1_gn_1950.nc
  * Unconsolidated metadata dataset: prod-giovanni-cache-GPM_3IMERGHH_06_precipitationCal

## v0.1.0 (2023-10-11)

Initial release of the project.
