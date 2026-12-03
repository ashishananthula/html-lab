import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _isolate  # noqa: E402,F401  (must precede app imports)

from app import diagnostics  # noqa: E402
from app.project_checks import browser_check_command, html_check_command  # noqa: E402


def run_html_check(files: dict[str, str], command=html_check_command):
    with tempfile.TemporaryDirectory() as tmp:
        for name, content in files.items():
            path = Path(tmp, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return subprocess.run(["/bin/sh", "-c", command().replace("python -", sys.executable + " -", 1)], cwd=tmp, capture_output=True, text=True)


class HtmlCheckTests(unittest.TestCase):
    def test_valid_page_passes(self):
        r = run_html_check({"index.html": "<script src='app.js'></script><script>let a=1;</script>", "app.js": ""})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_missing_asset_fails(self):
        r = run_html_check({"index.html": "<link rel='stylesheet' href='missing.css'>"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing.css", r.stdout)

    def test_inline_syntax_error_fails(self):
        r = run_html_check({"index.html": "<script>function (</script>"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("syntax error", r.stdout)


def run_browser_check(files):
    return run_html_check(files, browser_check_command)


class BrowserCheckTests(unittest.TestCase):
    def test_working_page_passes(self):
        r = run_browser_check({"index.html": "<button onclick=\"document.title='x'\">Go</button><p>hi</p>"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Browser-loaded 1", r.stdout)

    def test_runtime_error_on_click_fails(self):
        r = run_browser_check({"index.html": "<button onclick=\"nope()\">Go</button>"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("uncaught exception", r.stdout)

    def test_blank_page_fails(self):
        r = run_browser_check({"index.html": "<html><body></body></html>"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("blank", r.stdout)

    def test_missing_script_fails(self):
        r = run_browser_check({"index.html": "<p>hi</p><script src='gone.js'></script>"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("404", r.stdout)


class RepositoryDiagnosticsTests(unittest.TestCase):
    def test_worker_results_are_used_and_unavailable_worker_fails(self):
        ok = [{"id": "llm", "label": "LLM", "status": "ok", "message": "", "action": ""}]
        self.assertIn(ok[0], diagnostics.run_diagnostics([("a/b", True)], ok)["checks"])
        down = diagnostics.run_diagnostics([("a/b", True)], diagnostics.worker_unavailable())
        self.assertEqual(down["status"], "fail")

    def test_no_grants_fails(self):
        self.assertEqual(diagnostics.check_repositories([])["status"], "fail")

    def test_read_only_fails(self):
        self.assertEqual(diagnostics.check_repositories([("a/b", False)])["status"], "fail")

    def test_mixed_warns(self):
        self.assertEqual(diagnostics.check_repositories([("a/b", True), ("a/c", False)])["status"], "warn")

    def test_all_write_ok(self):
        self.assertEqual(diagnostics.check_repositories([("a/b", True)])["status"], "ok")

    def test_llm_unconfigured_names_missing_settings(self):
        result = diagnostics.check_llm()
        self.assertEqual(result["status"], "fail")
        self.assertIn("LLM_API_KEY", result["message"])


if __name__ == "__main__":
    unittest.main()
