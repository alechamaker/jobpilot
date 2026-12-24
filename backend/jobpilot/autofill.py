"""Browser autofill for application forms (Playwright + Chromium).

Two modes:

* **preview** - open the form, fill every field from the packet, take a
  full-page screenshot, and report fields it couldn't place plus required
  fields on the page that the packet doesn't cover. Nothing is submitted.
* **submit**  - only after you confirm on the dashboard. Fills the form again,
  clicks the submit button and looks for a confirmation message.

It never tries to solve a CAPTCHA. If anything is off before the click (a
CAPTCHA, an unknown required field, a value that didn't fill), it stops without
clicking. If it clicked but saw no confirmation, it reports that, so the job
can be marked "submit outcome unknown" rather than re-sent.

Every request the browser makes is checked against the same private-address
rules as the rest of the worker. In preview mode the page is cut off from the
network once the form has loaded, so your details and resume never leave the
browser during a preview.

Selectors are matched by field name/id first, then by the visible label, so
the same code handles Greenhouse, Lever, Ashby and many plain HTML forms.
ATS pages change; if a form stops filling, run a preview and look at the
report on the dashboard.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from typing import Callable

from . import net
from .config import get_settings

log = logging.getLogger(__name__)

CAPTCHA_SELECTORS = [
    "iframe[src*='recaptcha'][src*='bframe']",   # visible reCAPTCHA challenge
    "iframe[src*='hcaptcha.com'][src*='challenge']",
    "iframe[src*='challenges.cloudflare.com']",
    ".h-captcha", "#cf-turnstile", ".cf-turnstile",
    "iframe[title*='recaptcha challenge' i]",
]
CHECKBOX_CAPTCHA = "iframe[src*='recaptcha'][src*='anchor']"
CONFIRM_RE = re.compile(
    r"thank(s| you)[^.\n]{0,40}?\b(for (applying|your application|submitting)|application)"
    r"|application (has been |was )?(successfully )?(received|submitted|sent)"
    r"|we('ve| have) received your application"
    r"|successfully (submitted|applied)"
    r"|your application (is|was) (in|complete)",
    re.I)
CONFIRM_URL_RE = re.compile(r"confirmation|thank|success|submitted|applied", re.I)
SUBMIT_SELECTORS = [
    "button[type=submit]:visible",
    "input[type=submit]:visible",
    "button:visible:has-text('Submit application')",
    "button:visible:has-text('Submit Application')",
    "button:visible:has-text('Submit')",
]
APPLY_BUTTON = re.compile(r"^\s*apply( (now|for this (job|position|role)))?\s*$", re.I)


@dataclass
class FillReport:
    url: str = ""
    filled: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)
    required_not_found: list[str] = field(default_factory=list)
    unknown_required: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    captcha: str | None = None
    clicked: bool = False      # the submit button was pressed
    submitted: bool = False
    confirmation: str | None = None
    outcome: str = ""          # previewed | submitted | blocked (not clicked) | unknown (clicked)
    screenshot: bytes | None = None

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("screenshot", None)
        return d


def _css_escape(value: str) -> str:
    return re.sub(r"([^a-zA-Z0-9_-])", r"\\\1", value)


def _locate(page, f: dict):
    """Find the element for a packet field, or None."""
    sel = f.get("selector") or {}
    candidates = []
    if sel.get("id"):
        candidates.append(f"#{_css_escape(sel['id'])}")
    if sel.get("name"):
        candidates.append(f"[name=\"{sel['name']}\"]")
    if f["type"] == "file":
        kind = "cover" if f.get("value") == "cover_letter" else "resume"
        candidates += [f"input[type=file][name*={kind} i]", f"input[type=file][id*={kind} i]",
                       f"input[type=file][aria-label*={kind} i]"]
    for css in candidates:
        loc = page.locator(css)
        try:
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    label = (f.get("label") or "").strip()
    if label:
        try:
            loc = page.get_by_label(label, exact=False)
            if loc.count() > 0:
                return loc.first
        except Exception:
            pass
    if f["type"] == "file" and f.get("value") == "resume":
        loc = page.locator("input[type=file]")
        if loc.count() > 0:
            return loc.first
    return None


def _norm(v: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(v).lower())


def _matches(expected: str, actual: str, ftype: str) -> bool:
    if ftype == "tel":  # input masks reformat phone numbers; compare the last 7 digits
        e, a = re.sub(r"\D", "", expected), re.sub(r"\D", "", actual)
        return len(e) >= 7 and e[-7:] == a[-7:]
    return _norm(expected) == _norm(actual)


def _pick_option(page, value: str):
    exact = page.get_by_role("option", name=value, exact=True)
    if exact.count() > 0:
        return exact.first
    loose = page.get_by_role("option", name=value, exact=False)
    return loose.first if loose.count() == 1 else None


def _fill_one(page, el, f: dict, files: dict[str, str]) -> None:
    """Fill one element and read the value back. Raises if it didn't stick."""
    value = f.get("value")
    tag = el.evaluate("e => e.tagName.toLowerCase()")
    itype = (el.get_attribute("type") or "").lower()
    role = (el.get_attribute("role") or "").lower()
    if f["type"] == "file" or itype == "file":
        path = files.get(str(value))
        if not path:
            raise ValueError(f"no file available for {value!r}")
        el.set_input_files(path)
        if el.evaluate("e => e.files ? e.files.length : 0") < 1:
            raise ValueError("file didn't attach")
        return
    if tag == "select":
        values = [str(v) for v in (value if isinstance(value, list) else [value])]
        try:
            el.select_option(label=values, timeout=5000)
        except Exception:
            opt_vals = f.get("option_values") or {}
            el.select_option(value=[str(opt_vals.get(v, v)) for v in values], timeout=5000)
        chosen = el.evaluate("e => Array.from(e.selectedOptions).map(o => o.text.trim())")
        if sorted(_norm(c) for c in chosen) != sorted(_norm(v) for v in values):
            raise ValueError(f"dropdown shows {chosen}, expected {values}")
        return
    if itype in ("checkbox", "radio"):
        if f["type"] in ("select", "multiselect"):
            if not _choice_group(page, f):
                raise ValueError("couldn't find the matching choice")
            return
        if str(value).lower() in ("yes", "true", "1", "on") or value is True:
            el.check()
        return
    if role == "combobox" or el.get_attribute("aria-autocomplete"):
        # React-select style dropdowns (new Greenhouse boards, Ashby). Only an
        # option that matches the value is ever chosen; no "press Enter" guessing.
        for v in (value if isinstance(value, list) else [value]):
            el.click()
            el.fill(str(v))
            page.wait_for_timeout(500)
            option = _pick_option(page, str(v))
            if option is None:
                el.fill("")
                raise ValueError(f"no dropdown option matching {v!r}")
            option.click()
        return
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    el.fill(str(value))
    actual = el.input_value()
    if not _matches(str(value), actual, f["type"]):
        raise ValueError(f"field shows {actual[:60]!r} after filling")


