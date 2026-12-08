from __future__ import annotations


class SandboxOpError(Exception):
    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        error_code: str | None = None,
        run_id: str | None = None,
    ) -> None:
        message = detail if run_id is None else f"{detail}: runId={run_id}"
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        self.run_id = run_id

    def http_detail(self) -> str | dict[str, str]:
        if self.error_code is None:
            return self.detail
        body = {"message": self.detail, "errorCode": self.error_code}
        if self.run_id is not None:
            body["runId"] = self.run_id
        return body
