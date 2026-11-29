import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Run isolated VisionCLI contracts; Windows Python required.")
    parser.add_argument("--allow-known-failures", action="store_true",
                        help="Allow documented expected failures in the baseline exit code.")
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    sys.path.insert(0, str(directory.parent))
    suite = unittest.defaultTestLoader.discover(str(directory), pattern="test_*.py")
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    known = [test.id() for test, _ in result.expectedFailures]
    passed = (result.testsRun - len(result.failures) - len(result.errors)
              - len(result.skipped) - len(known) - len(result.unexpectedSuccesses))
    ok = result.wasSuccessful() and (args.allow_known_failures or not (known or result.skipped))
    print(json.dumps({
        "ok": ok,
        "strict": not args.allow_known_failures,
        "tests_run": result.testsRun,
        "passed": passed,
        "known_failures": known,
        "failures": [test.id() for test, _ in result.failures],
        "errors": [test.id() for test, _ in result.errors],
        "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
        "skipped": [test.id() for test, _ in result.skipped],
    }, ensure_ascii=True, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
