#!/usr/bin/env python3
"""Bousla blog publisher (Blogger API v3) - runs inside GitHub Actions.

Reads blog/queue/<DATE>/*.json (posts that already PASSED the independent
reviewer in the Claude task), checks each one again (gate), publishes it,
and writes the result to blog/published/<DATE>.json.

Post template of 1 Dec 2026 (SEO plan, section «جاهز للتطبيق»), new posts only: a queue
file that carries "url_slug" follows it; older files publish as before. For every file, a
JobPosting loses the optional fields the ad did not give (validThrough, employmentType,
baseSalary) and a template field left unfilled is refused. A file with "url_slug":
- keeps its title to 60 characters and its search description to 155;
- gets its search description as the post's first paragraph (the API cannot set it);
- with the repo variable BOUSLA_LATIN_FIRST (off until one supervised trial; "trial" =
  the first such post of a run only, "1" = every one), is published first under its
  latin url_slug title, so Blogger builds a readable link from it, then its title is
  switched to the Arabic one (the link stays);
- gets no reminder post: on every live run its first line shows «باقي 3 أيام على الإغلاق
  (آخر يوم 5 ديسمبر)» … «آخر يوم للتقديم: 5 ديسمبر» from its "deadline", then «انتهى
  التقديم» with its JobPosting removed (posts.patch, never a delete).

No secret is ever stored in the repo: credentials come from the Actions
secrets BLOGGER_CLIENT_ID, BLOGGER_CLIENT_SECRET, BLOGGER_REFRESH_TOKEN.

Usage:
  python blog/scripts/publish.py --date 2026-11-28            # publish
  python blog/scripts/publish.py --date 2026-11-28 --draft    # test: drafts only
  python blog/scripts/publish.py --date 2026-11-28 --check    # gate only, no API call
  python blog/scripts/publish.py --export-feed                # write blog/feed/recent.json
"""
import argparse, datetime, glob, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
import html as htmllib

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

# Template of 1 Dec 2026 (see the top of this file)
TITLE_MAX = 60                      # «{الجهة} تعلن وظيفة {المسمى} لحملة {المؤهل} في {المدينة}»
DESC_MAX = 155                      # characters, files with url_slug (older files: 145 bytes)
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PLACEHOLDER = re.compile(r"\{[^{}]{1,80}\}")    # a template field left unfilled, e.g. {المدينة}
JP_OPTIONAL = ("validThrough", "employmentType", "baseSalary")   # dropped when the ad does not give them
JP_REQUIRED = ("title", "description", "datePosted")
LD_RE = re.compile(r'(<script\b[^>]*\btype=["\']application/ld\+json["\'][^>]*>)(.*?)(</script\s*>)',
                   re.S | re.I)
STATUS_RE = re.compile(r'<p\b[^>]*\bclass=["\']bousla-status["\'][^>]*>.*?</p>\n?', re.S | re.I)
AR_MONTHS = ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر",
             "أكتوبر", "نوفمبر", "ديسمبر")
LEFT_TEXT = {3: "باقي 3 أيام", 2: "باقي يومين", 1: "باقي يوم واحد"}
CLOSED_TEXT = "انتهى التقديم"
STATUS_STYLE = {
    "open": "background:#F4EBE0;border-right:4px solid #C9A063;padding:8px 12px;font-weight:bold",
    "closed": "background:#EEEEEE;border-right:4px solid #5C6860;padding:8px 12px;font-weight:bold;color:#5C6860"}
