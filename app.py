"""Local page to remove people from two Webex spaces by pasted email.

@cisco.com addresses are removed from the internal space. Every other domain
is removed from the partner space. The token is used only in memory.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import requests
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

APP_DIR = Path(__file__).resolve().parent

PORT = 8778
WEBEX_API = "https://webexapis.com/v1"
MAX_EMAILS = 10000
REQUEST_TIMEOUT = 30
LOOKUP_WORKERS = 4
MEMBERSHIP_PAGE_SIZE = 1000

INTERNAL_SPACE = {
    "key": "internal",
    "label": "Internal",
    "room_id": "Y2lzY29zcGFyazovL3VzL1JPT00vNmY0MDllMzAtYzcyMy0xMWVhLWFlNjktMjNkYjM0ZDk5ZjVk",
}
PARTNER_SPACE = {
    "key": "partner",
    "label": "Partner",
    "room_id": "Y2lzY29zcGFyazovL3VzL1JPT00vOGQ4NmE4ODAtNWJiNi0xMWViLWExNDQtMTFjZGE4Y2YyNjIw",
}

EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)

app = FastAPI()


class RemoveBody(BaseModel):
    token: str = Field(min_length=20, max_length=8192)
    emails: str = Field(min_length=1, max_length=2_000_000)


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _parse_emails(text: str) -> list[str]:
    seen: set[str] = set()
    emails: list[str] = []
    for match in EMAIL_RE.finditer(text):
        email = match.group(0).strip().lower()
        if email in seen:
            continue
        seen.add(email)
        emails.append(email)
        if len(emails) >= MAX_EMAILS:
            break
    return emails


def _space_for(email: str) -> dict[str, str]:
    if email.endswith("@cisco.com"):
        return INTERNAL_SPACE
    return PARTNER_SPACE


def _webex_error(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        text = (response.text or "").strip().replace("\n", " ")[:180]
        return text or f"HTTP {response.status_code}"
    message = payload.get("message") or payload.get("error") or payload.get("errors")
    if isinstance(message, list):
        message = "; ".join(str(item) for item in message[:3])
    if not message:
        message = f"HTTP {response.status_code}"
    return str(message)[:180]


def _get_me(token: str) -> tuple[dict | None, str | None]:
    try:
        response = requests.get(
            f"{WEBEX_API}/people/me",
            headers=_headers(token),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        return None, f"Could not reach Webex: {exc}"
    if response.status_code != 200:
        if response.status_code in (401, 403):
            return None, "Token was rejected. Paste a moderator token for both spaces."
        return None, _webex_error(response)
    data = response.json()
    return {
        "displayName": data.get("displayName") or "",
        "emails": data.get("emails") or [],
    }, None


def _room_title(token: str, room_id: str) -> str:
    try:
        response = requests.get(
            f"{WEBEX_API}/rooms/{room_id}",
            headers=_headers(token),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException:
        return ""
    if response.status_code != 200:
        return ""
    return str(response.json().get("title") or "")


@dataclass
class MembershipLookup:
    membership_id: str | None = None
    error: str | None = None
    not_found: str | None = None
    display_name: str = ""
    is_moderator: bool = False


def _next_link(response: requests.Response) -> str | None:
    link = response.headers.get("Link") or response.headers.get("link") or ""
    for part in link.split(","):
        if 'rel="next"' in part:
            start = part.find("<")
            end = part.find(">")
            if start != -1 and end > start:
                return part[start + 1 : end]
    return None


def _unknown_webex_person(response: requests.Response) -> bool:
    if response.status_code != 400:
        return False
    return "invalid parameter" in _webex_error(response).lower()


def _find_membership(token: str, room_id: str, email: str) -> MembershipLookup:
    try:
        response = requests.get(
            f"{WEBEX_API}/memberships",
            headers=_headers(token),
            params={"roomId": room_id, "personEmail": email},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        return MembershipLookup(error=f"Could not reach Webex: {exc}")
    if response.status_code == 429:
        return MembershipLookup(error="Webex rate limit. Wait a moment and retry this address.")
    if response.status_code in (401, 403):
        return MembershipLookup(error="Not allowed to read memberships. Need a moderator token.")
    if _unknown_webex_person(response):
        return MembershipLookup(
            not_found="No Webex account for this email. They are not in the space under this address."
        )
    if response.status_code != 200:
        return MembershipLookup(error=_webex_error(response))
    items = response.json().get("items") or []
    if not items:
        return MembershipLookup(not_found="Not in that space.")
    item = items[0]
    membership_id = item.get("id")
    if not membership_id:
        return MembershipLookup(error="Membership lookup returned no id.")
    return MembershipLookup(
        membership_id=str(membership_id),
        display_name=str(item.get("personDisplayName") or ""),
        is_moderator=bool(item.get("isModerator")),
    )


def _delete_membership(token: str, membership_id: str) -> str | None:
    try:
        response = requests.delete(
            f"{WEBEX_API}/memberships/{membership_id}",
            headers=_headers(token),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        return f"Could not reach Webex: {exc}"
    if response.status_code in (200, 204):
        return None
    if response.status_code == 429:
        return "Webex rate limit. Wait a moment and retry this address."
    if response.status_code in (401, 403):
        return "Not allowed to remove this person. Need a moderator token."
    return _webex_error(response)


def _event(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=True) + "\n"


def _name_event(
    email: str,
    display_name: str,
    *,
    in_space: bool,
    moderator: bool = False,
    detail: str = "",
) -> str:
    return _event(
        {
            "type": "name",
            "email": email,
            "displayName": display_name,
            "inSpace": in_space,
            "moderator": moderator,
            "detail": detail,
        }
    )


def _lookup_one_cisco(token: str, email: str) -> dict:
    lookup = _find_membership(token, INTERNAL_SPACE["room_id"], email)
    if lookup.error:
        return {
            "email": email,
            "displayName": "",
            "inSpace": False,
            "moderator": False,
            "detail": lookup.error,
            "status": "error",
            "auth": "not allowed" in lookup.error.lower() or "token" in lookup.error.lower(),
        }
    if not lookup.membership_id:
        return {
            "email": email,
            "displayName": "",
            "inSpace": False,
            "moderator": False,
            "detail": lookup.not_found or "Not in Internal space.",
            "status": "not_in_space",
            "auth": False,
        }
    return {
        "email": email,
        "displayName": lookup.display_name,
        "inSpace": True,
        "moderator": lookup.is_moderator,
        "detail": "",
        "status": "ok",
        "auth": False,
    }


def _lookup_cisco_via_roster(token: str, cisco: list[str]) -> Iterator[str | None]:
    """Yield NDJSON events while scanning Internal members. Yield None if roster listing fails."""
    wanted = set(cisco)
    found: set[str] = set()
    url: str | None = f"{WEBEX_API}/memberships"
    params: dict[str, str | int] | None = {
        "roomId": INTERNAL_SPACE["room_id"],
        "max": MEMBERSHIP_PAGE_SIZE,
    }
    scanned = 0
    retries = 0
    while url:
        try:
            response = requests.get(
                url,
                headers=_headers(token),
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException:
            yield None
            return
        if response.status_code == 429:
            retries += 1
            if retries > 8:
                yield None
                return
            time.sleep(min(2 * retries, 12))
            continue
        retries = 0
        if response.status_code in (401, 403):
            yield _event(
                {
                    "type": "error",
                    "message": "Not allowed to list Internal members. Need a moderator token.",
                }
            )
            return
        if response.status_code != 200:
            yield None
            return
        items = response.json().get("items") or []
        scanned += len(items)
        for item in items:
            email = str(item.get("personEmail") or "").strip().lower()
            if not email or email not in wanted or email in found:
                continue
            found.add(email)
            yield _name_event(
                email,
                str(item.get("personDisplayName") or ""),
                in_space=True,
                moderator=bool(item.get("isModerator")),
            )
        yield _event(
            {
                "type": "progress",
                "scanned": scanned,
                "matched": len(found),
                "total": len(cisco),
            }
        )
        url = _next_link(response)
        params = None
    for email in cisco:
        if email not in found:
            yield _name_event(
                email,
                "",
                in_space=False,
                detail="Not in Internal space.",
            )
    yield _event(
        {
            "type": "done",
            "matched": len(found),
            "missing": len(cisco) - len(found),
            "total": len(cisco),
            "method": "roster",
        }
    )


def _lookup_cisco_via_email(token: str, cisco: list[str]) -> Iterator[str]:
    matched = 0
    missing = 0
    errors = 0
    stop = False
    with ThreadPoolExecutor(max_workers=LOOKUP_WORKERS) as pool:
        futures = {pool.submit(_lookup_one_cisco, token, email): email for email in cisco}
        completed = 0
        for future in as_completed(futures):
            if stop:
                continue
            result = future.result()
            completed += 1
            if result["status"] == "error" and result["auth"]:
                stop = True
                yield _event({"type": "error", "message": result["detail"]})
                continue
            if result["status"] == "ok":
                matched += 1
            elif result["status"] == "not_in_space":
                missing += 1
            else:
                errors += 1
            yield _name_event(
                result["email"],
                result["displayName"],
                in_space=result["inSpace"],
                moderator=result["moderator"],
                detail=result["detail"],
            )
            if completed % 10 == 0 or completed == len(cisco):
                yield _event(
                    {
                        "type": "progress",
                        "scanned": completed,
                        "matched": matched,
                        "total": len(cisco),
                    }
                )
    yield _event(
        {
            "type": "done",
            "matched": matched,
            "missing": missing,
            "error": errors,
            "total": len(cisco),
            "method": "email",
        }
    )


def _lookup_events(token: str, emails_text: str) -> Iterator[str]:
    emails = _parse_emails(emails_text)
    cisco = [email for email in emails if email.endswith("@cisco.com")]
    if not cisco:
        yield _event({"type": "error", "message": "No @cisco.com addresses to look up."})
        return
    me, err = _get_me(token)
    if err:
        yield _event({"type": "error", "message": err})
        return
    yield _event(
        {
            "type": "start",
            "total": len(cisco),
            "me": (me or {}).get("displayName") or "",
        }
    )
    roster_failed = False
    for event in _lookup_cisco_via_roster(token, cisco):
        if event is None:
            roster_failed = True
            break
        yield event
        if '"type": "done"' in event or '"type": "error"' in event:
            return
    if roster_failed:
        yield _event(
            {
                "type": "progress",
                "scanned": 0,
                "matched": 0,
                "total": len(cisco),
                "detail": "Listing the space failed; looking up each Cisco address instead.",
            }
        )
        yield from _lookup_cisco_via_email(token, cisco)


def _remove_events(token: str, emails_text: str) -> Iterator[str]:
    emails = _parse_emails(emails_text)
    if not emails:
        yield _event({"type": "error", "message": "No email addresses found in the paste."})
        return

    me, err = _get_me(token)
    if err:
        yield _event({"type": "error", "message": err})
        return

    internal_title = _room_title(token, INTERNAL_SPACE["room_id"])
    partner_title = _room_title(token, PARTNER_SPACE["room_id"])
    yield _event(
        {
            "type": "start",
            "total": len(emails),
            "me": (me or {}).get("displayName") or "",
            "internal_title": internal_title,
            "partner_title": partner_title,
        }
    )

    counts = {"removed": 0, "not_found": 0, "error": 0}
    for email in emails:
        space = _space_for(email)
        lookup = _find_membership(token, space["room_id"], email)
        if lookup.error:
            counts["error"] += 1
            yield _event(
                {
                    "type": "row",
                    "email": email,
                    "space": space["label"],
                    "status": "error",
                    "detail": lookup.error,
                }
            )
            continue
        if not lookup.membership_id:
            counts["not_found"] += 1
            yield _event(
                {
                    "type": "row",
                    "email": email,
                    "space": space["label"],
                    "status": "not_found",
                    "detail": lookup.not_found or "Not in that space.",
                }
            )
            continue
        delete_err = _delete_membership(token, lookup.membership_id)
        if delete_err:
            counts["error"] += 1
            yield _event(
                {
                    "type": "row",
                    "email": email,
                    "space": space["label"],
                    "status": "error",
                    "detail": delete_err,
                }
            )
            continue
        counts["removed"] += 1
        yield _event(
            {
                "type": "row",
                "email": email,
                "space": space["label"],
                "status": "removed",
                "detail": "Removed.",
            }
        )

    yield _event({"type": "done", **counts, "total": len(emails)})


PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Webex Space Remover</title>
  <style>
    :root { --bg:#0f1419; --panel:#1a2332; --border:#2d3a4d; --text:#e7ecf3; --muted:#8b9cb3; --accent:#049fd9; --ok:#3dd68c; --err:#f87171; --warn:#fbbf24; }
    * { box-sizing: border-box; }
    body { margin:0; font-family:"Segoe UI",system-ui,sans-serif; background:var(--bg); color:var(--text); }
    .wrap { max-width:980px; margin:0 auto; padding:2rem 1.25rem 3rem; }
    .title-row { display:flex; justify-content:space-between; align-items:center; gap:.8rem; flex-wrap:wrap; margin-bottom:.25rem; }
    h1 { font-size:1.4rem; margin:0; }
    .pill { display:inline-block; margin-left:.4rem; padding:.12rem .45rem; border:1px solid var(--border); border-radius:999px; font-size:.75rem; font-weight:650; color:var(--muted); vertical-align:middle; }
    p { color:var(--muted); line-height:1.45; }
    .panel { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:1rem 1.1rem; margin-bottom:1rem; }
    label { display:block; font-size:.82rem; color:var(--muted); margin-bottom:.3rem; }
    textarea, input[type=text] { width:100%; background:#0f1419; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:.6rem; font-family:ui-monospace,monospace; }
    #token { min-height:72px; }
    #emails { min-height:160px; }
    #internal-filter { margin-top:.45rem; padding:.4rem .55rem; font-size:.82rem; }
    .row { display:flex; gap:.6rem; flex-wrap:wrap; align-items:center; margin-top:.8rem; }
    button { background:var(--accent); color:#041018; border:0; border-radius:8px; padding:.55rem .9rem; font-weight:650; cursor:pointer; }
    button.secondary { background:transparent; color:var(--text); border:1px solid var(--border); }
    button:disabled { opacity:.55; cursor:wait; }
    .hint { font-size:.82rem; color:var(--muted); }
    table { width:100%; border-collapse:collapse; font-size:.92rem; }
    th, td { text-align:left; padding:.4rem .35rem; border-bottom:1px solid var(--border); vertical-align:top; }
    th { color:var(--muted); font-weight:600; }
    .ok { color:var(--ok); }
    .err { color:var(--err); }
    .warn { color:var(--warn); }
    .muted { color:var(--muted); }
    .status { display:flex; align-items:center; gap:.6rem; padding:.75rem .9rem; border-radius:8px; background:#243044; font-weight:650; margin-bottom:.8rem; }
    .status.busy::before { content:""; width:.8rem; height:.8rem; border:2px solid var(--accent); border-right-color:transparent; border-radius:50%; animation:spin .7s linear infinite; flex:0 0 auto; }
    @keyframes spin { to { transform:rotate(360deg); } }
    .split { display:grid; grid-template-columns:1.25fr .75fr; gap:.7rem; margin-top:.85rem; }
    .bucket { background:#0f1419; border:1px solid var(--border); border-radius:8px; padding:.7rem .8rem; min-height:7rem; }
    .bucket h2 { font-size:.9rem; margin:0 0 .15rem; }
    .bucket-actions { display:flex; gap:.4rem; flex-wrap:wrap; margin-top:.45rem; }
    .bucket-actions button { padding:.3rem .55rem; font-size:.78rem; }
    .bucket ul { margin:.45rem 0 0; padding-left:1.1rem; max-height:180px; overflow:auto; }
    .bucket li { font-family:ui-monospace,monospace; font-size:.82rem; margin:.15rem 0; }
    ul.people { list-style:none; padding-left:0; max-height:320px; }
    .person { margin:0; padding:.28rem .2rem; border-bottom:1px solid var(--border); }
    .person label { display:flex; gap:.5rem; align-items:flex-start; margin:0; cursor:pointer; color:var(--text); font-size:.85rem; }
    .person input { margin-top:.2rem; flex:0 0 auto; }
    .person .meta { display:flex; flex-direction:column; min-width:0; }
    .person .name-row { display:flex; align-items:baseline; gap:.25rem; flex-wrap:wrap; }
    .person .name { font-family:"Segoe UI",system-ui,sans-serif; font-weight:650; }
    .person .addr { font-family:ui-monospace,monospace; font-size:.78rem; color:var(--muted); }
    .person .badge { display:inline-block; margin-left:.4rem; font-size:.7rem; font-weight:700; color:var(--warn); }
    .person.keep { background:#13261c; }
    .person.hidden { display:none; }
    .scope { display:flex; gap:.45rem; flex-wrap:wrap; margin-top:.9rem; }
    .scope-opt { display:flex; align-items:center; gap:.4rem; margin:0; padding:.4rem .65rem; border:1px solid var(--border); border-radius:8px; color:var(--text); font-size:.85rem; cursor:pointer; background:#0f1419; }
    .scope-opt:has(input:checked) { border-color:var(--accent); }
    .bucket.dim { opacity:.45; }
    @media (max-width: 700px) { .split { grid-template-columns:1fr; } }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="title-row">
      <h1>Webex space remover <span class="pill" id="appVersion">Version …</span></h1>
      <button id="update" class="secondary" type="button">Check for updates</button>
    </div>
    <p>Paste every email into the one box below. The tool sorts by domain: <strong style="color:var(--text)">@cisco.com</strong> leaves Internal, every other domain leaves Partner. Choose whether to remove everyone, Cisco only, or partners only. Look up Cisco names first, then uncheck anyone who should stay. The token is not saved.</p>
    <div class="panel">
      <label for="token">Webex token</label>
      <textarea id="token" autocomplete="off" spellcheck="false" placeholder="Paste a bearer token for a moderator of both spaces"></textarea>
      <label for="emails" style="margin-top:.85rem">Emails (one box for both spaces)</label>
      <textarea id="emails" spellcheck="false" placeholder="Paste all emails here, mixed together. One per line or separated by commas."></textarea>
      <div class="scope" role="radiogroup" aria-label="Who to remove">
        <label class="scope-opt"><input type="radio" name="scope" value="all" checked /> All (Cisco + partners)</label>
        <label class="scope-opt"><input type="radio" name="scope" value="cisco" /> Cisco only</label>
        <label class="scope-opt"><input type="radio" name="scope" value="partner" /> Partners only</label>
      </div>
      <div class="split">
        <div id="internal-bucket" class="bucket">
          <h2>Internal</h2>
          <span id="internal-count" class="hint">0 @cisco.com</span>
          <input id="internal-filter" type="text" placeholder="Filter Internal by name or email" />
          <div class="bucket-actions">
            <button id="lookup" class="secondary" type="button">Look up Cisco names</button>
            <button id="check-all" class="secondary" type="button">Check all</button>
            <button id="keep-all" class="secondary" type="button">Uncheck all (keep)</button>
          </div>
          <ul id="internal-list" class="people"></ul>
        </div>
        <div id="partner-bucket" class="bucket">
          <h2>Partner</h2>
          <span id="partner-count" class="hint">0 other domains</span>
          <ul id="partner-list"></ul>
        </div>
      </div>
      <div class="row">
        <button id="run" type="button">Remove from spaces</button>
        <span id="count" class="hint">0 emails</span>
      </div>
    </div>
    <div class="panel">
      <div id="status" class="status">Waiting for a token and emails.</div>
      <table>
        <thead><tr><th>Email</th><th>Space</th><th>Result</th></tr></thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
  </div>
  <script>
    const tokenEl = document.getElementById("token");
    const emailsEl = document.getElementById("emails");
    const runBtn = document.getElementById("run");
    const updateBtn = document.getElementById("update");
    const appVersionEl = document.getElementById("appVersion");
    const lookupBtn = document.getElementById("lookup");
    const checkAllBtn = document.getElementById("check-all");
    const keepAllBtn = document.getElementById("keep-all");
    const countEl = document.getElementById("count");
    const statusEl = document.getElementById("status");
    const rowsEl = document.getElementById("rows");
    const internalCountEl = document.getElementById("internal-count");
    const partnerCountEl = document.getElementById("partner-count");
    const internalListEl = document.getElementById("internal-list");
    const partnerListEl = document.getElementById("partner-list");
    const internalFilterEl = document.getElementById("internal-filter");
    const internalBucketEl = document.getElementById("internal-bucket");
    const partnerBucketEl = document.getElementById("partner-bucket");
    const emailRe = /[A-Z0-9._%+\\-]+@[A-Z0-9.\\-]+\\.[A-Z]{2,}/gi;
    const ciscoState = new Map();
    let busy = false;

    function uniqueEmails(text) {
      const seen = new Set();
      const out = [];
      const matches = text.match(emailRe) || [];
      matches.forEach((raw) => {
        const email = raw.toLowerCase();
        if (!seen.has(email)) {
          seen.add(email);
          out.push(email);
        }
      });
      return out;
    }
    function splitByDomain(emails) {
      const internal = [];
      const partner = [];
      emails.forEach((email) => {
        if (email.endsWith("@cisco.com")) internal.push(email);
        else partner.push(email);
      });
      return { internal, partner };
    }
    function currentSplit() {
      return splitByDomain(uniqueEmails(emailsEl.value));
    }
    function syncCiscoState(internalEmails) {
      const keep = new Set(internalEmails);
      for (const email of [...ciscoState.keys()]) {
        if (!keep.has(email)) ciscoState.delete(email);
      }
      internalEmails.forEach((email) => {
        if (!ciscoState.has(email)) {
          ciscoState.set(email, { checked: true, name: "", lookup: "", moderator: false, inSpace: null, detail: "", el: null });
        }
      });
    }
    function selectedCisco() {
      const split = currentSplit();
      return split.internal.filter((email) => ciscoState.get(email)?.checked !== false);
    }
    function selectedScope() {
      const el = document.querySelector('input[name="scope"]:checked');
      return el ? el.value : "all";
    }
    function emailsForRemoval() {
      const split = currentSplit();
      const scope = selectedScope();
      const cisco = selectedCisco();
      if (scope === "cisco") return { cisco, partner: [] };
      if (scope === "partner") return { cisco: [], partner: split.partner };
      return { cisco, partner: split.partner };
    }
    function applyScopeUi() {
      const scope = selectedScope();
      internalBucketEl.classList.toggle("dim", scope === "partner");
      partnerBucketEl.classList.toggle("dim", scope === "cisco");
      if (scope === "cisco") runBtn.textContent = "Remove Cisco only";
      else if (scope === "partner") runBtn.textContent = "Remove partners only";
      else runBtn.textContent = "Remove from spaces";
      updateActionHint();
    }
    function updateActionHint() {
      const split = currentSplit();
      const scope = selectedScope();
      const selected = selectedCisco().length;
      const kept = split.internal.length - selected;
      const parts = [];
      if (scope !== "partner") {
        parts.push(selected + " of " + split.internal.length + " Cisco selected");
        if (kept) parts.push(kept + " kept");
      } else {
        parts.push(split.internal.length + " Cisco skipped");
      }
      if (scope !== "cisco") parts.push(split.partner.length + " partner");
      else parts.push(split.partner.length + " partner skipped");
      countEl.textContent = parts.join(" · ");
    }
    function nameText(st) {
      if (st.name) return st.name;
      if (st.lookup === "not_in_space") return "Not in Internal space";
      if (st.lookup === "error") return st.detail || "Lookup failed";
      return "";
    }
    function paintPerson(li, email, st) {
      li.className = "person" + (st.checked ? "" : " keep");
      const nameEl = li.querySelector(".name");
      const addrEl = li.querySelector(".addr");
      const badgeEl = li.querySelector(".badge");
      const cb = li.querySelector("input");
      const text = nameText(st);
      nameEl.textContent = text;
      nameEl.className = "name";
      if (st.lookup === "not_in_space") nameEl.classList.add("warn");
      if (st.lookup === "error") nameEl.classList.add("err");
      addrEl.textContent = email;
      badgeEl.textContent = st.moderator ? "moderator" : "";
      cb.checked = st.checked;
    }
    function applyFilter() {
      const filter = (internalFilterEl.value || "").trim().toLowerCase();
      [...internalListEl.children].forEach((li) => {
        const email = li.dataset.email || "";
        const st = ciscoState.get(email) || {};
        const hay = ((st.name || "") + " " + email).toLowerCase();
        li.classList.toggle("hidden", Boolean(filter) && !hay.includes(filter));
      });
    }
    function fillInternalList(emails) {
      syncCiscoState(emails);
      internalListEl.replaceChildren();
      emails.forEach((email) => {
        const st = ciscoState.get(email);
        const li = document.createElement("li");
        li.dataset.email = email;
        const label = document.createElement("label");
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.addEventListener("change", () => {
          st.checked = cb.checked;
          li.classList.toggle("keep", !cb.checked);
          updateActionHint();
        });
        const meta = document.createElement("span");
        meta.className = "meta";
        const nameEl = document.createElement("span");
        nameEl.className = "name";
        const badgeEl = document.createElement("span");
        badgeEl.className = "badge";
        const addrEl = document.createElement("span");
        addrEl.className = "addr";
        const nameRow = document.createElement("span");
        nameRow.className = "name-row";
        nameRow.appendChild(nameEl);
        nameRow.appendChild(badgeEl);
        meta.appendChild(nameRow);
        meta.appendChild(addrEl);
        label.appendChild(cb);
        label.appendChild(meta);
        li.appendChild(label);
        paintPerson(li, email, st);
        st.el = li;
        internalListEl.appendChild(li);
      });
      applyFilter();
    }
    function fillPartnerList(el, emails) {
      el.replaceChildren();
      emails.forEach((email) => {
        const li = document.createElement("li");
        li.textContent = email;
        el.appendChild(li);
      });
    }
    function applyName(event) {
      const email = event.email;
      const st = ciscoState.get(email);
      if (!st) return;
      st.name = event.displayName || "";
      st.moderator = Boolean(event.moderator);
      st.inSpace = Boolean(event.inSpace);
      st.detail = event.detail || "";
      if (event.moderator) st.checked = false;
      if (event.inSpace) st.lookup = "ok";
      else if ((event.detail || "").toLowerCase().includes("not allowed") || (event.detail || "").toLowerCase().includes("rate limit")) st.lookup = "error";
      else st.lookup = "not_in_space";
      if (st.el) paintPerson(st.el, email, st);
    }
    function setCount() {
      const split = currentSplit();
      internalCountEl.textContent = split.internal.length === 1
        ? "1 @cisco.com · checked names will be removed"
        : split.internal.length + " @cisco.com · checked names will be removed";
      partnerCountEl.textContent = split.partner.length === 1
        ? "1 other domain"
        : split.partner.length + " other domains";
      fillInternalList(split.internal);
      fillPartnerList(partnerListEl, split.partner);
      updateActionHint();
    }
    function setBusy(isBusy) {
      busy = isBusy;
      runBtn.disabled = isBusy;
      lookupBtn.disabled = isBusy;
      updateBtn.disabled = isBusy;
    }
    async function loadVersion() {
      try {
        const data = await fetch("/api/version").then((r) => r.json());
        if (data.version) appVersionEl.textContent = "Version " + data.version;
      } catch (err) {}
    }
    async function checkUpdates() {
      setStatus("Checking GitHub for a newer version.", true);
      updateBtn.disabled = true;
      try {
        const response = await fetch("/api/update/check", { method: "POST" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
          const detail = data.detail;
          throw new Error(typeof detail === "string" ? detail : "Update check failed (" + response.status + ").");
        }
        setStatus(data.message || "", Boolean(data.updating));
        if (!data.updating) {
          updateBtn.disabled = busy;
          return;
        }
        let tries = 0;
        const tick = setInterval(async () => {
          tries += 1;
          try {
            const ver = await fetch("/api/version").then((r) => r.json());
            if (data.version && ver.version === data.version) {
              clearInterval(tick);
              location.reload();
              return;
            }
          } catch (err) {}
          if (tries > 24) {
            clearInterval(tick);
            location.reload();
          }
        }, 1500);
      } catch (err) {
        setStatus(String(err.message || err), false);
        updateBtn.disabled = false;
      }
    }
    function setStatus(text, isBusy) {
      statusEl.textContent = text;
      statusEl.className = isBusy ? "status busy" : "status";
    }
    function addRow(email, space, status, detail) {
      const tr = document.createElement("tr");
      const tdEmail = document.createElement("td");
      const tdSpace = document.createElement("td");
      const tdResult = document.createElement("td");
      tdEmail.textContent = email;
      tdSpace.textContent = space;
      tdResult.textContent = detail;
      if (status === "removed") tdResult.className = "ok";
      else if (status === "not_found") tdResult.className = "warn";
      else tdResult.className = "err";
      tr.appendChild(tdEmail);
      tr.appendChild(tdSpace);
      tr.appendChild(tdResult);
      rowsEl.appendChild(tr);
    }
    async function readNdjson(response, onEvent) {
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });
        const lines = buffer.split("\\n");
        buffer = lines.pop();
        lines.forEach((line) => {
          if (!line.trim()) return;
          let event;
          try { event = JSON.parse(line); } catch (e) { return; }
          onEvent(event);
        });
      }
    }
    async function lookupNames() {
      const token = tokenEl.value.trim();
      const split = currentSplit();
      if (!token) { setStatus("Paste the Webex token first to look up names.", false); return; }
      if (!split.internal.length) { setStatus("No @cisco.com addresses to look up.", false); return; }
      setBusy(true);
      setStatus("Looking up " + split.internal.length + " Cisco names from the Internal space.", true);
      try {
        const response = await fetch("/api/lookup-names", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token, emails: split.internal.join("\\n") })
        });
        if (!response.ok) {
          setStatus("Lookup failed (" + response.status + ").", false);
          return;
        }
        let matched = 0;
        let missing = 0;
        await readNdjson(response, (event) => {
          if (event.type === "error") {
            setStatus(event.message, false);
          } else if (event.type === "start") {
            const who = event.me ? " as " + event.me : "";
            setStatus("Looking up " + event.total + " Cisco names" + who + ".", true);
          } else if (event.type === "progress") {
            setStatus("Matched " + event.matched + " of " + event.total + " Cisco addresses in Internal" + (event.scanned ? " after " + event.scanned + " members" : "") + ".", true);
          } else if (event.type === "name") {
            applyName(event);
            updateActionHint();
          } else if (event.type === "done") {
            matched = event.matched || 0;
            missing = event.missing || 0;
            setStatus(
              "Cisco names loaded. " + matched + " in Internal, " + missing +
              " not in that space. Uncheck anyone who should stay. Moderators were left unchecked.",
              false
            );
          }
        });
      } catch (err) {
        setStatus(String(err), false);
      } finally {
        setBusy(false);
        applyFilter();
      }
    }
    async function removePeople() {
      const token = tokenEl.value.trim();
      const split = currentSplit();
      const scope = selectedScope();
      const chosen = emailsForRemoval();
      const cisco = chosen.cisco;
      const partner = chosen.partner;
      const emails = cisco.concat(partner);
      if (!token) { setStatus("Paste the Webex token first.", false); return; }
      if (!emails.length) {
        if (scope === "cisco") setStatus("Check at least one Cisco address to remove.", false);
        else if (scope === "partner") setStatus("No partner addresses in the paste.", false);
        else setStatus("Paste at least one email, or check a Cisco address to remove.", false);
        return;
      }
      const kept = split.internal.length - cisco.length;
      let confirmMsg;
      if (scope === "cisco") {
        confirmMsg = "Remove " + cisco.length + " from Internal" +
          (kept ? " (keeping " + kept + ")" : "") +
          "? Partner addresses will not be touched.";
      } else if (scope === "partner") {
        confirmMsg = "Remove " + partner.length + " from Partner? Cisco addresses will not be touched.";
      } else {
        confirmMsg = "Remove " + cisco.length + " from Internal" +
          (kept ? " (keeping " + kept + ")" : "") +
          " and " + partner.length + " from Partner?";
      }
      if (!window.confirm(confirmMsg)) return;
      setBusy(true);
      rowsEl.replaceChildren();
      setStatus("Removing people from the spaces.", true);
      try {
        const response = await fetch("/api/remove", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token, emails: emails.join("\\n") })
        });
        if (!response.ok) {
          setStatus("Request failed (" + response.status + ").", false);
          return;
        }
        await readNdjson(response, (event) => {
          if (event.type === "error") {
            setStatus(event.message, false);
          } else if (event.type === "start") {
            const who = event.me ? " as " + event.me : "";
            setStatus("Removing " + event.total + " people" + who + ".", true);
          } else if (event.type === "row") {
            addRow(event.email, event.space, event.status, event.detail);
          } else if (event.type === "done") {
            setStatus(
              "Done. Removed " + event.removed +
              ", not in space " + event.not_found +
              ", errors " + event.error + ".",
              false
            );
          }
        });
      } catch (err) {
        setStatus(String(err), false);
      } finally {
        setBusy(false);
      }
    }
    function setAllCisco(checked) {
      currentSplit().internal.forEach((email) => {
        const st = ciscoState.get(email);
        if (st) st.checked = checked;
      });
      fillInternalList(currentSplit().internal);
      updateActionHint();
    }
    emailsEl.addEventListener("input", setCount);
    internalFilterEl.addEventListener("input", applyFilter);
    lookupBtn.addEventListener("click", lookupNames);
    checkAllBtn.addEventListener("click", () => setAllCisco(true));
    keepAllBtn.addEventListener("click", () => setAllCisco(false));
    document.querySelectorAll('input[name="scope"]').forEach((el) => {
      el.addEventListener("change", applyScopeUi);
    });
    runBtn.addEventListener("click", removePeople);
    updateBtn.addEventListener("click", checkUpdates);
    setCount();
    applyScopeUi();
    loadVersion();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(HTML, headers=PAGE_HEADERS)


@app.post("/api/remove")
def remove(body: RemoveBody) -> StreamingResponse:
    return StreamingResponse(
        _remove_events(body.token.strip(), body.emails),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/lookup-names")
def lookup_names(body: RemoveBody) -> StreamingResponse:
    return StreamingResponse(
        _lookup_events(body.token.strip(), body.emails),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _read_app_version() -> str:
    try:
        text = (APP_DIR / "VERSION").read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return "0.0"
    return (text[0].strip() if text else "") or "0.0"


@app.get("/api/version")
def api_version() -> dict[str, str]:
    return {"version": _read_app_version()}


_update_check_lock = threading.Lock()


def _apply_github_update() -> None:
    time.sleep(0.8)
    try:
        env = dict(os.environ)
        env.pop("WEBEX_REMOVER_SKIP_UPDATE", None)
        subprocess.run(
            [sys.executable, str(APP_DIR / "update_from_github.py")],
            cwd=str(APP_DIR),
            env=env,
            timeout=180,
            check=False,
        )
        time.sleep(0.4)
        os.execv(sys.executable, [sys.executable, str(APP_DIR / "app.py")])
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if _update_check_lock.locked():
            _update_check_lock.release()


@app.post("/api/update/check")
def api_update_check() -> dict[str, object]:
    if not _update_check_lock.acquire(blocking=False):
        return {
            "ok": True,
            "updating": True,
            "version": _read_app_version(),
            "message": "An update check is already running.",
        }
    try:
        from update_from_github import fetch_public_version, is_newer, load_config, working_tree_dirty

        config = load_config()
        repo = str(config.get("repo") or "").strip()
        branch = str(config.get("branch") or "main").strip() or "main"
        if not repo:
            _update_check_lock.release()
            raise HTTPException(400, "GitHub updates are not configured.")
        remote_version = fetch_public_version(repo, branch)
        current = _read_app_version()
        if not remote_version:
            _update_check_lock.release()
            return {
                "ok": True,
                "updating": False,
                "reachable": False,
                "version": current,
                "message": (
                    f"GitHub was unreachable, so this copy was not checked. "
                    f"You are still on Version {current}."
                ),
            }
        if not is_newer(remote_version, current):
            _update_check_lock.release()
            return {
                "ok": True,
                "updating": False,
                "version": current,
                "message": f"Version {current} is already current.",
            }
        if working_tree_dirty():
            _update_check_lock.release()
            return {
                "ok": True,
                "updating": False,
                "localWork": True,
                "version": current,
                "message": (
                    f"This copy has local work, so it stays on Version {current}. "
                    f"GitHub {remote_version} was not installed."
                ),
            }
        threading.Thread(target=_apply_github_update, daemon=True).start()
        return {
            "ok": True,
            "updating": True,
            "version": remote_version,
            "message": (
                f"Updating to Version {remote_version}. The page will reload. "
                "Paste the token and emails again after it comes back."
            ),
        }
    except HTTPException:
        raise
    except Exception as exc:
        if _update_check_lock.locked():
            _update_check_lock.release()
        raise HTTPException(500, f"Could not check for updates: {exc}") from exc


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT)
