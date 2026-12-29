"""Run the published examples and compare their output with both guides."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

DOCS = Path(__file__).parents[1] / "docs"
EXAMPLE = re.compile(
    r'<!-- verify -->\n```python title="(?P<file>\w+\.py)"\n(?P<code>.*?)\n```\n\n'
    r'```text title="python (?P=file)"\n(?P<output>.*?)\n```',
    re.DOTALL,
)


def _examples() -> list[tuple[str, str, str]]:
    examples: list[tuple[str, str, str]] = []
    for locale in ("en", "zh"):
        for page in sorted((DOCS / locale).rglob("*.md")):
            text = page.read_text(encoding="utf-8")
            matches = list(EXAMPLE.finditer(text))
            assert len(matches) == text.count("<!-- verify -->"), page
            examples.extend(
                (f"{locale}/{match['file']}", match["code"], match["output"]) for match in matches
            )
    en = [name[3:] for name, _, _ in examples if name.startswith("en/")]
    zh = [name[3:] for name, _, _ in examples if name.startswith("zh/")]
    assert en and en == zh, "Both languages must cover the same examples"
    return examples


EXAMPLES = _examples()


@pytest.mark.integration
@pytest.mark.parametrize(("name", "code", "output"), EXAMPLES, ids=[e[0] for e in EXAMPLES])
def test_guide_example(name: str, code: str, output: str, tmp_path: Path) -> None:
    """Check the exact command, including imports, in an empty directory."""
    script = tmp_path / Path(name).name
    script.write_text(code, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", script.name],
        cwd=tmp_path,
        text=True,
        encoding="utf-8",
        check=False,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == output + "\n"
