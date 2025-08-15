class SecurityHeadersMiddleware:
    """Add basic security headers to each response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Content-Security-Policy", "default-src 'self'")
        response.setdefault("Referrer-Policy", "same-origin")
        return response
