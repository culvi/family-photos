#!/usr/bin/env python3
"""One-time import of the iPhone library (already downloaded from iCloud) into Photos/ and Videos/.

  import_iphone.py plan  STAGE EXIF.json LIBRARY.csv PLAN.csv   decide everything, change nothing
  import_iphone.py apply PLAN.csv MANIFEST.csv [--limit N]      copy planned files in, never overwrite
  import_iphone.py tags  MANIFEST.csv ARGS.txt FIRST_ROW        exiftool arguments for new photos
  import_iphone.py undo  MANIFEST.csv HOLDING_DIR               move imported files out, delete nothing

STAGE holds albums/<album>/<files> and all/<files>. It is only ever read.
EXIF.json is `exiftool -json -r` output for every file in STAGE.
LIBRARY.csv has: path,taken(YYYY-MM-DD HH:MM:SS local),model,width,height,size
"""
import csv, hashlib, json, os, re, shutil, sys
from collections import Counter, defaultdict

MEDIA = os.environ.get("MEDIA", "/mnt/Media-Storage")
VIDEO = {".mov", ".mp4", ".m4v"}
FIELDS = ["action", "reason", "source", "old_name", "album", "also_in", "taken", "model",
          "size", "sha256", "dest", "library_match"]


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def stamp(r, video):
    # Videos: CreationDate is local time; CreateDate is UTC, so it is not used.
    keys = ["CreationDate", "DateTimeOriginal"] if video else ["DateTimeOriginal"]
    for k in keys:
        m = re.match(r"(\d{4}):(\d\d):(\d\d) (\d\d:\d\d:\d\d)", str(r.get(k) or ""))
        if m and m[1] != "0000":
            return f"{m[1]}-{m[2]}-{m[3]} {m[4]}"
    return ""


def dims(w, h):
    try:
        return tuple(sorted((int(float(w)), int(float(h)))))
    except (TypeError, ValueError):
        return None


def number(name):
    m = re.match(r"IMG_E?(\d{4,})", name, re.I)
    return m[1] if m else (re.sub(r"\D", "", os.path.splitext(name)[0]) or "0")


def lib_number(path):
    m = re.match(r"\d{4}-\d{1,2}-(\d+)-", os.path.basename(path))
    return m[1] if m else None


def words(t):
    return set(re.findall(r"[a-z0-9]+", t.lower())) - {"and", "the", "of", "a"}


def album_folder(album, first):
    """(year, folder, event): an existing event folder if exactly one fits, else a new name."""
    m = re.match(r"\s*(\d{4})-(\d{1,2})\s+(.+?)\s*$", album)
    year, month, name = (m[1], int(m[2]), m[3]) if m else (first[:4], int(first[5:7]), album.strip())
    name = re.sub(r"[/\\:\0]+", "-", name).strip(". ") or "Album"
    root, hits = os.path.join(MEDIA, "Photos", year), []
    if os.path.isdir(root):
        for d in sorted(os.listdir(root)):
            k = re.match(r"\d{4}-(\d{1,2})\s+(.+)$", d)
            a, b = words(name), words(k[2]) if k else set()
            if k and int(k[1]) == month and a and b and (a <= b or b <= a):
                hits.append(d)
    return year, hits[0] if len(hits) == 1 else f"{year}-{month} {name}", name, len(hits) > 1


