"""Options and input handling shared by command families."""

import json


def access_arguments(sub, *, required=False):
    sub.add_argument("--profile", dest="access_profile", required=required, help="Named local access profile")
    sub.add_argument("--profiles-dir", help="Private profile directory (default: v3 .magic-scraper/profiles)")


def network_arguments(sub):
    sub.add_argument("--allow-host", action="append", default=[], dest="allowed_hosts")
    sub.add_argument("--allow-private", action="store_true")
    sub.add_argument("--ignore-robots", action="store_true")


def model_limits(sub, model, *, integers, floats):
    for kind, names in ((int, integers), (float, floats)):
        for name in names:
            sub.add_argument(
                "--" + name.replace("_", "-"), type=kind, default=model.model_fields[name].default
            )


def read_small_json(path, label):
    if path.stat().st_size > 200_000:
        raise ValueError(f"{label} file exceeds 200 KB")
    return json.loads(path.read_text())


def print_complete(result):
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["status"] == "complete" else 2)
