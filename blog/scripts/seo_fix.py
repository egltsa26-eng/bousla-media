#!/usr/bin/env python3
"""One-off SEO fixes for older Bousla posts and pages (SEO plan of 1 Dec 2026, «جاهز للتطبيق»).

Runs inside GitHub Actions (workflow bousla-seo-fix.yml) with the same Blogger secrets as the
publisher. Driven by blog/seo-fix/request.json:

  {"mode": "export", "ids": [post ids]}   backup: blog info, robots.txt, sitemaps, every page and
                                           the listed posts (+ the 2022 posts), nothing is written
  {"mode": "dry"}                          reads blog/seo-fix/plan.json and writes what each post or
                                           page WOULD become (+ a diff), nothing is written to Blogger
  {"mode": "live"}                         same plan, written to Blogger

Safety: never deletes anything; a post or page is only changed when its content is still exactly
the exported one (sha256), every "replace" must match exactly once, every JSON-LD block must parse,
at most MAX_WRITES writes per run, and every result is saved to blog/seo-fix/out/.
"""
import difflib, hashlib, html, json, os, re, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish as P  # token(), call(), API, LD_RE, with_status(), drop_jobposting(), write_json()

OUT = "blog/seo-fix/out"
SITE = "https://www.bouslajobs.com"
MAX_WRITES = 40
UA = {"User-Agent": "Mozilla/5.0 (compatible; bousla-seo-fix/1.0)"}


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha(s):
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if isinstance(data, str):
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)


def fetch(url, limit=None):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        b = r.read() if limit is None else r.read(limit)
        return r.status, b.decode("utf-8", "replace")


# ---------------------------------------------------------------- export (read only)
def export(tok, req):
    base = OUT + "/export"
    log = {"at": now(), "posts": [], "pages": [], "errors": []}
    b = P.call("GET", P.API, tok)
    save(base + "/blog.json", {k: b.get(k) for k in ("id", "name", "description", "url", "posts", "pages", "updated")})
    for name in ("robots.txt", "sitemap.xml", "sitemap-pages.xml"):
        try:
            st, txt = fetch(SITE + "/" + name)
            save(base + "/" + name, txt)
            log[name] = st
        except Exception as e:
            log["errors"].append("%s: %s" % (name, str(e)[:200]))
    try:
        st, txt = fetch(SITE + "/", 60000)
        head = txt.split("</head>", 1)[0]
        save(base + "/home-head.html", head)
    except Exception as e:
        log["errors"].append("home: %s" % str(e)[:200])
    r = P.call("GET", P.API + "/pages?fetchBodies=true&status=live&status=draft&maxResults=50", tok)
    for p in r.get("items", []):
        rec = {k: p.get(k) for k in ("id", "title", "url", "status", "published", "updated", "content")}
        rec["sha"] = sha(p.get("content"))
        save("%s/pages/%s.json" % (base, p["id"]), rec)
        log["pages"].append({"id": p["id"], "title": p.get("title"), "url": p.get("url"), "sha": rec["sha"]})
    ids = list(dict.fromkeys(req.get("ids", [])))
    r = P.call("GET", P.API + "/posts?endDate=2023-01-01T00:00:00Z&status=live&maxResults=20&fetchBodies=false", tok)
    ids += [p["id"] for p in r.get("items", []) if p["id"] not in ids]
    for pid in ids:
        try:
            p = P.call("GET", P.API + "/posts/%s?view=ADMIN" % pid, tok)
            rec = {k: p.get(k) for k in ("id", "title", "url", "status", "labels", "published", "updated", "content")}
            rec["sha"] = sha(p.get("content"))
            save("%s/posts/%s.json" % (base, pid), rec)
            log["posts"].append({"id": pid, "title": p.get("title"), "url": p.get("url"),
                                 "published": p.get("published"), "sha": rec["sha"]})
        except Exception as e:
            log["errors"].append("post %s: %s" % (pid, str(e)[:200]))
        time.sleep(0.3)
    save(base + "/index.json", log)
    print("export: %d posts, %d pages, errors: %s" % (len(log["posts"]), len(log["pages"]), log["errors"]))


# ---------------------------------------------------------------- dry / live
def ld_blocks(h):
    """Every JSON-LD block of an HTML string, parsed (raises if one does not parse)."""
    out = []
    for m in P.LD_RE.finditer(h):
        out.append(json.loads(m.group(2)))
    return out


