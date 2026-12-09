"""Copy final files from the calendar to Google Drive (runs on GitHub Actions every 10 minutes).

A calendar post's final files live in its libFiles list (uploaded from the post editor or the Library).
Once the post's stage is Scheduled or Posted, every file added through the upload box ("at" set) that
isn't on Drive yet is copied into the Finished Videos folder for the post's category, named after the
post title, and marked with drive=<file id>. It doesn't matter who scheduled it.

Needs the FIREBASE_SERVICE_ACCOUNT secret (same as notifications). That service account must:
  1) have the Google Drive API switched on in Google Cloud project eanna-media-calendar, and
  2) be added (Content manager / Editor) to the Finished Videos folder in Drive.
The run log prints the account's email if Drive refuses it.
"""
import json, os, re, sys, tempfile, time
import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

ROOT = "153bXDFmiRWVYm8SjtM4BSik4Vbat3lth"  # Finished Videos
FOLDERS = {  # calendar category name (lower case) -> Drive folder id (renaming folders on Drive is fine)
    "highlights": "1aC32_NoCzpsF1jS-0jugunq79ccnqTnA", "content video": "11HGYppZoHkYsLsbddonC4pCAkU4wKLOg",
    "game day trend": "1h0MDSAIz1CmyBWmgDTPlzFVh2p1p5Rnr", "games together": "1pphykkOBzkIyt4B0T7JmEoI3v4gdhVZM",
    "interview": "1Xp2UImtwGI6d4Y2OdYNghiUi0w_IQAjK", "carousel": "10SDHh_emZN4e7a4UPt9_Xvoc_ee2so8a",
    "graphic": "1Fg8D77C_afz_D8ShqwHKp59Rl1GXgiyO"}
SEND_STAGES = {"scheduled", "posted"}

key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
if not key:
    sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is missing.")
info = json.loads(key)
firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()
drive = build("drive", "v3", credentials=service_account.Credentials.from_service_account_info(
    info, scopes=["https://www.googleapis.com/auth/drive"]), cache_discovery=False)

try:
    drive.files().get(fileId=ROOT, fields="id,name", supportsAllDrives=True).execute()
    print("Drive access OK")
except HttpError as e:
    sys.exit(f"Drive can't open Finished Videos yet ({e.status_code}). Share that folder with {info.get('client_email')} "
             "as Content manager, and switch on the Google Drive API for project eanna-media-calendar.")

settings = (db.collection("config").document("settings").get().to_dict() or {})
stage_ok = {s["id"] for s in settings.get("statuses", []) if str(s.get("name", "")).strip().lower() in SEND_STAGES}
cat_name = {c["id"]: str(c.get("name", "")).strip().lower() for c in settings.get("categories", [])}

def folder_for(cat):
    n = cat_name.get(cat, "")
    return FOLDERS.get(n) or FOLDERS.get(n.rstrip("s")) or ROOT

def clean(s):
    return re.sub(r'[\\/:*?"<>|]+', "-", s.replace("’", "'")).strip() or "Untitled"

def existing(folder, name):
    q = "'%s' in parents and name = '%s' and trashed = false" % (folder, name.replace("'", "\\'"))
    r = drive.files().list(q=q, fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
    return (r.get("files") or [{}])[0].get("id")

sent = 0
for snap in db.collection("items").stream():
    it = snap.to_dict() or {}
    if it.get("kind") or not it.get("date") or it.get("status") not in stage_ok:
        continue
    files = it.get("libFiles") or []
    todo = [i for i, f in enumerate(files) if f.get("at") and not f.get("drive") and f.get("url")]
    if not todo:
        continue
    folder, title = folder_for(it.get("category")), clean(it.get("title") or "Untitled")
    for i in todo:
        f = files[i]
        ext = os.path.splitext(f.get("name") or f["url"])[1].lower() or ".mp4"
        name = title + (" %02d" % (i + 1) if len(files) > 1 else "") + ext
        try:
            fid = existing(folder, name)
            if not fid:
                with tempfile.NamedTemporaryFile(suffix=ext) as tmp:
                    with requests.get(f["url"], stream=True, timeout=120) as r:
                        r.raise_for_status()
                        for chunk in r.iter_content(8 << 20):
                            tmp.write(chunk)
                    tmp.flush()
                    media = MediaFileUpload(tmp.name, resumable=True, chunksize=32 << 20)
                    fid = drive.files().create(body={"name": name, "parents": [folder]}, media_body=media,
                                               fields="id", supportsAllDrives=True).execute()["id"]
        except HttpError as e:
            print(f"Drive refused {name}: {e}. Share the Finished Videos folder with {info.get('client_email')} "
                  "and make sure the Google Drive API is on for project eanna-media-calendar.")
            sys.exit(1)

        @firestore.transactional
        def mark(tx, ref=snap.reference, url=f["url"], fid=fid):
            cur = (ref.get(transaction=tx).to_dict() or {}).get("libFiles") or []
            for x in cur:
                if x.get("url") == url:
                    x["drive"] = fid
            tx.update(ref, {"libFiles": cur})
        mark(db.transaction())
        sent += 1
        print(f"→ Drive: {name} ({it.get('title')})")
print(f"done, {sent} file(s) copied to Drive")
