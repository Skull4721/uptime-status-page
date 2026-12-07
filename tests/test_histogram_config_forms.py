from __future__ import annotations

from pathlib import Path

import pytest

from uptimer import histogram
from uptimer.config import ConfigError, Settings, load_config, parse_config
from uptimer.forms import spec_from_form


# ----------------------------------------------------------------- histogram
def test_bucket_index_edges():
    assert histogram.bucket_index(0) == 0
    assert histogram.bucket_index(25) == 0
    assert histogram.bucket_index(25.1) == 1
    assert histogram.bucket_index(10_000) == len(histogram.BUCKETS_MS) - 1
    assert histogram.bucket_index(99_999) == len(histogram.BUCKETS_MS)


def test_quantile_interpolates_within_bucket():
    # 100 samples all in (100, 200]: p50 is the middle of that bucket.
    hist = histogram.from_samples([150] * 100)
    assert histogram.quantile(hist, 0.5) == pytest.approx(150)
    assert histogram.quantile(hist, 1.0) == pytest.approx(200)


def test_quantile_p95_from_mixed_samples():
    hist = histogram.from_samples([40] * 90 + [900] * 10)
    p95 = histogram.quantile(hist, 0.95)
    assert 750 < p95 <= 1000


def test_quantile_empty_overflow_and_validation():
    assert histogram.quantile(histogram.empty(), 0.95) is None
    assert histogram.quantile(histogram.from_samples([60_000]), 0.95) == 10_000
    with pytest.raises(ValueError, match="q must be"):
        histogram.quantile(histogram.empty(), 0)


def test_merge_is_bucketwise_sum_and_checks_shape():
    a, b = histogram.from_samples([10, 400]), histogram.from_samples([10])
    merged = histogram.merge([a, b])
    assert merged[0] == 2
    assert sum(merged) == 3
    with pytest.raises(ValueError, match="buckets"):
        histogram.merge([[1, 2]])


def test_fraction_at_or_below():
    hist = histogram.from_samples([20, 20, 20, 600])
    assert histogram.fraction_at_or_below(hist, 500) == pytest.approx(0.75)
    assert histogram.fraction_at_or_below(histogram.empty(), 500) is None


# -------------------------------------------------------------------- config
def http(**kw):
    base = {"id": "a", "name": "A", "type": "http", "http": {"url": "https://x.test"}}
    base.update(kw)
    return base


def test_parse_minimal_config_defaults():
    cfg = parse_config({"checks": [http()]})
    spec = cfg.checks[0]
    assert spec.slo.availability_target == 0.999
    assert spec.http.expected_status[0] == 200
    assert 399 in spec.http.expected_status
    assert spec.target == "https://x.test"
    assert parse_config(None).checks == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"checks": [http(), http()]}, "duplicate check ids"),
        ({"checks": [http(type="tcp")]}, "needs a 'tcp' section"),
        ({"checks": [http(tcp={"host": "h", "port": 1})]}, "must not have sections"),
        ({"checks": [http(id="Bad Id")]}, "checks.0.id"),
        ({"checks": [http(interval_s=5, timeout_s=10)]}, "timeout_s must not be longer"),
        ({"checks": [http(http={"url": "ftp://x"})]}, "checks.0.http.url"),
        ({"checks": [http(http={"url": "https://x", "keyword_absent": True})]}, "keyword_absent"),
        ({"checks": [http(slo={"availability_target": 1.0})]}, "availability_target"),
        (
            {
                "checks": [
                    {
                        "id": "t",
                        "name": "T",
                        "type": "tls",
                        "tls": {"host": "h", "warn_days": 7, "critical_days": 7},
                    }
                ]
            },
            "critical_days must be lower",
        ),
        (
            {"notifications": {"webhooks": [{"url": "https://h", "url_env": "X"}]}},
            "exactly one of url or url_env",
        ),
        ({"unknown_key": 1}, "unknown_key"),
    ],
)
def test_config_validation_errors(data, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(data)


def test_load_config_errors(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("checks: [", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(bad)
    listy = tmp_path / "list.yaml"
    listy.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(listy)


def test_example_configs_are_valid():
    examples = Path(__file__).resolve().parent.parent / "examples"
    assert len(load_config(examples / "demo.yaml").checks) == 8
    assert load_config(examples / "production.example.yaml").checks


def test_settings_from_env():
    s = Settings.from_env(
        {
            "DATABASE_URL": "sqlite://",
            "ADMIN_PASSWORD": "",
            "RAW_RETENTION_DAYS": "3",
            "MAX_CONCURRENCY": "4",
        }
    )
    assert s.database_url == "sqlite://"
    assert s.admin_password is None
    assert (s.raw_retention_days, s.max_concurrency) == (3, 4)
    assert Settings.from_env({}).config_path == "examples/demo.yaml"


# --------------------------------------------------------------------- forms
def test_form_http_check():
    spec = spec_from_form(
        {
            "id": "Site",
            "name": "Site",
            "type": "http",
            "target": "https://example.test/",
            "interval_s": "30",
            "timeout_s": "5",
            "retries": "2",
            "keyword": "Welcome",
            "availability_target_pct": "99.5",
            "latency_p95_ms": "400",
            "verify_tls": "on",
            "failure_threshold": "4",
            "recovery_threshold": "",
            "latency_threshold_ms": "800",
        }
    )
    assert spec.id == "site"
    assert spec.retries == 2
    assert spec.failure_threshold == 4
    assert spec.recovery_threshold == 2
    assert spec.http.keyword == "Welcome"
    assert spec.http.verify_tls
    assert spec.slo.availability_target == pytest.approx(0.995)
    assert spec.slo.latency_p95_ms == 400


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"type": "tcp", "target": "db.internal:5432"}, ("db.internal", 5432)),
        ({"type": "tcp", "target": "[::1]:22"}, ("::1", 22)),
        ({"type": "tls", "target": "example.test"}, ("example.test", 443)),
        ({"type": "tls", "target": "https://example.test:8443/x"}, ("example.test", 8443)),
    ],
)
def test_form_host_port_parsing(form, expected):
    spec = spec_from_form({"id": "x", "name": "X", **form})
    opts = spec.tcp or spec.tls
    assert (opts.host, opts.port) == expected


def test_form_dns_check():
    spec = spec_from_form(
        {
            "id": "d",
            "name": "D",
            "type": "dns",
            "target": "example.test",
            "record_type": "MX",
            "expected": "mx1.example.test, mx2.example.test",
        }
    )
    assert spec.dns.record_type == "MX"
    assert spec.dns.expected == ["mx1.example.test", "mx2.example.test"]


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"type": "http", "target": ""}, "target: required"),
        ({"type": "tcp", "target": "db.internal"}, "host:port"),
        ({"type": "tcp", "target": "db:abc"}, "port must be a number"),
        ({"type": "http", "target": "https://x.test", "interval_s": "fast"}, "not a number"),
        ({"type": "nope", "target": "x"}, "type"),
    ],
)
def test_form_errors(form, message):
    with pytest.raises(ConfigError, match=message):
        spec_from_form({"id": "x", "name": "X", **form})
