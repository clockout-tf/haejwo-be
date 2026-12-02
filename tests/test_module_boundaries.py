"""PostgreSQL-free checks for module ownership and API composition boundaries."""

import ast
import inspect
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_ROOT = ROOT / "app" / "modules"


def test_호출하는_업무_공개_기능은_실제로_사용할_수_있다() -> None:
    modules = {path.name for path in MODULE_ROOT.iterdir() if path.is_dir()}
    violations = []
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "app.modules":
                aliases.update(
                    (alias.asname or alias.name, alias.name)
                    for alias in node.names
                    if alias.name in modules
                )
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                module_name = aliases.get(node.value.id)
                if module_name and not hasattr(
                    import_module(f"app.modules.{module_name}"), node.attr
                ):
                    violations.append(
                        f"{path.relative_to(ROOT)}:{node.lineno} "
                        f"{module_name}.{node.attr}"
                    )
    assert not violations, "\n".join(violations)


def _module_dependencies() -> dict[str, set[str]]:
    dependencies: dict[str, set[str]] = {}
    for path in MODULE_ROOT.rglob("*.py"):
        module = path.relative_to(MODULE_ROOT).parts[0]
        dependencies.setdefault(module, set())
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imported_modules = []
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "app.modules":
                    imported_modules.extend(
                        f"app.modules.{alias.name}" for alias in node.names
                    )
                else:
                    imported_modules.append(node.module)
            elif isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            for imported in imported_modules:
                parts = imported.split(".")
                if (
                    len(parts) > 2
                    and parts[0:2] == ["app", "modules"]
                    and parts[2] != module
                ):
                    dependencies[module].add(parts[2])
    return dependencies


def _has_cycle(graph: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(module: str) -> bool:
        if module in visiting:
            return True
        if module in visited:
            return False
        visiting.add(module)
        if any(visit(dependency) for dependency in graph.get(module, set())):
            return True
        visiting.remove(module)
        visited.add(module)
        return False

    return any(visit(module) for module in graph)


def test_업무모듈_의존성에_순환이_없다() -> None:
    assert not _has_cycle(_module_dependencies())


def test_다른_업무모듈의_구현_파일을_직접_가져오지_않는다() -> None:
    violations = []
    for path in MODULE_ROOT.rglob("*.py"):
        owner = path.relative_to(MODULE_ROOT).parts[0]
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imports = []
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "app.modules":
                    continue
                imports.append(node.module)
                parts = node.module.split(".")
                if (
                    len(parts) == 3
                    and parts[:2] == ["app", "modules"]
                    and parts[2] != owner
                ):
                    for alias in node.names:
                        if alias.name.casefold() == "retention":
                            continue
                        implementation = MODULE_ROOT / parts[2] / f"{alias.name}.py"
                        if implementation.is_file():
                            violations.append(
                                f"{path.relative_to(ROOT)}:{node.lineno} "
                                f"{node.module}.{alias.name}"
                            )
            elif isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            for imported in imports:
                parts = imported.split(".")
                if (
                    len(parts) > 3
                    and parts[:2] == ["app", "modules"]
                    and parts[2] != owner
                    and parts[-1].casefold() != "retention"
                ):
                    violations.append(
                        f"{path.relative_to(ROOT)}:{node.lineno} {imported}"
                    )
    assert not violations, "\n".join(violations)


def _literal_table_accesses(tree: ast.AST) -> list[tuple[int, str]]:
    accesses = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        method = node.func
        if (
            isinstance(method, ast.Attribute)
            and isinstance(method.value, ast.Name)
            and method.value.id in {"u", "unit", "unit_of_work"}
            and method.attr
            in {"get", "one", "owner", "rows", "add", "change", "remove", "table"}
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            accesses.append((node.lineno, node.args[0].value))
    return accesses


def test_테이블_소유권_검사는_지정된_작업단위_변수들의_접근을_찾는다() -> None:
    for name in ("u", "unit", "unit_of_work"):
        tree = ast.parse(f'{name}.rows("users")\n{name}.table("jobs")')
        assert _literal_table_accesses(tree) == [(1, "users"), (2, "jobs")]
    unrelated = ast.parse('client.rows("users")\nu.rows(table_name)\nu.commit("users")')
    assert _literal_table_accesses(unrelated) == []


def test_승인_유스케이스는_다른_업무의_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/use_cases/review_flow.py"
    assert not _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))


def test_인증_업무는_구글_연결_구현체를_직접_생성하지_않는다() -> None:
    source = ROOT / "app/modules/auth/oauth.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    assert not any(
        isinstance(node, ast.ImportFrom)
        and node.module == "app.platform.google_adapter"
        for node in ast.walk(tree)
    )