MAX_STATUS_PATCHES = 30             # per run, so a mistake can never touch many posts at once
STATUS_SECONDS = 120                # the status step never takes longer than this in one run
STATUS_GIVE_UP_DAYS = 7             # a post that keeps failing is left alone a week after its deadline
# Repo variable BOUSLA_LATIN_FIRST (passed by the workflow), off until one supervised trial:
# "trial" = the first new-template post of a run only, "1" = every one
LATIN_FIRST = os.environ.get("BOUSLA_LATIN_FIRST", "").strip().lower()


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
    new_tpl = "url_slug" in post
    if new_tpl:
        slug = post.get("url_slug")
        if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug) or len(slug) > 60:
            errs.append("url_slug لازم حروف لاتينية صغيرة وأرقام وشرطات، 60 حرف بالأكثر")
        if len(t.strip()) > TITLE_MAX:
            errs.append("العنوان أطول من %d حرف" % TITLE_MAX)
        if reminder:
            errs.append("ما فيه تدوينة تذكير بالقالب الجديد: النشر الآلي يحدّث أول سطر في التدوينة الأصلية")
        if post.get("deadline") and not valid_date(post["deadline"]):
            errs.append("آخر موعد مو تاريخ صحيح (YYYY-MM-DD)")
    if PLACEHOLDER.search(t):
        errs.append("العنوان فيه حقل من القالب ما تعبّى")
    desc = post.get("search_description", "")
    if not isinstance(desc, str):
        desc = ""
    if new_tpl:
        if not desc.strip() or len(desc.strip()) > DESC_MAX:
            errs.append("وصف البحث فاضي أو أطول من %d حرف" % DESC_MAX)
        elif PLACEHOLDER.search(desc):
            errs.append("وصف البحث فيه حقل من القالب ما تعبّى")
    elif not desc or len(desc.encode("utf-8")) > 145:
        errs.append("وصف البحث فاضي أو أطول من 145 بايت")
    for m in LD_RE.finditer(h):
        if reminder or "تدريب منتهي بالتوظيف" in labels:
            errs.append("JobPosting على تذكير أو برنامج تدريب")
        try:
            jp = json.loads(m.group(2))
        except Exception as e:
            errs.append("JSON-LD ما ينقرا: %s" % e)
            continue
        if not is_jobposting(jp):
            continue
        clean_jobposting(jp)  # checked as it will be sent
        for k in JP_REQUIRED:
            if blank(jp.get(k)):
                errs.append("JobPosting ناقص: " + k)
        org = jp.get("hiringOrganization")
        if not isinstance(org, dict) or blank(org.get("name")):
            errs.append("JobPosting ناقص: hiringOrganization")
        if blank(jp.get("jobLocation")) and jp.get("jobLocationType") != "TELECOMMUTE":
            errs.append("JobPosting ناقص: jobLocation")
        if any(PLACEHOLDER.search(s) for s in strings(jp)):
            errs.append("JobPosting فيه حقل من القالب ما تعبّى")
        vt = jp.get("validThrough", "")
        if isinstance(vt, str) and vt and vt[:10] < date:
            errs.append("validThrough منتهي")
        if new_tpl and isinstance(vt, str) and vt and not valid_date(vt[:10]):
            errs.append("validThrough مو تاريخ صحيح")
    if post.get("deadline") and post["deadline"] < date:
        errs.append("آخر موعد فات")
    return errs


def valid_date(s):
    """A real YYYY-MM-DD date (2026-11-31 is not)."""
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return False
    try:
        datetime.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def write_json(path, data):
    """Written whole or not at all, so a run stopped half way never leaves a broken file.
    The temporary file sits outside blog/published/ and blog/feed/, which the save step commits."""
    tmp = os.path.join(os.path.dirname(os.path.dirname(path)) or ".", ".%s.tmp" % os.path.basename(path))
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def blank(v):
    """Empty, or still a template placeholder such as {المدينة}."""
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip() or bool(PLACEHOLDER.search(v))
    if isinstance(v, (list, dict)):
        return not v
    return False


def strings(v):
    """Every text value inside a JSON value."""
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from strings(x)


def is_jobposting(v):
    return isinstance(v, dict) and v.get("@type") == "JobPosting"


def clean_jobposting(jp):
    """Drops the optional fields the ad did not give (empty or still a placeholder).
    Returns the names it dropped."""
    gone = []
    for k in JP_OPTIONAL:
        if k in jp and (blank(jp[k]) or any(PLACEHOLDER.search(s) for s in strings(jp[k]))):
            del jp[k]
            gone.append(k)
    return gone


def clean_ld(h):
    """The post HTML with each JobPosting cleaned; a block with nothing to drop stays byte for byte."""
    def fix(m):
        try:
            jp = json.loads(m.group(2))
        except Exception:
            return m.group(0)
        if not is_jobposting(jp) or not clean_jobposting(jp):
            return m.group(0)
        txt = re.sub(r"</(script)", r"<\\/\1", json.dumps(jp, ensure_ascii=False), flags=re.I)
        return m.group(1) + txt.replace("<!--", "<\\u0021--") + m.group(3)
    return LD_RE.sub(fix, h)


def drop_jobposting(h):
    """The post HTML without its JobPosting blocks (after the job closes); other blocks stay."""
    def fix(m):
        try:
            return "" if is_jobposting(json.loads(m.group(2))) else m.group(0)
        except Exception:
            return m.group(0)
    return LD_RE.sub(fix, h)


def build_content(post):
    """The HTML sent to Blogger. A new-template post (url_slug) gets its search description
    as its first paragraph (the Blogger API cannot set the search description)."""
    h = clean_ld(post["html"])
    d = post.get("search_description")
    if "url_slug" in post and not post.get("reminder") and isinstance(d, str) and d.strip():
        lead = "<p>%s</p>" % htmllib.escape(d.strip(), quote=False)
        if lead not in h:
            h = lead + "\n" + h
    return h


