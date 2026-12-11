"""Library › Cut-outs worker (GitHub Actions cutouts.yml, every 10 minutes).

The Library page saves requests as items/libx_cut-<id> {section:"cut", src, file, keep:"one"|"all", status:"open"}.
This script cuts each open photo out with BiRefNet (rembg, MIT), uploads the see-through PNGs to R2
(bucket eanna-highlights, key lib/cut/<id>.png cropped to the subject, <id>-full.png same size as the photo,
<id>-t.png 480 px preview) and writes status "done" + png/full/thumb back (or status "failed" + err).
keep "point" + pt {x,y} = the player someone tapped (SAM point prompt, edges from BiRefNet), "one" = only the biggest
person/object, "all" = everything the model keeps. Requests still waiting for a tap have status "mark" and are skipped.

  python tools/cutouts.py --check        -> prints work=1/0 to $GITHUB_OUTPUT (cheap, no model)
  python tools/cutouts.py                -> does the cutting
  python tools/cutouts.py --local in.jpg out-prefix [one|all|point X Y]   -> test on this computer, no Firestore/R2

Secrets: FIREBASE_SERVICE_ACCOUNT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_ENDPOINT.
"""
import io, json, os, sys, time

PUBLIC = "https://pub-4f4b4e629e8546c5bbf67d6ca3aac10f.r2.dev"
BUCKET = "eanna-highlights"
MODEL = "birefnet-general"


def cut(data, keep, pt=None):
    """bytes of a photo -> (cropped RGBA, full RGBA). pt = {x,y} fractions = the player someone tapped"""
    import numpy as np
    from PIL import Image, ImageOps
    from scipy import ndimage
    from rembg import remove, new_session
    try:
        import pillow_heif; pillow_heif.register_heif_opener()
    except Exception:
        pass
    if not hasattr(cut, "s"):
        cut.s = new_session(MODEL)
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    if max(im.size) > 4000:  # keeps memory sane; still bigger than any thumbnail needs
        im.thumbnail((4000, 4000), Image.LANCZOS)
    mask = remove(im, session=cut.s, only_mask=True)
    a = np.asarray(mask.convert("L"), dtype=np.float32)
    if keep == "point" and pt:
        px, py = int(float(pt["x"]) * im.width), int(float(pt["y"]) * im.height)
        if not hasattr(cut, "sam"):
            cut.sam = new_session("sam")
        sm = remove(im, session=cut.sam, sam_prompt=[{"type": "point", "data": [px, py], "label": 1}], only_mask=True)
        who = np.asarray(sm.convert("L").resize(im.size)) > 128
        lab, n = ndimage.label(who)
        if n > 1 and lab[py, px]:
            who = lab == lab[py, px]
        if who.sum() < 0.002 * who.size:  # SAM found nothing useful: take the cut-out piece nearest the tap
            solid = a > 110
            lab, n = ndimage.label(solid)
            if not n:
                raise ValueError("nothing found to cut out")
            d, (iy, ix) = ndimage.distance_transform_edt(lab == 0, return_indices=True)
            who = lab == lab[iy[py, px], ix[py, px]]
        a = a * ndimage.binary_dilation(who, iterations=max(3, im.width // 250))
        keep = "point-done"
    if keep == "one":
        solid = ndimage.binary_dilation(a > 110, iterations=max(2, im.width // 400))
        lab, n = ndimage.label(solid)
        if n > 1:
            sizes = ndimage.sum(solid, lab, range(1, n + 1))
            big = lab == (1 + int(np.argmax(sizes)))
            a = a * ndimage.binary_dilation(big, iterations=2)
    if a.max() < 40:
        raise ValueError("nothing found to cut out")
    alpha = Image.fromarray(a.clip(0, 255).astype("uint8"))
    full = im.convert("RGBA"); full.putalpha(alpha)
    ys, xs = np.where(a > 8)
    pad = int(0.02 * max(im.size))
    box = (max(0, xs.min() - pad), max(0, ys.min() - pad), min(im.width, xs.max() + pad + 1), min(im.height, ys.max() + pad + 1))
    return full.crop(box), full


def png(img, maxside=None):
    from PIL import Image
    if maxside:
        img = img.copy(); img.thumbnail((maxside, maxside), Image.LANCZOS)
    b = io.BytesIO(); img.save(b, "PNG", optimize=maxside is not None); return b.getvalue()


if len(sys.argv) > 1 and sys.argv[1] == "--local":
    src, out = sys.argv[2], sys.argv[3]
    k = sys.argv[4] if len(sys.argv) > 4 else "one"
    t = time.time(); c, f = cut(open(src, "rb").read(), k, {"x": float(sys.argv[5]), "y": float(sys.argv[6])} if k == "point" else None)
    open(out + ".png", "wb").write(png(c)); open(out + "-full.png", "wb").write(png(f)); open(out + "-t.png", "wb").write(png(c, 480))
    print(f"cut {src} in {time.time() - t:.1f}s -> {c.size}")
    sys.exit(0)

import firebase_admin
from firebase_admin import credentials, firestore

key = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
if not key:
    sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is missing.")
firebase_admin.initialize_app(credentials.Certificate(json.loads(key)))
db = firestore.client()
# equality filters only, so no composite index is needed; reads only the open requests
jobs = [d for d in db.collection("items").where("kind", "==", "libx").where("section", "==", "cut").where("status", "==", "open").stream()
        if not (d.to_dict() or {}).get("removed")]

if len(sys.argv) > 1 and sys.argv[1] == "--check":
    print(f"{len(jobs)} open cut-out request(s)")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as g:
        g.write(f"work={1 if jobs else 0}\n")
    sys.exit(0)
if not jobs:
    print("nothing to cut"); sys.exit(0)

import requests, boto3
from botocore.config import Config
s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"].rstrip("/"),
                  aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                  region_name="auto", config=Config(retries={"max_attempts": 5}, s3={"addressing_style": "path"}))

ok = bad = 0
for d in jobs:
    x = d.to_dict(); cid = d.id.split("_", 1)[1]; keep = x.get("keep") or "one"
    ref = db.collection("items").document(d.id)
    try:
        r = requests.get(x["src"], timeout=120); r.raise_for_status()
        c, f = cut(r.content, keep, x.get("pt"))
        stamp = str(int(time.time()))
        urls = {}
        for field, suf, data in (("png", "", png(c)), ("full", "-full", png(f)), ("thumb", "-t", png(c, 480))):
            k = f"lib/cut/{cid}-{keep}-{stamp}{suf}.png"
            s3.put_object(Bucket=BUCKET, Key=k, Body=data, ContentType="image/png", CacheControl="public, max-age=31536000, immutable")
            urls[field] = f"{PUBLIC}/{k}"
        now = ref.get().to_dict() or {}
        if now.get("status") == "open" and (now.get("keep") or "one") == keep and now.get("pt") == x.get("pt"):  # not changed while we were cutting
            ref.update({**urls, "status": "done", "w": c.width, "h": c.height, "doneAt": int(time.time() * 1000), "err": None})
        ok += 1; print(f"cut {x.get('file')!r} ({keep}) -> {urls['png']}")
    except Exception as e:
        bad += 1; print(f"FAILED {x.get('file')!r}: {e}")
        ref.update({"status": "failed", "err": str(e)[:300]})
print(f"done: {ok} cut, {bad} failed")
