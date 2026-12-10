"""Make cut copies of trimmed Game Highlights clips (GitHub Actions, every 10 minutes).

In highlights.html anyone can trim a clip (fields trim {s,e} for the camera copy, streamTrim {s,e} for the
stream copy, seconds). This script finds trims that have no matching cut copy yet, cuts the web copy with
ffmpeg (frame-accurate, re-encoded), uploads it to R2 (bucket eanna-highlights, key hl/x/...) and writes
trimCut / streamTrimCut {s, e, url} on the clip, so Download gives the trimmed file.
Trim taken off -> the cut field is cleared (the file stays on R2, it's small).

Secrets: FIREBASE_SERVICE_ACCOUNT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_ENDPOINT.
"""
import json, os, subprocess, sys, tempfile, time
import requests
import boto3
from botocore.config import Config
import firebase_admin
from firebase_admin import credentials, firestore

PUBLIC = "https://pub-4f4b4e629e8546c5bbf67d6ca3aac10f.r2.dev"
BUCKET = "eanna-highlights"
VERSIONS = [("trim", "web", "trimCut", ""), ("streamTrim", "streamWeb", "streamTrimCut", "s")]

key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
if not key:
    sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is missing.")
firebase_admin.initialize_app(credentials.Certificate(json.loads(key)))
db = firestore.client()


def same(cut, t):
    return bool(cut) and abs(float(cut.get("s", -1)) - float(t["s"])) < 0.05 and abs(float(cut.get("e", -1)) - float(t["e"])) < 0.05


jobs, clears = [], []
for d in db.collection("items").where("kind", "==", "hlclip").stream():
    c = d.to_dict()
    if c.get("removed"):
        continue
    for tf, wf, cf, tag in VERSIONS:
        t, cut = c.get(tf), c.get(cf)
        if t and c.get(wf) and float(t.get("e") or 0) > float(t.get("s") or 0):
            if not same(cut, t):
                jobs.append((d.id, c, t, tf, wf, cf, tag))
        elif cut:
            clears.append((d.id, cf))

for doc_id, cf in clears:
    db.collection("items").document(doc_id).update({cf: None})
    print("trim taken off:", doc_id, cf)
if not jobs:
    print(f"nothing to cut ({len(clears)} cleared)")
    sys.exit(0)

import imageio_ffmpeg  # only needed when there is work
FF = imageio_ffmpeg.get_ffmpeg_exe()
s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"].rstrip("/"),
                  aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                  region_name="auto", config=Config(retries={"max_attempts": 5}, s3={"addressing_style": "path"}))

ok = fail = 0
with tempfile.TemporaryDirectory() as tmp:
    for doc_id, c, t, tf, wf, cf, tag in jobs:
        s, e = round(float(t["s"]), 1), round(float(t["e"]), 1)
        cid = doc_id.split("_", 1)[1] if "_" in doc_id else doc_id
        src, out = os.path.join(tmp, "in.mp4"), os.path.join(tmp, "out.mp4")
        try:
            r = requests.get(c[wf], timeout=120)
            r.raise_for_status()
            open(src, "wb").write(r.content)
            subprocess.run([FF, "-v", "error", "-y", "-ss", f"{s:.2f}", "-i", src, "-t", f"{e - s:.2f}",
                            "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out], check=True)
            k = f"hl/x/{cid}{('-' + tag) if tag else ''}-{int(s * 10)}-{int(e * 10)}.mp4"
            s3.upload_file(out, BUCKET, k, ExtraArgs={"ContentType": "video/mp4", "CacheControl": "public, max-age=31536000, immutable"})
            # write only if the trim hasn't changed while we were cutting
            ref = db.collection("items").document(doc_id)
            now = (ref.get().to_dict() or {}).get(tf)
            if now and same({"s": s, "e": e}, now):
                ref.update({cf: {"s": s, "e": e, "url": f"{PUBLIC}/{k}", "at": int(time.time() * 1000)}})
                ok += 1
                print(f"cut {c.get('title', cid)!r} {s}-{e} -> {k}")
            else:
                print(f"trim changed while cutting, next run picks it up: {cid}")
        except Exception as ex:  # one bad clip shouldn't stop the rest
            fail += 1
            print(f"FAILED {cid}: {ex}")
print(f"done: {ok} cut, {fail} failed, {len(clears)} cleared")
if fail and not ok:
    sys.exit(1)
