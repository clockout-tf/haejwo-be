"""Persist typed company and personal owners through approval descendants."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.platform.database.store import UnitOfWork
from tests.test_poc_company import company_case
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_registration import _change_member, _data

__all__ = ["company_case"]


def scope(row):
    return row["ownership_kind"], row["ownership_user_id"], row["ownership_company_id"]


def test_승인_파생_자료는_검토자나_발송자와_분리한_소유권을_저장한다(company_case):
    request, users, runtime = company_case
    companies = [
        _data(
            request(
                "operator",
                "POST",
                "/ops/companies",
                json={
                    "initial_admin_id": users["alice"],
                    "name": label,
                    "quota_bytes": 5_000_000,
                },
            ),
            201,
        )["id"]
        for label in ("첫 회사", "둘째 회사")
    ]
    _connect(runtime, users["alice"])
    approved = {}
    for company in companies:
        _change_member(request, users, company, "bob", revision=1, admin=True)
        template, definition = _company_form(request, runtime, company)
        receipt, _ = _approve(
            company_case, company, template, definition, ["approval@example.test"]
        )
        approved[company] = receipt["id"]

    for company, approval_id in approved.items():
        with runtime.engine.begin() as connection:
            store = UnitOfWork(connection)
            approval = store.get("approvals", approval_id)
            review = store.get("review_requests", approval["review_request_id"])
            assignment = store.one(
                "review_assignments", workflow_id=review["workflow_id"]
            )
            draft_requests = store.rows("requests", workflow_id=review["workflow_id"])
            assert draft_requests
            confirmation = store.one(
                "confirmation_records", request_id=draft_requests[0]["id"]
            )
            message = store.one("delivery_messages", approval_id=approval_id)
            recipient = store.one("delivery_recipients", message_id=message["id"])
            outputs = store.rows("report_outputs", revision_id=approval["revision_id"])
            attachments = store.rows("approval_files", approval_id=approval_id)
            bindings = store.rows(
                "review_request_outputs", review_request_id=review["id"]
            )
            assert outputs and attachments and bindings
            expected = ("company", None, company)
            for row in (
                approval,
                review,
                assignment,
                confirmation,
                message,
                recipient,
                *outputs,
                *attachments,
                *bindings,
                *draft_requests,
            ):
                assert scope(row) == expected

    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        request_row = store.add(
            "requests",
            target_user_id=users["bob"],
            kind="manual",
            status="open",
            subject_id=str(uuid4()),
            request_key=str(uuid4()),
        )
        assert scope(request_row) == ("user", users["bob"], None)
        second = store.get("approvals", approved[companies[1]])
        query = (
            store.table("approvals")
            .update()
            .where(store.table("approvals").c.id == second["id"])
        )
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(query.values(ownership_company_id=companies[0]))
