class GitHubAPIException(Exception):
    """خطای پایه ارتباط با API گیت‌هاب"""

    default_message = "Failed to communicate with GitHub API."
    status_code = 502
    allow_stale_cache = False

    def __init__(
        self,
        message=None,
        *,
        status_code=None,
        retry_after=None,
        upstream_status_code=None,
    ):
        self.message = message or self.default_message
        super().__init__(self.message)

        if status_code is not None:
            self.status_code = status_code
        self.retry_after = retry_after
        self.upstream_status_code = upstream_status_code


class GitHubRateLimitException(GitHubAPIException):
    default_message = "GitHub API rate limit exceeded. Please try again later."
    status_code = 429
    allow_stale_cache = True


class GitHubUserNotFoundException(GitHubAPIException):
    default_message = "GitHub user was not found."
    status_code = 404


class GitHubAuthException(GitHubAPIException):
    default_message = "Invalid or expired GitHub authentication token."
    status_code = 401


class GitHubTimeoutException(GitHubAPIException):
    default_message = "GitHub API request timed out."
    status_code = 503
    allow_stale_cache = True


class GitHubConnectionException(GitHubAPIException):
    default_message = "Could not connect to GitHub API."
    status_code = 503
    allow_stale_cache = True


class GitHubServerErrorException(GitHubAPIException):
    default_message = "GitHub API is currently unavailable."
    status_code = 503
    allow_stale_cache = True
