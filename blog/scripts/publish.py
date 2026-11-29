#!/usr/bin/env python3
"""Bousla blog publisher (Blogger API v3) - runs inside GitHub Actions.

Reads blog/queue/<DATE>/*.json (posts that already PASSED the independent
reviewer in the Claude task), checks each one again (gate), publishes it,
and writes the result to blog/published/<DATE>.json.

No secret is ever stored in the repo: credentials come from the Actions
secrets BLOGGER_CLIENT_ID, BLOGGER_CLIENT_SECRET, BLOGGER_REFRESH_TOKEN.

Usage:
  python blog/scripts/publish.py --date 2026-11-28            # publish
  python blog/scripts/publish.py --date 2026-11-28 --draft    # test: drafts only
  python blog/scripts/publish.py --date 2026-11-28 --check    # gate only, no API call
  python blog/scripts/publish.py --export-feed                # write blog/feed/recent.json
"""
import argparse, glob, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

BLOG_ID = os.environ.get("BLOGGER_BLOG_ID") or "6757310118763951976"
API = "https://www.googleapis.com/blogger/v3/blogs/" + BLOG_ID

CATEGORY = {"قطاع خاص", "وظائف حكومية", "وظائف عسكرية", "تدريب منتهي بالتوظيف"}
CITY = {"الرياض", "جدة", "مكة المكرمة", "المدينة المنورة", "الدمام", "الخبر", "الجبيل",
        "الأحساء", "بريدة", "تبوك", "أبها", "جازان", "نجران", "حائل", "الطائف", "ينبع",
        "عدة مدن", "عن بعد"}
QUAL = {"ثانوية فأعلى", "دبلوم فأعلى", "بكالوريوس", "متوسطة فأعلى", "حسب الوظيفة"}
SECTOR = {"صحة", "ضيافة وفنادق", "تجزئة", "لوجستيات", "طاقة ومياه", "بنوك ومالية", "تقنية",
          "طيران", "صناعة ومقاولات", "تعليم وتدريب", "حج وعمرة", "أمن وحراسات"}
AGGREGATORS = ["wdeftksa", "itawteen", "alwdaif", "wazaef", "awamirtawzif", "ewdifh",
               "wazaefsaudi", "wzufa"]
JOB_SECTIONS = ["تفاصيل الإعلان", "الوظائف المتاحة", "الشروط", "طريقة التقديم", "وظائف مشابهة"]


def gate(post, date):
    """Same rules as the daily task. Returns a list of problems (empty = OK)."""
    errs = []
    t, h, labels = post.get("title", ""), post.get("html", ""), post.get("labels", [])
    reminder = post.get("reminder", False)
    if not post.get("review") == "PASS":
        errs.append("ما عليه PASS من المراجع المستقل")
    if not t.strip() or not h.strip():
        errs.append("العنوان أو المحتوى فاضي")
    if len(labels) < (2 if reminder else 3) or len(labels) > 5:
        errs.append("عدد التصنيفات غلط")
    cats = [l for l in labels if l in CATEGORY]
    if len(cats) != 1:
        errs.append("لازم تصنيف قسم واحد بالضبط")
    allowed = CATEGORY | CITY | QUAL | SECTOR | {"تذكير"}
    bad = [l for l in labels if l not in allowed]
    if bad:
        errs.append("تصنيف خارج القائمة: " + "، ".join(bad))
    if reminder and "تذكير" not in labels:
        errs.append("التذكير بدون تصنيف «تذكير»")
    if "اضغط هنا" not in h:
        errs.append("ما فيه رابط «اضغط هنا»")
    m = re.search(r"المصدر:([^<]*)", h)
    if not reminder:
        if not m:
            errs.append("ما فيه سطر المصدر")
        elif any(a in m.group(1).lower() for a in AGGREGATORS):
            errs.append("المصدر موقع تجميع")
        for s in JOB_SECTIONS:
            if s not in h:
                errs.append("ناقص قسم: " + s)
        if "آخر تحقق من رابط التقديم الرسمي" not in h:
            errs.append("ناقص سطر آخر تحقق")
    for href in re.findall(r'href="([^"]+)"', h):
        if any(a in href.lower() for a in AGGREGATORS):
            errs.append("رابط لموقع تجميع: " + href)
    desc = post.get("search_description", "")
    if not desc or len(desc.encode("utf-8")) > 145:
        errs.append("وصف البحث فاضي أو أطول من 145 بايت")
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', h, re.S):
        if reminder or "تدريب منتهي بالتوظيف" in labels:
            errs.append("JobPosting على تذكير أو برنامج تدريب")
        try:
            jp = json.loads(block)
        except Exception as e:
            errs.append("JSON-LD ما ينقرا: %s" % e)
            continue
        vt = jp.get("validThrough", "")
        if vt and vt[:10] < date:
            errs.append("validThrough منتهي")
    if post.get("deadline") and post["deadline"] < date:
        errs.append("آخر موعد فات")
    return errs


