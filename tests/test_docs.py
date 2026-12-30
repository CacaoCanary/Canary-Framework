"""Run the published examples and compare their output with both guides."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

DOCS = Path(__file__).parents[1] / "docs"
EXAMPLE = re.compile(
    r"(?:<!-- uses: (?P<uses>[\w/-]+\.md#\w+\.py) -->\n)?"
    r'<!-- verify -->\n```python title="(?P<file>\w+\.py)"\n(?P<code>.*?)\n```\n\n'
    r'```text title="python (?P=file)"\n(?P<output>.*?)\n```',
    re.DOTALL,
)


def _examples(locale: str) -> dict[str, re.Match[str]]:
    root = DOCS / locale
    examples = {}
    for page in sorted(root.rglob("*.md")):
        text = page.read_text(encoding="utf-8")
        matches = list(EXAMPLE.finditer(text))
        assert len(matches) == text.count("<!-- verify -->"), page
        assert sum(bool(m["uses"]) for m in matches) == text.count("<!-- uses:"), page
        for match in matches:
            name = f"{page.relative_to(root).as_posix()}#{match['file']}"
            assert name not in examples, name
            examples[name] = match
    return examples


EXAMPLES = {locale: _examples(locale) for locale in ("en", "zh")}
assert EXAMPLES["en"] and EXAMPLES["en"].keys() == EXAMPLES["zh"].keys(), (
    "Both languages must cover the same examples"
)


@pytest.mark.integration
@pytest.mark.parametrize("locale", EXAMPLES)
@pytest.mark.parametrize("name", EXAMPLES["en"])
def test_guide_example(locale: str, name: str, tmp_path: Path) -> None:
    """Run the reader's files together, using only examples from the same language."""
    example = EXAMPLES[locale][name]
    if source := example["uses"]:
        module = EXAMPLES[locale][source]
        (tmp_path / module["file"]).write_text(module["code"], encoding="utf-8")
    script = tmp_path / example["file"]
    script.write_text(example["code"], encoding="utf-8")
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
    assert result.stdout == example["output"] + "\n"
