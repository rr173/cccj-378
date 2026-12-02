"""Runnable HTTP walk-through of the performance-release (演出版发布) workflow.

The orchestra needs every part score finalised together.  The leader:

1. creates a shared segment and two named scores (one referencing it);
2. opens a release plan naming the scores and one proofreading phrase per
   score, each phrase with a name, two endpoint character ids and a
   designated proofreader ``client_id``;
3. the proofreaders read their score version and sign the designated phrase;
4. the leader watches the phrase ranges / signature status;
5. a mid-work edit inside one phrase invalidates its signature (even after
   the text is restored via undo); the proofreader re-signs;
6. the leader publishes once and reads the frozen performance edition by its
   release number; repeating publish returns the same edition.

Run it with:

    python3 examples/release_workflow.py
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
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
        if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def cid(chars, glyph, occurrence=0):
    return [c["id"] for c in chars if c["ch"] == glyph][occurrence]


def print_plan(base, plan_id):
    _, plan = call(base, "GET", f"/plans/{plan_id}")
    for score in plan["scores"]:
        print(f"  score {score['score_id']} (read v{score['read_version']}, "
              f"now v{score['current_version']})")
        for ph in score["phrases"]:
            sig = ph["signature"]
            state = sig["status"] if sig else "unsigned"
            extra = f" ({sig['invalid_reason']})" if sig and sig["invalid"] else ""
            print(f"    - 乐句 {ph['phrase_id']} {ph['name']!r} "
                  f"range={ph['range']['text']!r} "
                  f"proofreader={ph['proofreader_id']} signature={state}{extra}")
    return plan


def main() -> int:
    server = Server().start()
    base = server.base_url
    try:
        # --- score setup: a shared motif and two part scores -------------
        call(base, "POST", "/segments/motif", {"text": "ABC"})
        call(base, "POST", "/scores/violin1", {"text": "xy"})
        call(base, "POST", "/scores/cello", {"text": "mn"})
        call(base, "POST", "/scores/violin1/bind",
             {"segment_id": "motif", "index": 1, "base_version": 0})
        call(base, "POST", "/scores/cello/bind",
             {"segment_id": "motif", "index": 2, "base_version": 0})

        violin = call(base, "GET", "/scores/violin1")[1]
        cello = call(base, "GET", "/scores/cello")[1]
        print(f"violin1 v{violin['version']}: {violin['text']!r}")
        print(f"cello   v{cello['version']}: {cello['text']!r}")

        # --- 1. the leader builds the fixed release plan -----------------
        # Phrase 1 spans a local char and the shared reference (x .. B).
        # Phrase 2 is a single character (the final local "n").
        status, plan = call(base, "POST", "/plans", {
            "plan_id": "rehearsal-2026-12",
            "leader_id": "conductor",
            "scores": [
                {"score_id": "violin1", "read_version": violin["version"],
                 "phrases": [{
                     "name": "呈示句·跨共享段",
                     "start_id": cid(violin["chars"], "x"),
                     "end_id": cid(violin["chars"], "B"),
                     "proofreader_id": "violin-proof"}]},
                {"score_id": "cello", "read_version": cello["version"],
                 "phrases": [{
                     "name": "收尾单音",
                     "start_id": cid(cello["chars"], "n"),
                     "end_id": cid(cello["chars"], "n"),
                     "proofreader_id": "cello-proof"}]}]})
        assert status == 200, plan
        pid = plan["plan_id"]
        p_violin = plan["scores"][0]["phrases"][0]["phrase_id"]
        p_cello = plan["scores"][1]["phrases"][0]["phrase_id"]
        print(f"\nplan {pid} created with {len(plan['scores'])} scores and "
              f"{sum(len(s['phrases']) for s in plan['scores'])} phrases")

        # --- 2. proofreaders sign against the versions they just read ----
        st, signed = call(base, "POST", f"/plans/{pid}/phrases/{p_violin}/sign",
                          {"client_id": "violin-proof",
                           "base_version": violin["version"]})
        assert st == 200, signed
        print("violin phrase signed:", signed["signature"]["span_text"],
              "at v", signed["signature"]["signed_version"])
        st, signed = call(base, "POST", f"/plans/{pid}/phrases/{p_cello}/sign",
                          {"client_id": "cello-proof",
                           "base_version": cello["version"]})
        assert st == 200, signed
        print("cello phrase signed:", signed["signature"]["span_text"],
              "at v", signed["signature"]["signed_version"])

        print("\nstatus before the rehearsal edit:")
        print_plan(base, pid)

        # --- 3. someone edits inside the violin phrase after signing ------
        # Delete the shared-segment character A (routed to the segment and
        # propagated to the main score).  The signature latches invalid.
        v_now = call(base, "GET", "/scores/violin1")[1]["version"]
        a_id = next(c["id"] for c in call(base, "GET", "/scores/violin1")[1]["chars"]
                    if c["ch"] == "A")
        st, edited = call(base, "POST", "/scores/violin1/edit", {
            "client_id": "arranger", "kind": "delete",
            "target_ids": [a_id], "count": 1, "base_version": v_now})
        assert st == 200, edited
        print(f"\nedit inside the violin phrase -> "
              f"{call(base, 'GET', '/scores/violin1')[1]['text']!r}")
        print_plan(base, pid)

        # Undo restores the same character id and content, but the latched
        # signature does not revive.
        v_now = call(base, "GET", "/scores/violin1")[1]["version"]
        call(base, "POST", "/segments/motif/undo",
             {"client_id": "arranger", "base_version":
              call(base, "GET", "/segments/motif")[1]["version"]})
        print("shared undo restored:",
              call(base, "GET", "/scores/violin1")[1]["text"])
        print_plan(base, pid)

        # Publishing now is refused and names the stuck phrase.
        st, blocked = call(base, "POST", f"/plans/{pid}/publish",
                           {"client_id": "conductor"})
        print(f"\npublish attempt -> HTTP {st} "
              f"({blocked['error']['code']})")
        for item in blocked["error"]["details"]["blocked"]:
            print(f"  stuck: {item['phrase_id']} {item['name']!r} "
                  f"reason={item['reason']}")

        # The proofreader re-reads the restored score and re-signs.
        violin = call(base, "GET", "/scores/violin1")[1]
        st, resigned = call(
            base, "POST", f"/plans/{pid}/phrases/{p_violin}/sign",
            {"client_id": "violin-proof", "base_version": violin["version"]})
        assert st == 200, resigned
        print("violin phrase re-signed at v",
              resigned["signature"]["signed_version"])

        # --- 4. the leader publishes the performance edition --------------
        st, release = call(base, "POST", f"/plans/{pid}/publish",
                           {"client_id": "conductor"})
        assert st == 200, release
        rid = release["release_id"]
        print(f"\npublished {rid} from plan {pid}")
        for score in release["scores"]:
            print(f"  {score['score_id']}: source v{score['source_version']} "
                  f"text={score['text']!r} chars={len(score['chars'])} "
                  f"refs={len(score['references'])}")
        for ph in release["phrases"]:
            sig = ph["signature"]
            print(f"  adopted {ph['phrase_id']} {ph['name']!r} "
                  f"signer={sig['client_id']} signed_v{sig['signed_version']} "
                  f"facts={len(sig['facts'])}")

        # Read it back by release number; a repeat publish returns the same.
        st, fetched = call(base, "GET", f"/releases/{rid}")
        assert st == 200 and fetched["release_id"] == rid
        st, again = call(base, "POST", f"/plans/{pid}/publish",
                         {"client_id": "conductor"})
        assert st == 200 and again["release_id"] == rid
        assert again["repeated"] is True
        print(f"\nGET /releases/{rid} OK; repeat publish returns {rid}")

        # Later changes to the main scores / shared source never rewrite it.
        seg_v = call(base, "GET", "/segments/motif")[1]["version"]
        call(base, "POST", "/segments/motif/edit",
             {"client_id": "late", "kind": "insert", "text": "!",
              "index": 0, "base_version": seg_v})
        st, frozen = call(base, "GET", f"/releases/{rid}")
        assert frozen["scores"][0]["text"] == "xABCy"
        print("later shared edit leaves the edition frozen at",
              frozen["scores"][0]["text"])
        print("\nworkflow complete.")
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
