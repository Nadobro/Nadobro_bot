import re
from pathlib import Path


def test_main_reduces_noisy_third_party_loggers():
    source = Path("main.py").read_text()
    assert 'logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)' in source
    assert 'logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)' in source
    assert "ApschedulerOverlapFilter" in source
    assert 'logging.getLogger("apscheduler.scheduler").addFilter(ApschedulerOverlapFilter())' in source
    assert 'logging.getLogger("httpx").setLevel(logging.WARNING)' in source
    assert "app.add_error_handler(_error_handler)" in source


def test_orjson_and_the_pinecone_sdk_stay_out_of_the_image():
    """orjson has unpatched advisories (PYSEC-2026-4403..4406) and no fixed
    release. It came in only through the pinecone SDK, which the bot replaced
    with a small REST client (llm/pinecone_rest.py). Neither may come back
    until orjson ships a fix."""
    for name in ("requirements.txt", "pyproject.toml", "requirements.lock.txt"):
        text = Path(name).read_text().lower()
        assert not re.search(r'^\s*"?orjson\b', text, re.MULTILINE), name
        assert not re.search(r'^\s*"?pinecone(-client)?\b', text, re.MULTILINE), name


def test_pillow_imagemath_is_not_used():
    """CVE-2026-137940 (no fix yet) crashes ImageMath integer divide/modulo on a
    crafted image. The bot only draws on its own bundled card art and never
    calls ImageMath; keep it that way while the advisory is open."""
    for path in Path("src").rglob("*.py"):
        assert "ImageMath" not in path.read_text(), str(path)