def latin_title(post):
    """The title of the first publish, from which Blogger builds the link."""
    return post["url_slug"].replace("-", " ")


def slug_in_url(url, slug):
    """Did Blogger build the link from the latin title? (it may shorten a long one)"""
    seg = urllib.parse.urlparse(url or "").path.rsplit("/", 1)[-1]
    seg = seg[:-5] if seg.endswith(".html") else seg
    return bool(seg) and seg.split("-")[0] == slug.split("-")[0]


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
    write_json("blog/feed/recent.json", {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "posts": items})
    print("feed:", len(items), "posts")


def riyadh_today():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))


def status_for(deadline, today):
    """The first line a post shows for its deadline; None while more than 3 days are left.
    Each line names the date, so it stays true between two runs."""
    d, t = datetime.date.fromisoformat(deadline), datetime.date.fromisoformat(today)
    left = (d - t).days
    if left < 0:
        return CLOSED_TEXT
    if left > 3:
        return None
    day = "%d %s" % (d.day, AR_MONTHS[d.month - 1]) + ("" if d.year == t.year else " %d" % d.year)
    if left == 0:
        return "آخر يوم للتقديم: %s" % day
    return "%s على الإغلاق (آخر يوم %s)" % (LEFT_TEXT[left], day)


def with_status(content, text):
    """The post HTML with its status line at the very top (added, or replaced in place);
    once closed, also without its JobPosting."""
    style = STATUS_STYLE["closed" if text == CLOSED_TEXT else "open"]
    line = '<p class="bousla-status" style="%s">%s</p>\n' % (style, htmllib.escape(text, quote=False))
    new, n = STATUS_RE.subn(lambda m: line, content, count=1)
    if not n:
        new = line + content
    return drop_jobposting(new) if text == CLOSED_TEXT else new


def update_status_lines(tok):
    """Reminders without reminder posts: the new-template posts this workflow published (their
    record in blog/published/ carries "deadline") get their first line updated from it. Older
    posts are never touched here. Never stops the run: the feed export and the save step come after it."""
    try:
        _update_status_lines(tok)
    except Exception as e:
        print("status lines stopped:", str(e)[:300])


