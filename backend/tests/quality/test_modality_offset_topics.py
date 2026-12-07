from hc_data_platform.quality import ModalityOffsetProfileV1, QualityCode, QualityEngine, QualityProfileV1
from tests.quality.test_quality import _input, _profile
from tests.quality.test_rule_evidence import rule


MS = 1_000_000


def test_per_topic_offset_limits_preserve_default_profile_and_report_effective_thresholds():
    default = ModalityOffsetProfileV1(maximum_p95_offset_ns_risk=20*MS, maximum_p95_offset_ns_reject=25*MS)
    legacy = _profile(engine_version="be06-qc/4", modality_offset=default)
    legacy_json = legacy.model_dump(mode="json")
    # Fingerprint taken from this same frozen profile before per-topic thresholds existed.
    assert legacy.content_sha256() == "f7a0542cb31c8fd8644bb974410001548e91b07f35bceff574ecc669a23da720"
    assert "modality_offset_profiles" not in legacy_json
    empty = QualityProfileV1.model_validate({**legacy_json, "modality_offset_profiles": {}})
    assert empty.model_dump(mode="json") == legacy_json and empty.content_sha256() == legacy.content_sha256()

    override = ModalityOffsetProfileV1(maximum_p95_offset_ns_risk=20*MS, maximum_p95_offset_ns_reject=50*MS)
    profile = QualityProfileV1.model_validate({**legacy_json, "modality_offset_profiles": {"/action": override}})
    assert profile.content_sha256() != legacy.content_sha256()
    assert profile.modality_offset_for("/action") == override
    assert profile.modality_offset_for("/observation/state") == default
    assert QualityProfileV1.model_validate_json(profile.model_dump_json()).content_sha256() == profile.content_sha256()

    observed = {"/action": (31*MS,), "/observation/state": (31*MS,)}
    engine = QualityEngine()
    evaluated = engine.evaluate_with_evidence(_input(modality_offsets_ns=observed), profile)
    action = rule(evaluated, QualityCode.MODALITY_OFFSET, "/action")
    state = rule(evaluated, QualityCode.MODALITY_OFFSET, "/observation/state")
    assert action.status == "warn" and action.thresholds == override.model_dump()
    assert state.status == "fail" and state.thresholds == default.model_dump()

    over_limit = {**observed, "/action": (51*MS,)}
    rejected = engine.evaluate_with_evidence(_input(modality_offsets_ns=over_limit), profile)
    assert rule(rejected, QualityCode.MODALITY_OFFSET, "/action").status == "fail"
