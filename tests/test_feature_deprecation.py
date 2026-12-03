"""Tests for the removal notice the API reports for an API feature."""

import logging
from dataclasses import replace
from datetime import date
from typing import Any

import pytest
from builders import build_device, load_fixture_device, load_fixture_json
from yarl import URL

from vi_api_client import (
    Feature,
    FeatureDeprecation,
    FixtureViClient,
    redact_device,
    redact_feature,
)
from vi_api_client.const import API_BASE_URL, ENDPOINT_FEATURES
from vi_api_client.exceptions import ViResponseError
from vi_api_client.parsing import api_feature_to_flat_features

FIXTURE_DEVICES = FixtureViClient.get_available_fixture_devices()

_NOTICE = {"removalDate": "2024-09-15", "info": "replaced by heating.new.feature"}
_COMMAND_URL = (
    f"{API_BASE_URL}{ENDPOINT_FEATURES}/123/gateways/GW123/devices/0/"
    "features/heating.old.feature/commands/setValue"
)


def _api_feature(deprecated: object = None, **overrides: Any) -> dict[str, Any]:
    """Build one API feature, optionally with a `deprecated` entry."""
    api_feature: dict[str, Any] = {
        "feature": "heating.old.feature",
        "isEnabled": True,
        "isReady": True,
        "properties": {"value": {"type": "number", "value": 21}},
        "commands": {},
        **overrides,
    }
    if deprecated is not None:
        api_feature["deprecated"] = deprecated
    return api_feature


def _recorded_features() -> list[Feature]:
    """Parse the recorded API features: two deprecated ones and a replacement.

    The responses are stored under ``tests/fixtures`` so these tests do not
    depend on which notices a bundled device fixture currently reports.
    """
    return [
        feature
        for api_feature in load_fixture_json("deprecated_features.json")
        for feature in api_feature_to_flat_features(api_feature)
    ]


def test_recorded_deprecated_features_carry_the_notice_of_their_api_feature():
    # Act: Parse the recorded API features.
    features = {feature.name: feature for feature in _recorded_features()}

    # Assert: Every flat feature of a deprecated API feature carries its
    # notice, and the replacement carries none.
    replaced = FeatureDeprecation(
        removal_date=date(2024, 9, 15),
        info="replaced by heating.dhw.sensors.temperature.dhwCylinder",
    )
    for feature_name in (
        "heating.dhw.sensors.temperature.hotWaterStorage",
        "heating.dhw.sensors.temperature.hotWaterStorage.status",
    ):
        assert features[feature_name].deprecation == replaced
    assert features["heating.dhw.sensors.temperature.dhwCylinder"].deprecation is None
    assert features["heating.dhw.temperature.levels.min"].deprecation == (
        FeatureDeprecation(removal_date=date(2027, 3, 31), info="Not used anymore")
    )


@pytest.mark.parametrize("fixture_device", FIXTURE_DEVICES, ids=FIXTURE_DEVICES)
def test_every_fixture_notice_reaches_all_flat_features_of_its_api_feature(
    fixture_device,
):
    # Arrange: Load the raw API features of one bundled fixture. The test
    # reads the notices from the fixture itself, so it holds for whatever a
    # refreshed fixture reports.
    api_features = load_fixture_device(fixture_device)["data"]

    for api_feature in api_features:
        # Act: Parse each API feature on its own to keep the link to its notice.
        features = api_feature_to_flat_features(api_feature)

        # Assert: Every flat feature carries exactly the reported notice, and
        # a regular API feature yields none.
        notice = api_feature.get("deprecated")
        expected = (
            None
            if notice is None
            else FeatureDeprecation(
                removal_date=date.fromisoformat(notice["removalDate"]),
                info=notice["info"],
            )
        )
        assert all(feature.deprecation == expected for feature in features)


def test_deprecated_api_feature_without_properties_yields_no_flat_feature():
    # Arrange: A disabled deprecated API feature that reports no properties,
    # as devices do for features they no longer serve.
    api_feature = _api_feature(_NOTICE, isEnabled=False, properties={})

    # Act and assert: There is no flat feature to carry the notice.
    assert api_feature_to_flat_features(api_feature) == []


