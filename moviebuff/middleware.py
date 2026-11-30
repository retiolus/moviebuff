import secrets
import uuid

from django.conf import settings

from moviebuff.logs import log_evt, request_id_var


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
    """Log each incoming request's method and path, without its query string, when enabled."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, "LOG_REQUESTS", False):
            log_evt(
                "incoming_request",
                method=request.method,
                path=request.path,
            )
        return self.get_response(request)


def content_security_policy(nonce: str) -> str:
    """Return the policy for a page whose own inline scripts and styles carry ``nonce``."""
    nonced = f"'self' 'nonce-{nonce}'"
    directives = {
        "default-src": "'self'",
        "script-src": nonced,
        "style-src": nonced,
        # Posters and avatars come from TMDB and peers; Bootstrap draws controls with data: images.
        "img-src": "'self' https: data:",
        "font-src": "'self'",
        # Plex's sign-in: the member's browser opens the PIN there itself.
        "connect-src": "'self' https://plex.tv",
        "object-src": "'none'",
        "base-uri": "'self'",
        "form-action": "'self'",
        "frame-ancestors": "'none'",
        "worker-src": "'self'",
        "manifest-src": "'self'",
    }
    return "; ".join(f"{name} {value}" for name, value in directives.items())


class ContentSecurityPolicyMiddleware:
    """Send every page a Content-Security-Policy keyed to its own nonce; JSON answers go without.

    Only server-written markup carries the nonce, so injected markup from a peer does not run.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = secrets.token_urlsafe(18)
        response = self.get_response(request)
        if _is_page(response) and not _is_debug_page(response):
            header = (
                "Content-Security-Policy-Report-Only"
                if settings.CSP_REPORT_ONLY
                else "Content-Security-Policy"
            )
            response.setdefault(header, content_security_policy(request.csp_nonce))
        return response


def _is_page(response) -> bool:
    return response.get("Content-Type", "").split(";")[0].strip() == "text/html"


def _is_debug_page(response) -> bool:
    # Django's error pages under DEBUG carry inline script and style without a nonce.
    return settings.DEBUG and response.status_code >= 400