def ld_script(obj):
    txt = json.dumps(obj, ensure_ascii=False, indent=1)
    txt = re.sub(r"</(script)", r"<\\/\1", txt, flags=re.I).replace("<!--", "<\\u0021--")
    return '<script type="application/ld+json">\n%s\n</script>' % txt


def apply_edits(content, edits):
    h = content
    for e in edits:
        t = e["type"]
        if t == "replace":
            n = h.count(e["old"])
            if n != 1:
                raise ValueError("replace: النص القديم موجود %d مرة (لازم مرة وحدة): %s" % (n, e["old"][:80]))
            h = h.replace(e["old"], e["new"])
        elif t == "prepend":
            # after the status line when there is one, so it stays the very first line
            m = P.STATUS_RE.match(h)
            h = (h[:m.end()] + e["html"] + "\n" + h[m.end():]) if m else (e["html"] + "\n" + h)
        elif t == "append":
            h = h.rstrip() + "\n" + e["html"] + "\n"
        elif t == "jobposting":
            if any(P.is_jobposting(x) for x in ld_blocks(h)):
                h = P.drop_jobposting(h)
            h = h.rstrip() + "\n" + ld_script(e["data"]) + "\n"
        elif t == "status":
            h = P.with_status(h, e["text"])
        elif t == "drop_jobposting":
            h = P.drop_jobposting(h)
        elif t == "set":
            h = e["html"]
        else:
            raise ValueError("نوع تعديل غير معروف: " + t)
    return h


def check(item, old, new):
    errs = []
    try:
        blocks = ld_blocks(new)
    except Exception as e:
        return ["JSON-LD ما ينقرا: %s" % e]
    for jp in blocks:
        if P.is_jobposting(jp):
            for k in P.JP_REQUIRED:
                if P.blank(jp.get(k)):
                    errs.append("JobPosting ناقص: " + k)
            org = jp.get("hiringOrganization")
            if not isinstance(org, dict) or P.blank(org.get("name")):
                errs.append("JobPosting ناقص: hiringOrganization")
            if P.blank(jp.get("jobLocation")) and jp.get("jobLocationType") != "TELECOMMUTE":
                errs.append("JobPosting ناقص: jobLocation")
            vt = jp.get("validThrough")
            if isinstance(vt, str) and vt[:10] < P.riyadh_today():
                errs.append("validThrough منتهي")
            if any(P.PLACEHOLDER.search(s) for s in P.strings(jp)):
                errs.append("JobPosting فيه حقل من القالب ما تعبّى")
    if item["op"] == "post" and "اضغط هنا" in old and "اضغط هنا" not in new:
        errs.append("رابط «اضغط هنا» اختفى")
    def text_len(h):
        return len(re.sub(r"<script\b.*?</script\s*>", "", h, flags=re.S | re.I))
    if item["op"] == "post" and text_len(new) < text_len(old) * 0.8:
        errs.append("المحتوى الجديد أقصر بكثير من القديم")
    def holes(h):
        return len(P.PLACEHOLDER.findall(re.sub(r"<(script|style)\b.*?</\1\s*>", "", h, flags=re.S | re.I)))
    if holes(new) > (holes(old) if old is not new else 0):
        errs.append("فيه حقل من القالب ما تعبّى في النص")
    return errs


