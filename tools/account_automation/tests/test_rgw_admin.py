from unittest.mock import patch

import pytest
import requests

from account_automation.services.rgw_admin import RgwAdminClient, RgwBucket


# A realistic implicit-tenant UID and its project-id half, used by delete tests.
_PID = "11111111111111111111111111111111"
_UID = f"{_PID}${_PID}"


def _prepare_request(client: RgwAdminClient, url: str) -> requests.PreparedRequest:
    request = requests.Request("GET", url, params={"uid": "test"})
    return client._session.prepare_request(request)


def test_prepared_request_includes_host_with_explicit_port() -> None:
    client = _make_client()

    prepared = _prepare_request(client, "https://s3.cloudnative.tw:6780/admin/bucket")

    assert prepared.headers["Host"] == "s3.cloudnative.tw:6780"


def test_prepared_request_includes_host_without_default_https_port() -> None:
    client = RgwAdminClient(
        "https://rgw.example.com",
        "access-key",
        "secret-key",
        "cloudnative",
    )

    prepared = _prepare_request(client, "https://rgw.example.com/admin/bucket")

    assert prepared.headers["Host"] == "rgw.example.com"


def _make_client() -> RgwAdminClient:
    return RgwAdminClient(
        "https://s3.cloudnative.tw:6780",
        "access-key",
        "secret-key",
        "cloudnative",
    )


def _mock_response(status_code: int) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = b""
    return resp


def test_delete_bucket_succeeds_on_200() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(200)):
        client.delete_bucket("test-bucket")


def test_delete_bucket_treats_404_as_success() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(404)):
        client.delete_bucket("already-gone")


def test_delete_bucket_passes_tenant_param() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(200)) as mock_del:
        client.delete_bucket("my-bucket", tenant=_PID)

    _, kwargs = mock_del.call_args
    assert kwargs["params"]["tenant"] == _PID
    assert kwargs["params"]["bucket"] == "my-bucket"


def test_delete_bucket_omits_tenant_when_empty() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(200)) as mock_del:
        client.delete_bucket("my-bucket")

    _, kwargs = mock_del.call_args
    assert "tenant" not in kwargs["params"]


def test_delete_bucket_raises_on_500() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(500)):
        with pytest.raises(requests.HTTPError):
            client.delete_bucket("test-bucket")


def test_delete_user_succeeds_on_200() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(200)):
        client.delete_user(_UID)


def test_delete_user_treats_404_as_success() -> None:
    client = _make_client()
    with patch.object(client._session, "delete", return_value=_mock_response(404)):
        client.delete_user(_UID)


def test_delete_implicit_tenant_user_formats_uid() -> None:
    client = _make_client()
    with patch.object(client, "delete_user") as mock_delete_user:
        client.delete_implicit_tenant_user(_PID)

    mock_delete_user.assert_called_once_with(_UID)


def test_init_rejects_non_https_url() -> None:
    with pytest.raises(ValueError, match="not HTTPS"):
        RgwAdminClient("http://rgw.example.com", "a", "s")


@pytest.mark.parametrize("url", [
    "http://localhost:6780",
    "http://127.0.0.1:6780",
    "http://[::1]:6780",
])
def test_init_allows_loopback_over_http(url: str) -> None:
    # Should not raise; loopback is treated as a secure context.
    RgwAdminClient(url, "a", "s")


def test_delete_user_rejects_non_implicit_uid() -> None:
    client = _make_client()
    with pytest.raises(ValueError, match="implicit-tenant"):
        client.delete_user("some-arbitrary-uid")


def test_delete_user_rejects_mismatched_halves() -> None:
    # The backreference must reject <pid1>$<pid2> with pid1 != pid2.
    other = "22222222222222222222222222222222"
    client = _make_client()
    with pytest.raises(ValueError, match="implicit-tenant"):
        client.delete_user(f"{_PID}${other}")


def test_delete_user_rejects_trailing_newline() -> None:
    # fullmatch (not match) must reject a UID with a trailing newline.
    client = _make_client()
    with pytest.raises(ValueError, match="implicit-tenant"):
        client.delete_user(f"{_UID}\n")


