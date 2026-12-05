"""Unit tests for the shared Authentik client."""

from unittest.mock import Mock, patch

import pytest
import requests

from five08.clients.authentik import AuthentikAPIError, AuthentikClient
from five08.tls import default_ca_bundle_path


def test_set_user_password_requires_a_204_and_posts_only_to_https() -> None:
    client = AuthentikClient("https://authentik.example.com", "test-token")
    response = Mock(status_code=204)
    with patch(
        "five08.clients.authentik.requests.request", return_value=response
    ) as request:
        client.set_user_password(user_id=42, password="generated")

    request.assert_called_once_with(
        "POST",
        "https://authentik.example.com/api/v3/core/users/42/set_password/",
        headers=client._headers(),
        json={"password": "generated"},
        timeout=20.0,
        verify=default_ca_bundle_path(),
        allow_redirects=False,
    )
    assert client.status_code == 204
    assert not response.mock_calls


@pytest.mark.parametrize("status", [200, 307, 400, 403, 500])
def test_set_user_password_never_reads_response_details_or_follows_redirects(
    status: int,
) -> None:
    response = Mock(status_code=status)
    client = AuthentikClient("https://authentik.example.com", "test-token")
    with patch(
        "five08.clients.authentik.requests.request", return_value=response
    ) as request:
        with pytest.raises(AuthentikAPIError, match=f"returned status {status}"):
            client.set_user_password(user_id=42, password="generated")

    request.assert_called_once()
    assert not response.mock_calls
    assert client.status_code == status


def test_set_user_password_hides_transport_error_details() -> None:
    client = AuthentikClient("https://authentik.example.com", "test-token")
    client.status_code = 404
    with patch(
        "five08.clients.authentik.requests.request",
        side_effect=requests.Timeout("generated"),
    ):
        with pytest.raises(AuthentikAPIError, match="Could not confirm") as error:
            client.set_user_password(user_id=42, password="generated")

    assert "generated" not in str(error.value)
    assert client.status_code is None


def test_set_user_password_rejects_insecure_urls_before_sending() -> None:
    client = AuthentikClient("http://authentik.example.com", "test-token")
    with patch("five08.clients.authentik.requests.request") as request:
        with pytest.raises(AuthentikAPIError, match="requires HTTPS"):
            client.set_user_password(user_id=42, password="generated")
    request.assert_not_called()


def test_create_user_posts_expected_payload() -> None:
    """User creation should post a minimal non-superuser payload."""
    mock_response = Mock()
    mock_response.status_code = 201
    mock_response.content = b'{"pk": 42}'
    mock_response.json.return_value = {"pk": 42}

    with patch(
        "five08.clients.authentik.requests.request",
        return_value=mock_response,
    ) as mock_request:
        result = AuthentikClient(
            "https://authentik.example.com",
            "secret",
        ).create_user(
            username="jane",
            name="Jane Doe",
            email="jane@508.dev",
        )

    assert result == {"pk": 42}
    mock_request.assert_called_once_with(
        "POST",
        "https://authentik.example.com/api/v3/core/users/",
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer secret",
            "Content-Type": "application/json",
        },
        params=None,
        json={
            "username": "jane",
            "name": "Jane Doe",
            "is_active": True,
            "type": "internal",
            "email": "jane@508.dev",
        },
        timeout=20.0,
        verify=default_ca_bundle_path(),
        allow_redirects=False,
    )


def test_create_user_preserves_post_across_redirect() -> None:
    """POST create-user should preserve method/body when Authentik returns a 301."""
    redirect_response = Mock()
    redirect_response.status_code = 301
    redirect_response.headers = {"Location": "/api/v3/core/users/"}
    redirect_response.content = b""
    redirect_response.text = ""

    success_response = Mock()
    success_response.status_code = 201
    success_response.content = b'{"pk": 42}'
    success_response.json.return_value = {"pk": 42}

    with patch(
        "five08.clients.authentik.requests.request",
        side_effect=[redirect_response, success_response],
    ) as mock_request:
        result = AuthentikClient(
            "https://authentik.example.com",
            "secret",
        ).create_user(
            username="jane",
            name="Jane Doe",
            email="jane@508.dev",
        )

    assert result == {"pk": 42}
    assert mock_request.call_count == 2
    first_call = mock_request.call_args_list[0]
    second_call = mock_request.call_args_list[1]
    assert first_call.args == (
        "POST",
        "https://authentik.example.com/api/v3/core/users/",
    )
    assert second_call.args == (
        "POST",
        "https://authentik.example.com/api/v3/core/users/",
    )
    assert first_call.kwargs["json"] == second_call.kwargs["json"]
    assert first_call.kwargs["allow_redirects"] is False
    assert second_call.kwargs["allow_redirects"] is False


