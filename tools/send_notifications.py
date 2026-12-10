"""Send the Éanna Media Calendar's waiting notifications to phones.

GitHub runs this every few minutes (.github/workflows/notify.yml). The site saves
each thing worth a notification (a new idea, a chat message...) as a waiting
item. This script sends each one to everyone who switched that kind on, then
deletes it, and drops any phone that has turned notifications off.

Needs the FIREBASE_SERVICE_ACCOUNT secret: the JSON key from Firebase
(Project settings > Service accounts > Generate new private key).
"""
import json
import os
import sys

import firebase_admin
from firebase_admin import credentials, firestore, messaging

key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
if not key:
    sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is missing. Add it in the repo's Settings > Secrets and variables > Actions.")

firebase_admin.initialize_app(credentials.Certificate(json.loads(key)))
db = firestore.client()


def site_url():
    """The calendar's address, worked out from the repo name (or SITE_URL if set)."""
    url = os.environ.get("SITE_URL", "").strip()
    if url:
        return url if url.endswith("/") else url + "/"
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    if not owner:
        return ""
    if repo.lower() == f"{owner.lower()}.github.io":
        return f"https://{owner.lower()}.github.io/"
    return f"https://{owner.lower()}.github.io/{repo}/"


URL = site_url()
settings_ref = db.collection("config").document("settings")
notify = (settings_ref.get().to_dict() or {}).get("notify") or {}

def tokens_of(cfg):
    return [t["t"] if isinstance(t, dict) else t for t in (cfg.get("webTokens") or []) if t]


def push(toks, title, body, link):
    """Send one notification to a list of phones; returns (sent, dead tokens)."""
    msg = messaging.MulticastMessage(
        tokens=toks,
        webpush=messaging.WebpushConfig(
            notification=messaging.WebpushNotification(title=title, body=body[:300], icon=(URL + "icon-192.png") if URL else None),
            fcm_options=messaging.WebpushFCMOptions(link=link) if link else None,
        ),
    )
    res = messaging.send_each_for_multicast(msg)
    dead = [tok for tok, r in zip(toks, res.responses)
            if not r.success and isinstance(r.exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError))]
    return res.success_count, dead


def weekly_tasks():
    """This week's tasks (items kind "wtask"): Monday from 8am Irish time each person gets their list,
    Friday from 9am a reminder of what's still open. Sent once per person (logged in the pushlog collection)."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Dublin"))
    slot = "mon" if (now.weekday() == 0 and 8 <= now.hour < 12) else "fri" if (now.weekday() == 4 and 9 <= now.hour < 13) else ""
    if os.environ.get("WEEK_TEST"):
        slot = os.environ["WEEK_TEST"]
    if not slot:
        return
    week = (now.date() - timedelta(days=now.weekday())).isoformat()
    tasks = [d.to_dict() or {} for d in db.collection("items").where("week", "==", week).stream()]
    tasks = [t for t in tasks if t.get("kind") == "wtask" and t.get("text")]
    people = {p.get("id"): p.get("name", "") for p in ((settings_ref.get().to_dict() or {}).get("people") or [])}
    n = 0
    for pid in sorted({t.get("person") for t in tasks}):
        mine = sorted([t for t in tasks if t.get("person") == pid], key=lambda t: t.get("order", 0))
        left = [t for t in mine if not t.get("done")]
        if slot == "fri" and not left:
            continue
        log = db.collection("pushlog").document(f"week-{week}-{slot}-{pid}")
        if log.get().exists:
            continue
        cfg = notify.get(pid) or {}
        if (cfg.get("on") or {}).get("week") is False:
            continue
        toks = tokens_of(cfg)
        if not toks:
            continue
        lines = "\n".join("• " + t["text"] for t in (mine if slot == "mon" else left))
        first = (people.get(pid) or "").split(" ")[0]
        title = f"This week you're on{', ' + first if first else ''}" if slot == "mon" else f"Friday check-in: {len(left)} of {len(mine)} still to do"
        sent, dead = push(toks, title, lines, (URL + "?tab=week") if URL else "")
        n += sent
        if dead:
            keep = [t for t in (cfg.get("webTokens") or []) if (t["t"] if isinstance(t, dict) else t) not in dead]
            settings_ref.update({db.field_path("notify", pid, "webTokens"): keep})
        log.set({"at": firestore.SERVER_TIMESTAMP, "sent": sent})
    print(f"Weekly tasks ({slot}): sent {n} notification(s).")


try:
    weekly_tasks()
except Exception as e:  # never block the normal notifications
    print("Weekly tasks skipped:", e)

waiting = sorted(db.collection("items").where("kind", "==", "evt").stream(),
                 key=lambda d: (d.to_dict() or {}).get("at", 0))
if not waiting:
    print("Nothing to send.")
    sys.exit(0)


gone = {}  # person id -> tokens that no longer work
sent = 0
for snap in waiting:
    ev = snap.to_dict() or {}
    kind, actor, only, own = ev.get("ev"), ev.get("actor"), ev.get("only"), ev.get("self")
    for pid, cfg in notify.items():
        if not isinstance(cfg, dict):
            continue
        if only and pid != only:
            continue
        if not own and (pid == actor or not (cfg.get("on") or {}).get(kind)):
            continue
        toks = tokens_of(cfg)
        if not toks:
            continue
        msg = messaging.MulticastMessage(
            tokens=toks,
            webpush=messaging.WebpushConfig(
                notification=messaging.WebpushNotification(
                    title=ev.get("title") or "Éanna Media Calendar",
                    body=(ev.get("message") or "")[:300],
                    icon=(URL + "icon-192.png") if URL else None,
                ),
                fcm_options=messaging.WebpushFCMOptions(link=URL) if URL else None,
            ),
        )
        res = messaging.send_each_for_multicast(msg)
        sent += res.success_count
        for tok, r in zip(toks, res.responses):
            if not r.success and isinstance(r.exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                gone.setdefault(pid, set()).add(tok)
            elif not r.success:
                print(f"Couldn't send to one of {pid}'s devices: {r.exception}")
    snap.reference.delete()

# Forget phones that have switched notifications off or been reset
for pid, dead in gone.items():
    cur = (notify.get(pid) or {}).get("webTokens") or []
    keep = [t for t in cur if (t["t"] if isinstance(t, dict) else t) not in dead]
    settings_ref.update({db.field_path("notify", pid, "webTokens"): keep})

print(f"Sent {sent} notification(s) for {len(waiting)} update(s).")
