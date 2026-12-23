"""Pull daily metrics for the Mimosa Farmstay Facebook page and its ad spend.

Writes one JSON file per day into OUT_DIR, ready to be merged into the
"Theo dõi Page Facebook" artifact store at data/fb/days/<YYYY-MM-DD>.

Rules (agreed with the page owner):
  * reach      = page_total_media_view_unique (Meta "Viewers")
  * views      = page_media_view
  * engagement = page_post_engagements
  * posts      = posts published by the page, counted by Vietnam date
  * spend      = spend Meta reports for ads promoting the page in ad account
                 U.C 01, multiplied by the client rate SPEND_RATE (1.75).
                 Before SPEND_RULE_FROM, a figure typed on the owner's Page Pulse
                 site (SITE) is copied instead wherever the site has one.
                 A day listed in SPEND_OVERRIDES always takes the owner's figure.
  * msgContacts = people who sent the page a Messenger message that Vietnam day;
                 msgIds holds them as short salted hashes so any range can count
                 distinct people; msgNew = people whose first-ever message fell that day
  * comments   = comments by others (replies included) on the page's own posts
                 and on its ad posts in U.C 01, by Vietnam date

The Graph API token is injected by the network proxy; none is read here.

Usage: python3 -I fbsync/mimosa_sync.py OUT_DIR [DAYS]
"""
import collections
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

GRAPH = "https://graph.facebook.com/v23.0/"
PAGE_ID = "105457359048232"
AD_ACCOUNT = "act_2300827287005675"
SPEND_RATE = 1.75
SPEND_RULE_FROM = "2026-12-01"  # before this date the owner's site figure wins where one exists
SITE = "https://page-pulse-weekly-nov11.transonha-work.chatgpt.site"
# Billed figures the page owner set by hand; they win over every rule above and are never recomputed.
# Week 30/11-06/12/2026: owner set the week total to 1,780,000 VND, split by each day's share of Meta spend.
SPEND_OVERRIDES = {
    "2026-11-30": 334757, "2026-12-01": 334757, "2026-12-02": 239112, "2026-12-03": 239112,
    "2026-12-04": 239112, "2026-12-05": 239112, "2026-12-06": 154038,
}
HASH_SALT = "mimosa-farmstay/"  # people are stored only as short salted hashes of their page-scoped id
COMMENT_POST_LOOKBACK = 45  # count new comments on posts published up to this many days before the window
VN = dt.timezone(dt.timedelta(hours=7))
PACIFIC = dt.timezone(dt.timedelta(hours=-8))  # Facebook page insights days


def get(path, **query):
    url = path if path.startswith("http") else GRAPH + path + "?" + urllib.parse.urlencode(query)
    with urllib.request.urlopen(url, timeout=180) as resp:
        return json.load(resp)


def all_pages(path, **query):
    out, resp = [], get(path, **query)
    while True:
        out += resp.get("data", [])
        nxt = resp.get("paging", {}).get("next")
        if not nxt or not resp.get("data"):
            return out
        resp = get(nxt)


def page_metrics(days, since, page_token):
    fb_today = dt.datetime.now(PACIFIC).date().isoformat()
    until = dt.date.today() + dt.timedelta(days=1)
    metrics = {
        "reach": "page_total_media_view_unique",
        "views": "page_media_view",
        "engagement": "page_post_engagements",
    }
    for key, metric in metrics.items():
        resp = get(PAGE_ID + "/insights", metric=metric, period="day",
                   since=since.isoformat(), until=until.isoformat(), access_token=page_token)
        for v in resp["data"][0]["values"]:
            # end_time marks the end of the Facebook day, so the value belongs to the day before
            day = (dt.date.fromisoformat(v["end_time"][:10]) - dt.timedelta(days=1)).isoformat()
            if since.isoformat() <= day <= fb_today:
                days[day][key] = int(v["value"] or 0)

    start_ts = int(dt.datetime.combine(since, dt.time(), VN).timestamp())
    counts = collections.Counter()
    for post in all_pages(PAGE_ID + "/posts", fields="created_time", limit=100,
                          since=start_ts, access_token=page_token):
        created = dt.datetime.strptime(post["created_time"], "%Y-%m-%dT%H:%M:%S%z")
        counts[created.astimezone(VN).date().isoformat()] += 1
    for day in list(days):
        days[day]["posts"] = counts.get(day, 0)
    for day, n in counts.items():
        days[day]["posts"] = n


def ad_spend(days, since):
    page_of = {}
    for ad in all_pages(AD_ACCOUNT + "/ads", limit=200,
                        fields="id,creative{effective_object_story_id,object_story_spec}"):
        creative = ad.get("creative", {})
        story = creative.get("effective_object_story_id") or ""
        page_of[ad["id"]] = (creative.get("object_story_spec") or {}).get("page_id") or story.split("_")[0]
    spend = collections.defaultdict(float)
    time_range = json.dumps({"since": since.isoformat(), "until": dt.date.today().isoformat()})
    for row in all_pages(AD_ACCOUNT + "/insights", level="ad", fields="ad_id,spend",
                         time_increment=1, time_range=time_range, limit=500):
        if page_of.get(row["ad_id"]) == PAGE_ID:
            spend[row["date_start"]] += float(row["spend"])
    early = sorted(d for d in set(spend) | set(days) if d < SPEND_RULE_FROM)
    site = site_spend(early[0], min(early[-1], dt.date.today().isoformat())) if early else {}
    # Only the billed figure is stored: the raw Meta amount and the rate stay out of the shared tool.
    for day, value in spend.items():
        if day not in site:
            days[day].update(spend=round(value * SPEND_RATE), spendSource="facebook")
    for day, value in site.items():
        # before SPEND_RULE_FROM a figure on the owner's site wins, copied as is
        days[day].update(spend=int(value), spendSource="site")
    for day, value in SPEND_OVERRIDES.items():
        if day >= since.isoformat():
            days[day].update(spend=value, spendSource="owner")