def test_HTTP_계층은_운영_감사_테이블을_직접_접근하지_않는다() -> None:
    for source in (ROOT / "app/main.py", ROOT / "app/api/operations_audit.py"):
        accesses = _literal_table_accesses(
            ast.parse(source.read_text(encoding="utf-8"))
        )
        assert not [
            row for row in accesses if row[1] == "service_operator_audit_events"
        ]


def test_HTTP_계층은_업로드_예약_테이블을_직접_접근하지_않는다() -> None:
    for source in (ROOT / "app/main.py", ROOT / "app/api/authentication.py"):
        accesses = _literal_table_accesses(
            ast.parse(source.read_text(encoding="utf-8"))
        )
        assert not [access for access in accesses if access[1] == "upload_reservations"]


def test_업무_유스케이스는_다른_업무의_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/use_cases/workflow_flow.py"
    assert not _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))


def test_PC_유스케이스는_다른_업무의_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/use_cases/pc_flow.py"
    assert not _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))


def test_실행_진입점은_업무_테이블을_직접_읽지_않는다() -> None:
    for pathname in (
        "api/testing.py",
        "workers/engine.py",
        "workers/reconciliation.py",
    ):
        source = ROOT / "app" / pathname
        assert not _literal_table_accesses(
            ast.parse(source.read_text(encoding="utf-8"))
        )


def test_작업처리기는_확인한_문서와_녹음_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/workers/processing.py"
    accesses = _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))
    owned_tables = {
        "workflow_runs",
        "document_versions",
        "file_refs",
        "transcripts",
        "recordings",
    }
    assert not [access for access in accesses if access[1] in owned_tables]


def test_작업처리기는_양식과_보고서와_자료입력_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/workers/processing.py"
    accesses = _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))
    owned_tables = {"report_templates", "report_revisions", "input_items"}
    assert not [access for access in accesses if access[1] in owned_tables]


def test_작업처리기는_자료출처_업로드와_편집본_테이블을_직접_접근하지_않는다() -> None:
    source = ROOT / "app/workers/processing.py"
    accesses = _literal_table_accesses(ast.parse(source.read_text(encoding="utf-8")))
    owned_tables = {"sources", "upload_reservations", "edit_sessions"}
    assert not [access for access in accesses if access[1] in owned_tables]


def test_업무모듈은_다른_소유_테이블에_직접_접근하지_않는다() -> None:
    """모든 owner 기준으로 literal UnitOfWork 접근을 검사한다.

    지정된 작업단위 변수와 리터럴 테이블명만 검사한다. 다른 변수명,
    동적 테이블명과 SQLAlchemy Core SQL은 검사 범위에 포함되지 않는다.
    """
    owner_files = [
        *MODULE_ROOT.rglob("retention.py"),
        ROOT / "app/platform/database/retention_contract.py",
        ROOT / "app/platform/storage/retention.py",
    ]
    owners = {}
    for path in owner_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "RetentionOwner"
                and len(node.args) > 1
            ):
                owner = (
                    node.args[0].value
                    if isinstance(node.args[0], ast.Constant)
                    else path.parent.name
                )
                owners.update(
                    (value.value, owner)
                    for value in ast.walk(node.args[1])
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                )
    from app.platform.database.schema import SPEC

    assert set(owners) == set(SPEC)

    violations = []
    for path in MODULE_ROOT.rglob("*.py"):
        module = path.relative_to(MODULE_ROOT).parts[0]
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for line, table in _literal_table_accesses(tree):
            table_owner = owners.get(table)
            if table_owner and table_owner != module:
                violations.append(
                    f"{path.relative_to(ROOT)}:{line} {module}->{table_owner} {table}"
                )
    assert not violations, "\n".join(violations)


def test_OAuth_콜백은_재승인_추적_복구_계약을_생략할_수_없다() -> None:
    from app.modules.auth.oauth import callback

    parameter = inspect.signature(callback).parameters["mark_reauthorized"]
    assert parameter.default is inspect.Parameter.empty


def test_API_요청은_조율_유스케이스를_호출한다() -> None:
    from app.main import OPERATIONS
    from app.use_cases import (
        auth_flow,
        delivery_flow,
        document_flow,
        input_flow,
        reminder_flow,
        report_flow,
        review_flow,
        service_ops_flow,
        settings_flow,
        transcription_flow,
        workflow_flow,
    )

    expected = {
        **auth_flow.OPERATIONS,
        **input_flow.OPERATIONS,
        **workflow_flow.OPERATIONS,
        **reminder_flow.OPERATIONS,
        **report_flow.OPERATIONS,
        **transcription_flow.OPERATIONS,
        **delivery_flow.OPERATIONS,
        **document_flow.OPERATIONS,
        **settings_flow.OPERATIONS,
        **review_flow.OPERATIONS,
        **service_ops_flow.OPERATIONS,
    }
    for operation, handler in expected.items():
        assert OPERATIONS[operation] is handler
