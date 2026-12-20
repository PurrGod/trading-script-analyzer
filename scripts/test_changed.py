"""Run only the tests that relate to files changed in git.

    python scripts/test_changed.py            # changed vs HEAD (staged + unstaged + new)
    python scripts/test_changed.py --base main

Rules, in order:
- A changed test file runs itself.
- A changed source/script module runs every test file that mentions its name.
- A changed tests/conftest.py runs the full suite.
- A changed file with no test mapping is reported and skipped (use --full to
  run everything instead).
Excludes the GUI launcher suite, matching the full-suite convention.
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXCLUDE = {"tests/test_tools_launcher.py"}


def changed_files(base: str) -> list[str]:
    out = set()
    for args in (["git", "diff", "--name-only", base],
                 ["git", "ls-files", "--others", "--exclude-standard"]):
        res = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, check=False)
        out.update(line.strip() for line in res.stdout.splitlines() if line.strip())
    return sorted(f for f in out if f.endswith(".py"))


def all_test_files() -> list[str]:
    return sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").rglob("test_*.py")
                  if str(p.relative_to(ROOT)) not in EXCLUDE)


def select(changed: list[str]) -> tuple[list[str], str, list[str]]:
    tests = all_test_files()
    chosen: set[str] = set()
    unmapped: list[str] = []
    for path in changed:
        if path.startswith("tests/") and path.endswith(".py"):
            if pathlib.Path(path).name == "conftest.py":
                return tests, "conftest changed: full suite", []
            if path in tests:
                chosen.add(path)
                continue
        module = pathlib.Path(path).stem
        hits = [t for t in tests
                if module in (ROOT / t).read_text(encoding="utf-8", errors="ignore")]
        if hits:
            chosen.update(hits)
        else:
            unmapped.append(path)
    return sorted(chosen), "changed-file mapping", unmapped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="git ref to diff against")
    parser.add_argument("--dry-run", action="store_true", help="print the selection only")
    parser.add_argument("--full", action="store_true", help="run the full suite instead")
    args = parser.parse_args()

    changed = changed_files(args.base)
    if not changed:
        print("No changed Python files; nothing to run.")
        return 0
    if args.full:
        tests, reason, unmapped = all_test_files(), "--full", []
    else:
        tests, reason, unmapped = select(changed)
    print(f"changed: {len(changed)} python file(s)")
    print(f"selected ({reason}): {len(tests)} test file(s)")
    for t in tests:
        print(f"  {t}")
    if unmapped:
        print("no test references these changed modules (skipped):")
        for p in unmapped:
            print(f"  {p}")
    if args.dry_run or not tests:
        return 0
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests]
    return subprocess.call(cmd, cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
