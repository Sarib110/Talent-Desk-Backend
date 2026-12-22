class ApplicationError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class InvalidRequest(ApplicationError):
    pass


class Unauthorized(ApplicationError):
    pass


class Forbidden(ApplicationError):
    pass


class NotFound(ApplicationError):
    pass


class TooManyRequests(ApplicationError):
    pass
