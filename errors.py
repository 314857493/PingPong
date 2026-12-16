"""Errors that can be reported to local clients."""


class Problem(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or {400: "invalid_request", 403: "forbidden", 404: "not_found",
                             405: "method_not_allowed", 409: "conflict", 413: "invalid_size",
                             415: "unsupported_media_type"}.get(status, "internal_error")
