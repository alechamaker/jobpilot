"""Build the list of form fields that will be submitted for a job.

A field is a plain dict, stored as JSON on the packet and shown (editable) on
the dashboard before anything is sent:

    key          unique key ("email", "question_123", ...)
    label        what the form calls it
    type         text | textarea | email | tel | url | select | multiselect | file
    required     bool
    value        str (or list for multiselect; for files: "resume"/"cover_letter")
    options      option labels for select/multiselect
    option_values  {label: form value} where the ATS uses ids
    source       profile | model | default | file | user
    confidence   high | low
    needs_review bool - highlighted on the dashboard
    note         why the value was chosen
    selector     {"name": ..., "id": ...} hints for the autofill browser
    exact_form   True when the field is known to exist on the real form (Greenhouse
                 API, or found by a preview). Only these block a submit when missing.
"""
from __future__ import annotations

import re
from typing import Any

GH_TYPES = {
    "input_text": "text",
    "textarea": "textarea",
    "multi_value_single_select": "select",
    "multi_value_multi_select": "multiselect",
    "input_file": "file",
}

DECLINE_RE = re.compile(r"decline|prefer not|don.?t wish|not to (say|answer|disclose)|i don.?t", re.I)


def _split_name(full: str) -> tuple[str, str]:
    parts = (full or "").strip().split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def field(key: str, label: str, type_: str = "text", *, value: Any = "", required: bool = False,
          source: str = "profile", options: list[str] | None = None,
          option_values: dict[str, Any] | None = None, selector: dict | None = None,
          note: str = "", confidence: str = "high") -> dict:
    return {
        "key": key, "label": label, "type": type_, "required": required, "value": value,
        "options": options or [], "option_values": option_values or {}, "source": source,
        "confidence": confidence, "needs_review": False, "note": note,
        "selector": selector or {},
    }


def _yes_no(options: list[str], yes: bool) -> str:
    want = "yes" if yes else "no"
    for o in options:
        if o.strip().lower().startswith(want):
            return o
    return ""


def profile_value_for_label(label: str, profile: dict, options: list[str]) -> tuple[Any, str] | None:
    """Answer common questions straight from the profile. Returns (value, note) or None."""
    lab = label.lower()
    first, last = _split_name(profile.get("full_name", ""))
    direct = [
        (r"\bfirst name\b|^first$|given name", first),
        (r"\blast name\b|surname|family name", last),
        (r"^(full )?name\b|your name", profile.get("full_name", "")),
        (r"e-?mail", profile.get("email", "")),
        (r"phone|mobile", profile.get("phone", "")),
        (r"linkedin", profile.get("linkedin", "")),
        (r"github", profile.get("github", "")),
        (r"website|portfolio|personal (site|url)", profile.get("website", "") or profile.get("github", "")),
        (r"current (company|employer)|^company$|organi[sz]ation", profile.get("current_company", "")),
        (r"where are you (located|based)|current location|^location|city", profile.get("location", "")),
    ]
    if options:
        if re.search(r"sponsor", lab):
            v = _yes_no(options, bool(profile.get("needs_sponsorship")))
            return (v, "from profile: needs_sponsorship") if v else None
        if re.search(r"authori[sz]ed to work|legally (authori[sz]ed|eligible)|right to work|eligible to work", lab):
            v = _yes_no(options, bool(profile.get("work_authorized", True)))
            return (v, "from profile: work_authorized") if v else None
        return None
    for pattern, value in direct:
        if re.search(pattern, lab) and value:
            return value, "from profile"
    return None


def standard_fields(profile: dict, needs_cover_letter: bool) -> list[dict]:
    """Fields every application has. Used for Lever, Ashby and non-ATS forms."""
    first, last = _split_name(profile.get("full_name", ""))
    out = [
        field("full_name", "Full name", value=profile.get("full_name", ""), required=True,
              selector={"name": "name"}),
        field("first_name", "First name", value=first, selector={"id": "first_name"}),
        field("last_name", "Last name", value=last, selector={"id": "last_name"}),
        field("email", "Email", "email", value=profile.get("email", ""), required=True,
              selector={"name": "email"}),
        field("phone", "Phone", "tel", value=profile.get("phone", ""), selector={"name": "phone"}),
        field("location", "Location", value=profile.get("location", "")),
        field("current_company", "Current company", value=profile.get("current_company", ""),
              selector={"name": "org"}),
        field("linkedin", "LinkedIn URL", "url", value=profile.get("linkedin", ""),
              selector={"name": "urls[LinkedIn]"}),
        field("github", "GitHub URL", "url", value=profile.get("github", ""),
              selector={"name": "urls[GitHub]"}),
        field("website", "Website / portfolio", "url", value=profile.get("website", ""),
              selector={"name": "urls[Portfolio]"}),
        field("resume", "Resume/CV", "file", value="resume", required=True, source="file",
              selector={"name": "resume"}),
    ]
    if needs_cover_letter:
        out.append(field("cover_letter", "Cover letter", "file", value="cover_letter",
                         source="file", selector={"name": "cover_letter"}))
    return out