def _update_status_lines(tok):
    today, todo = riyadh_today(), []
    give_up = (datetime.date.fromisoformat(today) - datetime.timedelta(days=STATUS_GIVE_UP_DAYS)).isoformat()
    for path in sorted(glob.glob("blog/published/*.json")):
        try:
            done = json.load(open(path))
        except Exception:
            continue
        for rec in done.get("posts", []):
            deadline = rec.get("deadline")  # only new-template posts carry it
            if rec.get("status") != "live" or not rec.get("id") or not valid_date(deadline):
                continue
            if rec.get("status_error") and deadline < give_up:
                continue  # kept failing for a week after its deadline: left to a person
            want = status_for(deadline, today)
            if want and rec.get("status_line") != want:
                todo.append((bool(rec.get("status_error")), deadline, path, rec["slug"], want))
    if not todo:
        print("status lines: nothing to change")
        return
    if tok is None:
        tok = token()
    start = time.time()
    # posts that failed before go last; then closed ones first
    for _, deadline, path, slug, want in sorted(todo)[:MAX_STATUS_PATCHES]:
        if time.time() - start > STATUS_SECONDS:
            print("status lines: time is up, the rest waits for the next run")
            break
        done = json.load(open(path))
        rec = next(r for r in done["posts"] if r.get("slug") == slug)
        try:
            p = call("GET", API + "/posts/%s?view=ADMIN" % rec["id"], tok)
            content = p.get("content") or ""
            # never write over a body that did not come back whole
            if p.get("id") != rec["id"] or "اضغط هنا" not in content:
                raise RuntimeError("محتوى التدوينة ما رجع كامل من Blogger، ما تعدّلت")
            if p.get("status") not in (None, "LIVE"):
                raise RuntimeError("التدوينة مو منشورة (%s)" % p.get("status"))
            new = with_status(content, want)
            if new != content:
                call("PATCH", API + "/posts/%s" % rec["id"], tok, {"content": new})
            rec.update(status_line=want, status_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            rec.pop("status_error", None)
            if want == CLOSED_TEXT:
                rec["closed_at"] = rec["status_at"]
                if '"JobPosting"' in new:  # the block came back in a shape this script does not know
                    rec["status_error"] = "انقفلت بس JobPosting ما انشال منها: يحتاج تعديل يدوي"
            print(slug, "status:", want, rec.get("status_error", ""))
        except Exception as e:
            rec["status_error"] = str(e)[:300]
            print(slug, "status error:", rec["status_error"])
        write_json(path, done)
        time.sleep(1)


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
        print("no queue for", a.date)
        if not a.check and not a.draft:
            update_status_lines(None)
        return 0
    out_path = "blog/published/%s.json" % a.date
    done = json.load(open(out_path)) if os.path.exists(out_path) else {"date": a.date, "posts": []}
    # live / draft are done; an "error" that has an id is a draft stuck in Blogger: never retry it
    # automatically (a retry would duplicate it), a person publishes it from Blogger's drafts
    done_slugs = {p["slug"] for p in done["posts"]
                  if p.get("status") in ("live", "draft") or (p.get("status") == "error" and p.get("id"))}

    tok = None if a.check else token()
    seen = set() if a.check else existing_titles(tok)
    failed = 0
    slug_on = True  # turned off for the rest of the run if Blogger does not build the link from a latin title
    def save():
        if not a.check:
            os.makedirs("blog/published", exist_ok=True)
            write_json(out_path, done)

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
        if "url_slug" in post and isinstance(post.get("deadline"), str) and post["deadline"]:
            rec["deadline"] = post["deadline"]  # new template: its first line comes from it
        errs = gate(post, a.date)
        if post.get("title") in seen:
            errs.append("منشور بنفس العنوان موجود")
        new_tpl = isinstance(post.get("url_slug"), str) and SLUG_RE.fullmatch(post["url_slug"])
        if new_tpl and latin_title(post) in seen:
            errs.append("فيه منشور ثاني بنفس url_slug")
        if errs:
            rec.update(status="rejected", errors=errs); failed += 1
        elif a.check:
            rec.update(status="ok")
            seen.add(post["title"])  # the gate also refuses a second file with the same title
            if new_tpl:
                seen.add(latin_title(post))
        else:
            go_live = not a.draft and not post.get("draft_only")
            latin = latin_title(post) if new_tpl and go_live and slug_on and LATIN_FIRST in ("1", "trial") else None
            if latin and LATIN_FIRST == "trial":
                slug_on = False  # trial: this post only, the rest of the run keeps the Arabic title
            body = {"kind": "blogger#post", "title": latin or post["title"],
                    "content": build_content(post), "labels": post["labels"]}
            stage = "insert"
            try:
                p = call("POST", API + "/posts/?isDraft=true", tok, body)
                seen.add(post["title"])  # a second file with the same title in this run is refused
                stage = "publish"
                # written at once: if the run stops half way, the next run sees the id and never duplicates it
                if latin:
                    seen.add(latin)
                    rec.update(latin_title=latin, errors=["المسودة باقية بالعنوان اللاتيني «%s»: بعد ما تنشرها "
                                                          "من Blogger غيّر عنوانها إلى «%s»" % (latin, post["title"])])
                else:
                    rec.update(errors=["وقف النشر بعد ما انخلقت المسودة"])
                rec.update(id=p["id"], status="error")
                done["posts"] = [x for x in done["posts"] if x["slug"] != slug] + [rec]
                save()
                if go_live:
                    p = call("POST", API + "/posts/%s/publish" % p["id"], tok)
                    rec["url"] = p.get("url", "")
                    if latin:
                        stage = "title"
                        rec["errors"] = ["انتشرت بالعنوان اللاتيني «%s»: غيّر عنوانها في Blogger إلى «%s»"
                                         % (latin, post["title"])]
                        save()
                        p = call("PATCH", API + "/posts/%s" % p["id"], tok, {"title": post["title"]})
                        if (p.get("title") or "").strip() == latin:
                            raise RuntimeError("Blogger رجّع العنوان اللاتيني")
                        rec["slug_ok"] = slug_in_url(p.get("url") or rec["url"], post["url_slug"])
                        if not rec["slug_ok"]:
                            slug_on = False  # the link did not come from it: plain titles for the rest of this run
                    rec.update(status="live")
                else:
                    rec.update(status="draft")
                rec.pop("errors", None)
                rec.update(id=p.get("id") or rec.get("id"), url=p.get("url") or rec.get("url", ""))
            except Exception as e:
                why = str(e) if stage == "insert" else "%s (%s)" % ((rec.get("errors") or ["وقف النشر في نصه"])[0], e)
                rec.update(status="error", errors=[why]); failed += 1
        rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        done["posts"] = [x for x in done["posts"] if x["slug"] != slug] + [rec]
        print(slug, rec["status"], rec.get("errors", ""))
        save()  # after every post, so a crash later keeps what was already published
        time.sleep(0 if a.check else 3)
    save()
    if not a.check and not a.draft:
        update_status_lines(tok)
    return 1 if failed and a.check else 0


if __name__ == "__main__":
    sys.exit(main())
