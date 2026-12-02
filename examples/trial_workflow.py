"""Runnable end-to-end example of the trial-draft (试编稿) workflow.

It starts the local HTTP service, creates a named score with a shared
segment reference, opens a trial, edits the trial while the main score keeps
moving, previews the net changes, and merges a conflict-free selection into
the main score as one commit.

Run it with:

    python3 examples/trial_workflow.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otscore import Server  # noqa: E402


def call(base, method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def main() -> int:
    server = Server().start()
    base = server.base_url
    try:
        # A shared segment and a named score that references it in the middle.
        call(base, "POST", "/segments/seg", {"text": "ABC"})
        call(base, "POST", "/scores/sonata", {"text": "xy"})
        call(base, "POST", "/scores/sonata/bind",
             {"segment_id": "seg", "index": 1, "base_version": 0})
        score = call(base, "GET", "/scores/sonata")[1]
        print("main score at v%s: %r" % (score["version"], score["text"]))

        # 1. Open a trial from the current score version.
        _, opened = call(base, "POST", "/scores/sonata/trials",
                         {"client_id": "arranger",
                          "base_version": score["version"]})
        tid = opened["trial_id"]
        print("opened %s from score version %s"
              % (tid, opened["base_score_version"]))

        # 2. The main score keeps being edited while the trial is open.
        call(base, "POST", "/scores/sonata/edit", {
            "client_id": "conductor", "kind": "insert", "text": "P",
            "index": 0, "base_version": score["version"]})
        print("main score moved on: %r"
              % call(base, "GET", "/scores/sonata")[1]["text"])

        # 3. Trial edits: one local insert, one reference-internal rewrite.
        trial = call(base, "GET", f"/scores/sonata/trials/{tid}")[1]
        x_id = next(c["id"] for c in trial["chars"] if c["ch"] == "x")
        a_id = next(c["id"] for c in trial["chars"] if c["ch"] == "A")
        call(base, "POST", f"/scores/sonata/trials/{tid}/edit", {
            "client_id": "arranger", "kind": "insert", "text": "L",
            "left": x_id, "right": a_id})
        trial = call(base, "GET", f"/scores/sonata/trials/{tid}")[1]
        b_id = next(c["id"] for c in trial["chars"] if c["ch"] == "B")
        call(base, "POST", f"/scores/sonata/trials/{tid}/edit", {
            "client_id": "arranger", "kind": "replace", "text": "Q",
            "target_ids": [b_id], "count": 1})
        print("trial text now:   %r (main score and segment unchanged)"
              % call(base, "GET", f"/scores/sonata/trials/{tid}")[1]["text"])

        # 4. Preview the net changes against the current main score.
        _, preview = call(
            base, "POST", f"/scores/sonata/trials/{tid}/preview")
        print("preview against score v%s, trial v%s:"
              % (preview["score_version"], preview["trial_version"]))
        for item in preview["items"]:
            print("  - %s [%s] applicable=%s %s"
                  % (item["item_id"], item["kind"], item["applicable"],
                     item.get("conflict_reason") or ""))

        # 5. Merge every applicable item as one score commit, naming both
        #    versions the preview was prepared from.
        selected = preview["applicable_item_ids"]
        status, merged = call(
            base, "POST", f"/scores/sonata/trials/{tid}/merge", {
                "selected": selected,
                "score_version": preview["score_version"],
                "trial_version": preview["trial_version"]})
        print("merge status %s -> main score: %r (version %s)"
              % (status, merged["score"]["text"], merged["score"]["version"]))
        print("trial is now:",
              call(base, "GET", f"/scores/sonata/trials/{tid}")[1]["status"])
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
