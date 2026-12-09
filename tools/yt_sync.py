"""Daily public YouTube stats for the Éanna YouTube space (runs on GitHub Actions).

Reads the channel set in the page's Settings (items/ytconf_main.channel: @handle, channel link or UC… id) and writes:
  items/ytchan_main      subscribers, total views, video count, public uploads in the last 90 days, daily history
  items/ytstat_<videoId> views, likes, comments, title, publish date, length, privacy, Short or not, daily history
Only public numbers: needs the YT_API_KEY secret (a plain YouTube Data API key, no channel sign-in).
Watch hours and Shorts views for monetisation are typed in on the page from YouTube Studio › Earn.
"""
import json, os, re, sys, datetime as dt
import requests
import firebase_admin
from firebase_admin import credentials, firestore

API = "https://www.googleapis.com/youtube/v3/"
key = os.environ.get("YT_API_KEY", "").strip()
sa = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
if not sa:
    sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is missing.")
firebase_admin.initialize_app(credentials.Certificate(json.loads(sa)))
db = firestore.client()
chan_ref = db.collection("items").document("ytchan_main")

def fail(msg):
    chan_ref.set({"kind": "ytchan", "error": msg, "errorAt": int(dt.datetime.now().timestamp() * 1000)}, merge=True)
    sys.exit(msg)

if not key:
    fail("The YT_API_KEY secret isn't set yet")
conf = (db.collection("items").document("ytconf_main").get().to_dict() or {})
raw = str(conf.get("channel", "")).strip()
if not raw:
    print("No channel set in the page's Settings yet, nothing to do.")
    sys.exit(0)

def get(path, **params):
    r = requests.get(API + path, params={**params, "key": key}, timeout=30)
    if r.status_code != 200:
        fail(f"YouTube said {r.status_code}: {r.text[:200]}")
    return r.json()

# @handle / link / UC id -> channel
m = re.search(r"(UC[\w-]{22})", raw)
h = re.search(r"@([\w.\-]+)", raw)
parts = "snippet,statistics,contentDetails"
res = get("channels", part=parts, id=m.group(1)) if m else get("channels", part=parts, forHandle="@" + (h.group(1) if h else raw.lstrip("@")))
if not res.get("items"):
    fail(f"Couldn't find the channel “{raw}”. Check it in Settings.")
ch = res["items"][0]
uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]

ids, tok = [], None
while True:
    pl = get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=50, **({"pageToken": tok} if tok else {}))
    ids += [x["contentDetails"]["videoId"] for x in pl.get("items", [])]
    tok = pl.get("nextPageToken")
    if not tok:
        break

def secs(iso):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    d, h_, mi, s = (int(x or 0) for x in m.groups()) if m else (0, 0, 0, 0)
    return d * 86400 + h_ * 3600 + mi * 60 + s

def is_short(vid, dur):
    if dur > 180:
        return False
    try:  # youtube.com/shorts/<id> answers 200 for a Short and redirects for a normal video
        r = requests.head(f"https://www.youtube.com/shorts/{vid}", allow_redirects=False, timeout=15)
        return r.status_code == 200
    except Exception:
        return dur <= 60

today = dt.date.today().isoformat()
cut90 = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)).isoformat()
up90, n = 0, 0
for i in range(0, len(ids), 50):
    vs = get("videos", part="snippet,statistics,contentDetails,status", id=",".join(ids[i:i + 50]))
    for v in vs.get("items", []):
        vid, sn, stt = v["id"], v["snippet"], v.get("statistics", {})
        dur = secs(v["contentDetails"].get("duration"))
        privacy = v["status"].get("privacyStatus", "")
        ref = db.collection("items").document("ytstat_" + vid)
        old = ref.get().to_dict() or {}
        views, likes, comments = (int(stt[k]) if k in stt else None for k in ("viewCount", "likeCount", "commentCount"))
        short = old.get("short") if "short" in old and old.get("dur") == dur else is_short(vid, dur)
        hist = old.get("hist", {})
        hist[today] = {"v": views, "l": likes, "c": comments}
        thumbs = sn.get("thumbnails", {})
        ref.set({"kind": "ytstat", "title": sn.get("title", ""), "published": sn.get("publishedAt", ""), "dur": dur, "short": bool(short),
                 "privacy": privacy, "views": views, "likes": likes, "comments": comments,
                 "thumb": (thumbs.get("medium") or thumbs.get("default") or {}).get("url", ""), "hist": hist,
                 "at": int(dt.datetime.now().timestamp() * 1000)})
        if privacy == "public" and sn.get("publishedAt", "") >= cut90:
            up90 += 1
        n += 1

cs = ch.get("statistics", {})
old = chan_ref.get().to_dict() or {}
hist = old.get("hist", {})
subs = None if cs.get("hiddenSubscriberCount") else int(cs.get("subscriberCount", 0))
hist[today] = {"s": subs, "v": int(cs.get("viewCount", 0))}
chan_ref.set({"kind": "ytchan", "id_": ch["id"], "title": ch["snippet"].get("title", ""), "subs": subs, "views": int(cs.get("viewCount", 0)),
              "videos": n, "uploads90": up90, "hist": hist, "at": int(dt.datetime.now().timestamp() * 1000), "error": firestore.DELETE_FIELD}, merge=True)
print(f"{ch['snippet'].get('title')}: {subs} subs, {n} videos, {up90} public uploads in 90 days")
