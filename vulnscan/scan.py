#!/usr/bin/env python3
"""Vulnerability scan of a server: inventory over SSH (read-only), matching locally against OSV.dev,
CISA KEV (known exploited) and EPSS (exploit probability).

  python3 scan.py odoo@host [--compose /mnt/test17 ...] [--only-python] [--out DIR] [--inventory FILE]

Nothing is installed or changed on the server. Only package names/versions are sent to api.osv.dev / api.first.org.
"""
import argparse, json, math, os, re, subprocess, sys, time, urllib.request, urllib.error
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(os.path.expanduser("~"), ".cache", "vuln-scan")
UA = {"User-Agent": "vuln-scan/1.0", "Content-Type": "application/json"}
KEV_URL = "https://raw.githubusercontent.com/cisagov/kev-data/main/known_exploited_vulnerabilities.json"  # official CISA mirror; cisa.gov answers 403 to scripts


def http(url, data=None, timeout=60):
    body = json.dumps(data).encode() if data is not None else None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=body, headers=UA, method="POST" if body else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 3:
                raise
        except Exception:
            if attempt == 3:
                raise
        time.sleep(2 * (attempt + 1))


# ---------------- inventory
def build_remote_script():
    sh = open(os.path.join(HERE, "collect.sh")).read()
    return sh.replace("__PYINV__", open(os.path.join(HERE, "pyinv.py")).read())


def collect(host):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, "bash -s"],
                       input=build_remote_script(), capture_output=True, text=True, timeout=900)
    if r.returncode not in (0,) and not r.stdout:
        sys.exit("ssh failed: " + r.stderr[-500:])
    return r.stdout


def parse_inventory(text):
    targets, pkgs = {}, []
    for line in text.splitlines():
        f = line.split("\t")
        if f[0] == "T" and len(f) >= 4:
            targets.setdefault(f[1], []).append((f[2], f[3]))
        elif f[0] == "P" and len(f) >= 6:
            pkgs.append({"target": f[1], "eco": f[2], "name": f[3], "version": f[4], "where": f[5]})
    return targets, pkgs


# ---------------- OSV
def osv_query(pkgs):
    """Returns {(eco,name,version): [vuln ids]}"""
    uniq = sorted({(p["eco"], p["name"], p["version"]) for p in pkgs})
    out = {}
    for i in range(0, len(uniq), 500):
        chunk = uniq[i:i + 500]
        queries = [{"package": {"ecosystem": e, "name": n}, "version": v} for e, n, v in chunk]
        res = http("https://api.osv.dev/v1/querybatch", {"queries": queries})["results"]
        for (e, n, v), r in zip(chunk, res):
            ids = [x["id"] for x in r.get("vulns", [])]
            tok, pages = r.get("next_page_token"), 0
            while tok and pages < 20:
                pages += 1  # rare: >1000 vulns for one package
                rr = http("https://api.osv.dev/v1/query", {"package": {"ecosystem": e, "name": n}, "version": v, "page_token": tok})
                ids += [x["id"] for x in rr.get("vulns", [])]
                tok = rr.get("next_page_token")
            if ids:
                out[(e, n, v)] = ids
    return out


def osv_vuln(vid):
    os.makedirs(os.path.join(CACHE, "osv"), exist_ok=True)
    p = os.path.join(CACHE, "osv", re.sub(r"[^A-Za-z0-9_.-]", "_", vid) + ".json")
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < 3 * 86400:
        return json.load(open(p))
    d = http("https://api.osv.dev/v1/vulns/" + vid) or {"id": vid}
    json.dump(d, open(p, "w"))
    return d


def load_kev():
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, "kev.json")
    if not os.path.exists(p) or time.time() - os.path.getmtime(p) > 86400:
        try:
            json.dump(http(KEV_URL, timeout=120), open(p, "w"))
        except Exception as e:
            print("WARN: KEV download failed:", e, file=sys.stderr)
            if not os.path.exists(p):
                return {}
    return {v["cveID"]: v for v in json.load(open(p)).get("vulnerabilities", [])}