@pytest.mark.parametrize(
    ("deprecated", "expected"),
    [
        pytest.param(
            _NOTICE,
            FeatureDeprecation(date(2024, 9, 15), "replaced by heating.new.feature"),
            id="date-and-info",
        ),
        pytest.param(
            {"info": "Not used anymore"},
            FeatureDeprecation(None, "Not used anymore"),
            id="missing-removal-date",
        ),
        pytest.param(
            {"removalDate": "", "info": "Not used anymore"},
            FeatureDeprecation(None, "Not used anymore"),
            id="empty-removal-date",
        ),
        pytest.param(
            {"removalDate": "   ", "info": "Not used anymore"},
            FeatureDeprecation(None, "Not used anymore"),
            id="whitespace-removal-date",
        ),
        pytest.param(
            {"removalDate": "2027-03-31"},
            FeatureDeprecation(date(2027, 3, 31), None),
            id="missing-info",
        ),
        pytest.param({}, FeatureDeprecation(None, None), id="empty-notice"),
        pytest.param(
            {**_NOTICE, "replacement": {"feature": "heating.new.feature"}},
            FeatureDeprecation(date(2024, 9, 15), "replaced by heating.new.feature"),
            id="unknown-extra-key",
        ),
    ],
)
def test_notice_fields_are_optional_and_unknown_keys_are_ignored(
    deprecated, expected, caplog
):
    # Act: Parse an API feature with the given notice.
    with caplog.at_level(logging.DEBUG, logger="vi_api_client.parsing"):
        (feature,) = api_feature_to_flat_features(_api_feature(deprecated))

    # Assert: Missing or blank dates become None silently and info stays verbatim.
    assert feature.deprecation == expected
    assert caplog.records == []


@pytest.mark.parametrize(
    "removal_date",
    [
        pytest.param("15.09.2024", id="local-date-format"),
        pytest.param("2024-02-30", id="impossible-date"),
        pytest.param("2024-09-15T00:00:00Z", id="date-with-time"),
        pytest.param("20240915", id="compact-date"),
        pytest.param("TBD", id="free-text"),
    ],
)
def test_unparseable_removal_date_falls_back_to_none_and_logs_debug(
    removal_date, caplog
):
    # Arrange: A deprecation notice whose removalDate string is not YYYY-MM-DD.
    deprecated = {"removalDate": removal_date, "info": "Not used anymore"}

    # Act: Parse the API feature while capturing debug logs.
    with caplog.at_level(logging.DEBUG, logger="vi_api_client.parsing"):
        (feature,) = api_feature_to_flat_features(_api_feature(deprecated))

    # Assert: Parsing succeeds with removal_date=None and logs feature + raw value.
    assert feature.deprecation == FeatureDeprecation(None, "Not used anymore")
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.DEBUG
    assert "heating.old.feature" in record.message
    assert repr(removal_date) in record.message


@pytest.mark.parametrize(
    ("deprecated", "message"),
    [
        pytest.param(True, "deprecated must be an object", id="boolean-notice"),
        pytest.param("2024-09-15", "deprecated must be an object", id="text-notice"),
        pytest.param([_NOTICE], "deprecated must be an object", id="list-notice"),
        pytest.param(
            {"removalDate": 20240915},
            "removalDate must be a string",
            id="numeric-removal-date",
        ),
        pytest.param({"info": 5}, "info must be a string", id="numeric-info"),
    ],
)
def test_malformed_notices_fail_loudly(deprecated, message):
    # Act and assert: A known field with the wrong type fails with the feature name.
    with pytest.raises(ViResponseError, match=message) as exc_info:
        api_feature_to_flat_features(_api_feature(deprecated))
    assert "heating.old.feature" in str(exc_info.value)


