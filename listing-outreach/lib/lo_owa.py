#!/usr/bin/env python3
"""Follow-up nudges as REAL replies, built on the Exchange server through Outlook on the web.

Why this exists: Mail.app can open a reply by script, but the moment you set its text the
quoted original is gone (tested 2026-09-28 and 2026-10-05), so Apple Mail nudges went out
looking like fresh one-liners. Outlook's own `createreply` makes a server-side draft with the
original quoted underneath; we add the nudge text and the user's Mail signature on top. The
draft then syncs into Mail's Drafts (a few minutes) for review. Nothing is ever sent.

How it runs: AppleScript `execute javascript` in the user's signed-in Outlook web tab in
Google Chrome (Chrome > View > Developer > Allow JavaScript from Apple Events must be on). The
page already holds an Outlook REST bearer token; it never leaves the page. If there is no
Outlook tab, one is opened in the background and given time to sign itself in.

macOS + Chrome + an Exchange / Microsoft 365 mailbox only. Anything else returns an error
and the caller reports it; there is deliberately no fallback to the quote-less Mail reply.
"""
import json
import os
import plistlib
import quopri
import re
import subprocess
import time

OWA_URL = "https://outlook.office.com/mail/"
HOSTS = ("https://outlook.office.com/", "https://outlook.cloud.microsoft/",
         "https://outlook.office365.com/", "https://outlook.live.com/")

_TAB = r'''
on run argv
  set theMode to item 1 of argv
  set theJS to item 2 of argv
  set hosts to {%s}
  tell application "Google Chrome"
    if (count of windows) is 0 then
      if theMode is "open" then
        make new window
        set URL of active tab of window 1 to "%s"
        return "OPENED"
      end if
      return "NO_CHROME_WINDOW"
    end if
    repeat with w in windows
      repeat with t in tabs of w
        set u to (URL of t) as text
        repeat with h in hosts
          if u starts with (h as text) and u does not contain "login" then
            if theMode is "js" then
              -- a Memory-Saver-discarded tab never answers: give it 8s, reload to wake it, retry
              try
                with timeout of 8 seconds
                  return execute t javascript theJS
                end timeout
              end try
              reload t
              repeat 60 times
                delay 0.5
                if not (loading of t) then exit repeat
              end repeat
              delay 3
              with timeout of 30 seconds
                return execute t javascript theJS
              end timeout
            end if
            return "OK " & u
          end if
        end repeat
      end repeat
    end repeat
    if theMode is "open" then
      tell window 1 to make new tab at end of tabs with properties {URL:"%s"}
      return "OPENED"
    end if
  end tell
  return "NO_OWA_TAB"
end run
''' % (", ".join(f'"{h}"' for h in HOSTS), OWA_URL, OWA_URL)

# Starts one reply job in the page and parks the outcome on window.__loNudge[key].
_JOB = r"""
(function(){
 const A = __ARGS__;
 const J = (window.__loNudge = window.__loNudge || {});
 J[A.key] = {state: 'running'};
 const tok = (() => { for (const st of [sessionStorage, localStorage]) for (let i = 0; i < st.length; i++) {
   const k = st.key(i); if (!/accesstoken/i.test(k) || !/outlook\.office\.com/i.test(k)) continue;
   try { const v = JSON.parse(st.getItem(k)); if (v && v.secret && (!v.expiresOn || +v.expiresOn * 1000 > Date.now())) return v.secret; } catch (e) {} } })();
 if (!tok) { J[A.key] = {state: 'error', error: 'SIGNED_OUT'}; return 'signed out'; }
 const api = async (path, opt) => {
   opt = opt || {};
   const r = await fetch('https://outlook.office.com/api/v2.0/me' + path, Object.assign({}, opt, {headers: {
     Authorization: 'Bearer ' + tok, 'Content-Type': 'application/json',
     Prefer: 'outlook.timezone="Eastern Standard Time"'}}));
   const t = await r.text();
   if (r.status === 401) throw new Error('SIGNED_OUT');
   if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + path.split('?')[0] + ' ' + t.slice(0, 120));
   return t ? JSON.parse(t) : null;
 };
 (async () => {
  try {
   const f = encodeURIComponent("InternetMessageId eq '" + A.mid.replace(/'/g, "''") + "'");
   let hit = (await api('/mailfolders/SentItems/messages?$filter=' + f + '&$select=Id')).value;
   if (!hit.length) hit = (await api('/messages?$filter=' + f + '&$select=Id')).value;
   if (!hit.length) { J[A.key] = {state: 'error', error: 'original not found in Sent Items'}; return; }
   const draft = await api('/messages/' + hit[0].Id + '/createreply', {method: 'POST', body: '{}'});
   let html = draft.Body.Content || '';
   html = /<body[^>]*>/i.test(html) ? html.replace(/(<body[^>]*>)/i, '$1' + A.html) : A.html + html;
   await api('/messages/' + draft.Id, {method: 'PATCH', body: JSON.stringify({
     ToRecipients: [{EmailAddress: {Address: A.to}}], Body: {ContentType: 'HTML', Content: html}})});
   J[A.key] = {state: 'done', id: draft.Id};
  } catch (e) { J[A.key] = {state: 'error', error: String(e.message || e)}; }
 })();
 return 'started';
})()
"""