def load_epss(cves):
    out = {}
    cves = sorted(cves)
    for i in range(0, len(cves), 80):
        try:
            d = http("https://api.first.org/data/v1/epss?cve=" + ",".join(cves[i:i + 80]))
            for r in d.get("data", []):
                out[r["cve"]] = float(r["epss"])
        except Exception as e:
            print("WARN: EPSS failed:", e, file=sys.stderr)
            break
    return out


# ---------------- severity (CVSS v3 base score from vector)
W = {"AV": {"N": .85, "A": .62, "L": .55, "P": .2}, "AC": {"L": .77, "H": .44}, "UI": {"N": .85, "R": .62},
     "C": {"H": .56, "L": .22, "N": 0}, "I": {"H": .56, "L": .22, "N": 0}, "A": {"H": .56, "L": .22, "N": 0}}


def cvss3(vec):
    try:
        m = dict(x.split(":") for x in vec.split("/")[1:])
        ch = m["S"] == "C"
        pr = {"N": .85, "L": .68 if ch else .62, "H": .5 if ch else .27}[m["PR"]]
        iss = 1 - (1 - W["C"][m["C"]]) * (1 - W["I"][m["I"]]) * (1 - W["A"][m["A"]])
        imp = 7.52 * (iss - .029) - 3.25 * (iss - .02) ** 15 if ch else 6.42 * iss
        ex = 8.22 * W["AV"][m["AV"]] * W["AC"][m["AC"]] * pr * W["UI"][m["UI"]]
        if imp <= 0:
            return 0.0
        s = min(1.08 * (imp + ex), 10) if ch else min(imp + ex, 10)
        return math.ceil(s * 10 - 1e-9) / 10
    except Exception:
        return None


KERNEL = re.compile(r"^linux(-signed|-meta|-hwe|-lowlatency|-aws|-azure|-gcp|-oracle|-kvm|-raspi|-oem)?(-[0-9.]+)?$")

LEVEL = {"critical": 4, "high": 3, "moderate": 2, "medium": 2, "low": 1, "negligible": 0, "unimportant": 0}


def severity(v):
    """-> (label, score or None)"""
    best = None
    for s in v.get("severity", []) or []:
        if s.get("type", "").startswith("CVSS_V3"):
            sc = cvss3(s.get("score", ""))
            if sc is not None and (best is None or sc > best):
                best = sc
    if best is not None:
        lab = "critical" if best >= 9 else "high" if best >= 7 else "medium" if best >= 4 else "low"
        return lab, best
    for s in v.get("severity", []) or []:
        if s.get("type") == "Ubuntu" and s.get("score"):
            return s["score"].lower(), None
    ds = (v.get("database_specific") or {}).get("severity")
    if isinstance(ds, str):
        return ds.lower(), None
    for a in v.get("affected", []) or []:
        es = (a.get("ecosystem_specific") or {}).get("urgency") or (a.get("database_specific") or {}).get("severity")
        if isinstance(es, str):
            return es.lower(), None
    return "unknown", None


def fixed_versions(v, eco, name):
    out = set()
    norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()
    for a in v.get("affected", []) or []:
        pk = a.get("package", {})
        if norm(pk.get("name", "")) != norm(name) or pk.get("ecosystem", "") != eco:
            continue
        for r in a.get("ranges", []) or []:
            if r.get("type") == "GIT":
                continue
            for ev in r.get("events", []):
                if "fixed" in ev:
                    out.add(ev["fixed"])
    return sorted(out)


def cves_of(v):
    ids = [v["id"]] + (v.get("aliases") or []) + (v.get("upstream") or [])
    return sorted({re.sub(r"^(UBUNTU|DEBIAN)-", "", i) for i in ids if re.search(r"CVE-\d{4}-\d+", i)})


# ---------------- main
# ---------------- lifecycle (update when dates pass; source: endoflife.date)
EOL_OS = {"debian:9": "2022-06", "debian:10": "2024-06", "debian:11": "2026-08", "ubuntu:18.04": "2023-05",
          "ubuntu:20.04": "2025-05", "ubuntu:22.04": "2027-06", "ubuntu:24.04": "2029-05"}
EOL_PY = {"2.7": "2020-01", "3.6": "2021-12", "3.7": "2023-06", "3.8": "2024-10", "3.9": "2025-10", "3.10": "2026-10",
          "3.11": "2027-10", "3.12": "2028-10", "3.13": "2029-10", "3.14": "2030-10"}


