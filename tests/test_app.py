from app import safe


def test_safe_escapes_html():
    assert "&lt;" in safe("<script>")


def test_safe_keeps_plain_text():
    assert safe("hello") == "hello"