def verify(req):
    """After a live run: open each changed page as a visitor sees it and check the change shows (read only)."""
    plan = {(i.get("key") or i.get("id")): i for i in json.load(open("blog/seo-fix/plan.json", encoding="utf-8"))["items"]}
    res = json.load(open(OUT + "/live/results.json", encoding="utf-8"))
    out = {"at": now(), "items": []}
    for r in res["items"]:
        if r.get("status") != "done" or not r.get("url"):
            continue
        item, rec = plan.get(r["key"], {}), {"key": r["key"], "label": r.get("label"), "url": r["url"]}
        url = r["url"] + ("&" if "?" in r["url"] else "?") + "nocache=" + str(int(time.time()))
        for attempt in range(3):
            try:
                st, page = fetch(url)
                break
            except Exception as e:
                st, page = 0, ""
                rec["error"] = str(e)[:200]
                time.sleep(10 * (attempt + 1))
        rec["status"] = st
        blocks = []
        for m in P.LD_RE.finditer(page):
            try:
                blocks.append(json.loads(m.group(2)))
            except Exception:
                blocks.append("BAD")
        rec["jsonld_bad"] = blocks.count("BAD")
        rec["jobposting"] = sum(1 for b in blocks if P.is_jobposting(b))
        def words(h):
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)).split()
        checks = []
        for e in item.get("edits", []):
            if e["type"] == "replace":
                old_txt, new_w = " ".join(words(e["old"])), words(e["new"])
                # the first four words of the new text that the old text did not have
                for i in range(max(1, len(new_w) - 3)):
                    w = " ".join(new_w[i:i + 4])
                    if w not in old_txt:
                        checks.append(w)
                        break
            elif e["type"] == "status":
                checks.append(e["text"])
        page = " ".join(words(html.unescape(page)))
        if item.get("op") == "new_post":
            checks.append(item["title"])
        rec["shows"] = {c: (c in page) for c in checks if c}
        out["items"].append(rec)
        time.sleep(1)
    save(OUT + "/live/verify.json", out)
    print(json.dumps(out, ensure_ascii=False)[:4000])


def run_plan(tok, live, only=None):
    plan = json.load(open("blog/seo-fix/plan.json", encoding="utf-8"))
    if only:
        plan["items"] = [i for i in plan["items"] if (i.get("key") or i.get("id")) in only]
    tag = "live" if live else "dry"
    base = "%s/%s" % (OUT, tag)
    res_path = base + "/results.json"
    results = json.load(open(res_path, encoding="utf-8")) if (live and os.path.exists(res_path)) else {"items": []}
    done_keys = {r["key"] for r in results["items"] if r.get("status") == "done"}
    results["at"] = now()
    writes = 0
    titles = None
    for item in plan["items"]:
        key = item.get("key") or item.get("id")
        if key in done_keys:
            continue
        rec = {"key": key, "op": item["op"], "label": item.get("label", ""), "at": now()}
        try:
            if item["op"] in ("post", "page"):
                kind = "posts" if item["op"] == "post" else "pages"
                cur = P.call("GET", P.API + "/%s/%s?view=ADMIN" % (kind, item["id"]), tok)
                old = cur.get("content") or ""
                if sha(old) != item["sha"]:
                    raise ValueError("المحتوى تغيّر بعد النسخة الاحتياطية، ما تعدّل")
                new = apply_edits(old, item["edits"])
                errs = check(item, old, new)
                if errs:
                    raise ValueError("؛ ".join(errs))
                rec.update(url=cur.get("url"), before=sha(old), after=sha(new), title=cur.get("title"))
                save("%s/%s/%s.html" % (base, kind, item["id"]), new)
                diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                                    "before", "after", n=1))
                save("%s/%s/%s.diff" % (base, kind, item["id"]), diff)
                if new == old:
                    rec["status"] = "same"
                elif live:
                    if writes >= MAX_WRITES:
                        raise ValueError("وصلنا حد التعديلات لهالتشغيل")
                    P.call("PATCH", P.API + "/%s/%s" % (kind, item["id"]), tok, {"content": new})
                    writes += 1
                    back = P.call("GET", P.API + "/%s/%s?view=ADMIN" % (kind, item["id"]), tok)
                    got = back.get("content") or ""
                    ld_blocks(got)  # still parses after Blogger saved it
                    rec.update(status="done", saved=sha(got), saved_same=(got == new))
                else:
                    rec["status"] = "would-change"
            elif item["op"] == "new_post":
                if titles is None:
                    titles = P.existing_titles(tok)
                if item["title"] in titles or (item.get("latin_title") and item["latin_title"] in titles):
                    raise ValueError("فيه منشور بنفس العنوان")
                html = item["html"]
                errs = check(item, html, html)
                if errs:
                    raise ValueError("؛ ".join(errs))
                save("%s/new/%s.html" % (base, key), html)
                if not live:
                    rec["status"] = "would-publish"
                else:
                    if writes >= MAX_WRITES:
                        raise ValueError("وصلنا حد التعديلات لهالتشغيل")
                    latin = item.get("latin_title")
                    body = {"kind": "blogger#post", "title": latin or item["title"],
                            "content": html, "labels": item["labels"]}
                    p = P.call("POST", P.API + "/posts/?isDraft=true", tok, body)
                    writes += 1
                    rec.update(id=p["id"], status="draft")
                    titles.add(latin or item["title"])
                    # saved at once: if the run stops here, the record keeps the draft's id
                    results["items"] = [r for r in results["items"] if r["key"] != key] + [dict(rec)]
                    save(res_path, results)
                    p = P.call("POST", P.API + "/posts/%s/publish" % p["id"], tok)
                    rec.update(url=p.get("url", ""), status="live-latin" if latin else "done")
                    if latin:
                        p = P.call("PATCH", P.API + "/posts/%s" % rec["id"], tok, {"title": item["title"]})
                        if (p.get("title") or "").strip() != item["title"]:
                            raise ValueError("العنوان ما رجع عربي، يحتاج تعديل يدوي")
                        rec.update(status="done", url=p.get("url") or rec["url"],
                                   slug_ok=P.slug_in_url(p.get("url") or rec["url"], item["url_slug"]))
                    titles.add(item["title"])
            else:
                raise ValueError("عملية غير معروفة: " + item["op"])
        except Exception as e:
            rec.update(status="error", error=str(e)[:400])
            # keep the id of a draft an earlier attempt created, so it is never lost from the record
            prev = next((r for r in results["items"] if r["key"] == key and r.get("id")), None)
            if prev and not rec.get("id"):
                rec.update(id=prev["id"], url=prev.get("url", ""))
        print(key, rec.get("status"), rec.get("error", ""), rec.get("url", ""))
        results["items"] = [r for r in results["items"] if r["key"] != key] + [rec]
        save(res_path, results)
        time.sleep(1 if live else 0.2)
    print("%s: %d writes" % (tag, writes))


