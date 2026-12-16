class AppError(Exception):
    def __init__(self, message, code="APPLICATION_ERROR", data=None):
        super().__init__(message)
        self.code = code
        self.data = data if isinstance(data, dict) else {}


class BudgetExceeded(Exception):
    pass