def test_schedule_and_its_other_properties_carry_the_notice():
    # Arrange: A deprecated schedule API feature with a second property.
    api_feature = _api_feature(
        _NOTICE,
        feature="heating.old.schedule",
        properties={
            "active": {"type": "boolean", "value": True},
            "entries": {"type": "Schedule", "value": {"mon": []}},
        },
    )

    # Act: Parse the API feature.
    features = api_feature_to_flat_features(api_feature)

    # Assert: The schedule feature and the flat property both carry it.
    assert [feature.name for feature in features] == [
        "heating.old.schedule",
        "heating.old.schedule.active",
    ]
    assert all(feature.deprecation is not None for feature in features)


def test_time_series_and_its_consumption_aliases_carry_the_notice():
    # Arrange: A deprecated consumption time series, the kind of API feature
    # whose day and year values produce the synthetic aliases.
    api_feature = _api_feature(
        _NOTICE,
        feature="heating.power.consumption.heating",
        properties={
            "day": {"type": "array", "value": [1.5, 2.5], "unit": "kilowattHour"},
            "year": {"type": "array", "value": [300.0], "unit": "kilowattHour"},
        },
    )

    # Act: Parse the API feature.
    features = api_feature_to_flat_features(api_feature)

    # Assert: The single complex feature and both aliases carry the notice.
    assert [feature.name for feature in features] == [
        "heating.power.consumption.heating",
        "heating.power.consumption.heating.currentDay",
        "heating.power.consumption.heating.currentYear",
    ]
    expected = FeatureDeprecation(date(2024, 9, 15), "replaced by heating.new.feature")
    assert all(feature.deprecation == expected for feature in features)


def test_notice_takes_part_in_equality_and_repr():
    # Arrange: The same feature with and without a notice.
    (deprecated,) = api_feature_to_flat_features(_api_feature(_NOTICE))
    (regular,) = api_feature_to_flat_features(_api_feature())

    # Assert: The notice distinguishes the two and is visible in the repr.
    assert deprecated != regular
    assert replace(regular, deprecation=deprecated.deprecation) == deprecated
    assert "replaced by heating.new.feature" in repr(deprecated)
    assert "deprecation=None" in repr(regular)


async def test_deprecated_feature_is_written_like_any_other_and_keeps_its_notice(
    vi_client, mock_responses
):
    # Arrange: A deprecated writable API feature whose removal date has
    # passed. No bundled fixture reports a deprecated writable feature.
    api_feature = _api_feature(
        _NOTICE,
        commands={
            "setValue": {
                "isExecutable": True,
                "name": "setValue",
                "params": {"value": {"type": "number", "required": True}},
                "uri": _COMMAND_URL,
            }
        },
    )
    device = build_device("0", "123", "GW123")
    mock_responses.post(
        f"{API_BASE_URL}{ENDPOINT_FEATURES}/123/gateways/GW123/devices/0/"
        "features/filter",
        payload={"data": [api_feature]},
    )
    mock_responses.post(_COMMAND_URL, payload={"data": {"success": True}})
    device = await vi_client.refresh_device(device)
    feature = device.get_feature("heating.old.feature")
    assert feature is not None
    assert feature.is_settable

    # Act: Write the feature.
    updated_device = await vi_client.set_feature(device, feature, 22)

    # Assert: The command is sent, and the command-updated snapshot keeps
    # the notice next to the new value.
    (request,) = mock_responses.requests[("POST", URL(_COMMAND_URL))]
    assert await request.json() == {"value": 22}
    updated_feature = updated_device.get_feature("heating.old.feature")
    assert updated_feature is not None
    assert updated_feature.value == 22
    assert updated_feature.deprecation == feature.deprecation


def test_redaction_keeps_the_notice_unchanged():
    # Arrange: The recorded features, two of them deprecated, on one device.
    features = _recorded_features()
    feature = next(feature for feature in features if feature.deprecation is not None)
    device = replace(build_device("7654321"), features=features)

    # Act: Redact the feature and the device.
    redacted_feature = redact_feature(feature)
    redacted_device = redact_device(device)

    # Assert: The notice carries no identifier and passes through unredacted.
    assert redacted_feature.deprecation == feature.deprecation
    assert [feature.deprecation for feature in redacted_device.features] == [
        feature.deprecation for feature in features
    ]