def lifecycle(info):
    """warnings for one target from its T lines"""
    today = time.strftime("%Y-%m")
    w = []
    for kind, i in info:
        m = re.search(r"os=?([a-z]+:[0-9.]+)", i) if kind in ("container", "os") else None
        if kind == "os":
            m = re.match(r"([a-z]+:[0-9.]+)", i)
        if m and EOL_OS.get(m.group(1), "9999") <= today:
            w.append("OS %s end of life since %s: no security updates; OSV data for it is incomplete -> rebuild on a supported base" % (m.group(1), EOL_OS[m.group(1)]))
        if kind == "python":
            mm = re.search(r" (\d+\.\d+)\.\d+$", i)
            if mm and EOL_PY.get(mm.group(1), "9999") <= today:
                w.append("Python %s (%s) end of life since %s" % (mm.group(1), i.split()[0], EOL_PY[mm.group(1)]))
        if kind == "odoo_conf":
            if re.search(r"admin_passwd=(plain|empty|DEFAULT|missing)", i) and "list_db=False" not in i:
                w.append("Odoo master password (admin_passwd) is not hashed/strong: " + i)
            if "list_db=default" in i or re.search(r"list_db=(True|1)", i):
                w.append("Odoo database manager enabled (list_db not False): " + i.split()[0])
        if kind == "os" and "reboot_required=yes" in i:
            w.append("reboot required (new kernel/libs installed, old ones still running)")
    return sorted(set(w))


def norm(n):
    return re.sub(r"[-_.]+", "-", n).lower()


def mark_python(pkgs):
    """src=apt|pip; shadowed=True when an earlier sys.path entry of the same interpreter has the same package"""
    first = {}
    for p in pkgs:
        if p["eco"] != "PyPI":
            continue
        interp, _, loc = p["where"].partition(":")
        p["src"] = "apt" if loc.startswith("/usr/lib/python3/dist-packages") or loc.startswith("/usr/lib/python2") else "pip"
        k = (p["target"], interp, norm(p["name"]))
        p["shadowed"] = k in first and first[k] != p["version"]
        first.setdefault(k, p["version"])


def need_version(rows, installed):
    """minimal version that fixes all listed vulns: per vuln the smallest fixed > installed, then the max"""
    iv = verkey(installed)
    best = None
    for r in rows:
        cand = sorted((f for f in r["fixed"] if verkey(f) > iv), key=verkey)
        if not cand:
            return "no fix for %s" % r["id"]
        if best is None or verkey(cand[0]) > verkey(best):
            best = cand[0]
    return best


