class AppError(Exception):
    def __init__(self, message, code="APPLICATION_ERROR"):
        super().__init__(message)
        self.code = code


class BudgetExceeded(Exception):
    pass
