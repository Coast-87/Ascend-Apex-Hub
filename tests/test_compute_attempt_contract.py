from types import SimpleNamespace

from app.platform.compute import _attempt_matches, _has_valid_ab_measurements


def test_redispersed_job_requires_attempt_generation_fields():
    job = SimpleNamespace(dispatch_attempt=2, dispatch_token="token-two")

    assert not _attempt_matches(job, attempt_id=None, dispatch_attempt=None)
    assert not _attempt_matches(job, attempt_id="token-two", dispatch_attempt=None)
    assert not _attempt_matches(job, attempt_id=None, dispatch_attempt=2)
    assert not _attempt_matches(job, attempt_id="token-one", dispatch_attempt=1)
    assert _attempt_matches(job, attempt_id="token-two", dispatch_attempt=2)


def test_first_dispatch_keeps_legacy_report_compatibility():
    job = SimpleNamespace(dispatch_attempt=1, dispatch_token="token-one")

    assert _attempt_matches(job, attempt_id=None, dispatch_attempt=None)
    assert _attempt_matches(job, attempt_id="token-one", dispatch_attempt=1)


def test_ab_measurements_require_paired_positive_finite_samples():
    assert _has_valid_ab_measurements({"a_times_us": [10.0], "b_times_us": [9.0]})
    assert not _has_valid_ab_measurements({"a_times_us": [], "b_times_us": []})
    assert not _has_valid_ab_measurements({"a_times_us": [10.0], "b_times_us": []})
    assert not _has_valid_ab_measurements(
        {"a_times_us": [float("nan")], "b_times_us": [9.0]}
    )
