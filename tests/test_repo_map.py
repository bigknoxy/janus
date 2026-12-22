"""Repo map coverage for JavaScript sources (#100) and mtime/size caching (#110)."""

import os

from janus.context.repo_map import repo_map

JS_CALC = '''import { tax } from "./rates.js";

export function calcTax(amount, rate = 0.2) {
  const total = amount * (1 + rate);
  return total;
}

const helper = (x) => x * 2;

class Order {
  total() {
    return calcTax(1);
  }
}
'''


def test_repo_map_includes_js_mjs_and_jsx_signatures(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.js").write_text(JS_CALC)
    (tmp_path / "src" / "box.mjs").write_text(
        "export class Box {\n  open() { return 1; }\n}\n"
    )
    (tmp_path / "src" / "view.jsx").write_text(
        "export const View = (props) => <div>{props.x}</div>;\n"
    )

    out = repo_map(str(tmp_path))
    lines = {line.split(" ", 1)[0]: line for line in out.splitlines()}
    assert "src/calc.js" in lines
    calc = lines["src/calc.js"]
    assert "function calcTax(amount, rate = 0.2)" in calc
    assert "class Order" in calc
    assert "const helper = (x) => x * 2" in calc
    assert "src/box.mjs" in lines and "class Box" in lines["src/box.mjs"]
    assert "src/view.jsx" in lines and "const View" in lines["src/view.jsx"]


def test_repo_map_python_behavior_unchanged(tmp_path):
    (tmp_path / "app.py").write_text(
        "import os\n\nclass Order:\n    def total(self):\n        return 1\n\n"
        "async def fetch():\n    pass\n"
    )
    out = repo_map(str(tmp_path))
    line = out.splitlines()[0]
    assert line.startswith("app.py ")
    assert "class Order" in line and "async def fetch" in line and "import os" in line
    assert "return 1" not in line


def test_repo_map_cache_invalidates_on_mtime_even_same_size(tmp_path, monkeypatch):
    import janus.context.repo_map as repo_map_mod

    path = tmp_path / "mod.py"
    path.write_text("def one():\n    pass\n")
    calls = 0
    original = repo_map_mod.skeleton

    def spy(source: str, language: str = "python") -> str:
        nonlocal calls
        calls += 1
        return original(source, language)

    monkeypatch.setattr(repo_map_mod, "skeleton", spy)
    first = repo_map(str(tmp_path))
    second = repo_map(str(tmp_path))
    assert "def one()" in first
    assert second == first
    assert calls == 1

    path.write_text("def two():\n    pass\n")  # same size, new mtime
    st = path.stat()
    os.utime(path, (st.st_atime + 10, st.st_mtime + 10))
    third = repo_map(str(tmp_path))
    assert calls == 2
    assert "def two()" in third