def test_send_recovery_email_posts_required_stage() -> None:
    """Recovery emails should use the Authentik stage UUID payload."""
    mock_response = Mock()
    mock_response.status_code = 204
    mock_response.content = b""
    mock_response.text = ""

    with patch(
        "five08.clients.authentik.requests.request",
        return_value=mock_response,
    ) as mock_request:
        AuthentikClient(
            "https://authentik.example.com/api/v3",
            "secret",
        ).send_recovery_email(
            user_id=42,
            email_stage="3fa85f64-5717-4562-b3fc-2c963f66afa6",
        )

    mock_request.assert_called_once_with(
        "POST",
        "https://authentik.example.com/api/v3/core/users/42/recovery_email/",
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer secret",
            "Content-Type": "application/json",
        },
        params=None,
        json={"email_stage": "3fa85f64-5717-4562-b3fc-2c963f66afa6"},
        timeout=20.0,
        verify=default_ca_bundle_path(),
        allow_redirects=False,
    )


def test_send_recovery_email_retries_with_query_params_after_400() -> None:
    """Recovery email should retry with query params for older Authentik versions."""
    client = AuthentikClient("https://authentik.example.com/api/v3", "secret")

    with patch.object(
        client,
        "request",
        side_effect=[
            AuthentikAPIError(
                "Authentik request failed with status 400: Bad Request (Email stage does not exist.)"
            ),
            {},
        ],
    ) as mock_request:
        client.status_code = 400
        client.send_recovery_email(
            user_id=42,
            email_stage="3fa85f64-5717-4562-b3fc-2c963f66afa6",
        )

    assert mock_request.call_count == 2
    first_call = mock_request.call_args_list[0]
    second_call = mock_request.call_args_list[1]
    assert first_call.args == ("POST", "core/users/42/recovery_email/")
    assert first_call.kwargs == {
        "payload": {"email_stage": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}
    }
    assert second_call.args == ("POST", "core/users/42/recovery_email/")
    assert second_call.kwargs == {
        "params": {"email_stage": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}
    }


def test_resolve_email_stage_id_returns_explicit_override_without_lookup() -> None:
    """An explicit stage UUID should bypass the list call."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(client, "list_email_stages") as mock_list:
        result = client.resolve_email_stage_id(
            stage_name="default-recovery-email",
            stage_id="3fa85f64-5717-4562-b3fc-2c963f66afa6",
        )

    assert result == "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    mock_list.assert_not_called()


def test_resolve_email_stage_id_looks_up_exact_stage_name() -> None:
    """Stage name resolution should return the matched Email Stage UUID."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(
        client,
        "list_email_stages",
        return_value={
            "results": [
                {
                    "pk": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "name": "default-recovery-email",
                }
            ]
        },
    ) as mock_list:
        result = client.resolve_email_stage_id(
            stage_name="default-recovery-email",
        )

    assert result == "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    mock_list.assert_called_once_with(
        params={"name": "default-recovery-email", "page_size": 20, "page": 1}
    )


def test_resolve_email_stage_id_checks_later_pages() -> None:
    """Stage lookup should continue pagination before declaring a stage missing."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(
        client,
        "list_email_stages",
        side_effect=[
            {
                "pagination": {"current": 1, "total_pages": 2, "next": 2},
                "results": [{"pk": "ignore", "name": "other-stage"}],
            },
            {
                "pagination": {"current": 2, "total_pages": 2, "next": 0},
                "results": [
                    {
                        "pk": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                        "name": "default-recovery-email",
                    }
                ],
            },
        ],
    ) as mock_list:
        result = client.resolve_email_stage_id(
            stage_name="default-recovery-email",
        )

    assert result == "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    assert mock_list.call_args_list[0].kwargs == {
        "params": {"name": "default-recovery-email", "page_size": 20, "page": 1}
    }
    assert mock_list.call_args_list[1].kwargs == {
        "params": {"name": "default-recovery-email", "page_size": 20, "page": 2}
    }


def test_resolve_email_stage_id_raises_when_stage_name_missing() -> None:
    """Missing Email Stage names should surface a shared API error."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(client, "list_email_stages", return_value={"results": []}):
        with pytest.raises(
            AuthentikAPIError,
            match="No Authentik email stage found named 'default-recovery-email'",
        ):
            client.resolve_email_stage_id(stage_name="default-recovery-email")


