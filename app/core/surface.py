"""요청 헤더와 무관한 서버별 경로 및 로그인 세션 경계."""

from enum import StrEnum

OPERATOR_TOKEN_PREFIX = "ops."


class ApiSurface(StrEnum):
    MEMBER = "member"
    OPERATOR = "operator"

    @property
    def cookie_name(self) -> str:
        return "__Host-haejwo_ops" if self is self.OPERATOR else "haejwo_session"

    def cookie_name_for(self, *, test_mode: bool, secure: bool = True) -> str:
        if self is self.OPERATOR:
            if test_mode:
                return "haejwo_test_ops_session"
            if not secure:
                return "haejwo_ops_session"
        return self.cookie_name

    def session_token(
        self,
        cookies: dict[str, str],
        *,
        test_mode: bool = False,
        secure: bool = True,
    ) -> str | None:
        token = cookies.get(self.cookie_name_for(test_mode=test_mode, secure=secure))
        if not token or token.startswith(OPERATOR_TOKEN_PREFIX) != (
            self is self.OPERATOR
        ):
            return None
        return token

    def allows(self, path: str) -> bool:
        if self is self.OPERATOR:
            return path.startswith("/ops/") or path in {"/health", "/me"}
        return not path.startswith("/ops/")
