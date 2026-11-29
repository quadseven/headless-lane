"""Create the lane's labels and starter issues, as the lane's own App.

    sudo sh -c 'set -a; . /etc/headless-lane.env; cd /opt/headless-lane && python3 -m deploy.seed'

Idempotent: an existing label or an open issue with the same title is skipped.
Starter issues are filed WITHOUT the lane label; add `lane:sprite` to one to
put it in the queue.
"""

from lane import config
from lane.github import GitHub

LABELS = {
    "lane:sprite": ("1d76db", "Queue for headless-lane"),
    "lane:claimed": ("fbca04", "headless-lane has claimed this issue"),
    "size:XS": ("c2e0c6", "A few lines"),
}

ISSUES = [
    ("thaw_days rounds a 13 lb turkey down instead of up",
     "`kitchen.turkey.thaw_days` should give one day per 4 lb, rounded **up**: a turkey "
     "that is not fully thawed is not ready.\n\n"
     "Today `thaw_days(13)` returns `3`. It should return `4`. Whole multiples of 4 "
     "(12 lb gives 3, 16 lb gives 4) must not change.\n\nSize: XS"),
    ("scale() crashes with ZeroDivisionError when a recipe has 0 servings",
     "`kitchen.recipes.scale(ingredients, 0, 8)` raises `ZeroDivisionError`. A recipe "
     "written for zero servings is a data error: raise `ValueError` with a message that "
     "names the bad value instead. Negative servings on either side are also a "
     "`ValueError`.\n\nSize: XS"),
    ("Add pie_slices(guests) for dessert planning",
     "Add `kitchen.pie.pie_slices(guests: int, slices_per_pie: int = 8) -> int` that "
     "returns how many whole pies to bake so every guest gets two slices. "
     "`pie_slices(9)` is `3`. Zero guests need zero pies; negative guests are a "
     "`ValueError`.\n\nSize: XS"),
]


def main():
    cfg = config.load()
    gh = GitHub(cfg.api, cfg.repo)
    gh.mint(cfg.app_id, cfg.installation_id, cfg.key_path)
    have = {lab["name"] for lab in gh.call("GET", f"/repos/{cfg.repo}/labels?per_page=100")}
    for name, (color, desc) in LABELS.items():
        if name not in have:
            gh.call("POST", f"/repos/{cfg.repo}/labels",
                    body={"name": name, "color": color, "description": desc})
            print("label", name)
    open_titles = {i["title"] for i in gh.call(
        "GET", f"/repos/{cfg.repo}/issues?state=open&per_page=100") if "pull_request" not in i}
    for title, body in ISSUES:
        if title in open_titles:
            continue
        issue = gh.call("POST", f"/repos/{cfg.repo}/issues",
                        body={"title": title, "body": body, "labels": ["size:XS"]})
        print("issue", issue["number"], title)


if __name__ == "__main__":
    main()
