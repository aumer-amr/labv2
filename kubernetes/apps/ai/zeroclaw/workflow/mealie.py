"""Fixed read-only inputs for the household's Sunday dinner preview."""

from datetime import datetime, timedelta
import json
import os
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from monitor import http

BASE = "http://mealie.home.svc.cluster.local:9000/api"
HOUSEHOLD = "122f92d6-d421-48da-8752-8856aa3caf00"


def get(path, **params):
    return http(BASE + path + ("?" + urlencode(params) if params else ""),
                token=os.environ["MEALIE_API_TOKEN"], timeout=10)


def pages(path, **params):
    rows = []
    for page in range(1, 21):
        data = get(path, page=page, perPage=50, **params)
        if data["page"] != page or not isinstance(data["items"], list):
            raise ValueError("Incomplete Mealie read")
        rows.extend(data["items"])
        if page >= data["total_pages"]:
            return rows
    raise ValueError("Mealie read exceeds the pilot limit")


def preview(today):
    account = get("/users/self")
    if account["email"].casefold() != "zeroclaw-mealie@aumer.dev" or account["admin"] is not False:
        raise ValueError("Unexpected Mealie identity")
    household = account["householdId"]
    if household != HOUSEHOLD:
        raise ValueError("Unexpected Mealie household")

    # Always preview the coming Monday through Sunday, including a manual run on a Monday.
    start = today + timedelta(days=7 - today.weekday())
    end = start + timedelta(days=6)
    plans = pages("/households/mealplans", start_date=(start - timedelta(days=14)).isoformat(),
                  end_date=end.isoformat(), include_week_entries="true")
    occupied, recent = set(), set()
    for entry in plans:
        if entry["householdId"] != household or entry["entryType"] != "dinner":
            continue
        first = datetime.fromisoformat(entry["date"]).date()
        last = datetime.fromisoformat(entry.get("endDate") or entry["date"]).date()
        if first < start and entry.get("recipeId"):
            recent.add(entry["recipeId"])
        day = max(first, start)
        while day <= min(end, last):
            occupied.add(day.isoformat())
            day += timedelta(days=1)

    recipes = []
    for row in pages("/recipes", households=household):
        name = row.get("name")
        if row.get("householdId") == household and isinstance(name, str) and 0 < len(name) <= 140 and name.isprintable():
            recipes.append((row["id"] in recent, name))
    recipes.sort()
    return {"start": start.isoformat(), "end": end.isoformat(), "already_planned": sorted(occupied),
            "recipes": [name for _, name in recipes[:25]]}


if __name__ == "__main__":
    print(json.dumps(preview(datetime.now(ZoneInfo("Europe/Amsterdam")).date()), ensure_ascii=False))
