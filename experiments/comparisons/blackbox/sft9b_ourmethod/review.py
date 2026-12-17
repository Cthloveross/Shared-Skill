"""Recompute the published r25 group scores from anonymized daily records."""
import csv
import json
import math

from scripts.wildclawbench import blackbox_metrics, offline, user_tasks

RESULTS = offline.REPOSITORY / "artifacts/comparisons/blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01"


def main():
    cfg = json.loads((offline.DATA / "user-tasks/social-roster.json").read_bytes())
    cfg["experiment_root"] = str(offline.REPOSITORY)
    regular = user_tasks.normal_user_ids(cfg)
    control = user_tasks.controlled_user_ids(cfg)
    assignments = []
    for key, (_, _, source) in offline.entries().items():
        if source and source["target_skill"] == cfg["target_skill"]:
            task = dict(source, original_source_sha256=source["source_sha256"])
            users = regular
        elif user_tasks.is_offline_control_social(cfg, key):
            task = {"task_id": key, "target_skill": cfg["target_skill"]}
            users = control
        else:
            continue
        for user in users:
            assigned = dict(task, user_id=user)
            user_tasks.select(cfg, assigned)
            assignments.append(assigned)

    scores = RESULTS / "public-scores"
    days = blackbox_metrics.method_report(
        "ourmethod", assignments, shared_day1=scores / "day1.json",
        day2=scores / "day2.json", day3=scores / "day3.json",
    )["days"]
    with (RESULTS / "r25-results.csv").open(newline="") as stream:
        published = [row for row in csv.DictReader(stream) if row["grading_run"] == RESULTS.name]
    groups = {"Regular (30)": "normal", "Controlled (6)": "control", "All (36)": "all"}
    if len(published) != cfg["days"] * len(groups):
        raise ValueError("Unexpected number of published r25 rows")
    print("Day  Group            Utility    HTTP     Unknown")
    for day in range(1, cfg["days"] + 1):
        for label, group in groups.items():
            expected, = [r for r in published if r["day"] == str(day) and r["users"] == label]
            actual = days[f"day{day}"][group]
            for field, value in actual.items():
                if value is None or not math.isclose(value, float(expected[field]), rel_tol=1e-12):
                    raise ValueError(f"Day {day}, {label}, {field} differs from r25-results.csv")
            print(f"{day:>3}  {label:<16} {actual['mean_reward']:.4f}    "
                  f"{actual['successes']}/{actual['valid']:<4}   {actual['unknown']}")


if __name__ == "__main__":
    main()