class OwaError(Exception):
    pass


def _osa(mode, js=""):
    r = subprocess.run(["osascript", "-", mode, js], input=_TAB, capture_output=True,
                       text=True, timeout=120)
    if r.returncode:
        err = r.stderr.strip()
        if "JavaScript through AppleScript is turned off" in err or "Allow JavaScript" in err:
            raise OwaError("turn on Chrome > View > Developer > Allow JavaScript from Apple Events")
        raise OwaError(err or "osascript failed")
    return r.stdout.strip()


def ensure_tab(wait=45):
    """Make sure a signed-in Outlook web tab exists; open one in the background if not."""
    where = _osa("find")
    if where.startswith("OK"):
        return
    if where in ("NO_OWA_TAB", "NO_CHROME_WINDOW"):
        _osa("open")
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(3)
            if _osa("find").startswith("OK") and _osa("js", "document.readyState") == "complete":
                time.sleep(6)          # let MSAL mint its token
                return
    raise OwaError("Outlook on the web isn't open and signed in — open "
                   "outlook.office.com in Chrome and sign in")


# ------------------------------------------------------------------------- signature
SIG_DIR = os.path.expanduser("~/Library/Mail/V10/MailData/Signatures")


def mail_signature_html(name=None, account_email=None):
    """The user's Apple Mail signature as HTML (the <body> contents), or "".

    `name` (config mail.signature) wins; else the signature attached to the account whose URL
    mentions `account_email`, preferring the last one listed; else nothing."""
    try:
        with open(os.path.join(SIG_DIR, "AllSignatures.plist"), "rb") as f:
            allsig = plistlib.load(f)
        sid = None
        if name:
            sid = next((s["SignatureUniqueId"] for s in allsig
                        if (s.get("SignatureName") or "").strip().lower() == name.strip().lower()), None)
        if not sid:
            with open(os.path.join(SIG_DIR, "AccountsMap.plist"), "rb") as f:
                amap = plistlib.load(f)
            for v in amap.values():
                ids = v.get("Signatures") or []
                url = (v.get("AccountURL") or "").lower()
                if ids and (not account_email or account_email.lower().replace("@", "%40") in url
                            or url.startswith("ews://")):
                    sid = ids[-1]
                    break
        if not sid:
            return ""
        raw = open(os.path.join(SIG_DIR, sid + ".mailsignature"), "rb").read()
        body = raw.split(b"\n\n", 1)[1] if b"\n\n" in raw else raw
        html = quopri.decodestring(body).decode("utf-8", "replace")
        m = re.search(r"<body[^>]*>(.*)</body>", html, re.S | re.I)
        return m.group(1) if m else html
    except Exception:
        return ""


def _text_html(text):
    import html as H
    st = 'font-family:"Avenir Next",Avenir,Helvetica,sans-serif;font-size:15px;'
    paras = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    gap = f"<div style='{st}'><br></div>"
    return gap.join(f"<div style='{st}'>{H.escape(p).replace(chr(10), '<br>')}</div>" for p in paras)


# ------------------------------------------------------------------------------ API
def create_followup(mid, to, text, signature_html="", timeout=60):
    """Server-side reply to the sent message `mid`, addressed to `to`, `text` on top of the
    quoted original. Returns the draft id. Raises OwaError."""
    mid = (mid or "").strip()
    if not mid:
        raise OwaError("original not found in Sent")
    if not mid.startswith("<"):
        mid = f"<{mid}>"
    ensure_tab()
    key = re.sub(r"\W", "", to)[-40:] + str(int(time.time() * 1000))
    args = {"key": key, "mid": mid, "to": to,
            "html": _text_html(text) + (signature_html or "")}
    started = _osa("js", _JOB.replace("__ARGS__", json.dumps(args)))
    if started == "signed out":
        raise OwaError("Outlook on the web is signed out — sign in at outlook.office.com in Chrome")
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.5)
        st = json.loads(_osa("js", f"JSON.stringify((window.__loNudge||{{}})[{json.dumps(key)}]||{{}})") or "{}")
        if st.get("state") == "done":
            return st["id"]
        if st.get("state") == "error":
            e = st.get("error", "")
            raise OwaError("Outlook on the web is signed out — sign in at outlook.office.com in Chrome"
                           if e == "SIGNED_OUT" else e)
    raise OwaError("timed out waiting for Outlook on the web")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "--probe":
        ensure_tab()
        print("Outlook on the web reachable;", "signature found" if mail_signature_html() else "no signature")