def greenhouse_fields(job_data: dict, profile: dict, needs_cover_letter: bool) -> list[dict]:
    """Turn Greenhouse's ?questions=true payload into fields."""
    out: list[dict] = []
    first, last = _split_name(profile.get("full_name", ""))
    known_by_name = {
        "first_name": first, "last_name": last, "email": profile.get("email", ""),
        "phone": profile.get("phone", ""),
    }

    def add_question(q: dict, group: str = "") -> None:
        fields = [f for f in q.get("fields") or [] if f.get("type") in GH_TYPES]
        if not fields:
            return
        # Prefer the file upload over the paste-as-text alternative.
        f = next((x for x in fields if x["type"] == "input_file"), fields[0])
        name, gtype = f["name"], GH_TYPES[f["type"]]
        label = (q.get("label") or name).strip()
        required = bool(q.get("required"))
        values = f.get("values") or []
        options = [str(v.get("label")) for v in values]
        option_values = {str(v.get("label")): v.get("value") for v in values}
        sel = {"name": name, "id": name}
        if name in ("resume",):
            out.append(field("resume", label, "file", value="resume", required=True,
                             source="file", selector=sel))
            return
        if name == "cover_letter":
            if needs_cover_letter or required:
                out.append(field("cover_letter", label, "file", value="cover_letter",
                                 required=required, source="file", selector=sel))
            return
        if gtype == "file":  # some other upload (portfolio, transcript, ...)
            fd = field(name, label, "file", value="", required=required, source="user",
                       selector=sel, note="upload this file on the dashboard", confidence="low")
            fd["needs_review"] = required
            out.append(fd)
            return
        if name in known_by_name:
            out.append(field(name, label, gtype, value=known_by_name[name], required=required,
                             selector=sel))
            return
        hit = profile_value_for_label(label, profile, options)
        if group == "compliance":
            decline = next((o for o in options if DECLINE_RE.search(o)), "")
            fd = field(name, label, gtype, value=decline, required=required, source="default",
                       options=options, option_values=option_values, selector=sel,
                       note="voluntary self-identification; defaulted to decline - change if you wish",
                       confidence="low")
            fd["needs_review"] = True
            out.append(fd)
            return
        if hit:
            value, note = hit
            out.append(field(name, label, gtype, value=value, required=required, options=options,
                             option_values=option_values, selector=sel, note=note))
            return
        fd = field(name, label, gtype, value=[] if gtype == "multiselect" else "",
                   required=required, source="model", options=options,
                   option_values=option_values, selector=sel, confidence="low")
        out.append(fd)

    for q in job_data.get("questions") or []:
        add_question(q)
    for q in job_data.get("location_questions") or []:
        add_question(q)
    for block in job_data.get("compliance") or []:
        for q in block.get("questions") or []:
            add_question(q, "compliance")
    demo = job_data.get("demographic_questions") or {}
    for q in (demo.get("questions") if isinstance(demo, dict) else None) or []:
        opts = q.get("answer_options") or []
        add_question({
            "label": q.get("label"), "required": q.get("required"),
            "fields": [{"name": f"demographic_{q.get('id')}",
                        "type": "multi_value_single_select" if q.get("type") != "multi_value_multi_select"
                        else "multi_value_multi_select",
                        "values": [{"label": o.get("label"), "value": o.get("id")} for o in opts]}],
        }, "compliance")
    for f in out:
        f["exact_form"] = True  # known to be on this form, from Greenhouse's API
    if not any(f["key"] == "resume" for f in out):
        out.append(field("resume", "Resume/CV", "file", value="resume", required=True,
                         source="file", selector={"name": "resume", "id": "resume"}))
    return out


def model_questions(fields: list[dict]) -> list[dict]:
    return [f for f in fields if f["source"] == "model"]


def apply_answers(fields: list[dict], answers: list[dict]) -> list[dict]:
    """Merge the smart model's answers in, validating select options."""
    by_key = {a.get("key"): a for a in answers if isinstance(a, dict)}
    for f in fields:
        if f["source"] != "model":
            continue
        a = by_key.get(f["key"])
        if not a:
            f["needs_review"] = True
            f["note"] = "model gave no answer"
            continue
        value = a.get("value", "")
        if f["type"] == "select" and value not in f["options"]:
            match = next((o for o in f["options"] if o.lower() == str(value).lower()), "")
            value = match
        if f["type"] == "multiselect":
            vals = value if isinstance(value, list) else [v.strip() for v in str(value).split(",")]
            value = [v for v in vals if v in f["options"]]
        f["value"] = value
        f["confidence"] = a.get("confidence", "low") if value else "low"
        f["note"] = (a.get("note") or "")[:300]
        f["needs_review"] = f["confidence"] != "high" or not value
    return fields


def mark_review_flags(fields: list[dict]) -> list[dict]:
    """Flag required fields that are still empty."""
    for f in fields:
        empty = f["value"] in ("", None, [])
        if f["required"] and empty:
            f["needs_review"] = True
            f["note"] = f["note"] or "required and empty"
    return fields


def is_empty(f: dict, files: set[str] | None = None) -> bool:
    """A field is empty if it has no value, or it is a file that can't be attached."""
    if f["value"] in ("", None, []):
        return True
    return f["type"] == "file" and files is not None and f["value"] not in files


def missing_required(fields: list[dict], files: set[str] | None = None) -> list[str]:
    """Labels of required fields that are empty. Pass ``files`` (see
    repo.available_files) so a required file with no PDF/upload counts as empty."""
    return [f["label"] for f in fields if f["required"] and is_empty(f, files)]