def analyze(text, title, state_key=None, compose=(), only_python=False, no_host=False, log=None):
    """Inventory text (collect.sh output) -> {"md", "rows", "targets", "new", "nkev"}. Used by main() and by the bots."""
    log = log or (lambda m: print(m, file=sys.stderr))
    targets, pkgs = parse_inventory(text)
    if compose:
        want = {c.rstrip("/") for c in compose}
        keep = {t for t, info in targets.items() for _, i in info
                if re.search(r"compose=(\S*)", i) and re.search(r"compose=(\S*)", i).group(1) in want}
        keep.add("host")
        targets = {t: v for t, v in targets.items() if t in keep}
    if no_host:
        targets.pop("host", None)
    pkgs = [p for p in pkgs if p["target"] in targets and (not only_python or p["eco"] == "PyPI")]
    # kernel: thousands of CVEs per version, containers share the host kernel -> only reboot_required is reported
    pkgs = [p for p in pkgs if not (p["eco"] != "PyPI" and KERNEL.match(p["name"]))]
    mark_python(pkgs)

    log("packages: %d (%d unique) in %d targets; querying OSV…" % (len(pkgs), len({(p['eco'], p['name'], p['version']) for p in pkgs}), len(targets)))
    hits = osv_query(pkgs)
    ids = sorted({i for v in hits.values() for i in v})
    log("vulns to fetch: %d" % len(ids))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(16) as ex:
        vulns = dict(zip(ids, ex.map(osv_vuln, ids)))
    kev = load_kev()
    allcves = {c for v in vulns.values() for c in cves_of(v)}
    epss = load_epss(allcves)

    rows = []
    for p in pkgs:
        for vid in hits.get((p["eco"], p["name"], p["version"]), []):
            v = vulns[vid]
            if v.get("withdrawn"):
                continue
            lab, sc = severity(v)
            cv = cves_of(v)
            rows.append({**p, "id": vid, "cves": cv, "sev": lab, "score": sc,
                         "kev": [c for c in cv if c in kev], "epss": max([epss.get(c, 0) for c in cv] or [0]),
                         "fixed": fixed_versions(v, p["eco"], p["name"]),
                         "summary": (v.get("summary") or (v.get("details") or "")[:140]).replace("\n", " ")})
    # new since previous run with the same state_key (state in ~/.cache/vuln-scan/state)
    new = None
    if state_key:
        sp = os.path.join(CACHE, "state", re.sub(r"[^A-Za-z0-9_.@-]", "_", state_key) + ".json")
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        key = lambda r: "%s|%s|%s|%s" % (r["target"], r["name"], r["version"], r["id"])
        real = [r for r in rows if not (r["eco"] == "PyPI" and (r["src"] == "apt" or r["shadowed"]))]
        if os.path.exists(sp):
            old = set(json.load(open(sp)))
            new = [r for r in real if key(r) not in old and hi(r)]
        json.dump(sorted({key(r) for r in real}), open(sp, "w"))
    md = render(targets, pkgs, rows, title, len(kev), new)
    return {"md": md, "rows": rows, "targets": targets, "new": new, "nkev": len(kev), "pkgs": len(pkgs)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("host", nargs="?")
    ap.add_argument("--inventory", help="use saved inventory file instead of ssh")
    ap.add_argument("--compose", action="append", default=[], help="only containers of this compose dir (repeatable); host is kept")
    ap.add_argument("--only-python", action="store_true")
    ap.add_argument("--no-host", action="store_true")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    if not (a.host or a.inventory):
        ap.error("host or --inventory")
    os.makedirs(a.out, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    text = open(a.inventory).read() if a.inventory else collect(a.host)
    if not a.inventory:
        open(os.path.join(a.out, "inventory-%s.tsv" % stamp), "w").write(text)
    res = analyze(text, a.host or os.path.basename(a.inventory), state_key=a.host, compose=a.compose,
                  only_python=a.only_python, no_host=a.no_host)
    json.dump({"targets": res["targets"], "rows": res["rows"]}, open(os.path.join(a.out, "report-%s.json" % stamp), "w"), indent=1)
    path = os.path.join(a.out, "report-%s.md" % stamp)
    open(path, "w").write(res["md"])
    print(res["md"])
    print("\nsaved:", path, file=sys.stderr)


def prio(r):
    return (bool(r["kev"]), LEVEL.get(r["sev"], 1) if r["sev"] != "unknown" else 1.5, r["epss"], r["score"] or 0)


def hi(r):
    return LEVEL.get(r["sev"], 0) >= 3 or r["kev"] or r["epss"] >= 0.1


def render(targets, pkgs, rows, title, nkev, new=None):
    L = ["# Vulnerability scan %s — %s" % (title, time.strftime("%Y-%m-%d %H:%M")), ""]
    L += ["Sources: OSV.dev (PyPI/GHSA/PYSEC, Debian, Ubuntu), CISA KEV (%d CVEs exploited in the wild), EPSS (probability of exploitation in 30 days)." % nkev,
          "Python: `pip` = installed with pip (real finding); `apt` = distro package, versions are patched by backports, judged by the OS part. "
          "Shadowed copies (same package earlier on sys.path) are skipped. Kernel is not scanned (see reboot).", ""]
    by_t = defaultdict(list)
    for r in rows:
        if r["eco"] == "PyPI" and (r["src"] == "apt" or r["shadowed"]):
            continue
        by_t[r["target"]].append(r)
    L += ["## Summary", "", "| target | what | pip pkgs with vulns | of them high/critical/KEV | OS pkgs: high/critical with fix in this release | KEV | lifecycle |",
          "|---|---|---:|---:|---:|---:|---|"]
    for t, info in targets.items():
        rs = by_t.get(t, [])
        py = [r for r in rs if r["eco"] == "PyPI"]
        osr = [r for r in rs if r["eco"] != "PyPI"]
        kv = len({c for r in rs for c in r["kev"]})
        what = "; ".join(i for k, i in info if k in ("os", "container"))
        what = re.sub(r" compose=\S*", "", what)
        lc = lifecycle(info)
        L.append("| %s | %s | %d | %d | %d | %s | %s |" % (t, what[:90], len({r["name"] for r in py}), len({r["name"] for r in py if hi(r)}),
                                                       len({r["name"] for r in osr if hi(r) and r["fixed"]}), ("**%d**" % kv) if kv else "0", "⚠ %d" % len(lc) if lc else "ok"))
    L.append("")
    if new is not None:
        L += ["## New high/critical/KEV since previous scan: %d" % len({(r["target"], r["name"], r["id"]) for r in new}), ""]
        g = defaultdict(set)
        for r in new:
            g[(r["target"], r["name"], r["version"])].add(r["id"] + (" KEV" if r["kev"] else ""))
        for (t, n, v), ids in sorted(g.items()):
            L.append("- %s: %s %s — %s" % (t, n, v, ", ".join(sorted(ids))[:200]))
        L.append("")
    for t, info in targets.items():
        rs = by_t.get(t, [])
        lc = lifecycle(info)
        comp = re.search(r"compose=(\S+)", " ".join(i for _, i in info))
        L += ["## %s%s" % (t, " (%s)" % comp.group(1) if comp else ""), ""]
        for w in lc:
            L.append("- ⚠ " + w)
        if lc:
            L.append("")
        kevrows = [r for r in rs if r["kev"]]
        if kevrows:
            L += ["**Known exploited (CISA KEV) — fix first:**", ""]
            seen = set()
            for r in sorted(kevrows, key=prio, reverse=True):
                if (r["name"], r["version"], tuple(r["kev"])) in seen:
                    continue
                seen.add((r["name"], r["version"], tuple(r["kev"])))
                L.append("- **%s %s** (%s): %s — %s; fixed in %s" % (r["name"], r["version"], r["eco"], ", ".join(r["kev"]), r["summary"][:100], ", ".join(r["fixed"]) or "no fix"))
            L.append("")
        py = [r for r in rs if r["eco"] == "PyPI"]
        if py:
            L += ["| python package (pip) | installed | worst | vulns | max EPSS | upgrade to | interpreter |", "|---|---|---|---:|---:|---|---|"]
            g = defaultdict(list)
            for r in py:
                g[(r["name"], r["version"])].append(r)
            for (n, v), rr in sorted(g.items(), key=lambda kv: max(prio(r) for r in kv[1]), reverse=True):
                worst = max(rr, key=prio)
                w = ", ".join(sorted({r["where"].split(":")[0] for r in rr}))
                L.append("| %s | %s | %s%s | %d | %.2f | %s | %s |" % (n, v, worst["sev"], " %.1f" % worst["score"] if worst["score"] else "",
                                                                   len({r['id'] for r in rr}), max(r["epss"] for r in rr), need_version(rr, v), w))
            L.append("")
        osall = [r for r in rs if r["eco"] != "PyPI"]
        osfix = [r for r in osall if hi(r) and r["fixed"]]
        if osall:
            L += ["OS packages: %d findings in %d source packages; high/critical with a fix in this release: %d%s" % (
                len(osall), len({r['name'] for r in osall}), len(osfix), " → `apt upgrade` / pull newer image" if osfix else ""), ""]
            g = defaultdict(list)
            for r in osfix:
                g[(r["name"], r["version"])].append(r)
            for (n, v), rr in sorted(g.items(), key=lambda kv: max(prio(r) for r in kv[1]), reverse=True)[:20]:
                worst = max(rr, key=prio)
                L.append("- %s %s: %d (worst %s %s, EPSS %.2f) → %s" % (n, v, len(rr), worst["id"], worst["sev"], max(r["epss"] for r in rr), need_version(rr, v)))
            L.append("")
    return "\n".join(L)


def verkey(s):
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"[.\-+~:]", s)]


if __name__ == "__main__":
    main()
