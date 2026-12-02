import time
from datetime import date
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .exceptions import (
    GitHubConnectionException,
    GitHubRateLimitException,
    GitHubServerErrorException,
    GitHubTimeoutException,
    GitHubUserNotFoundException,
)
from .models import ContributionDay, GitHubProfile
from .serializers import GitHubProfileSerializer
from .services import GITHUB_GRAPHQL_URL, GRAPHQL_QUERY, GitHubService


def _sample_calendar(total_contributions=15):
    return {
        "totalContributions": total_contributions,
        "weeks": [
            {
                "contributionDays": [
                    {
                        "date": "2026-11-01",
                        "contributionCount": total_contributions,
                        "contributionLevel": "THIRD_QUARTILE",
                    }
                ]
            }
        ],
    }


def _github_payload(calendar=None):
    return {
        "data": {
            "user": {
                "contributionsCollection": {
                    "contributionCalendar": calendar or _sample_calendar()
                }
            }
        }
    }


def _mock_response(status_code=200, payload=None, headers=None):
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    response.json.return_value = payload if payload is not None else {}
    return response


class ModelTests(TestCase):
    """تست‌های مدل‌ها و محدودیت‌های دیتابیس"""

    def setUp(self):
        self.profile = GitHubProfile.objects.create(
            username="test_dev", total_contributions=10
        )

    def test_profile_str(self):
        self.assertEqual(str(self.profile), "test_dev")

    def test_unique_profile_date_constraint(self):
        """تست عدم امکان ثبت دو رکورد مشارکت در یک تاریخ برای یک کاربر"""
        ContributionDay.objects.create(
            profile=self.profile,
            date=date(2026, 11, 1),
            contribution_count=3,
            contribution_level="FIRST_QUARTILE",
        )

        with self.assertRaises(IntegrityError):
            ContributionDay.objects.create(
                profile=self.profile,
                date=date(2026, 11, 1),
                contribution_count=5,
                contribution_level="SECOND_QUARTILE",
            )


class SerializerTests(TestCase):
    """تست‌های ساختار خروجی Serializer"""

    def test_github_profile_serializer_empty_contributions(self):
        profile = GitHubProfile.objects.create(username="empty_user")
        serializer = GitHubProfileSerializer(profile)
        self.assertEqual(serializer.data["username"], "empty_user")
        self.assertEqual(serializer.data["contribution_days"], [])


