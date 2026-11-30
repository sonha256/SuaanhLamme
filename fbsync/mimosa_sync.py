"""Pull daily metrics for the Mimosa Farmstay Facebook page and its ad spend.

Writes one JSON file per day into OUT_DIR, ready to be merged into the
"Theo dõi Page Facebook" artifact store at data/fb/days/<YYYY-MM-DD>.

Rules (agreed with the page owner):
  * reach      = page_total_media_view_unique (Meta "Viewers")
  * views      = page_media_view
  * engagement = page_post_engagements
  * posts      = posts published by the page, counted by Vietnam date
  * spend      = spend Meta reports for ads promoting the page in ad account
                 U.C 01, multiplied by the client rate SPEND_RATE (1.75),
                 only for days from SPEND_RULE_FROM on (earlier spend is left untouched)

The Graph API token is injected by the network proxy; none is read here.

Usage: python3 -I fbsync/mimosa_sync.py OUT_DIR [DAYS]
"""
import collections
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request

GRAPH = "https://graph.facebook.com/v23.0/"
PAGE_ID = "105457359048232"
AD_ACCOUNT = "act_2300827287005675"
SPEND_RATE = 1.75
SPEND_RULE_FROM = "2026-12-01"  # the x1.75 rule applies from this date; November spend came from the owner's site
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
    for day, value in spend.items():
        if day < SPEND_RULE_FROM:
            continue  # spend before this date was taken from the owner's own site; never overwrite it
        days[day].update(spendMeta=round(value), spend=round(value * SPEND_RATE), spendRate=SPEND_RATE)


def main():
    out_dir = sys.argv[1]
    n_days = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    since = dt.date.today() - dt.timedelta(days=n_days)
    page_token = get(PAGE_ID, fields="access_token")["access_token"]  # kept in memory only

    days = collections.defaultdict(dict)
    page_metrics(days, since, page_token)
    ad_spend(days, since)

    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    os.makedirs(out_dir, exist_ok=True)
    for day in sorted(days):
        row = dict(days[day], source="facebook", syncedAt=now)
        with open(os.path.join(out_dir, day + ".json"), "w") as fh:
            json.dump(row, fh)
        print(day, row)


if __name__ == "__main__":
    main()
