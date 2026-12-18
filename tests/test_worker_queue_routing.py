"""작업 종류별 전용 Celery 큐 라우팅을 검증한다."""

from app.workers.engine import dispatch_options


def test_음성전사_job은_stt_전용큐로_전달된다():
    options = dispatch_options({"kind": "transcribe"})

    assert options["queue"] == "stt"


def test_문서추출_job은_long큐를_유지한다():
    options = dispatch_options({"kind": "extract_document"})

    assert options["queue"] == "long"


def test_일반_job은_short큐를_유지한다():
    options = dispatch_options({"kind": "generate_report"})

    assert options["queue"] == "short"