def site_spend(start, end):
    """Ad spend the owner typed on the Page Pulse site, {day: amount}; days left blank are absent."""
    url = SITE + "/api/ads?" + urllib.parse.urlencode({"from": start, "to": end})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; mimosa-sync/1.0)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        ads = json.load(resp).get("ads") or {}
    return {day: v for day, v in ads.items() if start <= day <= end and isinstance(v, int) and v >= 0}


def vn_day(stamp):
    return dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").astimezone(VN).date().isoformat()


def person_key(psid):
    """Short salted hash: lets the tool count distinct people over any range without storing who they are."""
    return hashlib.sha256((HASH_SALT + psid).encode()).hexdigest()[:12]


def messaging(days, since, page_token):
    """Per Vietnam day: people who messaged the page (msgContacts, msgIds) and people messaging it for the first time ever (msgNew)."""
    start = since.isoformat()
    people = collections.defaultdict(set)
    new = collections.Counter()
    resp = get(PAGE_ID + "/conversations", fields="id,updated_time", platform="messenger", limit=100, access_token=page_token)
    convs = []
    while True:
        batch = resp.get("data", [])
        convs += [c for c in batch if vn_day(c["updated_time"]) >= start]
        nxt = resp.get("paging", {}).get("next")
        if not nxt or not batch or vn_day(batch[-1]["updated_time"]) < start:
            break
        resp = get(nxt)
    for conv in convs:
        msgs = all_pages(conv["id"] + "/messages", fields="created_time,from", limit=100, access_token=page_token)
        mine = [(vn_day(m["created_time"]), m["from"]["id"]) for m in msgs
                if (m.get("from") or {}).get("id") and m["from"]["id"] != PAGE_ID]
        if not mine:
            continue
        first = min(d for d, _ in mine)
        if first >= start:
            new[first] += 1
        for day, psid in mine:
            if day >= start:
                people[day].add(person_key(psid))
    today = dt.datetime.now(VN).date().isoformat()
    day = since
    while day.isoformat() <= today:
        d = day.isoformat()
        ids = sorted(people.get(d, ()))
        days[d].update(msgContacts=len(ids), msgIds=ids, msgNew=new.get(d, 0))
        day += dt.timedelta(days=1)


def comments(days, since, page_token):
    """Per Vietnam day: comments other people left on the page's posts and ad posts (replies included)."""
    start = since.isoformat()
    lookback = int(dt.datetime.combine(since - dt.timedelta(days=COMMENT_POST_LOOKBACK), dt.time(), VN).timestamp())
    count = collections.Counter()
    targets = {p["id"] for p in all_pages(PAGE_ID + "/posts", fields="id", since=lookback, limit=100, access_token=page_token)}
    # Ad posts of the page (often never shown on its timeline) carry most of the comments
    for ad in all_pages(AD_ACCOUNT + "/ads", fields="creative{effective_object_story_id}", limit=200):
        story = (ad.get("creative") or {}).get("effective_object_story_id") or ""
        if story.startswith(PAGE_ID + "_"):
            targets.add(story)
    for target in sorted(targets):
        try:
            found = all_pages(target + "/comments", fields="created_time,from", filter="stream", limit=100, access_token=page_token)
        except urllib.error.HTTPError as err:
            # One post Facebook cannot serve (deleted ad, transient 5xx) must not stop the whole sync
            print("skip comments of", target, err.code, file=sys.stderr)
            continue
        for c in found:
            day = vn_day(c["created_time"])
            if day >= start and (c.get("from") or {}).get("id") != PAGE_ID:
                count[day] += 1
    today = dt.datetime.now(VN).date().isoformat()
    day = since
    while day.isoformat() <= today:
        days[day.isoformat()]["comments"] = count.get(day.isoformat(), 0)
        day += dt.timedelta(days=1)


def main():
    out_dir = sys.argv[1]
    n_days = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    since = dt.date.today() - dt.timedelta(days=n_days)
    page_token = get(PAGE_ID, fields="access_token")["access_token"]  # kept in memory only

    days = collections.defaultdict(dict)
    page_metrics(days, since, page_token)
    ad_spend(days, since)
    messaging(days, since, page_token)
    comments(days, since, page_token)

    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    os.makedirs(out_dir, exist_ok=True)
    for day in sorted(days):
        row = dict(days[day], source="facebook", syncedAt=now)
        with open(os.path.join(out_dir, day + ".json"), "w") as fh:
            json.dump(row, fh)
        print(day, row)


if __name__ == "__main__":
    main()
