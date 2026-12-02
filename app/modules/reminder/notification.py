"""알림 메시지에 포함할 공개 이미지와 링크를 구성한다."""


def public_mascot(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
        return (
            url
            if parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and len(url) <= 1024
            and all(ord(c) > 32 for c in url)
            else ""
        )
    except ValueError:
        return ""


def notification_text(origin: str, mascot_url: str, request_id: str) -> str:
    from urllib.parse import urlencode

    link = origin.rstrip("/") + "/?" + urlencode({"request_id": request_id})
    text = f"해줘: 확인이 필요한 업무가 있습니다. {link}"
    mascot = public_mascot(mascot_url)
    if mascot:
        text += "\n" + mascot
    return text