def token():
    # strip(): a value pasted with a trailing space or new line breaks the token call
    cid = os.environ["BLOGGER_CLIENT_ID"].strip()
    csec = os.environ["BLOGGER_CLIENT_SECRET"].strip()
    rtok = os.environ["BLOGGER_REFRESH_TOKEN"].strip()
    # Shape checks only (no value is printed), to tell a swapped or partial paste apart
    print("key shapes: client_id %s, client_secret %s, refresh_token %s" % (
        "ok" if re.fullmatch(r"\d+-[0-9a-z]+\.apps\.googleusercontent\.com", cid) else "UNEXPECTED",
        "ok" if csec.startswith("GOCSPX-") else "UNEXPECTED",
        "ok" if rtok.startswith("1//") else "UNEXPECTED"))
    data = urllib.parse.urlencode({
        "client_id": cid, "client_secret": csec, "refresh_token": rtok,
        "grant_type": "refresh_token"}).encode()
    try:
        with urllib.request.urlopen("https://oauth2.googleapis.com/token", data, timeout=30) as r:
            return json.load(r)["access_token"]
    except urllib.error.HTTPError as e:
        # Google's error body names the problem (invalid_client, invalid_grant...) and holds no secret
        raise RuntimeError("token %s %s" % (e.code, e.read().decode()[:300]))


def call(method, url, tok, body=None):
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + tok,
                                          "Content-Type": "application/json; charset=utf-8"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 2:
                time.sleep(20 * (attempt + 1))
                continue
            raise RuntimeError("%s %s" % (e.code, e.read().decode()[:300]))


def existing_titles(tok):
    """Titles of the latest 50 live posts + drafts, so a re-run never duplicates."""
    titles = set()
    for status in ("live", "draft"):
        r = call("GET", API + "/posts?maxResults=50&fetchBodies=false&view=ADMIN&status=" + status, tok)
        titles |= {p.get("title", "") for p in r.get("items", [])}
    return titles


