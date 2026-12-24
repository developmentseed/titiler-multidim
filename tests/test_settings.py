"""ApiSettings/AppSettings tests for earthdata configuration plumbing."""


def make_settings(**kwargs):
    # _env_file=None keeps a developer's local .env out of the assertions
    from titiler.multidim.settings import ApiSettings

    return ApiSettings(_env_file=None, **kwargs)


def test_chunk_access_defaults_empty():
    settings = make_settings()
    assert settings.authorized_chunk_access == {}
    assert settings.earthdata_secret_arn is None


def test_no_registry_expansion_field():
    # the all-CMR expansion flag was removed: earthdata access is granted
    # only through explicit authorized_chunk_access entries
    from titiler.multidim.settings import ApiSettings

    assert "earthdata_access" not in ApiSettings.model_fields


def test_explicit_earthdata_entry_parses():
    from titiler.multidim.chunk_access import S3ChunkAccess

    prefix = "s3://asdc-prod-protected/"
    settings = make_settings(authorized_chunk_access={prefix: {"earthdata": True}})
    entry = settings.authorized_chunk_access[prefix]
    assert isinstance(entry, S3ChunkAccess)
    assert entry.earthdata is True


def test_app_settings_forward_secret_arn():
    from titiler.multidim.settings import AppSettings

    settings = AppSettings(
        _env_file=None,
        reader_role_arn="arn:aws:iam::123456789012:role/reader",
        earthdata_secret_arn="arn:aws:secretsmanager:us-west-2:123456789012:secret:edl",
    )
    assert (
        settings.additional_env["TITILER_MULTIDIM_EARTHDATA_SECRET_ARN"]
        == "arn:aws:secretsmanager:us-west-2:123456789012:secret:edl"
    )
    assert "TITILER_MULTIDIM_EARTHDATA_ACCESS" not in settings.additional_env


def test_app_settings_secret_arn_defaults_off():
    from titiler.multidim.settings import AppSettings

    settings = AppSettings(
        _env_file=None,
        reader_role_arn="arn:aws:iam::123456789012:role/reader",
    )
    assert "TITILER_MULTIDIM_EARTHDATA_SECRET_ARN" not in settings.additional_env


def test_app_settings_forward_max_decompress_bytes():
    from titiler.multidim.settings import AppSettings

    settings = AppSettings(
        _env_file=None,
        reader_role_arn="arn:aws:iam::123456789012:role/reader",
        max_decompress_bytes=536870912,
    )
    assert settings.additional_env["NUMCODECS_MAX_DECOMPRESS_BYTES"] == "536870912"


def test_app_settings_max_decompress_bytes_defaults_off():
    # numcodecs refuses to import when the variable is set to an empty
    # string, so it must be absent, not empty, when no limit is configured
    from titiler.multidim.settings import AppSettings

    settings = AppSettings(
        _env_file=None,
        reader_role_arn="arn:aws:iam::123456789012:role/reader",
    )
    assert "NUMCODECS_MAX_DECOMPRESS_BYTES" not in settings.additional_env


def test_allowed_url_prefixes_defaults_open():
    assert make_settings().allowed_url_prefixes == []


def test_allowed_url_prefixes_parses_csv(monkeypatch):
    monkeypatch.setenv(
        "TITILER_MULTIDIM_ALLOWED_URL_PREFIXES", "s3://bucket/a/, s3://bucket/b/ ,"
    )
    assert make_settings().allowed_url_prefixes == ["s3://bucket/a/", "s3://bucket/b/"]


def test_app_settings_forward_allowed_url_prefixes():
    from titiler.multidim.settings import AppSettings

    settings = AppSettings(
        _env_file=None,
        reader_role_arn="arn:aws:iam::123456789012:role/reader",
        allowed_url_prefixes="s3://bucket/a/,s3://bucket/b/",
    )
    assert (
        settings.additional_env["TITILER_MULTIDIM_ALLOWED_URL_PREFIXES"]
        == "s3://bucket/a/,s3://bucket/b/"
    )


def test_app_settings_allowed_url_prefixes_unset_or_empty(monkeypatch):
    # an unset GitHub variable reaches the CDK step as an empty string
    from titiler.multidim.settings import AppSettings

    arn = "arn:aws:iam::123456789012:role/reader"
    unset = AppSettings(_env_file=None, reader_role_arn=arn)
    assert "TITILER_MULTIDIM_ALLOWED_URL_PREFIXES" not in unset.additional_env

    monkeypatch.setenv("TITILER_MULTIDIM_ALLOWED_URL_PREFIXES", "")
    empty = AppSettings(_env_file=None, reader_role_arn=arn)
    assert "TITILER_MULTIDIM_ALLOWED_URL_PREFIXES" not in empty.additional_env
