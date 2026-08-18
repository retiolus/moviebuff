import uuid

from django.conf import settings

from moviebuff.logs import log_evt, request_id_var


class SecurityHeadersMiddleware:
    """Add basic security headers to each response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Referrer-Policy", "same-origin")
        return response


class CorrelationIdMiddleware:
    """Propagate a correlation id for each request and response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.request_id = request_id
        token = request_id_var.set(request_id)
        try:
            response = self.get_response(request)
        finally:
            request_id_var.reset(token)
        response["X-Request-ID"] = request_id
        return response


class RequestLoggingMiddleware:
    """Log incoming HTTP requests when enabled."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, "LOG_REQUESTS", False):
            log_evt(
                "incoming_request",
                method=request.method,
                path=request.get_full_path(),
                body=request.body,
            )
        return self.get_response(request)