def _choice_group(page, f: dict) -> bool:
    """Radio/checkbox groups: click the option whose label matches the value."""
    values = f["value"] if isinstance(f["value"], list) else [f["value"]]
    label = (f.get("label") or "")[:80]
    groups = page.locator("fieldset, [role=group], [role=radiogroup]").filter(has_text=label)
    if groups.count() == 0:
        return False
    group = groups.first
    done = False
    for v in values:
        opt = group.get_by_label(str(v), exact=True)
        if opt.count() == 0:
            loose = group.get_by_label(str(v), exact=False)
            opt = loose if loose.count() == 1 else opt
        if opt.count() == 0:
            return False
        opt.first.check()
        group.evaluate("g => g.setAttribute('data-jobpilot-filled', '1')")
        done = True
    return done


_UNFILLED_REQUIRED_JS = r"""
() => {
  const out = [];
  const els = document.querySelectorAll(
      'input[required], textarea[required], select[required], [aria-required="true"]');
  for (const e of els) {
    if (e.type === 'hidden' || e.disabled || e.offsetParent === null) continue;
    let empty;
    if (e.type === 'file') empty = !e.files || e.files.length === 0;
    else if (e.type === 'checkbox' || e.type === 'radio') {
      const name = e.name;
      empty = name ? !document.querySelector(`input[name="${CSS.escape(name)}"]:checked`) : !e.checked;
    } else empty = !(e.value || '').trim();
    if (!empty) continue;
    let label = '';
    if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) label = l.innerText; }
    if (!label && e.closest('label')) label = e.closest('label').innerText;
    if (!label) label = e.getAttribute('aria-label') || e.getAttribute('placeholder') || '';
    if (!label) { const fs = e.closest('fieldset'); if (fs) { const lg = fs.querySelector('legend'); if (lg) label = lg.innerText; } }
    let type = e.tagName === 'SELECT' ? (e.multiple ? 'multiselect' : 'select')
             : e.tagName === 'TEXTAREA' ? 'textarea' : (e.type || 'text');
    let options = [];
    if (e.tagName === 'SELECT') {
      options = Array.from(e.options).map(o => o.text.trim()).filter(t => t);
    } else if ((e.type === 'radio' || e.type === 'checkbox') && e.name) {
      const group = document.querySelectorAll(`input[name="${CSS.escape(e.name)}"]`);
      options = Array.from(group).map(r => {
        const l = (r.id && document.querySelector(`label[for="${CSS.escape(r.id)}"]`)) || r.closest('label');
        return (l ? l.innerText : r.value).trim();
      }).filter(t => t);
      type = e.type === 'radio' ? 'select' : (group.length > 1 ? 'multiselect' : 'checkbox');
      const fs = e.closest('fieldset'); const lg = fs && fs.querySelector('legend');
      if (lg) label = lg.innerText;
    }
    out.push({name: e.name || '', id: e.id || '', type, options,
              label: (label || e.name || e.id).trim().replace(/\s*\*$/, '').slice(0, 200)});
  }
  const seen = new Set();
  return out.filter(x => { const k = x.name || x.id || x.label; if (seen.has(k)) return false; seen.add(k); return true; });
}
"""