def test_delete_bucket_rejects_malformed_tenant() -> None:
    client = _make_client()
    with pytest.raises(ValueError, match="project-id shape"):
        client.delete_bucket("my-bucket", tenant="not-a-project-id")


def test_delete_bucket_rejects_tenant_with_trailing_newline() -> None:
    client = _make_client()
    with pytest.raises(ValueError, match="project-id shape"):
        client.delete_bucket("my-bucket", tenant=f"{_PID}\n")


def test_init_rejects_loopback_host_confusion() -> None:
    # A userinfo-prefixed URL must not be treated as loopback: the real host
    # is evil.com, so the cleartext guard must still fire.
    with pytest.raises(ValueError, match="not HTTPS"):
        RgwAdminClient("http://localhost@evil.com/", "a", "s")


def test_list_implicit_tenant_uids_uses_user_list_pagination() -> None:
    client = _make_client()
    page_one = {
        "keys": [
            "11111111111111111111111111111111$11111111111111111111111111111111",
            "not-an-implicit-user",
        ],
        "truncated": True,
        "marker": "page-2",
    }
    page_two = {
        "keys": [
            "22222222-2222-2222-2222-222222222222$22222222-2222-2222-2222-222222222222",
        ],
        "truncated": False,
    }

    with patch.object(client, "_get", side_effect=[page_one, page_two]) as mock_get:
        result = client.list_implicit_tenant_uids()

    assert result == [
        "11111111111111111111111111111111$11111111111111111111111111111111",
        "22222222-2222-2222-2222-222222222222$22222222-2222-2222-2222-222222222222",
    ]
    assert mock_get.call_count == 2
    assert mock_get.call_args_list[0].args == ("user",)
    assert mock_get.call_args_list[0].kwargs == {"list": "true"}
    assert mock_get.call_args_list[1].args == ("user",)
    assert mock_get.call_args_list[1].kwargs == {"list": "true", "marker": "page-2"}


def test_list_user_buckets_treats_empty_200_for_missing_user_as_no_buckets() -> None:
    # Ceph 21.2.0 answers GET /admin/bucket?uid=<missing user> with 200 and an
    # empty body, where earlier releases returned 404.
    client = _make_client()
    with patch.object(
        client._session, "get", side_effect=[_mock_response(200), _mock_response(404)]
    ) as mock_get:
        assert client.list_user_buckets(_PID) == []

    assert mock_get.call_args_list[0].args[0].endswith("/admin/bucket")
    assert mock_get.call_args_list[1].args[0].endswith("/admin/user")
    assert mock_get.call_args_list[1].kwargs["params"] == {"uid": f"{_PID}${_PID}"}


def test_list_user_buckets_raises_on_empty_200_for_existing_user() -> None:
    # A blank listing for a user that exists (/admin/user 200) must fail, not
    # read as "no buckets".
    client = _make_client()
    with (
        patch.object(
            client._session, "get", side_effect=[_mock_response(200), _mock_response(200)]
        ),
        pytest.raises(requests.JSONDecodeError),
    ):
        client.list_user_buckets(_PID)


def test_list_user_buckets_raises_on_non_json_body_without_user_lookup() -> None:
    # A proxy error page is a failed listing, not a missing user.
    client = _make_client()
    html = _mock_response(200)
    html._content = b"<html>502 Bad Gateway</html>"
    with (
        patch.object(client._session, "get", return_value=html) as mock_get,
        pytest.raises(requests.JSONDecodeError),
    ):
        client.list_user_buckets(_PID)

    assert mock_get.call_count == 1


def test_list_user_buckets_raises_on_unexpected_shape() -> None:
    client = _make_client()
    with (
        patch.object(client, "_get", return_value={"Code": "InternalError"}),
        pytest.raises(ValueError, match="bucket listing"),
    ):
        client.list_user_buckets(_PID)


_BUCKET = {
    "bucket": "data",
    "usage": {"rgw.main": {"num_objects": 3, "size_actual": 4096}},
}


