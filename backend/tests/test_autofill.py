"""Browser autofill against local fake application forms (real Chromium)."""
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from jobpilot import autofill, net
from jobpilot import fields as F

from .conftest import PROFILE, settings_with

pytestmark = pytest.mark.browser


def _browser() -> str | None:
    if os.environ.get("BROWSER_EXECUTABLE"):
        return os.environ["BROWSER_EXECUTABLE"]
    for name in ("google-chrome", "chromium", "chromium-browser"):
        if shutil.which(name):
            return shutil.which(name)
    try:  # Playwright's bundled Chromium (as installed in the worker image)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            path = p.chromium.executable_path
        return "" if os.path.exists(path) else None
    except Exception:
        return None


BROWSER = _browser()
if BROWSER is None:
    pytest.skip("no Chromium/Chrome available", allow_module_level=True)

FORM = """<!doctype html><html><body><h1>Senior Backend Engineer</h1>
<form method="post" action="/thanks" enctype="multipart/form-data">
 <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
 <label for="last_name">Last Name *</label><input id="last_name" name="last_name" required>
 <label for="email">Email *</label><input id="email" name="email" type="email" required>
 <label for="phone">Phone</label><input id="phone" name="phone">
 <label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>
 <label for="question_2">Will you require sponsorship? *</label>
 <select id="question_2" name="question_2" required><option value=""></option><option value="1">Yes</option><option value="0">No</option></select>
 <label for="question_3">Why Acme? *</label><textarea id="question_3" name="question_3" required></textarea>
 %EXTRA%
 <button type="submit">Submit application</button>
</form></body></html>"""

THANKS = "<html><body><h1>Thank you for applying!</h1><p>Your application has been received.</p></body></html>"
LABEL_ONLY = """<!doctype html><html><body><form action="/thanks" method="post">
 <label>Full name <input type="text" name="xx1" required></label>
 <label>Email <input type="text" name="xx2" required></label>
 <label>LinkedIn Profile <input type="text" name="xx3"></label>
 <fieldset><legend>Are you legally authorized to work in the US?</legend>
   <label><input type="radio" name="auth" value="y" required> Yes</label><label><input type="radio" name="auth" value="n"> No</label></fieldset>
 <input type="submit" value="Send">
</form></body></html>"""
APPLY_FIRST = """<!doctype html><html><body><p>Job description…</p>
<button onclick="document.getElementById('f').style.display='block'">Apply</button>
<div id="f" style="display:none"><form action="/thanks" method="post">
 <label for="email">Email</label><input id="email" name="email"><button type="submit">Submit</button></form></div>
</body></html>"""


NEWSLETTER = """<!doctype html><html><body>
<p>Thank you for your interest in Acme! Thanksgiving hours apply.</p>
<form action="/subscribe" method="post" id="news"><label for="nl">Newsletter email</label>
  <input id="nl" name="nl_email"><button type="submit">Submit</button></form>
""" + FORM.replace("%EXTRA%", "").split("<body>")[1]

LEAKY = FORM.replace("%EXTRA%", """<script>
document.addEventListener('input', e => {
  fetch('/leak?v=' + encodeURIComponent(e.target.value), {method: 'POST'}).catch(() => {});
  new Image().src = '/leak-img?v=' + encodeURIComponent(e.target.value);
});</script>""")

FAKE_SUBMIT = FORM.replace("/thanks", "/done").replace("%EXTRA%", "")


