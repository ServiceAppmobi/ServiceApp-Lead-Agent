import pytest

from app.config import settings
from app.modules.aws_sync import (
    _auth_headers,
    _extract_items,
    normalize_aws_provider,
    push_event_to_aws_webservice,
    sync_providers_from_aws_webservice,
)


def valid_provider():
    return {
        "provider_id": "crm-provider-001",
        "email": "provider@example.com",
        "name": "Provider",
        "service_category": "encanador",
        "city": "São Paulo",
        "lat": -23.5895,
        "lng": -46.6347,
        "has_serviceapp": False,
    }


@pytest.mark.parametrize(
    "field",
    ["provider_id", "email", "service_category", "city", "lat", "lng"],
)
def test_missing_required_provider_data_is_rejected(field):
    item = valid_provider()
    item.pop(field)
    with pytest.raises(ValueError):
        normalize_aws_provider(item)


def test_unknown_service_category_is_rejected_not_defaulted():
    item = valid_provider()
    item["service_category"] = ""
    with pytest.raises(ValueError):
        normalize_aws_provider(item)


def test_missing_coordinates_are_not_guessed_from_city_or_neighborhood():
    item = valid_provider()
    item.pop("lat")
    item.pop("lng")
    item["neighborhood"] = "Vila Mariana"
    with pytest.raises(ValueError):
        normalize_aws_provider(item)


def test_invalid_coordinate_is_rejected():
    item = valid_provider()
    item["lat"] = "NaN"
    with pytest.raises(ValueError):
        normalize_aws_provider(item)


def test_unrecognized_city_is_rejected():
    item = valid_provider()
    item["city"] = "Unknown city"
    with pytest.raises(ValueError):
        normalize_aws_provider(item)


def test_string_false_is_not_treated_as_true():
    item = valid_provider()
    item["has_serviceapp"] = "false"
    assert normalize_aws_provider(item)["has_serviceapp"] is False


def test_malformed_provider_envelope_is_rejected():
    with pytest.raises(ValueError):
        _extract_items({"unexpected": []})


def test_missing_dedicated_credential_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "aws_providers_api_key", "")
    with pytest.raises(RuntimeError):
        _auth_headers()


def test_crm_writeback_is_always_disabled():
    monkeypatch_result = push_event_to_aws_webservice("lead_sold", {"lead_id": "test"})
    assert monkeypatch_result["status"] == "blocked_no_approved_write_endpoint"


def test_provider_sync_requires_explicit_feature_flag(monkeypatch):
    monkeypatch.setattr(settings, "enable_aws_provider_sync", False)
    result = sync_providers_from_aws_webservice(db=None)
    assert result == {"status": "disabled_by_feature_flag", "synced": 0}
