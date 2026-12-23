import pytest

from rest_framework.exceptions import ValidationError

from wagtail_localize_smartling.api.serializers import (
    AddLocaleToJobResponseSerializer,
    UploadFileToBatchResponseSerializer,
)


pytestmark = [pytest.mark.django_db]


def test_UploadFileToBatchResponseSerializer__valid():
    valid_response = {
        "response": {
            "code": "ACCEPTED",
            "data": None,  # The regular ResponseSerializer would not like this None
        }
    }
    serializer = UploadFileToBatchResponseSerializer(data=valid_response)
    assert serializer.is_valid(), serializer.errors
    validated_data = serializer.validated_data
    assert validated_data["response"]["code"] == "ACCEPTED"
    assert validated_data["response"]["data"] is None


def test_UploadFileToBatchResponseSerializer__invalid_code():
    invalid_response = {
        "response": {
            "code": "REJECTED",
            "data": None,
        }
    }
    serializer = UploadFileToBatchResponseSerializer(data=invalid_response)
    with pytest.raises(ValidationError):
        serializer.is_valid(raise_exception=True)


def test_UploadFileToBatchResponseSerializer__data_present():
    valid_response = {
        "response": {
            "code": "ACCEPTED",
            "data": {"file_id": "12345"},  # Unrealistic to get a value back for `data`, but not impossible
        }
    }
    serializer = UploadFileToBatchResponseSerializer(data=valid_response)
    assert serializer.is_valid(), serializer.errors
    validated_data = serializer.validated_data
    assert validated_data["response"]["code"] == "ACCEPTED"
    assert validated_data["response"]["data"] == {}  # cleaned up to {} but still falsey


def test_UploadFileToBatchResponseSerializer__data_and_errors():
    invalid_response = {
        "response": {
            "code": "ACCEPTED",
            "data": {"file_id": "12345"},
            "errors": [{"key": "ERROR_KEY", "message": "Some error"}],
        }
    }
    serializer = UploadFileToBatchResponseSerializer(data=invalid_response)
    with pytest.raises(ValidationError):
        serializer.is_valid(raise_exception=True)


def test_UploadFileToBatchResponseSerializer__error_response():
    """A Smartling error body carries `errors` and no `data` key at all."""
    error_response = {
        "response": {
            "code": "VALIDATION_ERROR",
            "errors": [{"key": "file", "message": "no strings to translate"}],
        }
    }
    serializer = UploadFileToBatchResponseSerializer(data=error_response)

    assert serializer.is_valid(), serializer.errors

    code, errors = serializer.response_errors
    assert code == "VALIDATION_ERROR"
    assert [error["message"] for error in errors] == ["no strings to translate"]


def test_UploadFileToBatchResponseSerializer__response_is_not_an_object():
    serializer = UploadFileToBatchResponseSerializer(data={"response": "ACCEPTED"})

    with pytest.raises(ValidationError):
        serializer.is_valid(raise_exception=True)


def test_AddLocaleToJobResponseSerializer__success_body_without_a_data_key():
    """Smartling leaves the `data` key out entirely on some endpoints."""
    success_response = {
        "response": {
            "code": "SUCCESS",
        }
    }
    serializer = AddLocaleToJobResponseSerializer(data=success_response)

    assert serializer.is_valid(), serializer.errors
    assert serializer.response_data is None