def export_feed(tok):
    """Latest 150 live posts (title, url, labels, date, deadline) for the Claude task:
    the cloud cannot open the blog itself, so it reads this file for the 21-day
    duplicate check, "وظائف مشابهة" links and reminders."""
    # at least 150 posts, and back at least 22 days (the 21-day duplicate rule), at most 400
    items, page = [], ""
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 22 * 86400))
    while len(items) < 400:
        r = call("GET", API + "/posts?maxResults=50&status=live&fetchImages=false" + page, tok)
        for p in r.get("items", []):
            m = re.search(r"آخر موعد[^<]*</th>\s*<td[^>]*>(.*?)</td>", p.get("content", ""), re.S)
            items.append({"id": p["id"], "title": p.get("title", ""), "url": p.get("url", ""),
                          "labels": p.get("labels", []), "published": p.get("published", ""),
                          "deadline": re.sub("<[^>]+>", "", m.group(1)).strip() if m else ""})
        if not r.get("nextPageToken"):
            break
        if len(items) >= 150 and items[-1]["published"][:10] < cutoff:
            break
        page = "&pageToken=" + r["nextPageToken"]
    os.makedirs("blog/feed", exist_ok=True)
    json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "posts": items},
              open("blog/feed/recent.json", "w"), ensure_ascii=False, indent=1)
    print("feed:", len(items), "posts")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--export-feed", action="store_true", help="write blog/feed/recent.json")
    ap.add_argument("--draft", action="store_true", help="test mode: create drafts only")
    ap.add_argument("--check", action="store_true", help="gate only, no API call")
    a = ap.parse_args()
    if a.export_feed:
        export_feed(token()); return 0
    if not a.date:
        ap.error("--date is required")

    files = sorted(glob.glob("blog/queue/%s/*.json" % a.date))
    if not files:
        print("no queue for", a.date); return 0
    out_path = "blog/published/%s.json" % a.date
    done = json.load(open(out_path)) if os.path.exists(out_path) else {"date": a.date, "posts": []}
    # live / draft are done; an "error" that has an id is a draft stuck in Blogger: never retry it
    # automatically (a retry would duplicate it), a person publishes it from Blogger's drafts
    done_slugs = {p["slug"] for p in done["posts"]
                  if p.get("status") in ("live", "draft") or (p.get("status") == "error" and p.get("id"))}

    tok = None if a.check else token()
    seen = set() if a.check else existing_titles(tok)
    failed = 0
    def save():
        if not a.check:
            os.makedirs("blog/published", exist_ok=True)
            json.dump(done, open(out_path, "w"), ensure_ascii=False, indent=1)

    for f in files:
        slug = os.path.basename(f)[:-5]
        if slug in done_slugs:
            continue
        try:
            post = json.load(open(f))
        except Exception as e:
            post = {"_bad": "JSON ما ينقرا: %s" % e}
        if not isinstance(post, dict) or "_bad" in post or not post.get("title") or not post.get("html"):
            why = post.get("_bad") if isinstance(post, dict) and "_bad" in post else "الملف مو منشور (ما فيه title و html)"
            rec = {"slug": slug, "title": None, "status": "rejected", "errors": [why],
                   "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            failed += 1
            done["posts"] = [x for x in done["posts"] if x["slug"] != slug] + [rec]
            print(slug, "rejected", rec["errors"]); save()
            continue
        rec = {"slug": slug, "title": post.get("title")}
        errs = gate(post, a.date)
        if post.get("title") in seen:
            errs.append("منشور بنفس العنوان موجود")
        if errs:
            rec.update(status="rejected", errors=errs); failed += 1
        elif a.check:
            rec.update(status="ok")
            seen.add(post["title"])  # the gate also refuses a second file with the same title
        else:
            body = {"kind": "blogger#post", "title": post["title"], "content": post["html"],
                    "labels": post["labels"]}
            try:
                p = call("POST", API + "/posts/?isDraft=true", tok, body)
                rec.update(id=p["id"])
                seen.add(post["title"])  # a second file with the same title in this run is refused
                if not a.draft and not post.get("draft_only"):
                    p = call("POST", API + "/posts/%s/publish" % p["id"], tok)
                    rec.update(status="live")
                else:
                    rec.update(status="draft")
                rec.update(id=p["id"], url=p.get("url", ""))
            except Exception as e:
                rec.update(status="error", errors=[str(e)]); failed += 1
        rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        done["posts"] = [x for x in done["posts"] if x["slug"] != slug] + [rec]
        print(slug, rec["status"], rec.get("errors", ""))
        save()  # after every post, so a crash later keeps what was already published
        time.sleep(0 if a.check else 3)
    save()
    return 1 if failed and a.check else 0


if __name__ == "__main__":
    sys.exit(main())
