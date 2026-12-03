"""요청 헤더와 무관한 서버별 경로 및 로그인 세션 경계."""

from enum import StrEnum

OPERATOR_TOKEN_PREFIX = "ops."


class ApiSurface(StrEnum):
    MEMBER = "member"
    OPERATOR = "operator"

    @property
    def cookie_name(self) -> str:
        return "haejwo_operator_session" if self is self.OPERATOR else "haejwo_session"

    def session_token(self, cookies: dict[str, str]) -> str | None:
        token = cookies.get(self.cookie_name)
        if not token or token.startswith(OPERATOR_TOKEN_PREFIX) != (
            self is self.OPERATOR
        ):
            return None
        return token

    def allows(self, path: str) -> bool:
        if path.startswith("/ops/"):
            return self is self.OPERATOR
        return self is self.MEMBER or path in {
            "/health",
            "/me",
            "/auth/google/start",
            "/auth/google/callback",
            "/auth/logout",
        }