class Handler(BaseHTTPRequestHandler):
    pages = {
        "/form": FORM.replace("%EXTRA%", ""),
        "/form-extra": FORM.replace("%EXTRA%", '<label for="question_9">Pronouns *</label><input id="question_9" name="question_9" required>'),
        "/form-captcha": FORM.replace("%EXTRA%", '<iframe src="/recaptcha/api2/bframe?k=x" title="recaptcha challenge expires in two minutes" width="300" height="200"></iframe>'),
        "/form-silent": FORM.replace("/thanks", "/form-silent").replace("%EXTRA%", ""),
        "/labels": LABEL_ONLY,
        "/apply-first": APPLY_FIRST,
        "/recaptcha/api2/bframe": "<html><body>challenge</body></html>",
        "/newsletter": NEWSLETTER,
        "/leaky": LEAKY,
        "/fake-thanks": FAKE_SUBMIT,
    }
    gets: list[str] = []
    posts: list[str] = []

    def do_GET(self):
        self.gets.append(self.path)
        body = self.pages.get(self.path.split("?")[0], "not found")
        self._send(200 if body != "not found" else 404, body)

    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        self.posts.append(self.rfile.read(length).decode("latin-1"))
        replies = {"/thanks": THANKS, "/done": "<p>Thanks!</p>",
                   "/subscribe": "<p>Thanks! You're subscribed.</p>"}
        self._send(200, replies.get(self.path.split("?")[0], self.pages.get(self.path, "")))

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("content-type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    settings_with(browser_executable=BROWSER or "", browser_headless=True)
    monkeypatch.setattr(net, "_skip_ssrf_check", True)  # the fake site is on localhost
    Handler.posts.clear()
    Handler.gets.clear()


def packet_fields():
    form = {"questions": [
        {"required": True, "label": "First Name", "fields": [{"name": "first_name", "type": "input_text"}]},
        {"required": True, "label": "Last Name", "fields": [{"name": "last_name", "type": "input_text"}]},
        {"required": True, "label": "Email", "fields": [{"name": "email", "type": "input_text"}]},
        {"required": False, "label": "Phone", "fields": [{"name": "phone", "type": "input_text"}]},
        {"required": True, "label": "Resume/CV", "fields": [{"name": "resume", "type": "input_file"}]},
        {"required": True, "label": "Will you require sponsorship?", "fields": [
            {"name": "question_2", "type": "multi_value_single_select",
             "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
        {"required": True, "label": "Why Acme?", "fields": [{"name": "question_3", "type": "textarea"}]},
    ]}
    fs = F.greenhouse_fields(form, PROFILE, needs_cover_letter=False)
    F.apply_answers(fs, [{"key": "question_3", "value": "Payments!", "confidence": "high"}])
    return fs


FILES = {"resume": b"%PDF-1.4 fake resume", "cover_letter": b""}


def test_preview_fills_but_never_submits(site):
    r = autofill.run(f"{site}/form", packet_fields(), FILES, submit=False)
    assert r.outcome == "previewed" and not r.submitted
    assert {"first_name", "last_name", "email", "phone", "resume", "question_2", "question_3"} <= set(r.filled)
    assert r.unknown_required == [] and r.captcha is None and r.errors == []
    assert r.screenshot.startswith(b"\x89PNG")
    assert Handler.posts == []


def test_submit_posts_form_and_sees_confirmation(site):
    r = autofill.run(f"{site}/form", packet_fields(), FILES, submit=True,
                     file_names={"resume": "Jane_Doe_Resume.pdf"})
    assert r.submitted and r.outcome == "submitted" and "Thank you" in r.confirmation
    body = Handler.posts[0]
    assert "Jane" in body and "jane@example.com" in body and "Payments!" in body
    assert 'name="question_2"\r\n\r\n0' in body  # "No" -> value 0
    assert "Jane_Doe_Resume.pdf" in body


def test_unknown_required_field_blocks_submit(site):
    r = autofill.run(f"{site}/form-extra", packet_fields(), FILES, submit=True)
    assert not r.submitted and r.outcome == "blocked"
    assert [u["label"] for u in r.unknown_required] == ["Pronouns"]
    assert Handler.posts == []


def test_unknown_fields_report_type_and_options(site):
    """Extra required fields come back with their kind and choices so you can pick one."""
    only_email = [f for f in packet_fields() if f["key"] in ("email",)]
    r = autofill.run(f"{site}/labels", only_email + [], FILES, submit=False)
    by_label = {u["label"]: u for u in r.unknown_required}
    auth = by_label["Are you legally authorized to work in the US?"]
    assert auth["type"] == "select" and auth["options"] == ["Yes", "No"]
    r = autofill.run(f"{site}/form", [f for f in packet_fields() if f["key"] != "question_2"], FILES, submit=False)
    sponsor = next(u for u in r.unknown_required if u["name"] == "question_2")
    assert sponsor["type"] == "select" and sponsor["options"] == ["Yes", "No"]


def test_captcha_blocks_submit(site):
    r = autofill.run(f"{site}/form-captcha", packet_fields(), FILES, submit=True)
    assert not r.submitted and r.captcha and Handler.posts == []


def test_no_confirmation_means_outcome_unknown(site):
    clicks = []
    r = autofill.run(f"{site}/form-silent", packet_fields(), FILES, submit=True,
                     before_click=lambda: clicks.append(1))
    assert not r.submitted and r.clicked and r.outcome == "unknown" and clicks == [1]
    assert "no confirmation" in " ".join(r.errors)


def test_plain_thanks_is_not_a_confirmation(site):
    r = autofill.run(f"{site}/fake-thanks", packet_fields(), FILES, submit=True)
    assert r.clicked and not r.submitted and r.outcome == "unknown"


def test_clicks_the_filled_form_not_another_one(site):
    """A newsletter form and 'Thank you for your interest' on the page must not fool it."""
    r = autofill.run(f"{site}/newsletter", packet_fields(), FILES, submit=True)
    assert r.submitted, r.errors
    assert len(Handler.posts) == 1 and "Payments!" in Handler.posts[0]  # the application form


def test_preview_cannot_leak_typed_data(site):
    r = autofill.run(f"{site}/leaky", packet_fields(), FILES, submit=False)
    assert r.outcome == "previewed" and "email" in r.filled
    leaks = [g for g in Handler.gets if g.startswith(("/leak?", "/leak-img"))]
    assert Handler.posts == [] and leaks == [], leaks


def test_fill_errors_block_submit(site):
    fs = packet_fields()
    next(f for f in fs if f["key"] == "question_2")["value"] = "Maybe"  # not an option on the form
    r = autofill.run(f"{site}/form", fs, FILES, submit=True)
    assert r.outcome == "blocked" and not r.clicked and Handler.posts == []
    assert "didn't fill" in r.errors[0]


def test_required_file_with_no_pdf_blocks_submit(site):
    r = autofill.run(f"{site}/form", packet_fields(), {"resume": b""}, submit=True)
    assert r.outcome == "blocked" and not r.clicked and Handler.posts == []


def test_browser_requests_to_private_addresses_are_blocked(site, monkeypatch):
    """With the SSRF check on, the page can't pull from internal hosts (here: itself)."""
    from jobpilot.autofill import _RequestGuard
    guard = _RequestGuard()
    monkeypatch.setattr(net, "_skip_ssrf_check", False)

    class Route:
        def __init__(self, url):
            self.request = type("R", (), {"url": url})()
            self.result = None

        def abort(self):
            self.result = "abort"

        def continue_(self):
            self.result = "continue"
    for url in ("http://169.254.169.254/latest", "http://ollama:11434/api/tags", f"{site}/form"):
        rt = Route(url)
        guard(rt)
        assert rt.result == "abort", url
    rt = Route("data:text/plain,hi")
    guard(rt)
    assert rt.result == "continue"


def test_label_matching_and_radio_groups(site):
    fs = F.standard_fields(PROFILE, needs_cover_letter=False)
    fs.append(F.field("auth", "Are you legally authorized to work in the US?", "select",
                      value="Yes", options=["Yes", "No"]))
    r = autofill.run(f"{site}/labels", fs, FILES, submit=True)
    assert r.submitted, r.errors
    body = Handler.posts[0]
    assert "xx1=Jane+Doe" in body and "xx2=jane%40example.com" in body and "auth=y" in body


def test_clicks_apply_button_first(site):
    fs = [F.field("email", "Email", "email", value="jane@example.com", selector={"id": "email"})]
    r = autofill.run(f"{site}/apply-first", fs, {}, submit=False)
    assert "email" in r.filled


def test_refuses_private_urls_by_default(monkeypatch):
    monkeypatch.setattr(net, "_skip_ssrf_check", False)
    with pytest.raises(net.FetchError):
        autofill.run("http://127.0.0.1:9/form", [], {}, submit=False)