class ProfileAPITests(APITestCase):
    """تست اندپوینت‌های خواندنی پروفایل و لیست مشارکت‌ها"""

    def setUp(self):
        self.profile = GitHubProfile.objects.create(
            username="atra", total_contributions=5
        )
        self.day = ContributionDay.objects.create(
            profile=self.profile,
            date=date(2026, 11, 1),
            contribution_count=5,
            contribution_level="FIRST_QUARTILE",
        )

    def test_get_profile_detail_success(self):
        url = reverse("contributions:profile-detail", kwargs={"username": "atra"})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["username"], "atra")
        self.assertEqual(len(response.data["contribution_days"]), 1)

    def test_get_profile_detail_not_found(self):
        url = reverse(
            "contributions:profile-detail", kwargs={"username": "unknown_user"}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_contributions_list_success(self):
        url = reverse(
            "contributions:profile-contributions-list", kwargs={"username": "atra"}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_get_contributions_list_not_found(self):
        url = reverse(
            "contributions:profile-contributions-list",
            kwargs={"username": "unknown_user"},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class SyncAPITests(APITestCase):
    """تست اندپوینت POST /sync/ و ذخیره در دیتابیس با Mock"""

    @patch("contributions.services.GitHubService.fetch_user_contributions")
    def test_sync_profile_success(self, mock_fetch):
        mock_fetch.return_value = _sample_calendar()

        url = reverse("contributions:profile-sync", kwargs={"username": "mocked_user"})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["username"], "mocked_user")
        self.assertEqual(response.data["total_contributions"], 15)

        profile = GitHubProfile.objects.get(username="mocked_user")
        self.assertEqual(profile.total_contributions, 15)
        self.assertIsNotNone(profile.last_synced_at)
        self.assertEqual(profile.contribution_days.count(), 1)

    @patch("contributions.services.GitHubService.fetch_user_contributions")
    def test_sync_profile_user_not_found(self, mock_fetch):
        mock_fetch.return_value = None

        url = reverse("contributions:profile-sync", kwargs={"username": "ghost_user"})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class GitHubServiceResilienceTests(TestCase):
    """تست‌های ایزوله کلاینت گیت‌هاب، کش و fallback داده‌های قدیمی"""

    def setUp(self):
        cache.clear()
        self.service = GitHubService(token="test-token")

    def _prime_cache(self, username="octocat"):
        calendar = _sample_calendar()
        with patch("contributions.services.requests.post") as mock_post:
            mock_post.return_value = _mock_response(payload=_github_payload(calendar))
            cached = self.service.fetch_user_contributions(username)

        cache.delete(GitHubService.cache_key(username))
        return cached

    @patch("contributions.services.requests.post")
    def test_successful_fetch_returns_calendar_and_populates_cache(self, mock_post):
        calendar = _sample_calendar()
        mock_post.return_value = _mock_response(payload=_github_payload(calendar))

        result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(result, calendar)
        self.assertEqual(cache.get(GitHubService.cache_key("octocat")), calendar)
        self.assertEqual(cache.get(GitHubService.stale_cache_key("octocat")), calendar)

        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], GITHUB_GRAPHQL_URL)
        self.assertIsInstance(kwargs["timeout"], tuple)
        self.assertEqual(len(kwargs["timeout"]), 2)
        self.assertEqual(kwargs["timeout"], settings.GITHUB_API_TIMEOUT)
        self.assertEqual(
            kwargs["json"],
            {"query": GRAPHQL_QUERY, "variables": {"username": "octocat"}},
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")

    @patch("contributions.services.requests.post")
    def test_cache_hit_does_not_call_github_again(self, mock_post):
        mock_post.return_value = _mock_response(payload=_github_payload())

        first_result = self.service.fetch_user_contributions("octocat")
        mock_post.reset_mock()
        second_result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(first_result, second_result)
        mock_post.assert_not_called()

    @patch("contributions.services.requests.post")
    def test_rate_limit_403_with_remaining_zero_raises_custom_exception(
        self, mock_post
    ):
        mock_post.return_value = _mock_response(
            status_code=403,
            payload={},
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 120),
            },
        )

        with self.assertRaises(GitHubRateLimitException) as context:
            self.service.fetch_user_contributions("octocat")

        exception = context.exception
        self.assertEqual(exception.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(exception.upstream_status_code, 403)
        self.assertIsNotNone(exception.retry_after)
        self.assertGreater(exception.retry_after, 0)
        self.assertLessEqual(exception.retry_after, 120)

    @patch("contributions.services.requests.post")
    def test_rate_limit_429_extracts_retry_after_header(self, mock_post):
        mock_post.return_value = _mock_response(
            status_code=429,
            payload={},
            headers={"Retry-After": "30"},
        )

        with self.assertRaises(GitHubRateLimitException) as context:
            self.service.fetch_user_contributions("octocat")

        exception = context.exception
        self.assertEqual(exception.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(exception.upstream_status_code, 429)
        self.assertEqual(exception.retry_after, 30)

    @patch("contributions.services.requests.post")
    def test_graphql_rate_limit_error_is_mapped(self, mock_post):
        mock_post.return_value = _mock_response(
            payload={
                "errors": [
                    {
                        "type": "RATE_LIMITED",
                        "message": "API rate limit exceeded for user.",
                    }
                ],
                "data": None,
            },
            headers={"Retry-After": "5"},
        )

        with self.assertRaises(GitHubRateLimitException) as context:
            self.service.fetch_user_contributions("octocat")

        self.assertEqual(context.exception.retry_after, 5)

    @patch("contributions.services.requests.post")
    def test_timeout_without_stale_cache_raises_timeout_exception(self, mock_post):
        mock_post.side_effect = requests.exceptions.Timeout("timed out")

        with self.assertRaises(GitHubTimeoutException) as context:
            self.service.fetch_user_contributions("octocat")

        self.assertEqual(
            context.exception.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )

    @patch("contributions.services.requests.post")
    def test_connection_error_without_stale_cache_raises_connection_exception(
        self, mock_post
    ):
        mock_post.side_effect = requests.exceptions.ConnectionError("dns failure")

        with self.assertRaises(GitHubConnectionException) as context:
            self.service.fetch_user_contributions("octocat")

        self.assertEqual(
            context.exception.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )

    @patch("contributions.services.requests.post")
    def test_server_error_raises_custom_exception(self, mock_post):
        mock_post.return_value = _mock_response(status_code=502, payload={})

        with self.assertRaises(GitHubServerErrorException) as context:
            self.service.fetch_user_contributions("octocat")

        self.assertEqual(
            context.exception.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
        )
        self.assertEqual(context.exception.upstream_status_code, 502)

    def test_timeout_serves_stale_cache_and_logs_without_token(self):
        calendar = self._prime_cache()

        with patch("contributions.services.requests.post") as mock_post:
            mock_post.side_effect = requests.exceptions.Timeout("timed out")
            with self.assertLogs("contributions.services", level="WARNING") as captured:
                result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(result, calendar)
        log_output = "\n".join(captured.output)
        self.assertIn("stale cached contributions", log_output)
        self.assertIn("octocat", log_output)
        self.assertNotIn("test-token", log_output)

    def test_connection_error_serves_stale_cache(self):
        calendar = self._prime_cache()

        with patch("contributions.services.requests.post") as mock_post:
            mock_post.side_effect = requests.exceptions.ConnectionError("dns failure")

            with self.assertLogs("contributions.services", level="WARNING"):
                result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(result, calendar)

    @patch("contributions.services.requests.post")
    def test_rate_limit_serves_stale_cache(self, mock_post):
        calendar = self._prime_cache()
        cache.delete(GitHubService.cache_key("octocat"))
        mock_post.return_value = _mock_response(
            status_code=403,
            payload={},
            headers={"X-RateLimit-Remaining": "0", "Retry-After": "60"},
        )

        with self.assertLogs("contributions.services", level="WARNING"):
            result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(result, calendar)

    @patch("contributions.services.requests.post")
    def test_server_error_serves_stale_cache(self, mock_post):
        calendar = self._prime_cache()
        cache.delete(GitHubService.cache_key("octocat"))
        mock_post.return_value = _mock_response(status_code=503, payload={})

        with self.assertLogs("contributions.services", level="WARNING"):
            result = self.service.fetch_user_contributions("octocat")

        self.assertEqual(result, calendar)

    @patch("contributions.services.requests.post")
    def test_user_not_found_does_not_fall_back_to_stale_cache(self, mock_post):
        self._prime_cache()
        cache.delete(GitHubService.cache_key("octocat"))
        mock_post.return_value = _mock_response(
            payload={
                "errors": [
                    {
                        "message": "Could not resolve to a User with the login of 'octocat'."
                    }
                ],
                "data": {"user": None},
            }
        )

        with self.assertRaises(GitHubUserNotFoundException):
            self.service.fetch_user_contributions("octocat")


class GitHubSyncResilienceAPITests(APITestCase):
    """تست پاسخ‌های HTTP اندپوینت sync هنگام خطا یا کش قدیمی"""

    def setUp(self):
        cache.clear()

    def _post_sync(self, username="octocat"):
        url = reverse("contributions:profile-sync", kwargs={"username": username})
        return self.client.post(url)

    @patch("contributions.services.requests.post")
    def test_rate_limit_403_returns_429_with_retry_after_header(self, mock_post):
        mock_post.return_value = _mock_response(
            status_code=403,
            payload={},
            headers={
                "X-RateLimit-Remaining": "0",
                "Retry-After": "45",
            },
        )

        response = self._post_sync()

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], "45")
        self.assertEqual(response.data["error"]["code"], "GitHubRateLimitException")
        self.assertEqual(response.data["error"]["retry_after"], 45)
        self.assertFalse(GitHubProfile.objects.filter(username="octocat").exists())

    @patch("contributions.services.requests.post")
    def test_rate_limit_429_returns_429_with_retry_after_header(self, mock_post):
        mock_post.return_value = _mock_response(
            status_code=429,
            payload={},
            headers={"Retry-After": "20"},
        )

        response = self._post_sync()

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], "20")
        self.assertEqual(response.data["error"]["code"], "GitHubRateLimitException")

    @patch("contributions.services.requests.post")
    def test_timeout_without_cache_returns_503(self, mock_post):
        mock_post.side_effect = requests.exceptions.Timeout("timed out")

        response = self._post_sync()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"]["code"], "GitHubTimeoutException")

    @patch("contributions.services.requests.post")
    def test_connection_error_without_cache_returns_503(self, mock_post):
        mock_post.side_effect = requests.exceptions.ConnectionError("dns failure")

        response = self._post_sync()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"]["code"], "GitHubConnectionException")

    @patch("contributions.services.requests.post")
    def test_server_error_without_cache_returns_503(self, mock_post):
        mock_post.return_value = _mock_response(status_code=500, payload={})

        response = self._post_sync()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"]["code"], "GitHubServerErrorException")

    @patch("contributions.services.requests.post")
    def test_timeout_with_stale_cache_returns_200(self, mock_post):
        calendar = _sample_calendar()
        mock_post.return_value = _mock_response(payload=_github_payload(calendar))

        first_response = self._post_sync()
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)

        cache.delete(GitHubService.cache_key("octocat"))
        mock_post.side_effect = requests.exceptions.Timeout("timed out")

        with self.assertLogs("contributions.services", level="WARNING"):
            second_response = self._post_sync()

        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.data["total_contributions"], 15)
        self.assertEqual(second_response.data["username"], "octocat")


class NegativeAndEdgeCaseAPITests(APITestCase):
    """تست اعتبارسنجی ورودی‌ها و ارورهای API خارجی"""

    def setUp(self):
        self.profile = GitHubProfile.objects.create(username="testuser")

    def test_invalid_date_format_in_contributions_filter(self):
        url = reverse(
            "contributions:profile-contributions-list", kwargs={"username": "testuser"}
        )
        response = self.client.get(f"{url}?from_date=2026-99-99")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("from_date", response.data)

    def test_date_range_inverted(self):
        url = reverse(
            "contributions:profile-contributions-list", kwargs={"username": "testuser"}
        )
        response = self.client.get(f"{url}?from_date=2026-10-10&to_date=2026-10-01")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("contributions.services.GitHubService.fetch_user_contributions")
    def test_sync_github_rate_limit(self, mock_fetch):
        mock_fetch.side_effect = GitHubRateLimitException()

        url = reverse("contributions:profile-sync", kwargs={"username": "testuser"})
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.data["error"]["code"], "GitHubRateLimitException")
