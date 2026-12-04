"""Tests for the ESConfig model."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import (
    EVIDENCE_SAMPLE_DIGEST_BITS,
    TOML,
    AzureBlobConfig,
    DedupAssessmentRecordingConfig,
    DedupCandidateScoringConfig,
    ESConfig,
)
from app.domain.references.models.models import RetrievalPolicyName
from app.persistence.blob.models import BlobContainer


def test_es_config_api_key_auth():
    """Test ESConfig with API key authentication."""
    config = ESConfig(cloud_id="test-cloud-id", api_key="test-api-key")
    assert config.uses_api_key is True
    assert config.cloud_id == "test-cloud-id"
    assert config.api_key == "test-api-key"


def test_es_config_insecure_url():
    """Test ESConfig with insecure URL."""
    config = ESConfig(es_insecure_url="http://localhost:9200/")
    assert str(config.es_insecure_url) == "http://localhost:9200/"
    assert config.uses_api_key is False


def test_es_config_traditional_auth():
    """Test ESConfig with traditional authentication."""
    config = ESConfig(es_url="https://localhost:9200/", es_user="user", es_pass="pass")
    assert config.es_user == "user"
    assert config.es_pass == "pass"
    assert config.es_hosts == ["https://localhost:9200/"]


def test_es_config_invalid_auth():
    """Test ESConfig with invalid authentication setup."""
    with pytest.raises(ValidationError):
        ESConfig()


def test_es_config_multiple_auth_methods_invalid():
    """Test ESConfig with multiple conflicting authentication methods."""
    with pytest.raises(ValidationError):
        ESConfig(
            cloud_id="test-cloud-id",
            api_key="test-api-key",
            es_insecure_url="http://localhost:9200/",
            es_user="user",
            es_pass="pass",
        )


def test_blob_backend_config_requires_all_containers():
    """Backend configs must include a container for every BlobContainer value."""
    with pytest.raises(ValidationError, match="operations"):
        AzureBlobConfig(
            storage_account_name="acct",
            containers={BlobContainer.FULL_TEXTS: "full-texts"},
        )
    with pytest.raises(ValidationError, match="full_texts"):
        AzureBlobConfig(
            storage_account_name="acct",
            containers={BlobContainer.OPERATIONS: "ops"},
        )


def test_azure_blob_config_account_urls_default_to_storage_account():
    """Without overrides, both account URLs are the public Azure endpoint."""
    config = AzureBlobConfig(
        storage_account_name="acct",
        containers={c: "test" for c in BlobContainer},
    )

    assert config.account_url == "https://acct.blob.core.windows.net"
    assert config.public_account_url == "https://acct.blob.core.windows.net"


def test_azure_blob_config_endpoint_overrides_both_account_urls():
    """An endpoint override applies to the public account URL when it is unset."""
    config = AzureBlobConfig(
        storage_account_name="devstoreaccount1",
        endpoint="http://azurite:10000/devstoreaccount1/",
        containers={c: "test" for c in BlobContainer},
    )

    assert config.account_url == "http://azurite:10000/devstoreaccount1"
    assert config.public_account_url == "http://azurite:10000/devstoreaccount1"


def test_azure_blob_config_public_endpoint_overrides_public_account_url():
    """A public endpoint override applies only to the public account URL."""
    config = AzureBlobConfig(
        storage_account_name="devstoreaccount1",
        endpoint="http://azurite:10000/devstoreaccount1",
        public_endpoint="http://localhost:10000/devstoreaccount1/",
        containers={c: "test" for c in BlobContainer},
    )

    assert config.account_url == "http://azurite:10000/devstoreaccount1"
    assert config.public_account_url == "http://localhost:10000/devstoreaccount1"


def test_azure_blob_config_shared_key_credential():
    """An account key yields a named key credential; managed identity yields None."""
    key_config = AzureBlobConfig(
        storage_account_name="devstoreaccount1",
        credential="a2V5",
        containers={c: "test" for c in BlobContainer},
    )
    managed_identity_config = AzureBlobConfig(
        storage_account_name="acct",
        containers={c: "test" for c in BlobContainer},
    )

    credential = key_config.shared_key_credential
    assert credential is not None
    assert credential.named_key.name == "devstoreaccount1"
    assert credential.named_key.key == "a2V5"
    assert managed_identity_config.shared_key_credential is None


def test_candidate_selection_config_defaults_to_production_policy_and_k():
    """Candidate selection uses the deployed policy unless explicitly overridden."""
    config = DedupCandidateScoringConfig()

    assert config.default_retrieval_policy is RetrievalPolicyName.CANDIDATE_SELECTION_V2
    assert config.candidate_k == 10
    assert config.retrieval_terminate_after == 50_000
    assert config.retrieval_search_timeout_seconds == 4.0


def test_dedup_assessment_recording_defaults_to_one_in_64_evidence_sample():
    """Default recording keeps evidence for one in 64 uninteresting assessments."""
    # The default is the deployed rate, so an override that sets only another key
    # (Terraform replaces the whole map) cannot silently widen the sample.
    config = DedupAssessmentRecordingConfig()

    assert config.evidence_sample_rate_bits == 6


@pytest.mark.parametrize(
    "sample_rate_bits", [None, 0, 1, 8, EVIDENCE_SAMPLE_DIGEST_BITS]
)
def test_dedup_assessment_recording_accepts_valid_sample_rate_bits(
    sample_rate_bits: int | None,
):
    """Evidence sampling is configured as a base-2 sample-rate exponent."""
    config = DedupAssessmentRecordingConfig(evidence_sample_rate_bits=sample_rate_bits)

    assert config.evidence_sample_rate_bits == sample_rate_bits


@pytest.mark.parametrize("sample_rate_bits", [-1, EVIDENCE_SAMPLE_DIGEST_BITS + 1])
def test_dedup_assessment_recording_rejects_invalid_sample_rate_bits(
    sample_rate_bits: int,
):
    """A rate the sampler's digest cannot express is refused at configuration time."""
    with pytest.raises(ValidationError):
        DedupAssessmentRecordingConfig(evidence_sample_rate_bits=sample_rate_bits)


def test_app_version_is_the_deployed_git_sha(monkeypatch: pytest.MonkeyPatch):
    """Deployed images set APP_VERSION, as pyproject.toml's version isn't bumped."""
    monkeypatch.setenv("APP_VERSION", "abc1234")

    assert TOML(toml_path=Path.cwd()).app_version == "abc1234"


def test_app_version_falls_back_to_pyproject(monkeypatch: pytest.MonkeyPatch):
    """Local runs and tests have no APP_VERSION."""
    monkeypatch.delenv("APP_VERSION", raising=False)
    toml = TOML(toml_path=Path.cwd())

    assert toml.app_version == toml.pyproject_toml["project"]["version"]
