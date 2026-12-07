# Inventory of installed Python distributions; works on python 2.7/3.x without pip or importlib.metadata.
# Prints: name<TAB>version<TAB>location
import os, sys, re
seen = set()
for d in sys.path:
    if not d or not os.path.isdir(d):
        continue
    try:
        entries = os.listdir(d)
    except Exception:
        continue
    for e in entries:
        if not (e.endswith(".dist-info") or e.endswith(".egg-info")):
            continue
        p = os.path.join(d, e)
        meta = None
        for f in ("METADATA", "PKG-INFO"):
            q = os.path.join(p, f) if os.path.isdir(p) else p
            if os.path.isfile(q):
                meta = q
                break
        name = ver = None
        if meta:
            try:
                with open(meta, "rb") as fh:
                    for line in fh.read(65536).decode("utf-8", "replace").splitlines():
                        if line.startswith("Name:") and name is None:
                            name = line[5:].strip()
                        elif line.startswith("Version:") and ver is None:
                            ver = line[8:].strip()
                        elif not line.strip():
                            break
            except Exception:
                pass
        if not name or not ver:
            m = re.match(r"([A-Za-z0-9_.]+)-([0-9][^-]*?)(-py[0-9.]+)?\.(dist|egg)-info$", e)
            if not m:
                continue
            name, ver = name or m.group(1), ver or m.group(2)
        key = (re.sub(r"[-_.]+", "-", name).lower(), ver)
        if key in seen:
            continue
        seen.add(key)
        sys.stdout.write("%s\t%s\t%s\n" % (name, ver, d))