def heads(req):
    """The live <head> of a few public pages (title, meta description, canonical), read only."""
    out = {}
    for url in req.get("urls", []):
        for attempt in range(4):
            try:
                rq = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(rq, timeout=30) as r:
                    raw, ctype, final = r.read(400000), r.headers.get("Content-Type", ""), r.geturl()
                if "pdf" in ctype.lower() or raw[:5] == b"%PDF-":
                    out[url] = {"status": 200, "type": ctype, "final": final, "bytes": len(raw),
                                "pdf": raw[:5] == b"%PDF-",
                                "pdf_title": re.findall(rb"/Title\s*\(([^)]{0,200})\)", raw)[:1] and
                                re.findall(rb"/Title\s*\(([^)]{0,200})\)", raw)[0].decode("latin-1", "replace")}
                    break
                txt = raw.decode("utf-8", "replace")
                st = 200
                head = txt.split("</head>", 1)[0]
                body_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", " ", txt, flags=re.S | re.I)))
                out[url] = {"status": st, "type": ctype, "final": final,
                            "h1": [re.sub(r"<[^>]+>", "", h).strip()[:200] for h in re.findall(r"<h1[^>]*>(.*?)</h1>", txt, re.S)][:3],
                            "text": body_txt.strip()[:1500],
                            "title": re.findall(r"<title[^>]*>(.*?)</title>", head, re.S),
                            "description": re.findall(r"<meta[^>]+name=.description.[^>]*>", head),
                            "og": re.findall(r"<meta[^>]+property=.og:(?:title|description|site_name)[^>]*>", head),
                            "canonical": re.findall(r"<link[^>]+rel=.canonical.[^>]*>", head),
                            "ld_json": len(re.findall(r"application/ld\+json", txt))}
                break
            except Exception as e:
                out[url] = {"error": str(e)[:200]}
                time.sleep(15 * (attempt + 1))
    save(OUT + "/export/heads-%s.json" % re.sub(r"[^a-z0-9-]", "", req.get("name", "pages")), out)
    print(json.dumps(out, ensure_ascii=False)[:3000])


def main():
    req = json.load(open("blog/seo-fix/request.json", encoding="utf-8"))
    mode = os.environ.get("SEO_FIX_MODE") or req.get("mode")
    if mode == "heads":
        heads(req)
        return 0
    if mode == "verify":
        verify(req)
        return 0
    tok = P.token()
    if mode == "export":
        export(tok, req)
    elif mode == "dry":
        run_plan(tok, live=False, only=req.get("only"))
    elif mode == "live":
        run_plan(tok, live=True, only=req.get("only"))
        if req.get("verify"):
            time.sleep(20)  # let Blogger serve the new version
            verify(req)
    else:
        print("unknown mode", mode)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