def _captcha(page) -> str | None:
    for css in CAPTCHA_SELECTORS:
        try:
            loc = page.locator(css)
            if loc.count() > 0 and loc.first.is_visible():
                return css
        except Exception:
            continue
    try:
        anchor = page.locator(CHECKBOX_CAPTCHA)
        if anchor.count() > 0 and anchor.first.is_visible():
            return "recaptcha checkbox"
    except Exception:
        pass
    return None


def _open_form(page, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    try:
        page.wait_for_selector("form input, form textarea, input[type=file]", timeout=12_000)
        return
    except Exception:
        pass
    # Some pages show the description first with an "Apply" button.
    for role in ("button", "link"):
        btn = page.get_by_role(role, name=APPLY_BUTTON)
        if btn.count() > 0:
            btn.first.click()
            page.wait_for_selector("input, textarea", timeout=15_000)
            return


def _skip(f: dict, page_has: callable) -> bool:
    """Name fields come in two shapes; only fill the one the page has."""
    if f["value"] in ("", None, []):
        return True
    if f["key"] == "full_name" and page_has("first_name"):
        return True
    if f["key"] in ("first_name", "last_name") and not page_has(f["key"]):
        return True
    return False


_BEST_FORM_JS = """
() => {
  const forms = Array.from(document.querySelectorAll('form'));
  let best = -1, most = 0;
  forms.forEach((f, i) => {
    const n = f.querySelectorAll('[data-jobpilot-filled]').length;
    if (n > most) { most = n; best = i; }
  });
  return best;
}
"""


class _RequestGuard:
    """Routes every browser request: blocks private addresses always, and blocks
    everything once ``lock()`` is called (preview mode after the form loads)."""

    def __init__(self):
        self.locked = False
        self.blocked: list[str] = []
        self._ok_hosts: dict[str, bool] = {}

    def lock(self) -> None:
        self.locked = True

    def __call__(self, route) -> None:
        url = route.request.url
        if url.startswith(("data:", "blob:", "about:")):
            route.continue_()
            return
        if self.locked:
            route.abort()
            return
        host = url.split("/")[2] if "://" in url else url
        if host not in self._ok_hosts:
            self._ok_hosts[host] = net.is_public_url(url)
        if self._ok_hosts[host]:
            route.continue_()
        else:
            self.blocked.append(url[:200])
            route.abort()


def run(url: str, packet_fields: list[dict], files: dict[str, bytes], *, submit: bool,
        file_names: dict[str, str] | None = None,
        before_click: Callable[[], None] | None = None) -> FillReport:
    """Fill (and, with ``submit=True``, submit) the form at ``url``.

    ``before_click`` is called right before the submit button is pressed, so the
    caller can durably record that a submission may have happened.
    """
    from playwright.sync_api import sync_playwright  # imported lazily: heavy

    net.assert_public_url(url)
    report = FillReport(url=url)
    s = get_settings()
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        paths = {}
        for key, data in files.items():
            if data:
                name = (file_names or {}).get(key) or f"{key.replace(':', '_')}.pdf"
                path = os.path.join(tmp, os.path.basename(name))
                with open(path, "wb") as fh:
                    fh.write(data)
                paths[key] = path
        launch = {"headless": s.browser_headless}
        if s.browser_executable:
            launch["executable_path"] = s.browser_executable
        browser = pw.chromium.launch(**launch)
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            guard = _RequestGuard()
            context.route("**/*", guard)
            page = context.new_page()
            _open_form(page, url)
            page.wait_for_timeout(300)
            if not submit:
                guard.lock()  # nothing typed below can leave the browser

            def page_has(key: str) -> bool:
                return page.locator(f"#{key}, [name='{key}'], [name$='[{key}]']").count() > 0

            for f in packet_fields:
                if _skip(f, page_has):
                    continue
                try:
                    el = _locate(page, f)
                    if el is None:
                        if f["type"] in ("select", "multiselect") and _choice_group(page, f):
                            report.filled.append(f["key"])
                            continue
                        report.not_found.append(f["label"])
                        if f.get("required") and f.get("exact_form"):
                            report.required_not_found.append(f["label"])
                        continue
                    _fill_one(page, el, f, paths)
                    el.evaluate("e => e.setAttribute('data-jobpilot-filled', '1')")
                    report.filled.append(f["key"])
                except Exception as e:
                    report.errors.append(f"{f['label']}: {str(e).splitlines()[0][:200]}")
            page.wait_for_timeout(500)
            report.unknown_required = page.evaluate(_UNFILLED_REQUIRED_JS)
            report.captcha = _captcha(page)
            report.screenshot = page.screenshot(full_page=True)

            if not submit:
                report.outcome = "previewed"
                return report

            # --- submit: refuse unless everything is in order --------------------
            problems = []
            if report.errors:
                problems.append("some fields didn't fill correctly: " + "; ".join(report.errors[:5]))
            if report.required_not_found:
                problems.append("required fields not found on the form: " + ", ".join(report.required_not_found))
            if report.unknown_required:
                problems.append("required fields on the page are still empty: " +
                                ", ".join(u["label"] for u in report.unknown_required))
            if report.captcha:
                problems.append("a CAPTCHA is showing; finish this one yourself")
            best = page.evaluate(_BEST_FORM_JS)
            scope = page.locator("form").nth(best) if best >= 0 else page
            button = None
            for css in SUBMIT_SELECTORS:
                loc = scope.locator(css)
                if loc.count() > 0:
                    button = loc.last
                    break
            if button is None:
                problems.append("couldn't find the submit button of the application form")
            if problems:
                report.outcome = "blocked"
                report.errors = problems
                return report

            before_text = page.inner_text("body")[:50000]
            before_hits = {m.group(0).lower() for m in CONFIRM_RE.finditer(before_text)}
            form_url = page.url
            if before_click:
                before_click()
            report.clicked = True
            button.click()
            confirmed = None
            for _ in range(40):  # up to ~20 s
                page.wait_for_timeout(500)
                body = page.inner_text("body")[:50000]
                fresh = [m.group(0) for m in CONFIRM_RE.finditer(body)
                         if m.group(0).lower() not in before_hits]
                moved = page.url.split("#")[0] != form_url.split("#")[0]
                if fresh or (moved and CONFIRM_URL_RE.search(page.url)):
                    confirmed = fresh[0] if fresh else page.url
                    break
                if _captcha(page):
                    report.captcha = _captcha(page)
                    break
            report.screenshot = page.screenshot(full_page=True)
            if confirmed:
                report.submitted, report.confirmation, report.outcome = True, confirmed, "submitted"
            else:
                report.outcome = "unknown"
                report.errors.append(
                    "a CAPTCHA appeared after clicking submit" if report.captcha else
                    "clicked submit but saw no confirmation; check the screenshot and your email")
            return report
        finally:
            browser.close()