def plan(stage, exif, library, out):
    lib = defaultdict(list)
    for r in csv.DictReader(open(library, newline="")):
        lib[r["taken"][:19]].append(r)

    # One item per distinct file content; remember every album it is in.
    items, albums = {}, Counter()
    for r in json.load(open(exif)):
        src = r["SourceFile"]
        rel = os.path.relpath(src, stage).split(os.sep)
        album = rel[1] if rel[0] == "albums" and len(rel) > 2 else ""
        digest = sha(src)
        it = items.setdefault(digest, dict(src=src, r=r, albums=set(), sha=digest))
        if album and album not in it["albums"]:
            it["albums"].add(album)
            albums[album] += 1

    stills = {}
    for it in items.values():
        it["ext"] = os.path.splitext(it["src"])[1]
        it["video"] = it["ext"].lower() in VIDEO
        it["taken"] = stamp(it["r"], it["video"])
        it["cid"] = it["r"].get("ContentIdentifier") or it["r"].get("MediaGroupUUID")
        if it["cid"] and not it["video"]:
            stills[it["cid"]] = it
    first = {}
    for it in items.values():
        for a in it["albums"]:
            if it["taken"]:
                first[a] = min(first.get(a, "9999"), it["taken"])

    here = defaultdict(set)                   # phone numbers downloaded for each second
    for it in items.values():
        here[it["taken"]].add(number(os.path.basename(it["src"])))
    used, rows = set(), []

    def row(it, action, reason, dest="", match="", album=""):
        it["action"], it["dest"] = action, dest
        rows.append(dict(action=action, reason=reason, source=it["src"], old_name=os.path.basename(it["src"]),
                         album=album, also_in="; ".join(sorted(it["albums"] - {album})), taken=it["taken"],
                         model=it["r"].get("Model", ""), size=os.path.getsize(it["src"]), sha256=it["sha"],
                         dest=dest, library_match=match))

    def free(path):
        return path.lower() not in used and not os.path.exists(path)

    def judge(it):
        r, name = it["r"], os.path.basename(it["src"])
        if "screenshot" in str(r.get("UserComment", "")).lower():
            return row(it, "leave-out", "screenshot")
        if not r.get("Model") and it["ext"].lower() == ".png":
            return row(it, "review", "PNG with no camera, maybe a screenshot")
        if it["video"] and (re.match(r"(RPReplay|ScreenRecording)", name, re.I)
                            or "replaykit" in str(r.get("Author", "")).lower()):
            return row(it, "review", "looks like a screen recording")
        if not it["taken"]:
            return row(it, "review", "no date taken")
        size, near = os.path.getsize(it["src"]), []
        for c in lib.get(it["taken"], []):
            if str(c["size"]) == str(size):
                return row(it, "skip-double", "same date and file size", match=c["path"])
            if (c["model"] or "") != (r.get("Model") or ""):
                continue
            a, b = dims(c["width"], c["height"]), dims(r.get("ImageWidth"), r.get("ImageHeight"))
            if lib_number(c["path"]) == number(name) and a == b:
                return row(it, "skip-double", "same date, camera, pixels and number", match=c["path"])
            # Another number is a burst neighbour only if that neighbour is in the download too.
            if lib_number(c["path"]) == number(name) or lib_number(c["path"]) not in here[it["taken"]]:
                near.append(c["path"])
        if near:
            return row(it, "review", "same date and camera, but not certain", match=near[0])
        album = min(it["albums"], key=lambda a: (albums[a], a)) if it["albums"] else ""
        if album:
            year, folder, event, unclear = album_folder(album, first[album])
            if unclear:
                return row(it, "review", "several event folders fit this album", album=album)
        else:
            year, folder, event = it["taken"][:4], it["taken"][:7] + " iPhone", "iPhone"
        slug = re.sub(r"[^\w]+", "-", event).strip("-")
        base = os.path.join(MEDIA, "Videos" if it["video"] else "Photos", year, folder,
                            f"{it['taken'][:7]}-{number(name)}-{slug}-WCN")
        cand, n = base, 2
        while not (free(cand + it["ext"]) and (it["video"] or free(cand + ".MOV"))):
            cand, n = f"{base}-{n}", n + 1
        used.add((cand + it["ext"]).lower())
        if not it["video"]:
            used.add((cand + ".MOV").lower())   # reserved for a Live Photo video
        row(it, "import", "album" if album else "no album", cand + it["ext"], album=album)

    order = sorted(items.values(), key=lambda i: (i["taken"], i["src"]))
    clips = [i for i in order if i["video"] and i["cid"] in stills]
    for it in order:
        if it not in clips:
            judge(it)
    seen = set()
    for it in clips:                          # Live Photo video follows its still
        s = stills[it["cid"]]
        if s["action"] == "import" and it["cid"] not in seen:
            seen.add(it["cid"])
            row(it, "import", "Live Photo video", os.path.splitext(s["dest"])[0] + ".MOV")
        elif s["action"] == "import":
            row(it, "review", "second video for one Live Photo")
        elif s["action"] == "skip-double":
            row(it, "review", "Live Photo video whose still is already in the library")
        else:
            row(it, s["action"], "goes with its still")
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)
    for (a, why), n in sorted(Counter((r["action"], r["reason"]) for r in rows).items()):
        print(f"{n:6}  {a:12} {why}")


def apply(planfile, manifest, limit=0):
    done = set()
    if os.path.exists(manifest):
        done = {r["dest"] for r in csv.DictReader(open(manifest, newline=""))}
    fresh, n = not os.path.exists(manifest), 0
    with open(manifest, "a", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if fresh:
            w.writeheader()
        for r in csv.DictReader(open(planfile, newline="")):
            if r["action"] != "import" or r["dest"] in done:
                continue
            if limit and n >= limit:
                break
            dest, part = r["dest"], r["dest"] + ".importing"
            if os.path.exists(dest):
                if sha(dest) != r["sha256"]:
                    sys.exit(f"STOPPED: a different file is already at {dest}")
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(r["source"], part)
                if sha(part) != r["sha256"]:
                    os.remove(part)
                    sys.exit(f"STOPPED: the copy did not match for {r['source']}")
                try:
                    os.link(part, dest)       # fails instead of overwriting
                    os.remove(part)
                except FileExistsError:
                    raise
                except OSError:               # drive without hard links; dest was checked above
                    os.rename(part, dest)
            w.writerow(r)
            f.flush()
            n += 1
    print(f"{n} files imported")


def tags(manifest, out, first):
    """Copyright, creator and event keyword for the photos in manifest rows from FIRST_ROW on."""
    n = 0
    with open(out, "w") as f:
        for i, r in enumerate(csv.DictReader(open(manifest, newline=""))):
            if i < first or os.path.splitext(r["dest"])[1].lower() in VIDEO:
                continue
            if r["album"]:
                event = re.sub(r"^\s*\d{4}-\d{1,2}\s+", "", r["album"]).strip()
                f.write(f"-XMP-dc:Subject+={event}\n")
            f.write(f"{r['dest']}\n-execute\n")
            n += 1
    print(n)


def undo(manifest, holding):
    n = 0
    for r in csv.DictReader(open(manifest, newline="")):
        if os.path.exists(r["dest"]):
            to = os.path.join(holding, os.path.relpath(r["dest"], MEDIA))
            if os.path.exists(to):
                sys.exit(f"STOPPED: {to} already exists")
            os.makedirs(os.path.dirname(to), exist_ok=True)
            shutil.move(r["dest"], to)
            n += 1
    print(f"{n} files moved to {holding}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["plan"] and len(a) == 5:
        plan(*a[1:])
    elif a[:1] == ["apply"] and len(a) in (3, 5):
        apply(a[1], a[2], int(a[4]) if len(a) == 5 and a[3] == "--limit" else 0)
    elif a[:1] == ["tags"] and len(a) == 4:
        tags(a[1], a[2], int(a[3]))
    elif a[:1] == ["undo"] and len(a) == 3:
        undo(*a[1:])
    else:
        sys.exit(__doc__)