def test_find_users_by_username_or_email_deduplicates_matches() -> None:
    """Username and email lookups should return unique users by id."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(
        client,
        "list_users",
        side_effect=[
            {"results": [{"pk": 42, "username": "jane", "email": "jane@508.dev"}]},
            {"results": [{"pk": 42, "username": "jane", "email": "jane@508.dev"}]},
        ],
    ) as mock_list:
        result = client.find_users_by_username_or_email(
            username="jane",
            email="jane@508.dev",
        )

    assert result == [{"pk": 42, "username": "jane", "email": "jane@508.dev"}]
    assert mock_list.call_count == 2


def test_find_users_by_username_or_email_checks_later_pages() -> None:
    """User search should continue pagination before deciding no exact match exists."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(
        client,
        "list_users",
        side_effect=[
            {
                "pagination": {"current": 1, "total_pages": 2, "next": 2},
                "results": [{"pk": 1, "username": "other", "email": "other@508.dev"}],
            },
            {
                "pagination": {"current": 2, "total_pages": 2, "next": 0},
                "results": [{"pk": 42, "username": "jane", "email": "jane@508.dev"}],
            },
            {
                "pagination": {"current": 1, "total_pages": 1, "next": 0},
                "results": [],
            },
        ],
    ) as mock_list:
        result = client.find_users_by_username_or_email(
            username="jane",
            email="jane@508.dev",
        )

    assert result == [{"pk": 42, "username": "jane", "email": "jane@508.dev"}]
    assert mock_list.call_args_list[0].kwargs == {
        "params": {"username": "jane", "page_size": 20, "page": 1}
    }
    assert mock_list.call_args_list[1].kwargs == {
        "params": {"username": "jane", "page_size": 20, "page": 2}
    }
    assert mock_list.call_args_list[2].kwargs == {
        "params": {"email": "jane@508.dev", "page_size": 20, "page": 1}
    }


def test_find_users_by_username_or_email_filters_non_exact_matches() -> None:
    """Search results should be filtered locally to exact username/email matches."""
    client = AuthentikClient("https://authentik.example.com", "secret")

    with patch.object(
        client,
        "list_users",
        side_effect=[
            {
                "results": [
                    {"pk": 1, "username": "jane-dev", "email": "jane@508.dev"},
                    {"pk": 2, "username": "jane", "email": "jane-other@508.dev"},
                ]
            },
            {
                "results": [
                    {"pk": 3, "username": "other", "email": "other@508.dev"},
                    {"pk": 4, "username": "jane", "email": "jane@508.dev"},
                ]
            },
        ],
    ):
        result = client.find_users_by_username_or_email(
            username="jane",
            email="jane@508.dev",
        )

    assert result == [
        {"pk": 2, "username": "jane", "email": "jane-other@508.dev"},
        {"pk": 4, "username": "jane", "email": "jane@508.dev"},
    ]


def test_request_raises_on_non_success_status() -> None:
    """Non-2xx Authentik responses should raise a shared API error."""
    mock_response = Mock()
    mock_response.status_code = 403
    mock_response.reason = "Forbidden"
    mock_response.text = '{"detail":"forbidden"}'
    mock_response.content = b'{"detail":"forbidden"}'
    mock_response.json.return_value = {"detail": "forbidden"}

    with patch(
        "five08.clients.authentik.requests.request",
        return_value=mock_response,
    ):
        with pytest.raises(
            AuthentikAPIError,
            match="Authentik request failed with status 403: Forbidden \\(forbidden\\)",
        ):
            AuthentikClient("https://authentik.example.com", "secret").get_user(42)
