class ApiRateLimitError(Exception):
    """Raised when IG API rate limits persist after retries are exhausted."""