@pytest.mark.parametrize("bad_entry", [
    {},
    {"bucket": ""},
    {"bucket": None},
    {"bucket": 7},
    "data",
    None,
    {"bucket": "b", "usage": None},
    {"bucket": "b", "usage": {"rgw.main": []}},
    {"bucket": "b", "usage": {"rgw.main": {"num_objects": "3"}}},
    {"bucket": "b", "usage": {"rgw.main": {"size_actual": None}}},
])
def test_list_user_buckets_raises_on_a_malformed_entry(bad_entry: object) -> None:
    client = _make_client()
    with (
        patch.object(client, "_get", return_value=[_BUCKET, bad_entry]),
        pytest.raises(ValueError, match="bucket listing"),
    ):
        client.list_user_buckets(_PID)


def test_list_user_buckets_accepts_valid_and_never_used_buckets() -> None:
    client = _make_client()
    # RGW reports empty usage for a bucket that never held an object.
    with patch.object(client, "_get", return_value=[_BUCKET, {"bucket": "new", "usage": {}}]):
        buckets = client.list_user_buckets(_PID)

    assert buckets == [
        RgwBucket(name="data", tenant=_PID, num_objects=3, size_bytes=4096),
        RgwBucket(name="new", tenant=_PID, num_objects=0, size_bytes=0),
    ]


def test_empty_listings_stay_empty() -> None:
    client = _make_client()
    with patch.object(client, "_get", return_value=[]):
        assert client.list_user_buckets(_PID) == []
    with patch.object(client, "_get", return_value={"keys": [], "truncated": False}):
        assert client.list_implicit_tenant_uids() == []


@pytest.mark.parametrize("page", [
    ["unexpected"],
    {"Code": "InternalError"},
    {"keys": "unexpected"},
    # Truncated with no marker to continue from: the rest would be lost.
    {"keys": [_UID], "truncated": True},
    {"keys": [_UID], "truncated": True, "marker": ""},
    {"keys": [_UID], "truncated": True, "marker": 7},
    # Not known to be the last page.
    {"keys": [_UID]},
    {"keys": [_UID], "truncated": None},
    {"keys": [_UID], "truncated": "false"},
    {"keys": [_UID, None], "truncated": False},
    {"keys": [_UID, {"user_id": "x"}], "truncated": False},
    {"keys": [_UID, ""], "truncated": False},
])
def test_list_implicit_tenant_uids_raises_on_unexpected_shape(page: object) -> None:
    client = _make_client()
    with (
        patch.object(client, "_get", return_value=page),
        pytest.raises(ValueError, match="user listing"),
    ):
        client.list_implicit_tenant_uids()


def test_list_implicit_tenant_uids_raises_on_repeated_marker() -> None:
    page = {"keys": [_UID], "truncated": True, "marker": "m"}
    client = _make_client()
    # Two pages only, so a missing check fails on the third call instead of looping.
    with (
        patch.object(client, "_get", side_effect=[page, page]),
        pytest.raises(ValueError, match="without a new marker"),
    ):
        client.list_implicit_tenant_uids()


def test_list_implicit_tenant_uids_raises_on_http_error() -> None:
    client = _make_client()
    with (
        patch.object(client._session, "get", return_value=_mock_response(500)),
        pytest.raises(requests.HTTPError),
    ):
        client.list_implicit_tenant_uids()


def test_requests_carry_connect_timeout_only() -> None:
    client = _make_client()
    with (
        patch.object(client._session, "get", return_value=_mock_response(404)) as mock_get,
        patch.object(client._session, "delete", return_value=_mock_response(200)) as mock_del,
    ):
        client.list_user_buckets(_PID)
        client.delete_bucket("my-bucket", tenant=_PID)

    # Connect timeout only: a read timeout would fail a slow but healthy listing
    # or purge, and with it the whole account deletion.
    assert mock_get.call_args.kwargs["timeout"] == (10.0, None)
    assert mock_del.call_args.kwargs["timeout"] == (10.0, None)
