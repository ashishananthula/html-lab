"""Check scripts that run inside the sandbox against a repository workspace."""

# Runs inside the sandbox image (python + node, no browser). Beyond parsing the
# markup, it verifies that locally referenced assets exist and that inline
# scripts are syntactically valid JavaScript.
HTML_CHECK_SCRIPT = r'''
import subprocess, sys, tempfile
from html.parser import HTMLParser
from pathlib import Path

SKIP = {".git", "node_modules", ".venv", ".forgeflow-python"}
files = sorted(p for p in Path(".").rglob("*.html") if not SKIP.intersection(p.parts))
assert files, "No HTML files found"


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs, self.scripts, self._script = [], [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            if a.get("src"):
                self.refs.append(a["src"])
            elif (a.get("type") or "text/javascript").lower() in ("text/javascript", "module", "application/javascript"):
                self._script = [a.get("type") == "module", []]
        elif tag == "link" and a.get("href") and "stylesheet" in (a.get("rel") or ""):
            self.refs.append(a["href"])
        elif tag in ("img", "source", "audio", "video") and a.get("src"):
            self.refs.append(a["src"])

    def handle_data(self, data):
        if self._script is not None:
            self._script[1].append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            self.scripts.append((self._script[0], "".join(self._script[1])))
            self._script = None


problems = []
for path in files:
    page = Page()
    page.feed(path.read_text(encoding="utf-8"))
    page.close()
    for ref in page.refs:
        if ref.startswith(("http:", "https:", "//", "data:", "mailto:", "#", "blob:")):
            continue
        target = ref.split("#")[0].split("?")[0]
        if not target:
            continue
        resolved = (Path(".") / target.lstrip("/")) if target.startswith("/") else path.parent / target
        if not resolved.exists():
            problems.append("%s: missing local asset %r" % (path, ref))
    for index, (is_module, source) in enumerate(page.scripts):
        if not source.strip():
            continue
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / ("inline.mjs" if is_module else "inline.js")
            script.write_text(source, encoding="utf-8")
            result = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
            if result.returncode:
                problems.append("%s: inline script #%d has a syntax error: %s" % (path, index + 1, result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "unknown"))

if problems:
    print("\n".join(problems))
    sys.exit(1)
print("Checked %d HTML files: markup parses, local assets exist, inline scripts compile" % len(files))
'''


def html_check_command() -> str:
    return "python - <<'FORGEFLOW_HTML_CHECK'\n" + HTML_CHECK_SCRIPT.strip() + "\nFORGEFLOW_HTML_CHECK"


# Real-browser smoke test. Serves the workspace on localhost, loads each page in
# headless Chromium, clicks visible buttons, and fails on uncaught exceptions,
# console errors, failed local requests, blank pages, or unexpected navigation.
# The sandbox has no internet, so failures of non-local requests are ignored.
BROWSER_CHECK_SCRIPT = r'''
import functools, http.server, sys, threading
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("SKIPPED: Playwright is not installed in the sandbox image; rebuild services/sandbox to enable browser checks")
    sys.exit(0)

SKIP = {".git", "node_modules", ".venv", ".forgeflow-python"}
pages = sorted(p for p in Path(".").rglob("*.html") if not SKIP.intersection(p.parts))[:10]
assert pages, "No HTML files found"


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory="."))
threading.Thread(target=server.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d/" % server.server_address[1]
problems = []

with sync_playwright() as pw:
    browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
    for path in pages:
        url = base + path.as_posix()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append("uncaught exception: %s" % e))
        page.on("console", lambda m: errors.append("console error: %s" % m.text) if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
        page.on("requestfailed", lambda r: errors.append("request failed: %s" % r.url) if r.url.startswith(base) else None)
        page.on("response", lambda r: errors.append("HTTP %d: %s" % (r.status, r.url)) if r.url.startswith(base) and r.status >= 400 else None)
        try:
            page.goto(url, wait_until="load", timeout=15000)
            if not page.evaluate("document.body && (document.body.innerText.trim().length > 0 || document.body.querySelector('canvas,svg,img,input,button,video'))"):
                errors.append("page rendered blank")
            clicked = 0
            for handle in page.query_selector_all("button, [role=button], input[type=button]")[:20]:
                if not (handle.is_visible() and handle.is_enabled()):
                    continue
                try:
                    handle.click(timeout=2000)
                    clicked += 1
                except Exception:
                    continue
                if page.url.split("#")[0] != url:
                    errors.append("clicking a button navigated away to %s" % page.url)
                    page.goto(url, wait_until="load", timeout=15000)
                page.wait_for_timeout(100)
        except Exception as e:
            errors.append("could not load page: %s" % str(e).splitlines()[0])
        for message in dict.fromkeys(errors):
            problems.append("%s: %s" % (path, message))
        page.close()
    browser.close()

if problems:
    print("\n".join(problems[:30]))
    sys.exit(1)
print("Browser-loaded %d page(s) in Chromium: no script errors, failed requests or blank pages; button clicks were error-free" % len(pages))
'''


def browser_check_command() -> str:
    return "python - <<'FORGEFLOW_BROWSER_CHECK'\n" + BROWSER_CHECK_SCRIPT.strip() + "\nFORGEFLOW_BROWSER_CHECK"
