#!/usr/bin/env python3
"""Runs a payer, a hop and a Mint in one process with file-backed meters.

    python3 test_bwkit.py

Covers: signing and tamper detection, the agreeing window, the two kinds of
disagreement and the rule that settles them, the clock rule, unknown and
badly signed senders, the outbox when the Mint is down, offline resolution
with `settle`, the monthly invoice, the status report, the hourly commitment
(the Merkle root, the ledger entry, /commitments, the report, `prove` and
`verify-proof`), the rebuild of the ledger from the parties' copies, and
the 0.3.0 profile: link announcements, the Steward's fee, the margin from
the announcement, patience, `proto`, the report's proof, and the vectors.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bwkit  # noqa: E402


class Lab:
    """Three nodes in temp dirs. Meters are JSON files the test moves by hand."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="bwkit-test-")
        self.mint = bwkit.Node(os.path.join(self.root, "mint"),
                               {"role": "mint", "name": "bw-mint", "price_usd_per_gb": 0.10})
        self.mint.keygen()
        self.mint_srv = self.mint.serve("127.0.0.1", 0, block=False)
        self.mint_url = "http://127.0.0.1:%d" % self.mint_srv.server_address[1]
        self.hop_meter = os.path.join(self.root, "hop-meter.json")
        self.hop = bwkit.Node(os.path.join(self.root, "hop"),
                              {"role": "hop", "name": "bw-forest", "iface": "file:" + self.hop_meter, "mint": self.mint_url})
        self.hop.keygen()
        self.hop_srv = self.hop.serve("127.0.0.1", 0, block=False)
        self.hop_url = "http://127.0.0.1:%d" % self.hop_srv.server_address[1]
        self.payer_meter = os.path.join(self.root, "payer-meter.json")
        self.payer = bwkit.Node(os.path.join(self.root, "payer"),
                                {"role": "payer", "name": "bw-house", "iface": "file:" + self.payer_meter,
                                 "hop_name": "bw-forest", "hop_url": self.hop_url, "mint": self.mint_url})
        self.payer.keygen()
        # everyone knows everyone, as the install step does it
        for n in (self.mint, self.hop, self.payer):
            n.peer_add("bw-house", self.payer.nym)
            n.peer_add("bw-forest", self.hop.nym)
        self.meters(0, 0)
        self.t = 1_800_000_000  # a fixed clock, so windows are exact
        self.hop_now = self.t
        orig_ack = self.hop.ack
        self.hop.ack = lambda env, now=None: orig_ack(env, self.hop_now)   # the hop's clock is ours
        self.payer.sample(self.t)
        self.hop.sample(self.t)

    def meters(self, payer_bytes, hop_bytes):
        with open(self.payer_meter, "w") as f:
            json.dump({"rx": payer_bytes // 2, "tx": payer_bytes - payer_bytes // 2}, f)
        with open(self.hop_meter, "w") as f:
            json.dump({"rx": hop_bytes - hop_bytes // 2, "tx": hop_bytes // 2}, f)

    def hour(self, payer_total, hop_total, skew=0):
        """Move the meters to cumulative totals and run the payer's hourly job."""
        self.meters(payer_total, hop_total)
        self.t += 3600
        self._patch_hop_clock(self.t)
        return self.payer.receipt_run(self.t + skew)

    def step(self, seconds, payer_total, hop_total):
        """A window shorter than an hour, as the forced tests make them: several in one hour."""
        self.meters(payer_total, hop_total)
        self.t += seconds
        self._patch_hop_clock(self.t)
        return self.payer.receipt_run(self.t)

    def _patch_hop_clock(self, t):
        self.hop_now = t

    def close(self):
        for srv in (self.mint_srv, self.hop_srv):
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(self.root)


def feed_server():
    """A stand-in for the status feed: records every POST (path, headers, parsed body) and answers 200 stored."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "agent": self.headers.get("User-Agent"),
                         "text": raw.decode(), "body": json.loads(raw)})
            data = b'{"stored": true, "received_at": 1}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen, "http://127.0.0.1:%d" % srv.server_address[1]


class Signing(unittest.TestCase):
    def test_sign_verify_and_tamper(self):
        priv = bwkit.Ed25519PrivateKey.generate()
        nym = bwkit.nym_of_pub(priv.public_key())
        r = {"payer": nym, "hop": nym, "hop_index": 1, "merkle_root": "0" * 64,
             "bytes": 12345, "t_first": 1, "t_last": 3601, "prev_sig": ""}
        sig = bwkit.sign_receipt(priv, r)
        self.assertTrue(bwkit.verify_receipt(nym, r, sig))
        r2 = dict(r, bytes=12346)
        self.assertFalse(bwkit.verify_receipt(nym, r2, sig))
        bent = ("B" if sig[0] != "B" else "C") + sig[1:]      # one character changed, never the same bytes
        self.assertFalse(bwkit.verify_receipt(nym, r, bent))
        # the canonical form is the Figure 2 tuple in order, so field order in the dict is irrelevant
        shuffled = {k: r[k] for k in reversed(bwkit.FIELDS)}
        self.assertEqual(bwkit.canon(r), bwkit.canon(shuffled))
        self.assertTrue(bwkit.canon(r).startswith(bwkit.DOMAIN))

    def test_check_receipt_rejects_bad_shapes(self):
        priv = bwkit.Ed25519PrivateKey.generate()
        nym = bwkit.nym_of_pub(priv.public_key())
        good = {"payer": nym, "hop": nym, "hop_index": 1, "merkle_root": "a" * 64,
                "bytes": 0, "t_first": 5, "t_last": 5, "prev_sig": ""}
        bwkit.check_receipt(good)
        for bad in (dict(good, extra=1), dict(good, bytes=-1), dict(good, bytes=True), dict(good, t_first=6),
                    dict(good, merkle_root="zz"), dict(good, hop_index=0), dict(good, payer="rsa:abc")):
            with self.assertRaises(ValueError):
                bwkit.check_receipt(bad)


class Windows(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_agreeing_window_settles(self):
        out = self.lab.hour(1_000_000, 1_000_000)
        self.assertEqual(out["receipt"]["receipt"]["bytes"], 1_000_000)
        self.assertEqual(out["ack"]["receipt"]["bytes"], 1_000_000)
        self.assertEqual(out["ack"]["receipt"]["prev_sig"], out["receipt"]["sig"])
        self.assertEqual(out["left"], 0)
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]
        self.assertEqual(len(s), 1)
        self.assertEqual(s[0]["status"], "settled")
        self.assertEqual(s[0]["settled_bytes"], 1_000_000)
        self.assertAlmostEqual(s[0]["amount_usd"], 0.0001)
        kinds = [e["kind"] for e in self.lab.mint.ledger_lines()]
        self.assertEqual(kinds, ["receipt", "ack", "settlement", "commitment"])

    def test_small_skew_still_agrees(self):
        out = self.lab.hour(100_000_000, 100_000_000 - 500_000)   # half a megabyte of in-flight packets
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][0]
        self.assertEqual(s["status"], "settled")
        self.assertEqual(s["settled_bytes"], 100_000_000 - 500_000)

    def test_hop_under_counts_is_disputed_and_settles_at_hop(self):
        out = self.lab.hour(50_000_000, 20_000_000)
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][0]
        self.assertEqual(s["status"], "disputed")
        self.assertEqual(s["payer_bytes"], 50_000_000)
        self.assertEqual(s["hop_bytes"], 20_000_000)
        self.assertEqual(s["settled_bytes"], 20_000_000)

    def test_hop_over_counts_is_disputed_and_settles_at_payer(self):
        out = self.lab.hour(50_000_000, 80_000_000)
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][0]
        self.assertEqual(s["status"], "disputed")
        self.assertEqual(s["settled_bytes"], 50_000_000)

    def test_counter_reset_on_hop(self):
        self.lab.hour(10_000_000, 10_000_000)
        # the hop's interface restarted mid-window: its counters start over
        self.lab.meters(30_000_000, 0)
        with open(self.lab.hop_meter, "w") as f:
            json.dump({"rx": 3_000_000, "tx": 3_000_000}, f)
        self.lab.t += 3600
        self.lab._patch_hop_clock(self.lab.t)
        out = self.lab.payer.receipt_run(self.lab.t)
        self.assertTrue(out["ack"]["meter"]["reset"])
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual(s["payer_bytes"], 20_000_000)
        self.assertEqual(s["hop_bytes"], 6_000_000)
        self.assertEqual(s["status"], "disputed")
        self.assertEqual(s["settled_bytes"], 6_000_000)

    def test_clock_rule_hop_declines(self):
        out = self.lab.hour(1_000_000, 1_000_000, skew=12)
        self.assertIsNone(out["ack"])
        entries = self.lab.mint.ledger_lines()
        self.assertEqual([e["kind"] for e in entries], ["receipt"])
        no_ack, no_receipt = self.lab.mint.pending()
        self.assertEqual(len(no_ack), 1)
        # within tolerance it goes through
        out = self.lab.hour(2_000_000, 2_000_000, skew=4)
        self.assertIsNotNone(out["ack"])

    def test_unknown_and_badly_signed_senders(self):
        out = self.lab.hour(1_000, 1_000)
        env = out["receipt"]
        tampered = json.loads(json.dumps(env))
        tampered["receipt"]["bytes"] += 1
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", tampered)
        self.assertEqual(status, 400)
        self.assertIn("signature", body["error"])
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", env)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "duplicate")
        stranger = bwkit.Node(os.path.join(self.lab.root, "stranger"),
                              {"role": "payer", "name": "x", "iface": "file:" + self.lab.payer_meter,
                               "hop_name": "bw-forest", "hop_url": self.lab.hop_url, "mint": self.lab.mint_url})
        stranger.keygen()
        stranger.peer_add("bw-forest", self.lab.hop.nym)
        stranger.sample(self.lab.t)
        senv = stranger.make_receipt(self.lab.t + 3600)
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", senv)
        self.assertEqual(status, 403)
        status, body = bwkit.http_post(self.lab.hop_url + "/ack", senv)
        self.assertEqual(status, 403)

    def test_outbox_survives_mint_outage(self):
        self.lab.mint_srv.shutdown()
        self.lab.mint_srv.server_close()
        out = self.lab.hour(5_000_000, 5_000_000)
        self.assertEqual(out["left"], 2)   # receipt and ack wait on the payer
        self.assertEqual(len(os.listdir(self.lab.hop.path("outbox"))), 1)   # the hop's copy of its ack waits too
        self.lab.mint_srv = self.lab.mint.serve("127.0.0.1", self.lab.mint_srv.server_address[1], block=False)
        sent, left = self.lab.payer.flush()
        self.assertEqual((sent, left), (2, 0))
        sent, left = self.lab.hop.flush()
        self.assertEqual((sent, left), (1, 0))   # a duplicate for the Mint, moved to sent all the same
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]
        self.assertEqual(len(s), 1)

    def test_two_flushers_of_one_outbox_do_not_trip_on_each_other(self):
        # the radio sidecar's sweep and `bwkit receipt` flush the payer's outbox from two processes (Nov 1, 2026):
        # the other one moves the file after the Mint has taken it, and this one must not raise over the missing file
        self.lab.mint_srv.shutdown()
        self.lab.mint_srv.server_close()
        self.lab.hour(5_000_000, 5_000_000)
        self.lab.mint_srv = self.lab.mint.serve("127.0.0.1", self.lab.mint_srv.server_address[1], block=False)
        payer, real_post = self.lab.payer, bwkit.http_post
        names = sorted(os.listdir(payer.path("outbox")))

        def other_flusher_wins(url, env):
            status, body = real_post(url, env)
            for name in names:                                   # the other process moves what it posted, too
                if name in os.listdir(payer.path("outbox")):
                    os.replace(payer.path("outbox", name), payer.path("sent", name))
                    break
            return status, body
        with mock.patch.object(bwkit, "http_post", other_flusher_wins):
            sent, left = payer.flush()
        self.assertEqual((sent, left), (2, 0))
        self.assertEqual(sorted(os.listdir(payer.path("sent"))), names)
        self.assertEqual(len([e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]), 1)

    def test_ack_before_receipt_still_settles(self):
        # the hop's own copy reaches the Mint first; the Mint pairs them when the receipt arrives
        self.lab.hour(1_000, 1_000)
        self.lab.meters(3_000, 3_000)
        env = self.lab.payer.make_receipt(self.lab.t + 3600)
        self.lab._patch_hop_clock(self.lab.t + 3600)
        ack = self.lab.hop.ack(env)
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", ack)
        self.assertEqual(status, 200)
        self.assertEqual(body["settlements"], [])
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", env)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["settlements"]), 1)
        self.assertEqual(body["settlements"][0]["settled_bytes"], 2_000)

    def test_offline_resolution_matches_the_mint(self):
        out = self.lab.hour(50_000_000, 80_000_000)
        s_mint = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][0]
        s_here = bwkit.resolve(out["receipt"], out["ack"], 0.10, now=s_mint["t"])
        self.assertEqual(s_here, s_mint)
        # and the command line does the same from two files
        rp, ap = os.path.join(self.lab.root, "r.json"), os.path.join(self.lab.root, "a.json")
        with open(rp, "w") as f:
            json.dump(out["receipt"], f)
        with open(ap, "w") as f:
            json.dump(out["ack"], f)
        self.assertEqual(bwkit.main(["verify", rp, ap]), 0)
        self.assertEqual(bwkit.main(["settle", rp, ap]), 0)
        with open(ap) as f:
            forged = json.load(f)
        forged["receipt"]["bytes"] = 1
        with open(ap, "w") as f:
            json.dump(forged, f)
        self.assertEqual(bwkit.main(["verify", ap]), 1)

    def test_invoice_sums_a_month(self):
        self.lab.hour(1_000_000_000, 1_000_000_000)
        self.lab.hour(3_000_000_000, 2_000_000_000)
        import time
        month = time.strftime("%Y-%m", time.localtime(self.lab.t))
        inv = self.lab.invoice = self.lab.mint.invoice(month)
        o = inv[(self.lab.payer.nym, self.lab.hop.nym)]
        self.assertEqual(o["windows"], 2)
        self.assertEqual(o["disputed"], 1)
        self.assertEqual(o["settled_bytes"], 2_000_000_000)
        self.assertAlmostEqual(o["amount_usd"], 0.2)

    def test_mint_index_survives_restart(self):
        self.lab.hour(1_000, 1_000)
        fresh = bwkit.Node(self.lab.mint.dir, self.lab.mint.config)
        fresh.load_index()
        self.assertEqual(len(fresh.index["settled"]), 1)
        self.assertEqual(fresh.pending(), ([], []))


class RepeatedAsk(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_a_repeated_ack_request_returns_the_held_ack(self):
        """A receipt presented twice (a retry over HTTP, or once by HTTP and once by radio) gets the one ack the hop
        signed, not a second one with a second count, which the Mint would refuse as a replay."""
        self.lab.hour(1_000, 1_000)
        env = json.loads(open(self.lab.payer.path("receipts.jsonl")).read().splitlines()[-1])
        first = json.loads(open(self.lab.hop.path("acks.jsonl")).read().splitlines()[-1])
        again = self.lab.hop.ack(env)
        self.assertEqual(again["sig"], first["sig"])
        self.assertEqual(len(open(self.lab.hop.path("acks.jsonl")).read().splitlines()), 1)
        status, body = bwkit.http_post(self.lab.hop_url + "/ack", env)      # over HTTP too
        self.assertEqual((status, body["sig"]), (200, first["sig"]))
        self.lab.meters(5_000, 5_000)
        self.lab.t += 3600
        self.lab._patch_hop_clock(self.lab.t)
        self.lab.payer.receipt_run(self.lab.t)                                # the next window is new and gets its own ack
        self.assertEqual(len(open(self.lab.hop.path("acks.jsonl")).read().splitlines()), 2)


class StatusReport(unittest.TestCase):
    """The Mint's summary for the status page: names and roles, nothing about the network."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_report_summarises_the_ledger_by_name(self):
        self.lab.hour(1_000_000, 1_000_000)                  # agreeing window
        self.lab.hour(3_000_000, 2_000_000)                  # the hop under-counts: disputed, settled at 1 MB
        rep = self.lab.mint.status_report(now=self.lab.t + 60, service=True)
        self.assertEqual(rep["generated_at"], self.lab.t + 60)
        self.assertEqual([n["name"] for n in rep["nodes"]], ["bw-house", "bw-forest", "bw-mint"])
        by = {n["name"]: n for n in rep["nodes"]}
        self.assertEqual(by["bw-house"]["role"], "payer")
        self.assertEqual(by["bw-forest"]["role"], "hop")
        self.assertEqual(by["bw-mint"]["role"], "mint")
        self.assertEqual(rep["prepaid"], {})                 # no deposit, no lock: the prepayment book is empty (Section 16)
        self.assertEqual(by["bw-house"]["receipts"], 2)
        self.assertEqual(by["bw-house"]["window_bytes"], 2_000_000)
        self.assertEqual((by["bw-house"]["window_t_first"], by["bw-house"]["window_t_last"]), (self.lab.t - 3600, self.lab.t))
        self.assertEqual(by["bw-forest"]["receipts"], 2)
        self.assertEqual(by["bw-forest"]["window_bytes"], 1_000_000)
        self.assertEqual(by["bw-mint"]["receipts"], 4)
        self.assertEqual(by["bw-mint"]["window_bytes"], 1_000_000)   # the settled count
        for name in ("bw-house", "bw-forest", "bw-mint"):
            self.assertEqual((by[name]["windows"], by[name]["disputed"]), (2, 1), name)
            self.assertIsNotNone(by[name]["last_receipt"])
        self.assertEqual(rep["ledger"], {"receipts": 2, "acks": 2, "settlements": 2, "disputed": 1,
                                         "receipts_without_ack": 0, "acks_without_receipt": 0})
        self.assertIs(rep["service"], True)
        self.assertIsNotNone(rep["since"])
        # the running totals: what each signed, counted or settled
        self.assertEqual((by["bw-house"]["total_bytes"], by["bw-forest"]["total_bytes"], by["bw-mint"]["total_bytes"]),
                         (3_000_000, 2_000_000, 2_000_000))
        # the history: both windows, oldest first, with the settlement on each
        h = by["bw-house"]["history"]
        self.assertEqual([(w["t_first"], w["t_last"], w["bytes"], w["settled_bytes"], w["disputed"]) for w in h],
                         [(self.lab.t - 7200, self.lab.t - 3600, 1_000_000, 1_000_000, False),
                          (self.lab.t - 3600, self.lab.t, 2_000_000, 1_000_000, True)])
        self.assertEqual([w["bytes"] for w in by["bw-forest"]["history"]], [1_000_000, 1_000_000])
        self.assertEqual([(w["bytes"], w["disputed"]) for w in by["bw-mint"]["history"]], [(1_000_000, False), (1_000_000, True)])
        # no lock was held for either window: each settled on credit, and every node's history says so (Section 16)
        for name in ("bw-house", "bw-forest", "bw-mint"):
            self.assertEqual([w["covered"] for w in by[name]["history"]], [False, False], name)
            self.assertEqual(set(by[name]["history"][0]), {"t_first", "t_last", "bytes", "settled_bytes", "disputed", "covered"}, name)
        text = json.dumps(rep)
        self.assertNotIn("127.0.0.1", text)                  # names, roles and signed records; never an address
        bwkit.assert_public(text)
        self.assertEqual(rep["commitment"]["mint"], self.lab.mint.nym)   # the Mint's NYM, so a browser can check the root

    def test_report_before_any_receipt_lists_the_peers(self):
        rep = self.lab.mint.status_report(now=self.lab.t)
        by = {n["name"]: n for n in rep["nodes"]}
        self.assertEqual(set(by), {"bw-house", "bw-forest", "bw-mint"})
        self.assertEqual(by["bw-house"]["role"], "peer")       # no receipt yet, so no role known
        self.assertIsNone(by["bw-house"]["last_receipt"])
        self.assertIsNone(by["bw-mint"]["window_bytes"])
        self.assertEqual((by["bw-mint"]["history"], by["bw-mint"]["total_bytes"]), ([], 0))
        self.assertEqual(rep["ledger"]["settlements"], 0)
        self.assertIsNone(rep["since"])

    def test_history_is_the_last_twelve_hours_and_an_unsettled_window_says_so(self):
        for i in range(14):
            self.lab.hour((i + 1) * 1000, (i + 1) * 1000)
        rep = self.lab.mint.status_report(now=self.lab.t + 5)
        by = {n["name"]: n for n in rep["nodes"]}
        h = by["bw-house"]["history"]
        self.assertEqual(len(h), bwkit.HISTORY_HOURS)
        cut = (self.lab.t // 3600 - (bwkit.HISTORY_HOURS - 1)) * 3600
        self.assertGreaterEqual(h[0]["t_last"], cut)
        self.assertLess(h[0]["t_last"] - 3600, cut)              # the one before it fell off
        self.assertEqual(h[-1]["t_last"], self.lab.t)
        self.assertEqual(by["bw-house"]["total_bytes"], 14 * 1000)
        self.assertEqual(len(by["bw-mint"]["history"]), bwkit.HISTORY_HOURS)
        # a receipt the hop never acked: on the ledger, in the history, unsettled
        self.lab.hop_srv.shutdown()
        self.lab.hop_srv.server_close()
        self.lab.hour(15 * 1000, 15 * 1000)
        rep = self.lab.mint.status_report(now=self.lab.t + 5)
        by = {n["name"]: n for n in rep["nodes"]}
        last = by["bw-house"]["history"][-1]
        self.assertEqual((last["bytes"], last["settled_bytes"], last["disputed"]), (1000, None, None))
        self.assertIsNone(last["covered"])                       # no settlement is held, so neither covered nor on credit
        self.assertIs(by["bw-house"]["history"][-2]["covered"], False)
        self.assertEqual(rep["ledger"]["receipts_without_ack"], 1)
        self.lab.hop_srv = self.lab.hop.serve("127.0.0.1", 0, block=False)   # so close() has something to shut down

    def test_report_skips_a_half_written_last_line(self):
        self.lab.hour(1_000, 1_000)
        with open(self.lab.mint.path("ledger.jsonl"), "a") as f:
            f.write('{"kind": "receipt", "from": "bw-ho')
        rep = self.lab.mint.status_report(now=self.lab.t)
        self.assertEqual(rep["ledger"]["settlements"], 1)
        with self.assertRaises(ValueError):
            bwkit.Node(self.lab.mint.dir, self.lab.mint.config).load_index()

    def test_status_record_is_signed_by_the_mint(self):
        self.lab.hour(1_000, 1_000)
        rec = self.lab.mint.status_record(now=self.lab.t + 60, service=True)
        self.assertEqual((rec["kind"], rec["proto"], rec["mint"]), ("status", 1, self.lab.mint.nym))
        self.assertEqual(len(rec["sig"]), 86)
        self.assertTrue(bwkit.verify_status(rec))
        self.assertTrue(bwkit.status_canon(rec).startswith(b"bandwidthswap/status/v1\n{"))
        self.assertNotIn(b'"sig"', bwkit.status_canon(rec))
        body = {k: v for k, v in rec.items() if k != "sig"}
        self.assertEqual(rec["sig"], bwkit.sign_status(self.lab.mint.priv, body))
        # what JSON carries round-trips: the signature holds on the parsed text, floats and all
        self.assertTrue(bwkit.verify_status(json.loads(json.dumps(rec))))
        flipped = bytearray(bwkit.b64u_dec(rec["sig"]))
        flipped[0] ^= 0x01                                                 # a flipped bit, never a no-op (zeroing the last byte was one in 256 runs)
        for tamper in ({"generated_at": rec["generated_at"] + 1}, {"mint": self.lab.hop.nym}, {"sig": bwkit.b64u(bytes(flipped))}):
            bad = dict(rec)
            bad.update(tamper)
            self.assertFalse(bwkit.verify_status(bad), tamper)
        with self.assertRaises(SystemExit):
            self.lab.payer.status_record()          # only the Mint reports

    def test_report_posts_the_signed_record_without_a_token(self):
        srv, seen, base = feed_server()
        try:
            self.lab.hour(1_000, 1_000)
            status, body = self.lab.mint.report(base + "/report", now=self.lab.t)
            self.assertEqual((status, body), (200, {"stored": True, "received_at": 1}))
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["path"], "/report")
            self.assertIsNone(seen[0]["auth"])                               # the record is its own credential
            self.assertEqual(seen[0]["agent"], "bwkit/" + bwkit.VERSION)     # Python's default is refused at the edge
            posted = seen[0]["body"]
            self.assertTrue(bwkit.verify_status(posted))
            self.assertEqual(posted["generated_at"], self.lab.t)
            self.assertEqual(len(posted["nodes"]), 3)
            self.assertIn(posted["service"], (True, False))                  # the test Mint serves on a port, so it was checked
            self.assertEqual(self.lab.mint.state()["last_report_at"], self.lab.t)
            # the URL from the config, and from the environment over it
            self.lab.mint.config["status_url"] = base + "/report"
            self.assertEqual(self.lab.mint.report(now=self.lab.t + 1)[0], 200)
            with mock.patch.dict(os.environ, {"BWKIT_STATUS_URL": base + "/env"}):
                self.assertEqual(self.lab.mint.report(now=self.lab.t + 2)[0], 200)
            self.assertEqual([r["path"] for r in seen], ["/report", "/report", "/env"])
        finally:
            del self.lab.mint.config["status_url"]
            srv.shutdown()
            srv.server_close()
        with self.assertRaises(SystemExit):
            self.lab.payer.report("http://127.0.0.1:1/report")   # only the Mint reports
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BWKIT_STATUS_URL", None)
            with self.assertRaises(SystemExit):
                self.lab.mint.report()                            # no URL anywhere

    def test_a_commitment_posts_a_report_after_a_delay(self):
        srv, seen, base = feed_server()
        self.lab.mint.config["status_url"] = base + "/report"
        try:
            with mock.patch.object(bwkit, "REPORT_AFTER_COMMIT_S", 0.3):
                self.lab.hour(1_000, 1_000)                       # settles, commits, and schedules a report
                self.assertIsNotNone(self.lab.mint._report_timer)
                self.lab.step(600, 2_000, 2_000)                  # a second commitment while the first report is pending: coalesced
                deadline = time.time() + 5
                while not seen and time.time() < deadline:
                    time.sleep(0.05)
            self.assertEqual(len(seen), 1, seen)
            self.assertEqual(seen[0]["path"], "/report")
            self.assertTrue(bwkit.verify_status(seen[0]["body"]))
            self.assertEqual(seen[0]["body"]["commitment"]["window"], self.lab.t // 3600 * 3600)   # the report carries the later commitment
            time.sleep(0.5)
            self.assertEqual(len(seen), 1)                        # and nothing more until the next commitment
            self.assertIsNone(self.lab.mint._report_timer)
        finally:
            del self.lab.mint.config["status_url"]
            srv.shutdown()
            srv.server_close()
        # without a status URL a commitment schedules nothing
        self.lab.hour(3_000, 3_000)
        self.assertIsNone(self.lab.mint._report_timer)

    def test_the_map_is_signed_by_the_mint_and_names_it(self):
        path = os.path.join(self.lab.root, "map.json")
        shutil.copy(os.path.join(os.path.dirname(os.path.abspath(__file__)), "phase0", "map.json"), path)
        self.lab.mint.config["map"] = path
        srv, seen, base = feed_server()
        try:
            rec = self.lab.mint.map_record(now=self.lab.t)
            self.assertEqual((rec["kind"], rec["proto"], rec["by"], rec["at"]), ("map", 1, self.lab.mint.nym, self.lab.t))
            self.assertEqual(rec["map"]["mints"], [{"nym": self.lab.mint.nym, "name": "bw-mint", "domain": "earth"}])
            self.assertEqual(set(rec["map"]["places"]), {"house", "next-door", "the-cabin"})
            self.assertEqual(rec["map"]["nodes"]["bw-neighbor"], "next-door")
            self.assertTrue(bwkit.verify_map(rec))
            self.assertTrue(bwkit.verify_map(json.loads(json.dumps(rec))))
            bad = dict(rec)
            bad["map"] = dict(rec["map"], mints=[])
            self.assertFalse(bwkit.verify_map(bad))
            self.assertIsNone(self.lab.mint.map_url())            # no status_url: nowhere to post by default
            self.lab.mint.config["status_url"] = base + "/report"
            self.assertEqual(self.lab.mint.map_url(), base + "/map")
            status, body = self.lab.mint.post_map(self.lab.mint.map_url(), rec)
            self.assertEqual((status, body), (200, {"stored": True, "received_at": 1}))
            self.assertEqual(seen[0]["path"], "/map")
            self.assertTrue(bwkit.verify_map(seen[0]["body"]))
            with self.assertRaises(SystemExit):
                self.lab.payer.map_record()                       # only the Mint signs the map
        finally:
            del self.lab.mint.config["map"]
            self.lab.mint.config.pop("status_url", None)
            srv.shutdown()
            srv.server_close()

    def test_assert_public_refuses_addresses(self):
        with self.assertRaises(ValueError):
            bwkit.assert_public('{"note": "bw-mint is at 192.168.0.61"}')
        with self.assertRaises(ValueError):
            bwkit.assert_public('{"note": "b8:27:eb:6b:1b:09"}')
        bwkit.assert_public('{"bwkit": "0.1.2", "amount_usd": 0.002195, "t": 1792186147, "name": "bw-house"}')


class Merkle(unittest.TestCase):
    """The hourly commitment's parts, with no node: leaves, roots, paths, signatures and proofs."""

    def settlement(self, i, **kw):
        s = {"kind": "settlement", "t": 1_800_000_000 + i, "payer": "ed25519:p", "hop": "ed25519:h", "hop_index": 1,
             "t_first": 1_800_000_000 + 60 * i, "t_last": 1_800_000_000 + 60 * i + 60,
             "payer_bytes": 1000 * i, "hop_bytes": 1000 * i, "settled_bytes": 1000 * i, "status": "settled",
             "rule": "r", "receipt_sig": "sig%d" % i, "ack_sig": "ack%d" % i, "price_usd_per_gb": 0.1, "amount_usd": 0.0}
        s.update(kw)
        return s

    def test_one_leaf_root_is_its_own_hash(self):
        s = self.settlement(1)
        leaf = bwkit.leaf_of(s)
        self.assertEqual(len(leaf), 32)
        self.assertEqual(bwkit.merkle_root([leaf]), leaf)
        self.assertEqual(bwkit.merkle_path([leaf], 0), [])
        self.assertTrue(bwkit.merkle_check(leaf, [], leaf.hex()))
        # the leaf is over the entry without t (the Mint's own clock), whatever the field order
        self.assertEqual(bwkit.leaf_of(dict(s, t=5)), leaf)
        self.assertEqual(bwkit.leaf_of({k: s[k] for k in reversed(list(s))}), leaf)
        self.assertNotEqual(bwkit.leaf_of(dict(s, settled_bytes=1001)), leaf)
        with self.assertRaises(ValueError):
            bwkit.merkle_root([])

    def test_several_leaves_and_their_paths(self):
        for n in (2, 3, 4, 5, 7, 8):
            ss, leaves = bwkit.hour_leaves([self.settlement(i) for i in reversed(range(n))])
            self.assertEqual([s["t_first"] for s in ss], sorted(s["t_first"] for s in ss))   # leaves go by window start
            root = bwkit.merkle_root(leaves).hex()
            for i, leaf in enumerate(leaves):
                path = bwkit.merkle_path(leaves, i)
                self.assertTrue(path)
                self.assertTrue(bwkit.merkle_check(leaf, path, root), (n, i))
                # a byte changed in the settlement, a byte changed in the path, the sides swapped
                changed = bwkit.leaf_of(dict(ss[i], settled_bytes=ss[i]["settled_bytes"] + 1))
                self.assertFalse(bwkit.merkle_check(changed, path, root), (n, i))
                bent = [[side, ("1" if h[0] == "0" else "0") + h[1:]] for side, h in path]
                self.assertFalse(bwkit.merkle_check(leaf, bent, root), (n, i))
                swapped = [["L" if side == "R" else "R", h] for side, h in path]
                self.assertFalse(bwkit.merkle_check(leaf, swapped, root), (n, i))
            # the root depends on the set and the order
            self.assertNotEqual(bwkit.merkle_root(leaves[:-1] + [bwkit.leaf_of(self.settlement(99))]).hex(), root)
            self.assertNotEqual(bwkit.merkle_root(list(reversed(leaves))).hex(), root)
            self.assertNotEqual(bwkit.merkle_root(leaves[:-1]).hex() if n > 2 else None, root)

    def test_commitment_signature(self):
        priv = bwkit.Ed25519PrivateKey.generate()
        ss = [self.settlement(1), self.settlement(2)]
        c = bwkit.make_commitment(priv, ss, 1_800_000_000, now=7)
        self.assertEqual((c["kind"], c["window"], c["count"], c["t"]), ("commitment", 1_800_000_000, 2, 7))
        self.assertEqual(c["mint"], bwkit.nym_of_pub(priv.public_key()))
        self.assertEqual(c["root"], bwkit.merkle_root([bwkit.leaf_of(s) for s in ss]).hex())
        self.assertTrue(bwkit.verify_commitment(c))
        other = bwkit.nym_of_pub(bwkit.Ed25519PrivateKey.generate().public_key())
        sig = bytearray(bwkit.b64u_dec(c["signature"]))
        sig[0] ^= 0x01                                                     # a flipped bit, never a no-op (zeroing the last byte was one in 256 runs)
        for bad in (dict(c, count=1), dict(c, window=c["window"] + 3600), dict(c, root="0" * 64),
                    dict(c, signature=bwkit.b64u(bytes(sig))), dict(c, mint=other), dict(c, signature=None)):
            self.assertFalse(bwkit.verify_commitment(bad))
        unsigned = bwkit.make_commitment(None, ss, 1_800_000_000, now=7)    # what a rebuild makes
        self.assertEqual(unsigned["root"], c["root"])
        self.assertEqual((unsigned["mint"], unsigned["signature"]), (None, None))
        self.assertFalse(bwkit.verify_commitment(unsigned))

    def test_proof_verifies_and_fails_after_a_changed_byte(self):
        priv = bwkit.Ed25519PrivateKey.generate()
        ss = [self.settlement(i) for i in range(3)]
        c = bwkit.make_commitment(priv, ss, 1_800_000_000, now=7)
        doc = bwkit.make_proof(c, ss)
        self.assertEqual((doc["kind"], doc["window"], doc["count"], len(doc["settlements"])), ("proof", 1_800_000_000, 3, 3))
        ok, lines = bwkit.check_proof(doc)
        self.assertTrue(ok, lines)
        self.assertEqual(len(lines), 4)
        self.assertIn("signature ok", lines[0])
        self.assertTrue(all("included" in line for line in lines[1:]), lines)
        self.assertTrue(bwkit.check_proof(doc, mint=c["mint"])[0])
        doc2 = json.loads(json.dumps(doc))                   # through a file and back
        self.assertTrue(bwkit.check_proof(doc2)[0])
        doc2["settlements"][1]["settlement"]["settled_bytes"] += 1
        ok, lines = bwkit.check_proof(doc2)
        self.assertFalse(ok)
        self.assertIn("included", lines[1])
        self.assertIn("NOT in the commitment", lines[2])
        doc3 = json.loads(json.dumps(doc))
        doc3["root"] = "f" * 64                               # a root the Mint never signed
        ok, lines = bwkit.check_proof(doc3)
        self.assertFalse(ok)
        self.assertIn("signature BAD", lines[0])
        ok, lines = bwkit.check_proof(doc, mint="ed25519:" + "A" * 43)
        self.assertFalse(ok)
        self.assertIn("not ed25519:AAAA", lines[0])
        self.assertFalse(bwkit.check_proof({"kind": "receipt"})[0])
        with self.assertRaises(ValueError):
            bwkit.make_proof(c, ss[:2])                       # not the settlements the commitment is over


class Commitments(unittest.TestCase):
    """The Mint's hourly commitment: on the ledger, at /commitments, in the report, proved and verified."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_each_settlement_appends_a_signed_commitment(self):
        self.lab.hour(1_000_000, 1_000_000)
        self.lab.step(600, 3_000_000, 2_000_000)
        entries = self.lab.mint.ledger_lines()
        self.assertEqual([e["kind"] for e in entries], ["receipt", "ack", "settlement", "commitment"] * 2)
        s1, s2 = [e for e in entries if e["kind"] == "settlement"]
        c1, c2 = [e for e in entries if e["kind"] == "commitment"]
        self.assertEqual((c1["window"], c2["window"]), (s1["t_first"], s2["t_first"]))   # the hour the window started in
        self.assertEqual((c1["window"] % 3600, c2["window"] - c1["window"]), (0, 3600))
        self.assertEqual((c1["count"], c2["count"]), (1, 1))
        self.assertEqual((c1["mint"], c1["t"]), (self.lab.mint.nym, s1["t"]))
        self.assertTrue(bwkit.verify_commitment(c1) and bwkit.verify_commitment(c2))
        self.assertEqual(c1["root"], bwkit.leaf_of(s1).hex())          # one leaf: its own hash
        # the endpoint: the current commitment of every hour, oldest first
        status, body = bwkit.http_get(self.lab.mint_url + "/commitments")
        self.assertEqual(status, 200)
        self.assertEqual([(c["window"], c["root"], c["signature"], c["count"]) for c in json.loads(body)],
                         [(c["window"], c["root"], c["signature"], c["count"]) for c in (c1, c2)])
        # a second window in the same hour, as the forced tests make them: a new commitment over both
        self.lab.step(600, 3_500_000, 2_500_000)
        entries = self.lab.mint.ledger_lines()
        s3, c3 = entries[-2], entries[-1]
        self.assertEqual((s3["kind"], c3["kind"], c3["window"], c3["count"]), ("settlement", "commitment", c2["window"], 2))
        self.assertEqual(c3["root"], bwkit.merkle_root([bwkit.leaf_of(s2), bwkit.leaf_of(s3)]).hex())
        self.assertTrue(bwkit.verify_commitment(c3))
        got = json.loads(bwkit.http_get(self.lab.mint_url + "/commitments")[1])
        self.assertEqual([(c["window"], c["count"], c["signature"]) for c in got],
                         [(c1["window"], 1, c1["signature"]), (c2["window"], 2, c3["signature"])])
        st = json.loads(bwkit.http_get(self.lab.mint_url + "/status")[1])
        self.assertEqual((st["commitments"], st["settlements"], st["ledger_lines"]), (2, 3, 12))
        # the payer's own record of the Mint's answers carries the Mint's signed commitment
        with open(self.lab.payer.path("sent.jsonl")) as f:
            sent = [json.loads(line) for line in f]
        self.assertEqual(sent[-1]["mint"]["commitments"], [c3])
        # the ledger listing names it
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, self.mint_env()):
            self.assertEqual(bwkit.main(["ledger"]), 0)
        self.assertEqual(sum(1 for line in out.getvalue().splitlines() if "COMMIT" in line), 3)

    def test_report_carries_the_latest_commitment_with_its_proof(self):
        rep = self.lab.mint.status_report(now=self.lab.t)
        self.assertEqual((rep["commitment"], rep["proof"]), (None, None))
        self.lab.hour(1_000_000, 1_000_000)
        self.lab.hour(2_000_000, 2_000_000)
        self.lab.step(600, 2_500_000, 2_500_000)             # a second window in the latest hour
        rep = self.lab.mint.status_report(now=self.lab.t + 60, service=True)
        self.assertEqual(set(rep), {"v", "generated_at", "bwkit", "proto", "phase", "window_s", "since", "service", "ledger", "nodes",
                                    "mint", "commitment", "proof", "steward", "prepaid"})
        self.assertEqual((rep["mint"], rep["steward"]), (self.lab.mint.nym, None))
        c = self.lab.mint.ledger_lines()[-1]
        self.assertEqual(rep["commitment"], {"t": c["t"], "window": self.lab.t - 600, "root": c["root"], "count": 1,
                                             "signature": c["signature"], "mint": self.lab.mint.nym})
        self.assertTrue(bwkit.verify_commitment(rep["commitment"]))
        # the proof: the same document `bwkit prove` prints for that hour, verifiable with nothing else
        self.assertEqual(rep["proof"], self.lab.mint.proof(rep["commitment"]["window"]))
        ok, lines = bwkit.check_proof(rep["proof"], mint=self.lab.mint.nym)
        self.assertTrue(ok, lines)
        self.assertEqual(len(rep["proof"]["settlements"]), 1)
        for n in rep["nodes"]:
            self.assertEqual(set(n), {"name", "role", "last_receipt", "window_bytes", "window_t_first", "window_t_last",
                                      "receipts", "windows", "disputed", "total_bytes", "history"})
        text = json.dumps(rep)
        bwkit.assert_public(text)                             # NYMs and signatures may appear; addresses may not
        self.assertLess(len(text), 64 * 1024)                 # the Worker's limit
        # GET /proof gives the same document for any moment in the hour; an hour with nothing is 404
        status, body = bwkit.http_get(self.lab.mint_url + "/proof?window=%d" % (rep["commitment"]["window"] + 1234))
        self.assertEqual((status, json.loads(body)), (200, rep["proof"]))
        with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
            bwkit.http_get(self.lab.mint_url + "/proof?window=%d" % (self.lab.t + 7200))
        self.assertEqual(cm.exception.code, 404)

    def test_a_ledger_from_before_commitments_starts_with_the_next_window(self):
        self.lab.hour(1_000_000, 1_000_000)
        self.lab.step(600, 2_000_000, 2_000_000)
        hour_a, hour_b = self.lab.t - 3600 - 600, self.lab.t - 600
        with open(self.lab.mint.path("ledger.jsonl")) as f:
            lines = [line for line in f if '"kind": "commitment"' not in line]
        with open(self.lab.mint.path("ledger.jsonl"), "w") as f:
            f.writelines(lines)
        self.lab.mint.load_index()                           # a Mint upgraded with two settled windows and no commitment
        self.assertEqual(json.loads(bwkit.http_get(self.lab.mint_url + "/commitments")[1]), [])
        self.assertIsNone(self.lab.mint.status_report(now=self.lab.t)["commitment"])
        with self.assertRaises(SystemExit):
            self.lab.mint.proof(hour_a)
        self.lab.step(600, 3_000_000, 3_000_000)             # the next settled window, in hour B
        got = json.loads(bwkit.http_get(self.lab.mint_url + "/commitments")[1])
        self.assertEqual([(c["window"], c["count"]) for c in got], [(hour_b, 2)])   # over both of hour B's, none for hour A
        with self.assertRaises(SystemExit):
            self.lab.mint.proof(hour_a)
        doc = self.lab.mint.proof(hour_b)
        self.assertEqual(doc["count"], 2)
        self.assertTrue(bwkit.check_proof(doc, mint=self.lab.mint.nym)[0])
        self.assertEqual(self.lab.mint.status_report(now=self.lab.t)["commitment"]["window"], hour_b)

    def mint_env(self):
        cfg = os.path.join(self.lab.root, "mint-config.json")
        with open(cfg, "w") as f:
            json.dump(self.lab.mint.config, f)
        return {"BWKIT_DIR": self.lab.mint.dir, "BWKIT_CONFIG": cfg}

    def test_prove_and_verify_proof_from_the_command_line(self):
        import time
        self.lab.hour(1_000_000, 1_000_000)
        self.lab.step(600, 3_000_000, 2_000_000)
        self.lab.step(600, 4_000_000, 4_000_000)
        hour = self.lab.t - 1200
        doc = self.lab.mint.proof(hour)
        self.assertEqual((doc["window"], doc["count"], doc["mint"]), (hour, 2, self.lab.mint.nym))
        self.assertTrue(bwkit.check_proof(doc, mint=self.lab.mint.nym)[0])
        self.assertEqual(bwkit.parse_hour(str(hour + 1799)), hour)
        self.assertEqual(bwkit.parse_hour(time.strftime("%Y-%m-%dT%H", time.localtime(hour))), hour)
        self.assertEqual(bwkit.parse_hour(time.strftime("%Y-%m-%dT%H:%M", time.localtime(hour + 60))), hour)
        with self.assertRaises(SystemExit):
            bwkit.parse_hour("tomorrow")
        # the command line, with the Mint's directory and config in the environment as the service has them
        with mock.patch.dict(os.environ, self.mint_env()):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(bwkit.main(["prove", str(hour + 1800)]), 0)    # any moment in the hour
            printed = json.loads(out.getvalue())
            self.assertEqual(printed, doc)
            with self.assertRaises(SystemExit):
                bwkit.main(["prove", str(hour + 7200)])                          # nothing settled in that hour
        path = os.path.join(self.lab.root, "proof.json")
        with open(path, "w") as f:
            json.dump(printed, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(bwkit.main(["verify-proof", path]), 0)
            self.assertEqual(bwkit.main(["verify-proof", path, "--mint", self.lab.mint.nym]), 0)
            self.assertEqual(bwkit.main(["verify-proof", path, "--mint", self.lab.payer.nym]), 1)
            printed["settlements"][0]["settlement"]["hop_bytes"] += 1
            with open(path, "w") as f:
                json.dump(printed, f)
            self.assertEqual(bwkit.main(["verify-proof", path]), 1)
        self.assertIn("NOT in the commitment", out.getvalue())


class Rebuild(unittest.TestCase):
    """The ledger from the parties' signed copies alone, compared with the Mint's."""

    def setUp(self):
        self.lab = Lab()
        self.lab.hour(1_000_000, 1_000_000)                  # agreeing
        self.lab.hour(3_000_000, 2_000_000)                  # the hop under-counts: disputed, settled at 1 MB
        self.lab.hour(4_000_000, 3_000_000, skew=12)         # the hop declines: a receipt without ack
        self.lab.step(600, 5_000_000, 4_000_000)             # the hop's count covers both windows: disputed
        self.lab.step(600, 5_500_000, 4_500_000)             # a second window in that hour, agreeing
        self.receipts = os.path.join(self.lab.root, "receipts.jsonl")
        self.acks = os.path.join(self.lab.root, "acks.jsonl")
        shutil.copy(self.lab.payer.path("receipts.jsonl"), self.receipts)   # bw-house's copy
        shutil.copy(self.lab.hop.path("acks.jsonl"), self.acks)             # bw-forest's copy
        self.ledger = self.lab.mint.path("ledger.jsonl")

    def tearDown(self):
        self.lab.close()

    def rebuild(self):
        return bwkit.rebuild(bwkit.read_jsonl(self.receipts)[0], bwkit.read_jsonl(self.acks)[0], now=self.lab.t + 9)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = bwkit.main(["rebuild", self.receipts, self.acks] + list(args))
        return rc, out.getvalue().splitlines()

    def test_rebuild_agrees_with_the_mint(self):
        entries, rep = self.rebuild()
        self.assertEqual(rep, {"receipts": 5, "acks": 4, "links": 0, "purchases": 0, "prepay": 0, "settlements": 4, "disputed": 2, "hours": 3,
                               "receipts_without_ack": 1, "acks_without_receipt": 0, "bad": []})
        self.assertEqual([e["kind"] for e in entries],
                         ["receipt", "ack", "settlement", "commitment"] * 2 + ["receipt"] + ["receipt", "ack", "settlement"] * 2 + ["commitment"])
        mint = self.lab.mint.ledger_lines()
        mine = {e["receipt_sig"]: e for e in entries if e["kind"] == "settlement"}
        theirs = {e["receipt_sig"]: e for e in mint if e["kind"] == "settlement"}
        self.assertEqual(set(mine), set(theirs))
        for sig in mine:                                      # the same settlement but for t, the Mint's clock
            self.assertEqual({k: v for k, v in mine[sig].items() if k != "t"}, {k: v for k, v in theirs[sig].items() if k != "t"})
        my_c = {e["window"]: e for e in entries if e["kind"] == "commitment"}
        their_c = {}
        for e in mint:
            if e["kind"] == "commitment":
                their_c[e["window"]] = e
        self.assertEqual({w: (c["root"], c["count"]) for w, c in my_c.items()}, {w: (c["root"], c["count"]) for w, c in their_c.items()})
        self.assertEqual({c["signature"] for c in my_c.values()}, {None})   # only the Mint can sign
        agree, verdict, lines = bwkit.compare(entries, mint)
        self.assertTrue(agree, (verdict, lines))
        self.assertEqual(verdict, "AGREE: 4 settlements in 3 hours rebuilt from the parties' copies match the Mint's ledger and its 3 commitments")
        self.assertEqual(lines, [])
        # the command line: the comparison, and a ledger a fresh Mint can load
        rc, out = self.run_cli("--compare", self.ledger)
        self.assertEqual(rc, 0)
        self.assertTrue(out[0].startswith("rebuilt 5 receipts and 4 acks under 0 announcements and 0 purchases into 4 settlements (2 disputed) in 3 hours"), out)
        self.assertTrue(out[1].startswith("AGREE"), out)
        path = os.path.join(self.lab.root, "rebuilt.jsonl")
        rc, out = self.run_cli("--ledger", path)
        self.assertEqual(rc, 0)
        fresh_dir = os.path.join(self.lab.root, "mint2")
        os.makedirs(fresh_dir)
        shutil.copy(path, os.path.join(fresh_dir, "ledger.jsonl"))
        shutil.copy(self.lab.mint.path("peers.json"), os.path.join(fresh_dir, "peers.json"))
        fresh = bwkit.Node(fresh_dir, self.lab.mint.config)
        fresh.load_index()
        self.assertEqual((len(fresh.index["settled"]), len(fresh.index["commitments"])), (4, 3))
        self.assertIsNone(fresh.index["last_commitment"]["signature"])
        no_ack, no_receipt = fresh.pending()
        self.assertEqual((len(no_ack), len(no_receipt)), (1, 0))
        rep2 = fresh.status_report(now=self.lab.t)
        self.assertEqual((rep2["ledger"]["settlements"], rep2["ledger"]["receipts_without_ack"]), (4, 1))
        self.assertEqual(bwkit.compare(fresh.ledger_lines(), mint)[0], True)

    def test_rebuild_disagrees_when_the_mint_alters_a_settlement(self):
        mint = self.lab.mint.ledger_lines()
        s2 = [e for e in mint if e["kind"] == "settlement"][1]
        altered = [dict(e, settled_bytes=2_000_000, amount_usd=0.0002) if e is s2 else e for e in mint]
        with open(self.ledger, "w") as f:
            for e in altered:
                f.write(json.dumps(e, sort_keys=True) + "\n")
        entries, rep = self.rebuild()
        agree, verdict, lines = bwkit.compare(entries, altered)
        self.assertFalse(agree)
        self.assertEqual(verdict, "DIFFER in window %d..%d and hour %d" % (s2["t_first"], s2["t_last"], s2["t_first"]))
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("window %d..%d: amount_usd 0.0001 here, 0.0002 on the Mint; settled_bytes 1000000 here, 2000000 on the Mint" % (
            s2["t_first"], s2["t_last"]), lines[0])
        self.assertEqual(lines[1], "hour %d: the Mint's own ledger no longer matches the commitment it signed" % s2["t_first"])
        rc, out = self.run_cli("--compare", self.ledger)
        self.assertEqual(rc, 1)
        self.assertTrue(out[1].startswith("DIFFER in window"), out)
        self.assertEqual(len(out), 4)

    def test_rebuild_sees_an_omitted_window_and_a_forged_copy(self):
        mint = self.lab.mint.ledger_lines()
        s1, s2 = [e for e in mint if e["kind"] == "settlement"][:2]
        # the Mint drops a settlement and its commitment, as if the window had never settled
        without = [e for e in mint if not (e["kind"] == "settlement" and e["receipt_sig"] == s2["receipt_sig"])
                   and not (e["kind"] == "commitment" and e["window"] == s2["t_first"])]
        entries, rep = self.rebuild()
        agree, verdict, lines = bwkit.compare(entries, without)
        self.assertFalse(agree)
        self.assertEqual(verdict, "DIFFER in window %d..%d" % (s2["t_first"], s2["t_last"]))
        self.assertEqual(lines, ["window %d..%d: settled from the parties' copies, not on the Mint's ledger" % (s2["t_first"], s2["t_last"]),
                                 "hour %d: no commitment on the Mint's ledger (1 settlement rebuilt)" % s2["t_first"]])
        # the hop's copy carries an ack that was changed after signing: left out, so that window is the Mint's word alone
        with open(self.acks) as f:
            acks = [json.loads(line) for line in f]
        acks[0]["receipt"]["bytes"] += 1
        with open(self.acks, "w") as f:
            for a in acks:
                f.write(json.dumps(a) + "\n")
        entries, rep = self.rebuild()
        self.assertEqual(rep["bad"], ["acks.jsonl line 1: bad signature"])
        self.assertEqual((rep["settlements"], rep["receipts_without_ack"]), (3, 2))
        agree, verdict, lines = bwkit.compare(entries, mint)
        self.assertFalse(agree)
        self.assertEqual(verdict, "DIFFER in window %d..%d and hour %d" % (s1["t_first"], s1["t_last"], s1["t_first"]))
        self.assertEqual(lines, ["window %d..%d: on the Mint's ledger, not in the parties' copies" % (s1["t_first"], s1["t_last"]),
                                 "hour %d: the Mint committed to 1 settlement; the parties' copies have none in that hour" % s1["t_first"]])
        rc, out = self.run_cli("--compare", self.ledger)
        self.assertEqual(rc, 1)
        self.assertIn("1 lines left out", out[0])
        # a ledger the Mint never had: the rebuild alone, printed
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)                               # the forged line
        self.assertEqual(sum(1 for line in out if '"kind": "settlement"' in line), 3)



def mint_env(lab):
    """The Mint's directory and config in the environment, as the service has them, for the command line."""
    cfg = os.path.join(lab.root, "mint-config.json")
    with open(cfg, "w") as f:
        json.dump(lab.mint.config, f)
    return {"BWKIT_DIR": lab.mint.dir, "BWKIT_CONFIG": cfg}


def hop_env(lab):
    cfg = os.path.join(lab.root, "hop-config.json")
    with open(cfg, "w") as f:
        json.dump(lab.hop.config, f)
    return {"BWKIT_DIR": lab.hop.dir, "BWKIT_CONFIG": cfg}


def payer_env(lab):
    cfg = os.path.join(lab.root, "payer-config.json")
    with open(cfg, "w") as f:
        json.dump(lab.payer.config, f)
    return {"BWKIT_DIR": lab.payer.dir, "BWKIT_CONFIG": cfg}


def cli(args, env):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, env):
        rc = bwkit.main(args)
    return rc, out.getvalue()


class Config(unittest.TestCase):
    """The config an operator edits by hand (phase0/NEIGHBOR.md): a file that does not parse names its line, not a traceback."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bwkit-test-")

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_a_config_that_is_not_json_names_the_line(self):
        cfg = os.path.join(self.root, "config.json")
        with open(cfg, "w") as f:
            f.write('{\n "role": "hop",\n "name": "x",\n "link": {"price": 0.12,}\n}\n')
        with mock.patch.dict(os.environ, {"BWKIT_DIR": self.root, "BWKIT_CONFIG": cfg}), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                bwkit.main(["nym"])
        self.assertIn("the config %s is not JSON: " % cfg, str(cm.exception))
        self.assertIn("line 4", str(cm.exception))
        self.assertIn("then restart bwkit", str(cm.exception))

    def test_a_missing_config_is_named(self):
        cfg = os.path.join(self.root, "nowhere.json")
        with mock.patch.dict(os.environ, {"BWKIT_DIR": self.root, "BWKIT_CONFIG": cfg}), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                bwkit.main(["nym"])
        self.assertIn("could not read the config %s: No such file or directory" % cfg, str(cm.exception))


class Invoices(unittest.TestCase):
    """The monthly invoice (spec, Section 8): the month before this one by default, written by the timer, served at /invoice."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_previous_month(self):
        self.assertEqual(bwkit.previous_month(time.mktime((2026, 11, 1, 0, 10, 0, 0, 0, -1))), "2026-10")
        self.assertEqual(bwkit.previous_month(time.mktime((2027, 1, 15, 12, 0, 0, 0, 0, -1))), "2026-12")

    def test_saved_and_served(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        # before the timer has run, /invoice is the month so far
        status, body = bwkit.http_get(lab.mint_url + "/invoice?month=" + month)
        self.assertEqual(status, 200)
        self.assertIn("1 windows (0 disputed), 1.00 GB, $0.1000: the relay's $0.0950, the Steward's $0.0050", body)
        self.assertIn("the month so far, computed now", body)
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/invoices")[1]), [])
        # what the timer runs; a second run rewrites the same file
        rc, text = cli(["invoice", month, "--save"], mint_env(lab))
        self.assertEqual(rc, 0)
        self.assertIn("the Network Steward's share: $0.0050", text)
        self.assertIn("saved to %s" % os.path.join(lab.mint.dir, "invoices", month + ".txt"), text)
        rc, text = cli(["invoice", month, "--save"], mint_env(lab))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/invoices")[1]), [month])
        status, body = bwkit.http_get(lab.mint_url + "/invoice?month=" + month)
        self.assertIn("1 windows (0 disputed), 1.00 GB", body)
        self.assertIn("written ", body)
        self.assertNotIn("computed now", body)
        # no month: the month before this one, which this lab has nothing in
        rc, text = cli(["invoice"], mint_env(lab))
        self.assertEqual((rc, text), (0, "no settlements in %s\n" % bwkit.previous_month()))
        with self.assertRaises(SystemExit):
            cli(["invoice", "10-2026"], mint_env(lab))
        with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
            bwkit.http_get(lab.mint_url + "/invoice?month=10-2026")
        self.assertEqual(cm.exception.code, 400)


class PaidMark(unittest.TestCase):
    """`bwkit invoice <month> --paid <hop> "<note>"`: the Mint's dated note beside a saved invoice, served with it."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_the_mark_is_kept_beside_the_invoice_and_served_with_it(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        # before the invoice is saved there is nothing to mark
        with self.assertRaises(SystemExit) as cm:
            cli(["invoice", month, "--paid", "bw-forest", "settled in person"], mint_env(lab))
        self.assertIn("no saved invoice for %s" % month, str(cm.exception))
        cli(["invoice", month, "--save"], mint_env(lab))
        saved = open(os.path.join(lab.mint.dir, "invoices", month + ".txt")).read()
        # a hop no line pays, a note that is empty
        with self.assertRaises(SystemExit) as cm:
            cli(["invoice", month, "--paid", "bw-cabin", "settled"], mint_env(lab))
        self.assertIn("no line of the %s invoice has bw-cabin paid: the lines are bw-house pays bw-forest" % month, str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            cli(["invoice", month, "--paid", "bw-forest", "  "], mint_env(lab))
        self.assertIn("a paid mark carries a note", str(cm.exception))
        self.assertEqual(lab.mint.invoice_marks(month), [])
        # the mark
        rc, text = cli(["invoice", month, "--paid", "bw-forest", "settled in person, Nov 2"], mint_env(lab))
        self.assertEqual(rc, 0)
        self.assertRegex(text, r"^%s  bw-house paid bw-forest: settled in person, Nov 2 \(noted \d{4}-\d{2}-\d{2} \d{2}:\d{2} \S+ on bw-mint\)\n$" % month)
        marks = lab.mint.invoice_marks(month)
        self.assertEqual([(m["kind"], m["month"], m["payer"], m["hop"], m["note"], m["by"]) for m in marks],
                         [("paid", month, "bw-house", "bw-forest", "settled in person, Nov 2", "bw-mint")])
        self.assertEqual(open(os.path.join(lab.mint.dir, "invoices", month + ".txt")).read(), saved)   # the invoice itself is unchanged
        # served after the invoice's own lines; the command prints it too; the hop reads it through its proxy; owed still parses the line
        status, body = bwkit.http_get(lab.mint_url + "/invoice?month=" + month)
        self.assertTrue(body.startswith(saved), body)
        self.assertEqual(body[len(saved):], text)
        rc, printed = cli(["invoice", month], mint_env(lab))
        self.assertTrue(printed.endswith(text), printed)
        self.assertEqual(bwkit.http_get(lab.hop_url + "/mint/invoice?month=" + month)[1], body)
        rc, owed = cli(["owed", month], hop_env(lab))
        self.assertEqual(rc, 0, owed)
        self.assertIn("matches the Mint's invoice, figure for figure", owed)
        # a second mark is kept as well, in order; the month so far (no saved invoice) is served without marks
        cli(["invoice", month, "--paid", "bw-forest", "and the rest, Nov 3"], mint_env(lab))
        self.assertEqual([m["note"] for m in lab.mint.invoice_marks(month)], ["settled in person, Nov 2", "and the rest, Nov 3"])
        self.assertEqual(bwkit.http_get(lab.mint_url + "/invoice?month=" + month)[1].count(" paid bw-forest: "), 2)
        # a hop does not keep marks
        with self.assertRaises(SystemExit) as cm:
            cli(["invoice", month, "--paid", "bw-forest", "x"], hop_env(lab))
        self.assertIn("only the Mint keeps the paid mark", str(cm.exception))


class Prepay(unittest.TestCase):
    """Prepayment, step 1 (spec, Section 16): deposits the Mint signs, locks the payer posts and the Mint countersigns, claims
    the hop posts, the registry and the balance. Settlement against a lock is step 2 and is not here."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def post(self, rec):
        return bwkit.http_post(self.lab.mint_url + "/prepay", rec)

    def signed(self, priv, body):
        rec = dict(body, id=bwkit.prepay_id(body))
        rec["sig"] = bwkit.sign_prepay(priv, rec)
        return rec

    def lock_body(self, t_first, amount, link=None, now=None):
        lab = self.lab
        return {"kind": "lock", "proto": 1, "payer": lab.payer.nym, "hop": lab.hop.nym, "t_first": t_first, "amount": amount,
                "unit": "USD", "carry": 0, "link": link, "posted_at": int(now if now is not None else time.time())}

    def test_deposit_lock_balance_and_claim(self):
        lab = self.lab
        now = int(time.time())
        # nothing yet
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1]),
                         {"payer": lab.payer.nym, "unit": "USD", "deposits": 0, "locked": 0, "debited": 0, "released": 0, "balance": 0, "open_locks": [], "locks": []})
        rc, text = cli(["prepay", "list"], mint_env(lab))
        self.assertIn("no deposit, lock or claim held", text)
        # the operator's deposit: signed by the Mint, kept, served, on the balance in micro-units
        lab.mint.config["steward_mint"] = lab.mint_url                 # the command posts through the Mint's own server
        rc, text = cli(["deposit", "bw-house", "0.05", "a dollar's twentieth, in cash"], mint_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("$0.050000 for bw-house (a dollar's twentieth, in cash); balance now $0.050000", text)
        lines = [json.loads(l) for l in bwkit.http_get(lab.mint_url + "/prepay")[1].splitlines() if l]
        self.assertEqual([(r["kind"], r["amount"], r["mint"], r["payer"]) for r in lines], [("deposit", 50000, lab.mint.nym, lab.payer.nym)])
        bwkit.check_prepay(lines[0]); self.assertTrue(bwkit.verify_prepay(lines[0]))
        bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=" + lab.payer.nym)[1])
        self.assertEqual((bal["deposits"], bal["balance"]), (50000, 50000))
        # a deposit someone else signed, or for no peer, is refused; a backdated one too
        body = {"kind": "deposit", "proto": 1, "mint": lab.mint.nym, "payer": lab.payer.nym, "amount": 1, "unit": "USD", "posted_at": now, "note": "forged"}
        status, ans = self.post(self.signed(lab.payer.priv, body))
        self.assertEqual((status, ans["error"]), (400, "bad signature"))
        body = {"kind": "deposit", "proto": 1, "mint": lab.mint.nym, "payer": "ed25519:" + "A" * 43, "amount": 1, "unit": "USD", "posted_at": now, "note": "x"}
        status, ans = self.post(self.signed(lab.mint.priv, body))
        self.assertEqual((status, ans["error"]), (403, "unknown payer ed25519:" + "A" * 43))
        status, ans = self.post(self.signed(lab.mint.priv, dict(body, payer=lab.payer.nym, posted_at=now - 600)))
        self.assertEqual((status, ans["error"]), (409, "since"))
        # a lock for the window about to open: countersigned by the Mint, on the balance
        t_first = now - now % 3600 + 3600
        rec = self.signed(lab.payer.priv, self.lock_body(t_first, 12500, now=now))
        status, ans = self.post(rec)
        self.assertEqual(status, 200, ans)
        held = ans["record"]
        self.assertEqual((ans["stored"], held["mint"], held["amount"]), (rec["id"], lab.mint.nym, 12500))
        bwkit.check_prepay(held)
        self.assertTrue(bwkit.verify_prepay(held) and bwkit.verify_lock_mint(held))
        self.assertFalse(bwkit.verify_lock_mint(dict(held, amount=12501)))
        bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1])
        self.assertEqual((bal["locked"], bal["balance"], [(l["hop"], l["t_first"], l["amount"]) for l in bal["open_locks"]]),
                         (12500, 37500, [(lab.hop.nym, t_first, 12500)]))
        # the hop reads the balance through its proxy
        self.assertEqual(json.loads(bwkit.http_get(lab.hop_url + "/mint/balance?payer=bw-house")[1]), bal)
        # refusals: the same window again, more than the balance, a window too far off, the wrong announcement, a stranger, a lock sent already countersigned
        status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(t_first, 1, now=now + 1)))
        self.assertEqual((status, ans["error"]), (409, "duplicate"))
        status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(now + 1, 40000, now=now + 1)))   # a window starting now, as a forced one does
        self.assertEqual((status, ans["error"]), (409, "balance"))
        self.assertIn("$0.037500 on hand, $0.040000 asked", ans["detail"])
        status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(t_first + 7200, 1, now=now + 1)))
        self.assertEqual((status, ans["error"]), (409, "since"))
        status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(now + 2, 1, link="0" * 64, now=now + 1)))
        self.assertEqual((status, ans["error"]), (409, "route"))
        status, ans = self.post(self.signed(lab.hop.priv, dict(self.lock_body(t_first, 1, now=now + 1), payer=lab.hop.nym)))
        self.assertEqual((status, ans["error"]), (409, "balance"))       # a peer with no deposit: nothing on hand
        status, ans = self.post(held)
        self.assertEqual((status, ans["error"]), (409, "duplicate"))
        # a claim: not before two windows have passed, then kept; not twice; not on a lock not held
        claim = {"kind": "claim", "proto": 1, "hop": lab.hop.nym, "payer": lab.payer.nym, "lock": rec["id"], "bytes": 1_000_000, "meter": None, "posted_at": now}
        status, ans = self.post(self.signed(lab.hop.priv, claim))
        self.assertEqual((status, ans["error"]), (409, "since"))
        self.assertIn("a claim waits 7200 s", ans["detail"])
        late = t_first + 7200 + 60                                      # inside the lock's claim window: two windows after its start, for two more
        with mock.patch("time.time", return_value=late):
            status, ans = self.post(self.signed(lab.hop.priv, dict(claim, posted_at=late)))
            self.assertEqual(status, 200, ans)
            status, ans = self.post(self.signed(lab.hop.priv, dict(claim, posted_at=late + 1)))
            self.assertEqual((status, ans["error"]), (409, "duplicate"))
            status, ans = self.post(self.signed(lab.hop.priv, dict(claim, lock="f" * 64, posted_at=late + 1)))
            self.assertEqual((status, ans["error"]), (409, "route"))
        # the registry and the balances, as the operator reads them; the index survives a reload
        rc, text = cli(["prepay", "list"], mint_env(lab))
        self.assertEqual(rc, 0)
        self.assertIn("deposit %s  $0.050000 for bw-house: a dollar's twentieth, in cash" % lines[0]["id"][:16], text)
        self.assertIn("lock    %s  $0.012500 by bw-house with bw-forest for the window at" % rec["id"][:16], text)
        self.assertIn(", countersigned", text)
        self.assertIn("claim   ", text); self.assertIn("bw-forest counts 1000000 bytes on lock %s of bw-house" % rec["id"][:16], text)
        rc, text = cli(["prepay", "balance"], mint_env(lab))
        self.assertIn("bw-house  deposits $0.050000  locked $0.000000 (0 open)  debited $0.000100  balance $0.049900", text)   # the claim settled 1 MB at 10c/GB and drew it
        lab.mint.load_index()
        self.assertEqual(lab.mint.prepay_balance(lab.payer.nym)["balance"], 49900)
        self.assertEqual(sorted(lab.mint.index["prepay"].claims), [rec["id"]])

    def test_the_report_marks_each_window_covered_on_credit_or_not_settled(self):
        """The public report's history (Nov 23, 2026): `covered` is true for a window settled against a lock, false for one
        settled on credit, null where no settlement is held; the record is still public and signed over what it carries."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        with mock.patch("time.time", return_value=lab.t - 1):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(lab.t, 12500, now=lab.t - 1)))
        self.assertEqual(status, 200, ans)
        lab.hour(100_000_000, 100_000_000)                                 # a lock was held: covered
        lab.hour(300_000_000, 150_000_000)                                 # none for this one: on credit, and disputed besides
        lab.hop_srv.shutdown()
        lab.hop_srv.server_close()
        try:
            lab.hour(301_000_000, 151_000_000)                             # the hop never acknowledges: no settlement is held
            rec = lab.mint.status_record(now=lab.t + 5)
        finally:
            lab.hop_srv = lab.hop.serve("127.0.0.1", 0, block=False)       # so close() has something to shut down
        by = {n["name"]: n["history"] for n in rec["nodes"]}
        self.assertEqual([(w["settled_bytes"], w["disputed"], w["covered"]) for w in by["bw-house"]],
                         [(100_000_000, False, True), (50_000_000, True, False), (None, None, None)])
        self.assertEqual([(w["settled_bytes"], w["covered"]) for w in by["bw-forest"]], [(100_000_000, True), (50_000_000, False)])
        self.assertEqual([(w["settled_bytes"], w["disputed"], w["covered"]) for w in by["bw-mint"]],
                         [(100_000_000, False, True), (50_000_000, True, False)])
        for h in by.values():
            for w in h:
                self.assertIn(w["covered"], (True, False, None))
                self.assertIs(type(w["covered"]), bool if w["settled_bytes"] is not None else type(None))   # a flag or null, never 0 or 1
        # the signed bytes carry the three values as JSON writes them, and the signature holds on the parsed text
        signed = bwkit.status_canon(rec).decode()
        for lit in ('"covered":true', '"covered":false', '"covered":null'):
            self.assertIn(lit, signed)
        self.assertTrue(bwkit.verify_status(rec))
        self.assertTrue(bwkit.verify_status(json.loads(json.dumps(rec))))
        bwkit.assert_public(json.dumps(rec))
        self.assertEqual(rec["prepaid"]["bw-house"]["covered"], 1)          # the book's count agrees with the marks

    def test_a_covered_window_draws_on_its_lock_a_claim_settles_and_a_lock_releases(self):
        """Step 2: the settlement debits the lock, a claim settles the window the payer never closed, an unclaimed lock releases,
        the invoice carries the prepayment line, the payer's `owed` agrees, and the rebuild from the files agrees with the Mint."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        # a lock for the window about to open, posted just before it opens (the Mint's clock is the test's)
        with mock.patch("time.time", return_value=lab.t - 1):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(lab.t, 12500, now=lab.t - 1)))
        self.assertEqual(status, 200, ans)
        lock_a = ans["record"]
        lab.hour(100_000_000, 100_000_000)                                 # the window settles: $0.0100 carriage, drawn from the lock
        s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((s["lock"], s["debit"], s["covered"], s["status"]), (lock_a["id"], 10000, True, "settled"))
        bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1])
        self.assertEqual((bal["deposits"], bal["locked"], bal["debited"], bal["released"], bal["balance"], bal["locks"][0]["state"]),
                         (50000, 0, 10000, 0, 40000, "settled"))
        # a lock for the next window; the payer never closes it; the hop claims after two windows: settled on the hop's count, up to the lock
        with mock.patch("time.time", return_value=lab.t - 1):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(lab.t, 20000, now=lab.t - 1)))
        self.assertEqual(status, 200, ans)
        lock_b = ans["record"]
        claim = {"kind": "claim", "proto": 1, "hop": lab.hop.nym, "payer": lab.payer.nym, "lock": lock_b["id"], "bytes": 250_000_000, "meter": None, "posted_at": lab.t + 7200 + 1}
        with mock.patch("time.time", return_value=lab.t + 7200 + 1):
            status, ans = self.post(self.signed(lab.hop.priv, claim))
        self.assertEqual(status, 200, ans)
        c = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((c["status"], c["payer_bytes"], c["hop_bytes"], c["settled_bytes"], c["amount_usd"], c["fee_usd"], c["lock"], c["debit"], c["receipt_sig"], c["claim_sig"]),
                         ("claimed", None, 250_000_000, 200_000_000, 0.02, 0.001, lock_b["id"], 20000, None, ans["record"]["sig"]))
        self.assertEqual(c["rule"], bwkit.CLAIM_RULE)
        self.assertEqual([e for e in lab.mint.ledger_lines() if e["kind"] == "commitment"][-1]["window"], bwkit.commit_hour(c))   # the hour is committed with it
        with mock.patch("time.time", return_value=lab.t + 7200 + 2):
            bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1])
        self.assertEqual((bal["debited"], bal["balance"], [l["state"] for l in bal["locks"]]), (30000, 20000, ["settled", "claimed"]))
        # a lock nobody settles or claims: open through its claim window, released after it
        with mock.patch("time.time", return_value=lab.t + 3599):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(lab.t + 3600, 15000, now=lab.t + 3599)))
        self.assertEqual(status, 200, ans)
        lock_c = ans["record"]
        with mock.patch("time.time", return_value=lab.t + 3600 + 14399):
            bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1])
            self.assertEqual((bal["locked"], bal["balance"], bal["locks"][-1]["state"]), (15000, 5000, "open"))
            claim_c = dict(claim, lock=lock_c["id"], posted_at=lab.t + 3600 + 14399)
        with mock.patch("time.time", return_value=lab.t + 3600 + 14400):
            bal = json.loads(bwkit.http_get(lab.mint_url + "/balance?payer=bw-house")[1])
            self.assertEqual((bal["locked"], bal["released"], bal["balance"], bal["locks"][-1]["state"]), (0, 15000, 20000, "released"))
            status, ans = self.post(self.signed(lab.hop.priv, dict(claim_c, posted_at=lab.t + 3600 + 14400)))
            self.assertEqual((status, ans["error"]), (409, "since"))
            self.assertIn("the claim window on that lock closed", ans["detail"])
        # the invoice: the payer's prepayment line, and the hop's line counts the claimed window
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        with mock.patch("time.time", return_value=lab.t + 3600 + 14400):
            text = lab.mint.invoice_text(month)
        self.assertIn("bw-house pays bw-forest: 2 windows (0 disputed), 300.00 MB, $0.0300: the relay's $0.0285, the Steward's $0.0015", text)
        self.assertIn("%s  bw-house prepaid: deposits $0.000000, drawn $0.030000 on 2 covered windows, balance $0.020000; on credit $0.0000 on 0 windows" % month, text)
        # the public report carries the book per payer, by name and in micro-units: what the page's Prepayment section draws from the feed
        with mock.patch("time.time", return_value=lab.t + 3600 + 14400):
            rep = lab.mint.status_report(now=lab.t + 3600 + 14400)
        self.assertEqual(list(rep["prepaid"]), ["bw-house"])
        self.assertEqual((rep["prepaid"]["bw-house"]["balance"], rep["prepaid"]["bw-house"]["debited"], rep["prepaid"]["bw-house"]["covered"], rep["prepaid"]["bw-house"]["released"]), (20000, 30000, 2, 15000))
        # and each window of the history says whether it settled against a lock: the page's covered mark. The claimed window is
        # on the Mint's row only (the payer signed no receipt for it and the hop no acknowledgement), and it is a covered one.
        hist = {n["name"]: n["history"] for n in rep["nodes"]}
        self.assertEqual([(w["t_first"], w["settled_bytes"], w["disputed"], w["covered"]) for w in hist["bw-mint"]],
                         [(lab.t - 3600, 100_000_000, False, True), (lab.t, 200_000_000, False, True)])
        self.assertEqual([(w["t_first"], w["covered"]) for w in hist["bw-house"]], [(lab.t - 3600, True)])
        self.assertEqual([(w["t_first"], w["covered"]) for w in hist["bw-forest"]], [(lab.t - 3600, True)])
        bwkit.assert_public(json.dumps(rep))
        # `owed` on the payer, with the registry through its proxy, agrees figure for figure, the prepayment line too
        with mock.patch("time.time", return_value=lab.t + 3600 + 14400):
            lab.mint.invoice_save(month)                                   # written at the same moment the payer reads it: the balance is of a moment
            rc, out = cli(["owed", month], payer_env(lab))
        self.assertEqual(rc, 0, out)
        self.assertIn("the prepayment registry", out)
        self.assertIn("bw-house prepaid: deposits $0.000000, drawn $0.030000 on 2 covered windows, balance $0.020000; on credit $0.0000 on 0 windows", out)
        self.assertIn("matches the Mint's invoice, figure for figure: I owe $0.0300", out)
        # the rebuild from the parties' files and the registry gives the Mint's ledger, claimed window and all
        receipts = bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0]
        acks = bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0]
        prepay = bwkit.read_jsonl(lab.mint.path("prepay.jsonl"))[0]
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=prepay)
        self.assertEqual((rep["settlements"], rep["prepay"]), (2, 5))          # a deposit, three locks, a claim
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        without, _ = bwkit.rebuild(receipts, acks, [], 0.1, 0.05)
        agree, verdict, lines = bwkit.compare(without, lab.mint.ledger_lines())
        self.assertFalse(agree)                                             # without the registry the covered window and the claim are not rebuilt
        # a changed lock in the registry fails its countersignature and is left out
        bad = list(prepay); bad[1] = (2, dict(prepay[1][1], amount=1))
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=bad)
        self.assertEqual(rep["bad"], ["prepay.jsonl line 2: id is not the hash of the record"])   # changed, so its id no longer fits; left out and named
        bad[1] = (2, dict(prepay[1][1], mint_sig=prepay[1][1]["mint_sig"][:-4] + "AAAA"))
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=bad)
        self.assertEqual(rep["bad"], ["prepay.jsonl line 2: a lock in the registry carries the Mint's countersignature"])   # a countersignature that fails

    def claimed_then_closed_late(self, late_by):
        """A locked window the hop claims two windows on, and the payer's receipt for it `late_by` seconds after the window's start.
        Returns the lock, the claim as stored, and the rebuild's inputs."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        t0 = lab.t
        with mock.patch("time.time", return_value=t0 - 1):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(t0, 20000, now=t0 - 1)))
        self.assertEqual(status, 200, ans)
        lock = ans["record"]
        claim = {"kind": "claim", "proto": 1, "hop": lab.hop.nym, "payer": lab.payer.nym, "lock": lock["id"], "bytes": 250_000_000, "meter": None, "posted_at": t0 + 7200 + 1}
        with mock.patch("time.time", return_value=t0 + 7200 + 1):
            status, ans = self.post(self.signed(lab.hop.priv, claim))
        self.assertEqual(status, 200, ans)
        lab.step(late_by, 300_000_000, 60_000_000)                         # the payer's job runs again: one receipt from the window's start to now
        return t0, lock, ans["record"]

    def test_a_claim_stands_when_the_payer_closes_the_window_late_and_the_rebuild_agrees(self):
        """The forfeiture test of Nov 23, 2026: the hop claims the locked window, then the payer's first receipt back starts at the
        same t_first. The Mint has the claimed settlement and the receipt's on credit; a rebuild from the parties' files has the same,
        and `owed` on the payer matches the invoice."""
        lab = self.lab
        t0, lock, claim = self.claimed_then_closed_late(9000)
        ss = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"]
        self.assertEqual([(s["status"], s.get("lock"), s.get("debit"), s["settled_bytes"]) for s in ss],
                         [("claimed", lock["id"], 20000, 200_000_000), ("disputed", None, None, 60_000_000)])
        self.assertEqual((ss[1]["t_first"], ss[1]["t_last"]), (t0, t0 + 9000))          # the same window start, closed after the claim
        receipts = bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0]
        acks = bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0]
        prepay = bwkit.read_jsonl(lab.mint.path("prepay.jsonl"))[0]
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=prepay)
        self.assertEqual((rep["settlements"], rep["bad"]), (2, []))
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        with mock.patch("time.time", return_value=lab.t + 60):
            lab.mint.invoice_save(month)
            rc, out = cli(["owed", month], payer_env(lab))
        self.assertEqual(rc, 0, out)
        self.assertIn("drawn $0.020000 on 1 covered window, balance $0.030000; on credit $0.0060 on 1 window", out)
        self.assertIn("matches the Mint's invoice, figure for figure: I owe $0.0260", out)

    def test_a_claim_stands_when_the_late_receipt_is_within_the_clock_tolerance_of_it(self):
        """The hop acknowledges within the link's clock tolerance of t_last, so a receipt closed a few seconds before the claim's
        posted_at can still have been acknowledged after the claim, as it was here: the claim stands and the rebuild agrees."""
        lab = self.lab
        t0, lock, claim = self.claimed_then_closed_late(7200 - 3)          # t_last four seconds before the claim's posted_at; the tolerance is five
        receipts = bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0]
        acks = bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0]
        prepay = bwkit.read_jsonl(lab.mint.path("prepay.jsonl"))[0]
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=prepay)
        self.assertEqual((rep["settlements"], rep["bad"]), (2, []))
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))

    def test_a_claim_on_a_window_the_hop_had_acknowledged_is_left_out_of_the_rebuild_and_named(self):
        """A registry that holds a claim posted well after the hop acknowledged the window: an honest Mint refuses it (the window
        settled), so a rebuild that meets one gives the lock to the receipt, leaves the claim out and names it."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        t0 = lab.t
        with mock.patch("time.time", return_value=t0 - 1):
            status, ans = self.post(self.signed(lab.payer.priv, self.lock_body(t0, 20000, now=t0 - 1)))
        self.assertEqual(status, 200, ans)
        lock = ans["record"]
        lab.hour(100_000_000, 100_000_000)                                 # closed on time and acknowledged: covered
        claim = self.signed(lab.hop.priv, {"kind": "claim", "proto": 1, "hop": lab.hop.nym, "payer": lab.payer.nym, "lock": lock["id"],
                                           "bytes": 250_000_000, "meter": None, "posted_at": t0 + 7200 + 1})
        with mock.patch("time.time", return_value=t0 + 7200 + 1):
            status, ans = self.post(claim)
        self.assertEqual((status, ans["error"]), (409, "since"))           # the Mint: the window settled, nothing to claim
        receipts = bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0]
        acks = bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0]
        prepay = bwkit.read_jsonl(lab.mint.path("prepay.jsonl"))[0]
        forged = prepay + [(len(prepay) + 1, claim)]                       # a registry that took it anyway
        entries, rep = bwkit.rebuild(receipts, acks, [], 0.1, 0.05, prepay=forged)
        self.assertEqual(rep["settlements"], 1)
        self.assertEqual(rep["bad"], ["prepay.jsonl: claim %s is on a lock whose window the hop had acknowledged (closed at %d, %d s before the claim); the receipt draws on the lock and the claim is left out"
                                      % (claim["id"][:12], t0 + 3600, 3601)])
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))                           # and it is the honest Mint's ledger

    def test_the_payer_locks_the_coming_window_after_each_receipt(self):
        """Step 3: with prepay.enabled, the hourly job posts a lock for the window that just opened, keeps the countersigned copy,
        shows it to the hop, and says so when the balance is short; `bwkit lock --print`, `balance` and `locks` on the payer."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        lab.payer.config["prepay"] = {"enabled": True, "headroom": 1.25}
        # the purchase minimum raises the estimate: 20 MB minimum, the first window is empty
        with mock.patch("time.time", return_value=lab.t):
            lab.payer.purchase_post("bw-forest", 20_000_000, 0.02, 100, 0.01, lab.t + 30 * 86400, now=lab.t)
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(0, 0)                                               # nothing moved: the estimate is the minimum times the headroom
        self.assertIsNone(out["lock"]); self.assertIn("balance", out["lock_error"])     # no deposit yet: the Mint refuses, the job goes on
        cli(["deposit", "bw-house", "0.02", "cash"], mint_env(lab))
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(100_000_000, 100_000_000)
        held = out["lock"]
        self.assertIsNotNone(held, out["lock_error"])
        self.assertEqual((held["payer"], held["hop"], held["t_first"], held["amount"], held["link"], held["mint"]),
                         (lab.payer.nym, lab.hop.nym, lab.t, 12500, None, lab.mint.nym))           # 100 MB x 1.25 at 10c/GB; no announcement
        self.assertTrue(bwkit.verify_lock_mint(held))
        self.assertEqual(out["lock_hop"], "held")                                                  # the hop keeps it, requiring none (step 4)
        self.assertEqual([r["id"] for r in lab.payer.read_lines("locks.jsonl")], [held["id"]])
        # the window the lock covers settles covered, and the next lock follows it
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(190_000_000, 190_000_000)
        s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((s.get("lock"), s.get("debit"), s.get("covered")), (held["id"], 10800, True))     # 90 MB at 10c/GB plus the purchase's 2c/GB premium
        self.assertIsNone(out["lock"]); self.assertIn("balance", out["lock_error"])                  # $0.011 left, $0.02375 asked for 190 MB x 1.25: short
        # the commands on the payer: the record it would post, the balance through the proxy, the copies it keeps
        rc, text = cli(["lock", "--print"], payer_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn('"kind": "lock"', text); self.assertIn("bytes estimated (the last window 90000000, minimum 20000000, headroom 1.25)", text)
        with mock.patch("time.time", return_value=lab.t + 10):
            rc, text = cli(["balance"], payer_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("balance at the Mint: $0.009200 (deposits $0.020000, locked $0.000000 on 0 open locks, drawn $0.010800, released $0.000000)", text)
        self.assertIn("with bw-forest  settled   drew $0.010800", text)
        rc, text = cli(["locks"], payer_env(lab))
        self.assertIn("%s  $0.012500 with bw-forest  countersigned" % held["id"][:16], text)
        with self.assertRaises(SystemExit):
            cli(["balance"], hop_env(lab))
        # off by default: a payer whose config does not enable it posts nothing
        del lab.payer.config["prepay"]
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(200_000_000, 200_000_000)
        self.assertNotIn("lock", out)

    def test_a_lock_is_sized_for_at_least_the_floor(self):
        """Nov 23, 2026: the first window after two days off the air was locked for 122 kB, 1.25 times the quiet window before
        it, and carried 111 MB. A lock is sized for at least prepay.floor_bytes, 50 MB unless set (the decision of Nov 1, 2026)."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        lab.payer.config["prepay"] = {"enabled": True}
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(100_000, 100_000)                                   # a quiet window, 100 kB
        self.assertIsNotNone(out["lock"], out["lock_error"])
        self.assertEqual(out["lock"]["amount"], 6250)                          # 50 MB x 1.25 at 10c/GB, where 100 kB x 1.25 is 12 micro-dollars
        rc, text = cli(["lock", "--print"], payer_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("62500000 bytes estimated (the last window 100000, floor 50000000, headroom 1.25)", text)
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(100_100_000, 100_100_000)                           # a busy window sets the lock as before
        self.assertEqual(out["lock"]["amount"], 12500)
        rc, text = cli(["lock", "--print"], payer_env(lab))
        self.assertIn("bytes estimated (the last window 100000000, headroom 1.25)", text)      # the floor is named only when it is what set the size
        lab.payer.config["prepay"] = {"enabled": True, "floor_bytes": 0}       # none: the size before the floor
        self.assertEqual(lab.payer.lock_estimate(100_000, lab.t + 3600)[0], 12)
        lab.payer.config["prepay"] = {"enabled": True, "floor_bytes": 200_000_000}     # the operator's own
        self.assertEqual(lab.payer.lock_estimate(100_000, lab.t + 3600)[0], 25000)

    def test_a_window_that_draws_more_than_the_balance_settles_in_full_and_the_rest_is_owed(self):
        """The decision of Nov 23, 2026: a covered window settles in full whatever the balance holds. The balance goes below
        zero, that is what the payer owes, the Mint takes no lock until a deposit covers one, and every reader says so."""
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        lab.payer.config["prepay"] = {"enabled": True}
        cli(["deposit", "bw-house", "0.008", "cash"], mint_env(lab))           # enough for the floor's lock, not for a busy window
        with mock.patch("time.time", side_effect=lambda: lab.t):               # the Mint's clock is the lab's, hour by hour
            out = lab.hour(1_000_000, 1_000_000)
            self.assertEqual(out["lock"]["amount"], 6250)                      # the window that opens is locked at the floor
            out = lab.hour(101_000_000, 101_000_000)                           # and carries 100 MB: $0.010000 against $0.008 on deposit
            s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
            self.assertEqual((s["status"], s["settled_bytes"], s["debit"], s["covered"]), ("settled", 100_000_000, 10000, True))   # in full
            bal = lab.mint.prepay_balance(lab.payer.nym)
            self.assertEqual((bal["deposits"], bal["locked"], bal["debited"], bal["balance"]), (8000, 0, 10000, -2000))
            self.assertIsNone(out["lock"])                                     # no lock while the balance is below one
            self.assertIn("balance: $-0.002000 on hand, $0.012500 asked", out["lock_error"])
            rc, text = cli(["balance"], payer_env(lab))
            self.assertEqual(rc, 0, text)
            self.assertIn("balance at the Mint: $-0.002000 (deposits $0.008000", text)
            self.assertIn("owed to the Mint: $0.002000. A covered window drew more than the balance held", text)
            rc, text = cli(["prepay", "balance"], mint_env(lab))
            self.assertIn("balance $-0.002000  (owes $0.002000: a covered window drew more than the balance held)", text)
            # the invoice's line carries the figure and reads back; the signed public report carries it as an integer below zero
            month = time.strftime("%Y-%m", time.localtime(lab.t))
            line = [l for l in lab.mint.invoice_text(month).split("\n") if " prepaid: " in l][0]
            self.assertIn("drawn $0.010000 on 1 covered window, balance $-0.002000; on credit $0.0001 on 1 window", line)
            self.assertEqual(bwkit.parse_prepaid_line(line)["balance"], "-0.002000")
            rep = lab.mint.status_report(now=lab.t)
            self.assertEqual(rep["prepaid"]["bw-house"]["balance"], -2000)
            bwkit.assert_public(json.dumps(rep))
        # a deposit pays what is owed first: the balance is the deposits less every draw, and the next window is locked again
        cli(["deposit", "bw-house", "0.02", "what was owed, and more"], mint_env(lab))
        with mock.patch("time.time", side_effect=lambda: lab.t):
            self.assertEqual(lab.mint.prepay_balance(lab.payer.nym)["balance"], 18000)
            out = lab.hour(201_000_000, 201_000_000)
        self.assertIsNotNone(out["lock"], out["lock_error"])
        self.assertEqual(out["lock"]["amount"], 12500)

    def test_a_hop_that_does_not_answer_does_not_make_the_lock_late(self):
        """Nov 23, 2026: with the hop off the air the hourly job waited out its post to the hop, so the lock reached the Mint ten
        seconds behind its window and was refused (`since`), at each of 51 hours. The payer now locks without waiting for a hop
        that is silent, and still takes the hop's answer when it comes."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        lab = self.lab
        lab.mint.config["steward_mint"] = lab.mint_url
        lab.payer.config["prepay"] = {"enabled": True}
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        clock = {"t": lab.t}
        seen = {}

        def held_at_the_mint():
            return lab.mint.index["prepay"].lock_for(lab.payer.nym, lab.hop.nym, lab.t) is not None

        class SilentHop(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/ack":
                    # hold the receipt as a hop that is away holds it, until the Mint has the lock or three seconds pass;
                    # after that the Mint's clock is ten seconds on, where it stands when a post to the hop has timed out
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline and not held_at_the_mint():
                        time.sleep(0.02)
                    seen["locked while the hop was silent"] = held_at_the_mint()
                    clock["t"] += 10
                data = b'{"error": "away"}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), SilentHop)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        lab.payer.config["hop_url"] = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            clock["t"] = lab.t + 3600
            with mock.patch("time.time", side_effect=lambda: clock["t"]), mock.patch.object(bwkit, "LOCK_HOP_GRACE_S", 0.2):
                out = lab.hour(100_000_000, 100_000_000)
                held = out["lock"]
                self.assertIsNotNone(held, out["lock_error"])                       # countersigned, though the hop never acknowledged
                self.assertEqual((held["t_first"], held["mint"]), (lab.t, lab.mint.nym))
                self.assertTrue(seen["locked while the hop was silent"])            # the Mint had it before the hop's post came back
                self.assertIsNone(out["ack"])
                self.assertEqual((out["sent"], out["left"]), (1, 0))                # the receipt went to the Mint too, once
                self.assertEqual(clock["t"], lab.t + 10)
                # the same lock asked for only now, as the job asked for it before, is behind its window: the Mint's rule holds
                late = lab.payer.lock_record(lab.t, 100_000_000, now=clock["t"])[0]
                status, ans = self.post(late)
                self.assertEqual((status, ans["error"]), (409, "since"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_the_hop_takes_locks_gates_on_them_and_claims_a_window_never_closed(self):
        """Step 4: the hop keeps the locks payers show it, declines a receipt with no lock when it requires one (the on_decline hook),
        offers the service again when a lock arrives (on_cover), says who is covered in its status, and claims a window the payer
        never closed two windows on; the announcement may carry `prepay: true`."""
        lab = self.lab
        root = lab.root
        hooks = {}
        for name in ("on_decline", "on_cover"):
            path = os.path.join(root, name + ".sh"); hooks[name] = os.path.join(root, name + ".txt")
            with open(path, "w") as f:
                f.write('#!/bin/sh\necho "$1" >> "%s"\n' % hooks[name])
            os.chmod(path, 0o755)
            lab.hop.config[name] = path
        lab.hop.config["prepay"] = {"require_lock": True}
        lab.hop.config["link"] = {"margin": 0.1, "medium": "wifi", "range_class": "building", "prepay": True}
        lab.mint.config["steward_mint"] = lab.mint_url
        lab.payer.config["prepay"] = {"enabled": True}
        cli(["deposit", "bw-house", "0.10", "cash"], mint_env(lab))
        # the announcement carries the flag; an old one without it still checks
        with mock.patch("time.time", return_value=lab.t):
            rec, h = lab.hop.announce(now=lab.t, since=lab.t)
        self.assertIs(rec["prepay"], True); bwkit.check_link(rec); self.assertTrue(bwkit.link_params(rec)["prepay"])
        old = {k: v for k, v in rec.items() if k != "prepay"}; bwkit.check_link(old); self.assertFalse(bwkit.link_params(old)["prepay"])
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/links")[1])[-1]["prepay"], True)
        with self.assertRaises(ValueError):
            bwkit.check_link(dict(rec, prepay="yes"))
        # the first receipt after the switch has no lock: declined, the service withdrawn; the payer still locks the next window and shows it
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(100_000_000, 100_000_000)
        self.assertIsNone(out["ack"])
        def hook_lines(name):                                                                   # the hooks run as processes: give them a moment
            for _ in range(50):
                if os.path.exists(hooks[name]):
                    return open(hooks[name]).read().split()
                time.sleep(0.05)
            return []
        self.assertEqual(hook_lines("on_decline"), [lab.payer.nym])
        self.assertIsNotNone(out["lock"], out["lock_error"]); self.assertEqual(out["lock_hop"], "held")   # the same job locked the next window and showed it
        self.assertEqual(hook_lines("on_cover"), [lab.payer.nym])                            # the lock arrived: offered again
        self.assertEqual(lab.hop.uncovered_state(), {})
        self.assertEqual(list(lab.hop.hop_locks()), [out["lock"]["id"]])
        with mock.patch("time.time", return_value=lab.t + 5):
            st = json.loads(bwkit.http_get(lab.hop_url + "/status")[1])["prepay"]
        self.assertEqual(st, {"require_lock": True, "covered": {lab.payer.nym: lab.t}, "uncovered": []})
        # the covered window is acknowledged and settles covered; the next lock follows
        with mock.patch("time.time", return_value=lab.t):
            out = lab.hour(200_000_000, 200_000_000)
        self.assertIsNotNone(out["ack"])
        s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((s["status"], s.get("covered"), s.get("debit")), ("disputed", True, 10000))       # the hop's count holds the declined window too: disputed, paid at the payer's 100 MB, $0.01 drawn
        lock_next = out["lock"]; self.assertEqual(lock_next["t_first"], lab.t)
        # the lock door refuses what is not its own: another hop's lock, a stranger's countersignature, a window far off, a plain lock
        status, ans = bwkit.http_post(lab.hop_url + "/lock", dict(lock_next, mint="ed25519:" + "A" * 43))
        self.assertEqual((status, ans["error"]), (409, "domain"))
        far = dict(lock_next); far["t_first"] += 86400
        status, ans = bwkit.http_post(lab.hop_url + "/lock", far)
        self.assertEqual(status, 400)                                                             # its id no longer fits
        status, ans = bwkit.http_post(lab.hop_url + "/lock", {k: v for k, v in lock_next.items() if k not in ("mint", "mint_sig")})
        self.assertEqual(status, 400)
        with mock.patch("time.time", return_value=lab.t + 5):
            self.assertEqual(bwkit.http_post(lab.hop_url + "/lock", lock_next), (200, {"held": lock_next["id"]}))   # shown twice: held once
        # the payer goes quiet: no receipt for the locked window; two windows on the hop claims it with its own count, then the sample moves on
        lab.meters(260_000_000, 230_000_000)                                                     # the hop saw 30 MB more since its last ack
        self.assertEqual(lab.hop.claim_due(lab.t + 7199), [])                                     # not yet
        with mock.patch("time.time", return_value=lab.t + 7200 + 1):
            posted = lab.hop.claim_due(lab.t + 7200 + 1)
        self.assertEqual([(c["lock"], c["bytes"]) for c in posted], [(lock_next["id"], 30_000_000)])
        c = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((c["status"], c["hop_bytes"], c["settled_bytes"], c["lock"], c["debit"]), ("claimed", 30_000_000, 30_000_000, lock_next["id"], 3000))
        self.assertEqual(lab.hop.claim_due(lab.t + 7200 + 2), [])                                 # claimed once
        self.assertEqual(lab.hop.state()["sample"]["t"], lab.t + 7200 + 1)                        # the baseline moved with the claim
        with mock.patch("time.time", return_value=lab.t + 7200 + 3):
            rc, text = cli(["claim"], hop_env(lab))
        self.assertIn("nothing to claim", text)
        with self.assertRaises(SystemExit):
            cli(["claim"], payer_env(lab))

    def test_shapes_are_refused_with_the_reason(self):
        lab = self.lab
        now = int(time.time())
        good = self.signed(lab.mint.priv, {"kind": "deposit", "proto": 1, "mint": lab.mint.nym, "payer": lab.payer.nym, "amount": 5, "unit": "USD", "posted_at": now, "note": ""})
        bwkit.check_prepay(good)
        for change, words in ((dict(amount=0), "amount must be a positive integer"), (dict(amount=0.5), "amount must be a positive integer"),
                              (dict(unit="EUR"), "unit must be USD"), (dict(note="n" * 201), "at most 200"), (dict(extra=1), "exactly the fields"),
                              (dict(id="0" * 64), "id is not the hash")):
            with self.assertRaises(ValueError) as cm:
                bwkit.check_prepay(dict(good, **change))
            self.assertIn(words, str(cm.exception), change)
        status, ans = self.post(dict(good, amount=7))
        self.assertEqual(status, 400)
        with self.assertRaises(ValueError):
            bwkit.check_prepay(dict(self.lock_body(now, 1), id="0" * 64, sig="x", mint=lab.mint.nym))   # mint without mint_sig
        with self.assertRaises(ValueError):
            bwkit.check_prepay({"kind": "release"})
        with self.assertRaises(SystemExit):
            cli(["deposit", "bw-house", "0", "nothing"], mint_env(lab))
        with self.assertRaises(SystemExit):
            cli(["deposit", "bw-house", "1", "x"], hop_env(lab))


class TwoLinks(unittest.TestCase):
    """One payer, two links (radio/PLAN.md, Section 7): a second payer process on the same board, with its own directory,
    meter and hop and the first process's key and peer list, buys from a second hop while the first link runs. The receipt
    names its hop and the spec keys a window by payer, hop and time, so nothing of one link may reach the other: each window
    settles under its own hop's announcement, against its own lock, and the hour's commitment holds both."""

    def setUp(self):
        lab = self.lab = Lab()
        self.cabin_meter = os.path.join(lab.root, "cabin-meter.json")
        self.cabin = bwkit.Node(os.path.join(lab.root, "cabin"),
                                {"role": "hop", "name": "bw-cabin", "iface": "file:" + self.cabin_meter, "mint": lab.mint_url,
                                 "link": {"price": 0.10, "margin": 0.05, "min_bytes": 65536, "patience_windows": 0,
                                          "medium": "halow", "range_class": "building"}})
        self.cabin.keygen()
        self.cabin_srv = self.cabin.serve("127.0.0.1", 0, block=False)
        cabin_url = "http://127.0.0.1:%d" % self.cabin_srv.server_address[1]
        for n in (lab.mint, lab.hop, lab.payer, self.cabin):
            n.peer_add("bw-cabin", self.cabin.nym)
        self.cabin.peer_add("bw-house", lab.payer.nym)
        # the second process: its own directory, with the payer's key and peer list copied in, as the install step does it
        d2 = os.path.join(lab.root, "payer-cabin")
        os.makedirs(d2)
        for name in ("key.priv", "peers.json"):
            shutil.copy(lab.payer.path(name), os.path.join(d2, name))
        self.payer2_meter = os.path.join(lab.root, "payer-cabin-meter.json")
        self.payer2 = bwkit.Node(d2, {"role": "payer", "name": "bw-house", "iface": "file:" + self.payer2_meter,
                                      "hop_name": "bw-cabin", "hop_url": cabin_url, "mint": lab.mint_url})
        orig_ack = self.cabin.ack
        self.cabin.ack = lambda env, now=None: orig_ack(env, lab.hop_now)       # the cabin's clock is the lab's, as the hop's is
        self.cabin_meters(0, 0)
        self.payer2.sample(lab.t)
        self.cabin.sample(lab.t)

    def tearDown(self):
        self.cabin_srv.shutdown()
        self.cabin_srv.server_close()
        self.lab.close()

    def cabin_meters(self, payer_bytes, hop_bytes):
        with open(self.payer2_meter, "w") as f:
            json.dump({"rx": payer_bytes // 2, "tx": payer_bytes - payer_bytes // 2}, f)
        with open(self.cabin_meter, "w") as f:
            json.dump({"rx": hop_bytes - hop_bytes // 2, "tx": hop_bytes // 2}, f)

    def hour(self, house, forest, house2, cabin):
        """One hour on both links, cumulative totals: the first process's job, then the second's, at the same second."""
        lab = self.lab
        self.cabin_meters(house2, cabin)
        with mock.patch("time.time", return_value=lab.t + 3600):
            out1 = lab.hour(house, forest)
            out2 = self.payer2.receipt_run(lab.t)
        return out1, out2

    def settlements(self):
        return [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]

    def test_the_second_process_is_the_same_payer(self):
        self.assertEqual(self.payer2.nym, self.lab.payer.nym)
        self.assertNotEqual(self.payer2.dir, self.lab.payer.dir)

    def test_both_links_settle_in_one_hour_each_under_its_own_terms(self):
        lab = self.lab
        rec, h = self.cabin.announce(now=lab.t)                     # the cabin's link: a 5% margin; the forest's is the pilot's 1%
        self.hour(100_000_000, 103_000_000, 20_000_000, 20_600_000)  # a 3% gap on each link
        both = self.settlements()
        self.assertEqual(len(both), 2)
        by_hop = {s["hop"]: s for s in both}
        self.assertEqual(set(by_hop), {lab.hop.nym, self.cabin.nym})
        forest, cabin = by_hop[lab.hop.nym], by_hop[self.cabin.nym]
        self.assertEqual({s["payer"] for s in both}, {lab.payer.nym})
        self.assertEqual((forest["t_first"], forest["t_last"]), (cabin["t_first"], cabin["t_last"]))      # the same hour
        self.assertEqual((forest["status"], forest["link"], forest["margin"], forest["settled_bytes"]), ("disputed", None, 0.01, 100_000_000))
        self.assertEqual((cabin["status"], cabin["link"], cabin["margin"], cabin["settled_bytes"]), ("settled", h, 0.05, 20_000_000))
        self.assertEqual((forest["amount_usd"], cabin["amount_usd"]), (0.01, 0.002))
        # the hour's commitment holds both, and its proof verifies
        commits = [e for e in lab.mint.ledger_lines() if e["kind"] == "commitment"]
        self.assertEqual(commits[-1]["count"], 2)
        # each process keeps its own copies, and each hop its own
        self.assertEqual([e["receipt"]["hop"] for e in lab.payer.read_lines("receipts.jsonl")], [lab.hop.nym])
        self.assertEqual([e["receipt"]["hop"] for e in self.payer2.read_lines("receipts.jsonl")], [self.cabin.nym])
        # the Mint's public report names both hops with a window each, and the payer once
        rep = lab.mint.status_report(now=lab.t)
        nodes = {n["name"]: n for n in rep["nodes"]}
        self.assertEqual((nodes["bw-forest"]["windows"], nodes["bw-cabin"]["windows"], nodes["bw-house"]["windows"]), (1, 1, 2))
        self.assertEqual([n["name"] for n in rep["nodes"]].count("bw-house"), 1)

    def test_each_link_locks_its_own_window_from_the_one_balance(self):
        lab = self.lab
        lab.payer.config["prepay"] = {"enabled": True}
        self.payer2.config["prepay"] = {"enabled": True}
        lab.mint.config["steward_mint"] = lab.mint_url              # the deposit goes through the Mint's own server, as on a node
        cli(["deposit", "bw-house", "0.05", "cash"], mint_env(lab))
        out1, out2 = self.hour(100_000_000, 100_000_000, 20_000_000, 20_000_000)      # on credit: no lock was held for this hour
        l1, l2 = out1["lock"], out2["lock"]
        self.assertIsNotNone(l1, out1["lock_error"]); self.assertIsNotNone(l2, out2["lock_error"])
        self.assertEqual((l1["payer"], l2["payer"]), (lab.payer.nym, lab.payer.nym))
        self.assertEqual((l1["hop"], l2["hop"], l1["t_first"], l2["t_first"]), (lab.hop.nym, self.cabin.nym, lab.t, lab.t))
        self.assertEqual((l1["amount"], l2["amount"]), (12500, 6250))               # 100 MB x 1.25; the 50 MB floor x 1.25 for the 20 MB link
        self.assertEqual((out1["lock_hop"], out2["lock_hop"]), ("held", "held"))
        self.assertEqual([s.get("lock") for s in self.settlements()], [None, None])      # this hour had no lock: both on credit
        self.hour(200_000_000, 200_000_000, 40_000_000, 40_000_000)
        by_hop = {s["hop"]: s for s in self.settlements()[-2:]}
        forest, cabin = by_hop[lab.hop.nym], by_hop[self.cabin.nym]
        self.assertEqual((forest["lock"], forest["debit"], forest["covered"]), (l1["id"], 10000, True))
        self.assertEqual((cabin["lock"], cabin["debit"], cabin["covered"]), (l2["id"], 2000, True))
        # one balance: both links' windows drew on it
        with mock.patch("time.time", return_value=lab.t + 10):
            rc, text = cli(["balance"], payer_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("deposits $0.050000", text); self.assertIn("drawn $0.012000", text)


class SettleWindow(unittest.TestCase):
    """`bwkit settle --window`: one window resolved from a node's own copies alone, by the Mint's rule."""

    def setUp(self):
        self.lab = Lab()
        self.lab.hop.config["link"] = {"price": 0.10, "margin": 0.10, "min_bytes": 65536, "patience_windows": 0,
                                       "medium": "wifi", "range_class": "building"}

    def tearDown(self):
        self.lab.close()

    def test_the_hop_and_the_payer_settle_a_disputed_window_from_their_own_copies(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)                          # agrees, under the pilot defaults
        rec, h = lab.hop.announce(now=lab.t + 1, since=lab.t)            # 10% from the window starting now on
        lab.hour(2_000_000_000, 2_050_000_000)                           # 5%: settled under the announcement
        lab.step(600, 2_500_000_000, 2_150_000_000)                      # the hop's meter reset mid-window: 500 MB against 100 MB
        t_first = lab.t - 600
        mint = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((mint["status"], mint["settled_bytes"], mint["link"]), ("disputed", 100_000_000, h))
        for env in (hop_env(lab), payer_env(lab)):
            rc, text = cli(["settle", "--window", str(lab.t - 60)], env)
            self.assertEqual(rc, 0, text)
            self.assertIn("the receipt, signed by bw-house: 500000000 bytes, ok", text)
            self.assertIn("the ack, signed by bw-forest: 100000000 bytes, ok", text)
            self.assertIn("settled at 100000000 bytes, DISPUTED beyond the margin: $0.010000, the Steward's fee $0.000500", text)
            s = json.loads(text[text.index("{"):])
            self.assertEqual((s["status"], s["settled_bytes"], s["t_first"], s["receipt_sig"], s["ack_sig"]),
                             ("disputed", 100_000_000, t_first, mint["receipt_sig"], mint["ack_sig"]))
        # the hop holds the announcement; the payer keeps none, so it settles under the pilot defaults and says so
        rc, hop_text = cli(["settle", "--window", str(lab.t - 60)], hop_env(lab))
        self.assertIn("the announcement in force: %s, margin 0.1, 0.1 USD/GB" % h[:16], hop_text)
        self.assertEqual(json.loads(hop_text[hop_text.index("{"):])["link"], h)
        rc, payer_text = cli(["settle", "--window", str(lab.t - 60)], payer_env(lab))
        self.assertIn("no announcement of mine in force at its start: the pilot defaults, margin 0.01, 0.1 USD/GB", payer_text)
        # the moment as a local time, to the minute, lands in the same window
        local = time.strftime("%Y-%m-%dT%H:%M", time.localtime(lab.t - 60))
        rc, text = cli(["settle", "--window", local], hop_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("settled at 100000000 bytes, DISPUTED", text)
        # the settled window before it, by the same door
        rc, text = cli(["settle", "--window", str(t_first - 1800)], hop_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("the ack, signed by bw-forest: 1050000000 bytes, ok", text)
        self.assertIn("settled at 1000000000 bytes, SETTLED within the margin: $0.100000, the Steward's fee $0.005000", text)

    def test_a_moment_no_window_holds_and_an_altered_copy_are_named(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        rc, text = cli(["settle", "--window", str(lab.t + 7200)], hop_env(lab))
        self.assertEqual(rc, 1)
        self.assertIn("no window of my copies holds", text)
        self.assertIn("the receipts here run", text)
        with self.assertRaises(SystemExit):
            cli(["settle", "--window", "yesterday"], hop_env(lab))
        with self.assertRaises(SystemExit) as cm:
            cli(["settle"], hop_env(lab))
        self.assertIn("settle takes a receipt file and an ack file, or --window", str(cm.exception))
        # a byte changed in the hop's ack: the copy fails its check and the window does not settle
        path = os.path.join(lab.hop.dir, "acks.jsonl")
        lines = open(path).read().splitlines()
        a = json.loads(lines[-1]); a["receipt"]["bytes"] += 1
        with open(path, "w") as f:
            f.write("\n".join(lines[:-1] + [json.dumps(a)]) + "\n")
        rc, text = cli(["settle", "--window", str(lab.t - 60)], hop_env(lab))
        self.assertEqual(rc, 1, text)
        self.assertIn("the ack in my copies fails its check: bad signature", text)
        # the ack gone: the receipt stands alone
        with open(path, "w") as f:
            f.write("")
        rc, text = cli(["settle", "--window", str(lab.t - 60)], hop_env(lab))
        self.assertEqual(rc, 1, text)
        self.assertIn("no ack chains to it in my copies", text)


class Owed(unittest.TestCase):
    """`bwkit owed`: the invoice line from a node's own copies, by the Mint's rule, set against the Mint's invoice."""

    WEEK = 7 * 86400

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_hop_and_payer_agree_with_the_mint(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        lab.hour(2_000_000_000, 2_000_000_000)
        lab.hour(2_500_000_000, 2_700_000_000)                     # disputed: the hop over the payer by 8%
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        mint_line = [l for l in lab.mint.invoice_text(month).split("\n") if " pays " in l][0]
        self.assertIn("3 windows (1 disputed), 2.50 GB, $0.2500: the relay's $0.2375, the Steward's $0.0125", mint_line)
        rc, text = cli(["owed", month], hop_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("from my own copies: 3 receipts and 3 acks under 0 announcements and 0 purchases (my own announcements; from the Mint through this node: purchases, the invoice, the prepayment registry) rebuilt into 3 settlements, 3 of them mine in " + month, text)
        self.assertIn(mint_line, text)                              # the hop prints the Mint's line from its own copies
        self.assertIn("%s  owed to me, the relay's share of every line: $0.2375" % month, text)
        self.assertIn("matches the Mint's invoice, figure for figure: the relay's $0.2375", text)
        self.assertNotIn("no purchases at hand", text)              # the Mint's registry was read; it is empty
        rc, text = cli(["owed", month], payer_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("from the Mint through this node: purchases, announcements, the invoice, the prepayment registry", text)
        self.assertIn(mint_line, text)
        self.assertIn("%s  I owe, carriage and premiums of every line: $0.2500" % month, text)
        self.assertIn("matches the Mint's invoice, figure for figure: I owe $0.2500", text)
        # a month with nothing on either side
        rc, text = cli(["owed", "2001-01"], hop_env(lab))
        self.assertEqual(rc, 0)
        self.assertIn("matches the Mint's invoice: neither side has a window of mine in 2001-01", text)
        # the Mint cannot be reached and no file is given: computed, not compared
        cfg = os.path.join(lab.root, "hop-dead-mint.json")
        with open(cfg, "w") as f:
            json.dump(dict(lab.hop.config, mint="http://127.0.0.1:9"), f)
        rc, text = cli(["owed", month], {"BWKIT_DIR": lab.hop.dir, "BWKIT_CONFIG": cfg})
        self.assertEqual(rc, 2)
        self.assertIn(mint_line, text)
        self.assertIn("the Mint's invoice was not read", text)
        self.assertIn("no purchases at hand (the Mint did not answer; pass --purchases <file>)", text)
        # with the Mint's invoice as a file, the comparison runs; one changed figure in it is named
        path = os.path.join(lab.root, "invoice.txt")
        with open(path, "w") as f:
            f.write(lab.mint.invoice_text(month).replace("the relay's $0.2375", "the relay's $0.2380"))
        rc, text = cli(["owed", month, "--invoice", path], {"BWKIT_DIR": lab.hop.dir, "BWKIT_CONFIG": cfg})
        self.assertEqual(rc, 1)
        self.assertIn("DIFFERS from the Mint's invoice:\n  relay with bw-house: $0.2375 here, $0.2380 on the Mint", text)

    def test_an_altered_copy_differs(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        lab.hour(2_000_000_000, 2_000_000_000)
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        # one byte count changed in the hop's own acks: that ack's signature no longer holds, the window drops out, the line differs
        p = lab.hop.path("acks.jsonl")
        with open(p) as f:
            lines = f.read().split("\n")
        a = json.loads(lines[1])
        a["receipt"]["bytes"] += 1
        lines[1] = json.dumps(a, sort_keys=True)
        with open(p, "w") as f:
            f.write("\n".join(lines))
        rc, text = cli(["owed", month], hop_env(lab))
        self.assertEqual(rc, 1, text)
        self.assertIn("left out: acks.jsonl line 2: bad signature", text)
        self.assertIn("DIFFERS from the Mint's invoice:\n  windows with bw-house: 1 here, 2 on the Mint", text)
        self.assertIn("bytes with bw-house: 1.00 GB here, 2.00 GB on the Mint", text)
        self.assertIn("relay with bw-house: $0.0950 here, $0.1900 on the Mint", text)

    def test_premiums_come_from_the_mints_purchases(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 3, 1.0, lab.t + self.WEEK, now=lab.t + 1)
        lab.hour(200_000_000, 200_000_000)
        lab.hour(220_000_000, 220_000_000)                        # short: the premium in proportion, the rest returns
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        mint_text = lab.mint.invoice_text(month)
        self.assertIn("+ $0.0024 premium on 2 purchased windows", mint_text)
        rc, text = cli(["owed", month], hop_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("from the Mint through this node: purchases, the invoice, the prepayment registry", text)
        self.assertIn("+ $0.0024 premium on 2 purchased windows ($0.0000 of it the Steward's)", text)
        self.assertIn("returned to bw-house on short windows: $0.0006", text)
        self.assertIn("matches the Mint's invoice, figure for figure", text)
        # the same copies with no purchases at hand: the premium is missing and the comparison says where
        cfg = os.path.join(lab.root, "hop-dead-mint.json")
        with open(cfg, "w") as f:
            json.dump(dict(lab.hop.config, mint="http://127.0.0.1:9"), f)
        path = os.path.join(lab.root, "invoice.txt")
        with open(path, "w") as f:
            f.write(mint_text)
        rc, text = cli(["owed", month, "--invoice", path], {"BWKIT_DIR": lab.hop.dir, "BWKIT_CONFIG": cfg})
        self.assertEqual(rc, 1, text)
        self.assertIn("no purchases at hand", text)
        self.assertIn("premium with bw-house: $0.0000 here, $0.0024 on the Mint", text)
        self.assertIn("purchases with bw-house: 0 here, 2 on the Mint", text)
        rc, text = cli(["owed", month, "--invoice", path, "--purchases", lab.mint.path("purchases.jsonl")], {"BWKIT_DIR": lab.hop.dir, "BWKIT_CONFIG": cfg})
        self.assertEqual(rc, 0, text)

    def test_a_gap_in_my_copies_is_named_and_the_other_partys_copy_fills_it(self):
        lab = self.lab
        lab.hour(1_000_000_000, 1_000_000_000)
        lab.hour(2_000_000_000, 2_000_000_000)
        lab.hour(3_000_000_000, 3_000_000_000)
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        # the hop's copy of the payer's receipt for the first window is gone, as on a hop from before 0.4.0 kept it
        p = lab.hop.path("receipts.jsonl")
        with open(p) as f:
            lines = [l for l in f.read().split("\n") if l]
        with open(p, "w") as f:
            f.write("\n".join(lines[1:]) + "\n")
        rc, text = cli(["owed", month], hop_env(lab))
        self.assertEqual(rc, 1, text)
        self.assertIn("1 acks have no receipt in my copies, so their windows are not rebuilt here", text)
        self.assertIn("windows with bw-house: 2 here, 3 on the Mint", text)
        rc, text = cli(["owed", month, "--receipts", lab.payer.path("receipts.jsonl")], hop_env(lab))
        self.assertEqual(rc, 0, text)
        self.assertIn("receipts from receipts.jsonl added to mine", text)
        self.assertNotIn("have no receipt", text)
        self.assertIn("matches the Mint's invoice, figure for figure: the relay's $0.2850", text)
        # a receipt from before profile 1 (no `proto` on the envelope; the signature covers the tuple, not the envelope) is
        # summed without a fee, and the text says so; this lab's Mint took one, so the comparison names the fee alone
        p = lab.payer.path("receipts.jsonl")
        with open(p) as f:
            envs = [json.loads(l) for l in f.read().split("\n") if l]
        del envs[0]["proto"]
        with open(p, "w") as f:
            f.write("\n".join(json.dumps(e, sort_keys=True) for e in envs) + "\n")
        rc, text = cli(["owed", month], payer_env(lab))
        self.assertEqual(rc, 1, text)
        self.assertIn("1 settlements are from before profile 1 (no `proto` on the receipt): summed without a fee", text)
        self.assertIn("DIFFERS from the Mint's invoice:\n  relay with bw-forest: $0.2900 here, $0.2850 on the Mint\n  fee with bw-forest: $0.0100 here, $0.0150 on the Mint\n", text)

    def test_the_mint_declines_and_the_proxy_carries_the_invoice(self):
        lab = self.lab
        with self.assertRaises(SystemExit):
            cli(["owed"], mint_env(lab))
        lab.hour(1_000_000_000, 1_000_000_000)
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        status, body = bwkit.http_get(lab.hop_url + "/mint/invoice?month=" + month)
        self.assertEqual(status, 200)
        self.assertEqual(body, lab.mint.invoice_text(month) + "the month so far, computed now; the Mint writes %s.txt on the first of the next month\n" % month)
        self.assertEqual(json.loads(bwkit.http_get(lab.hop_url + "/mint/invoices")[1]), [])


class Links(unittest.TestCase):
    """Link announcements (spec, Section 7): signed by the hop, registered with the Mint, in force from `since`."""

    def setUp(self):
        self.lab = Lab()
        self.lab.hop.config["link"] = {"price": 0.10, "margin": 0.10, "min_bytes": 65536, "patience_windows": 0,
                                       "medium": "wifi", "range_class": "building"}

    def tearDown(self):
        self.lab.close()

    def settlements(self):
        return [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]

    def resign(self, priv, rec, **changes):
        body = {k: v for k, v in rec.items() if k != "sig"}
        body.update(changes)
        return dict(body, sig=bwkit.sign_link(priv, body))

    def test_announcement_governs_the_windows_that_start_after_it(self):
        self.lab.hour(100_000_000, 105_000_000)               # a 5% gap under the pilot's 1%: disputed, no announcement
        s1 = self.settlements()[-1]
        self.assertEqual((s1["proto"], s1["status"], s1["link"], s1["margin"], s1["min_bytes"], s1["price_usd_per_gb"]),
                         (1, "disputed", None, 0.01, 65536, 0.1))
        rec, h = self.lab.hop.announce(now=self.lab.t + 1)    # since = now; the window running now started before it
        self.assertEqual((rec["kind"], rec["proto"], rec["relay"], rec["payer"], rec["domain"], rec["since"]),
                         ("link", 1, self.lab.hop.nym, "*", self.lab.mint.nym, self.lab.t + 1))
        self.assertEqual((rec["price"], rec["margin"], rec["min_bytes"], rec["medium"], rec["range_class"], rec["unit"], rec["carry"]),
                         (0.1, 0.1, 65536, "wifi", "building", "USD/GB", 0))
        self.assertTrue(bwkit.verify_link(rec))
        bwkit.check_link(rec)
        self.assertEqual(bwkit.link_hash(rec), h)
        self.assertEqual(len(h), 64)
        self.assertEqual(self.lab.mint.load_links(), [rec])                   # the Mint's registry
        self.assertEqual(self.lab.hop.load_links(), [rec])                    # the hop's own copy
        self.assertEqual(json.loads(bwkit.http_get(self.lab.mint_url + "/links")[1]), [rec])
        st = json.loads(bwkit.http_get(self.lab.mint_url + "/status")[1])
        self.assertEqual((st["links"], st["proto"], st["impl"]), ([rec], [1], "bwkit/" + bwkit.VERSION))
        hs = json.loads(bwkit.http_get(self.lab.hop_url + "/status")[1])
        self.assertEqual((hs["link"]["margin"], hs["link"]["medium"], hs["patience"][self.lab.payer.nym]["short"], hs["proto"]), (0.1, "wifi", 0, [1]))
        self.lab.hour(200_000_000, 210_000_000)               # started at self.lab.t, before since: still the defaults (5% gap)
        s2 = self.settlements()[-1]
        self.assertEqual((s2["status"], s2["link"], s2["margin"]), ("disputed", None, 0.01))
        out = self.lab.hour(300_000_000, 320_000_000)         # starts after since: a 10% gap is within the 10% margin
        s3 = self.settlements()[-1]
        self.assertEqual((s3["status"], s3["link"], s3["margin"], s3["min_bytes"], s3["price_usd_per_gb"], s3["amount_usd"], s3["fee_usd"]),
                         ("settled", h, 0.1, 65536, 0.1, 0.01, 0.0005))
        # offline, with the announcement, the same record; without it, the defaults
        self.assertEqual(bwkit.resolve(out["receipt"], out["ack"], 0.1, now=s3["t"], link=rec), s3)
        self.assertEqual(bwkit.resolve(out["receipt"], out["ack"], 0.1, now=s3["t"])["status"], "disputed")
        rp, ap, lp = [os.path.join(self.lab.root, n) for n in ("r.json", "a.json", "l.json")]
        for path, obj in ((rp, out["receipt"]), (ap, out["ack"]), (lp, rec)):
            with open(path, "w") as f:
                json.dump(obj, f)
        rc, text = cli(["settle", rp, ap, "--link", lp], {})
        self.assertEqual(rc, 0)
        self.assertEqual({k: v for k, v in json.loads(text).items() if k != "t"}, {k: v for k, v in s3.items() if k != "t"})
        rc, text = cli(["verify", lp], {})
        self.assertEqual((rc, "link by %s" % self.lab.hop.nym in text), (0, True))
        # a later announcement supersedes for the windows that start from its since; the earlier keeps its own
        self.lab.hop.config["link"]["price"] = 0.2
        rec2, h2 = self.lab.hop.announce(now=self.lab.t, since=self.lab.t)
        self.assertNotEqual(h2, h)
        self.lab.hour(400_000_000, 420_000_000)
        s4 = self.settlements()[-1]
        self.assertEqual((s4["link"], s4["price_usd_per_gb"], s4["amount_usd"], s4["fee_usd"]), (h2, 0.2, 0.02, 0.001))
        links = self.lab.mint.load_links()
        self.assertEqual(bwkit.link_in_force(links, self.lab.payer.nym, self.lab.hop.nym, s3["t_first"]), rec)
        self.assertEqual(bwkit.link_in_force(links, self.lab.payer.nym, self.lab.hop.nym, s4["t_first"]), rec2)
        self.assertIsNone(bwkit.link_in_force(links, self.lab.payer.nym, self.lab.hop.nym, s1["t_first"]))
        rc, text = cli(["links"], mint_env(self.lab))
        self.assertEqual((rc, text.count("bw-forest for any payer")), (0, 2))

    def test_which_announcement_is_in_force(self):
        a = {"relay": "h", "payer": "*", "since": 100}
        b = {"relay": "h", "payer": "p", "since": 100}
        c = {"relay": "h", "payer": "*", "since": 200}
        d = {"relay": "other", "payer": "*", "since": 50}
        e = {"relay": "h", "payer": "q", "since": 150}
        self.assertIsNone(bwkit.link_in_force([a, b, c, d, e], "p", "h", 99))
        self.assertIs(bwkit.link_in_force([a, b, c, d, e], "p", "h", 100), b)      # the same since: the payer's own
        self.assertIs(bwkit.link_in_force([a, c, d], "p", "h", 150), a)
        self.assertIs(bwkit.link_in_force([a, b, c, d, e], "p", "h", 200), c)      # the newest since
        self.assertIs(bwkit.link_in_force([a, b, c, d, e], "q", "h", 160), e)
        self.assertIs(bwkit.link_in_force([a, b, c, d, e], "q", "h", 300), c)
        self.assertIsNone(bwkit.link_in_force([a, b, c, e], "p", "other", 300))
        f, g = dict(a, note=1), dict(a, note=2)                                      # still tied: the greater hash
        pick = bwkit.link_in_force([f, g], "p", "h", 100)
        self.assertEqual(bwkit.link_hash(pick), max(bwkit.link_hash(f), bwkit.link_hash(g)))
        self.assertEqual(bwkit.link_params(None)["margin"], 0.01)
        self.assertEqual(bwkit.link_params(dict(bwkit.PILOT_LINK, margin=0.3, relay="h"))["margin"], 0.3)

    def test_mint_refuses_what_it_must(self):
        import time
        rec, h = self.lab.hop.announce(now=self.lab.t, post=False)
        self.assertEqual(self.lab.hop.load_links(), [])                       # not posted, not kept
        post = lambda r: bwkit.http_post(self.lab.mint_url + "/link", r)   # noqa: E731
        self.assertEqual(post(rec), (200, {"stored": h}))
        status, body = post(rec)
        self.assertEqual((status, body["error"]), (409, "duplicate"))
        status, body = post(dict(rec, margin=0.5))
        self.assertEqual((status, body["error"]), (400, "bad signature"))
        status, body = post(dict(rec, extra=1))
        self.assertEqual(status, 400)
        hop = self.lab.hop
        for changes, code, word in ((dict(domain=self.lab.payer.nym), 409, "domain"),
                                    (dict(carry=1), 409, "profile"), (dict(light_time_s=10), 409, "profile"),
                                    (dict(unit="EUR/GB"), 409, "profile"), (dict(contact_plan={"at": 1}), 409, "profile"),
                                    (dict(payer=self.lab.mint.nym), 403, None),            # not in the peer list
                                    (dict(since=int(time.time()) - 60), 409, "since")):   # backdated
            status, body = post(self.resign(hop.priv, rec, **changes))
            self.assertEqual(status, code, (changes, body))
            if word:
                self.assertEqual(body["error"], word, (changes, body))
        stranger = bwkit.Ed25519PrivateKey.generate()
        status, body = post(self.resign(stranger, rec, relay=bwkit.nym_of_pub(stranger.public_key())))
        self.assertEqual(status, 403)
        status, body = post(self.resign(hop.priv, rec, payer=self.lab.payer.nym, since=self.lab.t + 5))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.lab.mint.load_links()), 2)
        # an announcement that would change a window the Mint already holds is refused
        self.lab.hour(1000, 1000)
        status, body = post(self.resign(hop.priv, rec, since=self.lab.t - 3600, margin=0.2))
        self.assertEqual((status, body["error"]), (409, "since"))
        self.assertIn("already held", body["detail"])
        for bad in (dict(rec, margin=2), dict(rec, min_bytes=-1), dict(rec, medium="Wi Fi"), dict(rec, since="now"),
                    dict(rec, proto=2), dict(rec, price=True), dict(rec, receipt_lifetime_s=-1)):
            with self.assertRaises(ValueError):
                bwkit.check_link(bad)
        hop.config["link"]["carry"] = 1                                        # the hop cannot announce outside profile 1
        with self.assertRaises(SystemExit):
            hop.announce(now=self.lab.t, post=False)


class Fee(unittest.TestCase):
    """The Steward's fee (spec, Section 8): f of every settlement, shown apart on the invoice."""

    def test_every_settlement_carries_the_stewards_fee(self):
        import time
        lab = Lab()
        try:
            lab.hour(1_000_000_000, 1_000_000_000)
            lab.hour(3_000_000_000, 2_000_000_000)
            ss = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"]
            self.assertEqual([(s["amount_usd"], s["steward_fee"], s["fee_usd"]) for s in ss], [(0.1, 0.05, 0.005)] * 2)
            month = time.strftime("%Y-%m", time.localtime(lab.t))
            o = lab.mint.invoice(month)[(lab.payer.nym, lab.hop.nym)]
            self.assertEqual((o["amount_usd"], o["fee_usd"], o["relay_usd"]), (0.2, 0.01, 0.19))
            # a settlement from before profile 1 carries no fee, and none is taken from it
            legacy = bwkit.legacy_shape(dict(ss[0], receipt_sig="legacy", t_last=ss[0]["t_last"] + 1))
            self.assertEqual(set(ss[0]) - set(legacy), set(bwkit.SETTLEMENT_PROFILE_KEYS))
            lab.mint.append("ledger.jsonl", legacy)
            o = lab.mint.invoice(month)[(lab.payer.nym, lab.hop.nym)]
            self.assertEqual((o["windows"], o["amount_usd"], o["fee_usd"], o["relay_usd"]), (3, 0.3, 0.01, 0.29))
            # f is the Mint's configuration
            lab.mint.config["steward_fee"] = 0.1
            lab.hour(4_000_000_000, 4_000_000_000)
            s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
            self.assertEqual((s["steward_fee"], s["fee_usd"]), (0.1, 0.01))
            rc, text = cli(["invoice", month], mint_env(lab))
            self.assertEqual(rc, 0)
            self.assertIn("4 windows (2 disputed), 4.00 GB, $0.4000: the relay's $0.3800, the Steward's $0.0200", text)
            self.assertIn("the Network Steward's share: $0.0200", text)
            rc, text = cli(["ledger"], mint_env(lab))
            self.assertIn("fee $0.005000  margin 0.01 (default)", text)
        finally:
            lab.close()


class Patience(unittest.TestCase):
    """The hop's patience (spec, Section 12): short windows counted per payer, the decline, the hook, the reset."""

    def setUp(self):
        self.lab = Lab()
        self.hook_out = os.path.join(self.lab.root, "declined.txt")
        hook = os.path.join(self.lab.root, "on-decline.sh")
        with open(hook, "w") as f:
            f.write('#!/bin/sh\necho "$1" >> "%s"\n' % self.hook_out)
        os.chmod(hook, 0o755)
        self.lab.hop.config["link"] = {"patience_windows": 2, "margin": 0.01, "min_bytes": 65536}
        self.lab.hop.config["on_decline"] = hook

    def tearDown(self):
        self.lab.close()

    def test_hop_declines_after_patience_windows_and_runs_the_hook(self):
        import time
        nym = self.lab.payer.nym
        self.lab.hour(1_000_000, 1_000_000)                   # agrees: not short
        self.lab.hour(3_000_000, 1_500_000)                   # the payer's count is the larger: not short
        self.assertEqual(self.lab.hop.patience_state()[nym]["short"], 0)
        self.lab.hour(4_000_000, 4_000_000)                   # payer 1 MB, hop 2.5 MB: short, 1 (a hop over-count looks the same)
        self.lab.hour(4_500_000, 6_000_000)                   # short, 2: patience spent
        self.assertEqual(self.lab.hop.patience_state()[nym], {"short": 2, "declined": False, "declined_at": None})
        out = self.lab.hour(5_000_000, 7_000_000)             # the next receipt is declined
        self.assertIsNone(out["ack"])
        ps = self.lab.hop.patience_state()[nym]
        self.assertEqual((ps["short"], ps["declined"], ps["declined_at"]), (2, True, self.lab.t))
        for _ in range(30):                                    # the hook ran with the payer's NYM as its argument
            if os.path.exists(self.hook_out):
                break
            time.sleep(0.1)
        with open(self.hook_out) as f:
            self.assertEqual(f.read().split(), [nym])
        st = json.loads(bwkit.http_get(self.lab.hop_url + "/status")[1])
        self.assertTrue(st["patience"][nym]["declined"])
        self.assertEqual(st["link"]["patience_windows"], 2)
        out = self.lab.hour(5_500_000, 8_000_000)             # and keeps declining, the hook not run again
        self.assertIsNone(out["ack"])
        with open(self.hook_out) as f:
            self.assertEqual(len(f.read().split()), 1)
        self.assertEqual(self.lab.mint.pending()[0].__len__(), 2)   # two receipts without ack on the Mint
        # the operator clears it; the next window is acked and covers the lost ones at the payer's count
        rc, text = cli(["patience"], hop_env(self.lab))
        self.assertIn("2 short, declined since", text)
        rc, text = cli(["patience", "--reset", nym], hop_env(self.lab))
        self.assertEqual((rc, self.lab.hop.patience_state()), (0, {}))
        out = self.lab.hour(6_000_000, 9_000_000)
        self.assertIsNotNone(out["ack"])
        self.assertEqual(out["ack"]["receipt"]["bytes"], 3_000_000)   # the hop's count since its last ack
        s = [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((s["settled_bytes"], s["status"]), (500_000, "disputed"))

    def test_patience_zero_never_declines_and_the_tolerance_is_the_links(self):
        self.lab.hop.config["link"] = {"patience_windows": 0, "clock_tolerance_s": 30}
        for i in range(4):
            out = self.lab.hour((i + 1) * 100_000, (i + 1) * 1_000_000, skew=12)   # short every time, and 12 s off
            self.assertIsNotNone(out["ack"])
        self.assertEqual(self.lab.hop.patience_state()[self.lab.payer.nym]["short"], 4)
        self.lab.hop.config["link"]["clock_tolerance_s"] = 5
        self.assertIsNone(self.lab.hour(500_000, 5_000_000, skew=12)["ack"])


class Profile(unittest.TestCase):
    """`proto: 1` in every record the kit writes; readers take a record without it as profile 1 and refuse other profiles."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_proto_in_every_envelope_and_record(self):
        out = self.lab.hour(1000, 1000)
        self.assertEqual((out["receipt"]["proto"], out["receipt"]["impl"]), (1, "bwkit/" + bwkit.VERSION))
        self.assertEqual((out["ack"]["proto"], out["ack"]["impl"]), (1, "bwkit/" + bwkit.VERSION))
        self.assertNotIn("bwkit", out["receipt"])
        for e in self.lab.mint.ledger_lines():
            if e["kind"] in ("settlement", "commitment"):
                self.assertEqual(e["proto"], 1, e["kind"])
        self.assertEqual(self.lab.mint.proof(self.lab.t - 3600)["proto"], 1)
        # a 0.2.0 envelope: no proto, `bwkit` where `impl` is now: the hop acks it and the Mint stores it
        env = self.lab.payer.make_receipt(self.lab.t + 3600)
        del env["proto"], env["impl"]
        env["bwkit"] = "0.2.0"
        self.lab._patch_hop_clock(self.lab.t + 3600)
        ack = self.lab.hop.ack(env)
        self.assertEqual(ack["proto"], 1)
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", [env, ack])
        self.assertEqual((status, len(body["settlements"])), (200, 1))
        # another profile is refused everywhere
        env2 = dict(self.lab.payer.make_receipt(self.lab.t + 7200), proto=2)
        with self.assertRaises(ValueError):
            bwkit.check_envelope(env2)
        self.assertEqual(bwkit.http_post(self.lab.mint_url + "/receipt", env2)[0], 400)
        self.assertEqual(bwkit.http_post(self.lab.hop_url + "/ack", env2)[0], 400)
        doc = dict(self.lab.mint.proof(self.lab.t - 3600), proto=2)
        self.assertFalse(bwkit.check_proof(doc)[0])
        self.assertFalse(bwkit.check_proof(dict(doc, proto=True))[0])

    def test_mint_refuses_a_second_record_for_a_window_it_holds(self):
        out = self.lab.hour(1000, 1000)
        r2 = dict(out["receipt"]["receipt"], bytes=999)             # the same window, another count, re-signed
        env2 = dict(out["receipt"], receipt=r2, sig=bwkit.sign_receipt(self.lab.payer.priv, r2))
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", env2)
        self.assertEqual((status, body["error"]), (409, "replay"))
        a2 = dict(out["ack"]["receipt"], bytes=2000)                 # a second ack for the same receipt
        ack2 = dict(out["ack"], receipt=a2, sig=bwkit.sign_receipt(self.lab.hop.priv, a2))
        status, body = bwkit.http_post(self.lab.mint_url + "/receipt", ack2)
        self.assertEqual((status, body["error"]), (409, "replay"))
        self.assertEqual(len(self.lab.mint.ledger_lines()), 4)       # nothing stored
        # the rebuild keeps the first and names the second
        rows = [(1, out["receipt"]), (2, env2)]
        entries, rep = bwkit.rebuild(rows, [(1, out["ack"]), (2, ack2)], now=self.lab.t)
        self.assertEqual((rep["receipts"], rep["acks"], rep["settlements"]), (1, 1, 1))
        self.assertEqual(len(rep["bad"]), 2)
        self.assertTrue(all("replay" in b for b in rep["bad"]), rep["bad"])
        self.assertEqual(bwkit.compare(entries, self.lab.mint.ledger_lines())[0], True)


class RebuildWithLinks(unittest.TestCase):
    """The rebuild's third input (spec, Section 11): the announcements; and a ledger from before profile 1."""

    def setUp(self):
        self.lab = Lab()
        self.lab.hop.config["link"] = {"margin": 0.10}
        self.lab.hour(100_000_000, 105_000_000)               # the defaults: disputed
        self.rec, self.h = self.lab.hop.announce(now=self.lab.t, since=self.lab.t)
        self.lab.hour(200_000_000, 210_000_000)               # under the announcement: settled
        self.lab.hour(300_000_000, 340_000_000)               # under it: disputed
        self.files = {}
        for name, src in (("receipts.jsonl", self.lab.payer.path("receipts.jsonl")), ("acks.jsonl", self.lab.hop.path("acks.jsonl")),
                          ("links.jsonl", self.lab.hop.path("links.jsonl"))):
            self.files[name] = os.path.join(self.lab.root, name)
            shutil.copy(src, self.files[name])
        self.ledger = self.lab.mint.path("ledger.jsonl")

    def tearDown(self):
        self.lab.close()

    def rebuild(self, with_links=True):
        read = lambda n: bwkit.read_jsonl(self.files[n])[0]   # noqa: E731
        return bwkit.rebuild(read("receipts.jsonl"), read("acks.jsonl"), read("links.jsonl") if with_links else (), now=self.lab.t + 9)

    def test_rebuild_with_the_announcements_matches_and_without_them_differs(self):
        entries, rep = self.rebuild()
        self.assertEqual((rep["links"], rep["settlements"], rep["disputed"], rep["bad"]), (1, 3, 2, []))
        mine = [e for e in entries if e["kind"] == "settlement"]
        self.assertEqual([s["link"] for s in mine], [None, self.h, self.h])
        agree, verdict, lines = bwkit.compare(entries, self.lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        self.assertEqual(verdict, "AGREE: 3 settlements in 3 hours rebuilt from the parties' copies match the Mint's ledger and its 3 commitments")
        entries2, rep2 = self.rebuild(with_links=False)
        agree, verdict, lines = bwkit.compare(entries2, self.lab.mint.ledger_lines())
        self.assertFalse(agree)
        self.assertTrue(verdict.startswith("DIFFER in windows "), verdict)
        self.assertEqual(len(lines), 4, lines)                 # two windows, and their two hours' roots
        self.assertIn("link None here, '%s' on the Mint" % self.h, lines[0])
        self.assertIn("margin 0.01 here, 0.1 on the Mint", lines[0])
        self.assertIn("status 'disputed' here, 'settled' on the Mint", lines[0])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = bwkit.main(["rebuild", self.files["receipts.jsonl"], self.files["acks.jsonl"], self.files["links.jsonl"], "--compare", self.ledger])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertTrue(out.getvalue().startswith("rebuilt 3 receipts and 3 acks under 1 announcements and 0 purchases into 3 settlements (2 disputed) in 3 hours"), out.getvalue())
        # the Mint's copy of the registry serves as well as the hop's
        shutil.copy(self.lab.mint.path("links.jsonl"), self.files["links.jsonl"])
        self.assertTrue(bwkit.compare(self.rebuild()[0], self.lab.mint.ledger_lines())[0])
        # a forged announcement in the file is left out and named
        with open(self.files["links.jsonl"], "a") as f:
            f.write(json.dumps(dict(self.rec, margin=0.5)) + "\n")
        entries3, rep3 = self.rebuild()
        self.assertEqual(rep3["bad"], ["links.jsonl line 2: bad signature"])
        self.assertTrue(bwkit.compare(entries3, self.lab.mint.ledger_lines())[0])

    def legacy_ledger(self, entries, until=None):
        """The Mint's ledger as 0.2.0 wrote it, up to the hour `until`: settlements without the profile-1 members, commitments over those."""
        out, by_hour = [], {}
        for e in entries:
            if e["kind"] == "settlement" and (until is None or bwkit.commit_hour(e) < until):
                e = bwkit.legacy_shape(e)
            if e["kind"] == "settlement":
                by_hour.setdefault(bwkit.commit_hour(e), []).append(e)
            elif e["kind"] == "commitment":
                e = bwkit.make_commitment(self.lab.mint.priv, by_hour[e["window"]], e["window"], e["t"])
                if until is None or e["window"] < until:
                    del e["proto"]
            out.append(e)
        return out

    def test_a_ledger_from_before_profile_1_compares_in_its_own_form(self):
        lab = Lab()                                            # a lab with no announcement, as the 0.2.0 nodes ran
        try:
            lab.hour(1_000_000, 1_000_000)
            lab.hour(3_000_000, 2_000_000)
            lab.step(600, 3_500_000, 2_500_000)
            self.lab, keep = lab, self.lab
            try:
                legacy = self.legacy_ledger(lab.mint.ledger_lines())
            finally:
                self.lab = keep
            self.assertTrue(all("proto" not in e for e in legacy if e["kind"] in ("settlement", "commitment")))
            self.assertTrue(all(bwkit.verify_commitment(e) for e in legacy if e["kind"] == "commitment"))
            entries, rep = bwkit.rebuild(bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0],
                                         bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0], now=lab.t + 9)
            self.assertTrue(all(s["proto"] == 1 for s in entries if s["kind"] == "settlement"))
            agree, verdict, lines = bwkit.compare(entries, legacy)
            self.assertTrue(agree, (verdict, lines))
            self.assertEqual(verdict, "AGREE: 3 settlements in 3 hours rebuilt from the parties' copies match the Mint's ledger and its 3 commitments "
                                      "(3 settled before profile 1, compared in that form)")
            # a mixed ledger: the first two hours before the upgrade, the last after
            self.lab, keep = lab, self.lab
            try:
                mixed = self.legacy_ledger(lab.mint.ledger_lines(), until=lab.t - 600 - (lab.t - 600) % 3600)
            finally:
                self.lab = keep
            agree, verdict, lines = bwkit.compare(entries, mixed)
            self.assertTrue(agree, (verdict, lines))
            self.assertIn("(2 settled before profile 1, compared in that form)", verdict)
            # and a legacy record differing in a shared field is still a difference
            legacy[2]["settled_bytes"] += 1
            agree, verdict, lines = bwkit.compare(entries, legacy)
            self.assertFalse(agree)
            self.assertIn("settled_bytes 1000000 here, 1000001 on the Mint", lines[0])
        finally:
            lab.close()

    def test_a_pre_profile_record_under_an_announcement_is_a_difference(self):
        # the Mint's ledger stripped to the 0.2.0 shape although an announcement was in force: the rebuild says so
        legacy = self.legacy_ledger(self.lab.mint.ledger_lines())
        entries, rep = self.rebuild()
        agree, verdict, lines = bwkit.compare(entries, legacy)
        self.assertFalse(agree)
        self.assertEqual(sum(1 for line in lines if "settled under announcement %s here; the Mint settled it before profile 1" % self.h[:16] in line), 2)


class Vectors(unittest.TestCase):
    """The kit against its own vectors (spec/CONFORMANCE.md): what it writes now is what is committed."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
        import conform
        import vectors
        cls.vectors, cls.conform = vectors, conform

    def test_the_committed_vectors_are_what_the_kit_writes(self):
        self.assertEqual(self.vectors.check(), [])
        files = self.vectors.generate(self.vectors.inputs())
        self.assertEqual(set(files), {"keys.json", "receipt.json", "ack.json", "link.json", "deposit.json", "lock.json", "claim.json", "settlement-default.json",
                                      "settlement-disputed.json", "settlement-settled.json", "purchase.json", "settlement-purchased.json", "settlement-claimed.json",
                                      "commitment.json", "proof.json", "rebuild/receipts.jsonl", "rebuild/acks.jsonl",
                                      "rebuild/links.jsonl", "rebuild/purchases.jsonl", "rebuild/prepay.jsonl", "rebuild/ledger.jsonl"})
        sp = files["settlement-purchased.json"]
        self.assertEqual((sp["purchase"], sp["premium_usd"], sp["from_poster_usd"], sp["from_steward_usd"], sp["refund_usd"], sp["fee_usd"]),
                         (files["purchase.json"]["id"], 0.0006, 0.0006, 0.0, 0.0, 0.00033))
        self.assertIn('"from_steward_usd":0.0,', bwkit.canon_json(sp))          # floats, never the integer 0, in the leaf's bytes
        self.assertEqual((files["settlement-default.json"]["link"], files["settlement-default.json"]["status"]), (None, "settled"))
        self.assertEqual((files["settlement-disputed.json"]["link"], files["settlement-disputed.json"]["status"]),
                         (bwkit.link_hash(files["link.json"]), "disputed"))
        self.assertEqual((files["settlement-settled.json"]["price_usd_per_gb"], files["settlement-settled.json"]["margin"]), (0.2, 0.05))
        self.assertEqual((files["commitment.json"]["count"], len(files["proof.json"]["settlements"])), (3, 3))
        self.assertTrue(bwkit.check_proof(files["proof.json"], files["keys.json"]["mint"]["nym"])[0])
        # a claim and a receipt for one window, both ways (spec, Section 16, the rebuild): the second window's claim came an hour
        # after its acknowledgement and is left out; the eighth's receipt was closed inside the clock tolerance of its claim, which stands
        sc = files["settlement-claimed.json"]
        self.assertEqual((sc["status"], sc["hop_bytes"], sc["settled_bytes"], sc["amount_usd"], sc["debit"]), ("claimed", 55_000_000, 40_000_000, 0.008, 8000))
        ss = [e for e in files["rebuild/ledger.jsonl"] if e["kind"] == "settlement"]
        self.assertEqual([(s["status"], s.get("debit")) for s in ss if s["t_first"] == sc["t_first"]], [("claimed", 8000), ("disputed", None)])
        self.assertEqual([(s["status"], s.get("lock")) for s in ss if s["t_first"] == files["lock.json"]["t_first"]], [("disputed", files["lock.json"]["id"])])
        self.assertEqual([r["kind"] for r in files["rebuild/prepay.jsonl"]], ["deposit", "lock", "claim", "lock", "claim"])

    def test_conform_passes_on_the_vectors_and_fails_on_a_changed_byte(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.conform.main([self.vectors.VECTORS_DIR]), 0)
        self.assertIn("conformance: PASS", out.getvalue())
        tmp = os.path.join(tempfile.mkdtemp(prefix="bwkit-conform-"), "v")
        shutil.copytree(self.vectors.VECTORS_DIR, tmp)
        try:
            p = os.path.join(tmp, "settlement-settled.json")
            with open(p) as f:
                s = json.load(f)
            s["settled_bytes"] += 1
            with open(p, "w") as f:
                json.dump(s, f)
            p = os.path.join(tmp, "proof.json")
            with open(p) as f:
                doc = json.load(f)
            doc["settlements"][1]["path"][0][0] = "L" if doc["settlements"][1]["path"][0][0] == "R" else "R"
            with open(p, "w") as f:
                json.dump(doc, f)
            os.remove(os.path.join(tmp, "ack.json"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.conform.main([tmp]), 1)
            text = out.getvalue()
            self.assertIn("FAIL settlement-settled.json: $.settled_bytes: 20000001 here, 20000000 expected", text)
            self.assertIn("FAIL proof.json: $.settlements[1].path[0][0]", text)
            self.assertIn("FAIL ack.json:", text)
            self.assertIn("FAIL proof.json verifies against the Mint's NYM", text)
            self.assertIn("ok   commitment.json", text)
            self.assertIn("conformance: FAIL", text)
        finally:
            shutil.rmtree(os.path.dirname(tmp))

    def test_the_vectors_pin_the_number_encodings(self):
        files = self.vectors.generate(self.vectors.inputs())
        ss = [e for e in files["rebuild/ledger.jsonl"] if e["kind"] == "settlement"]
        amounts = {json.dumps(s["amount_usd"]) for s in ss}
        fees = {json.dumps(s["fee_usd"]) for s in ss}
        self.assertTrue({"0.0", "5e-05", "0.01"} <= amounts, amounts)   # positional, exponent, and the zero with its point
        self.assertIn("3e-06", fees)
        tiny = [s for s in ss if s["settled_bytes"] == 1712][0]
        self.assertIn('"amount_usd":0.0,', bwkit.canon_json({k: v for k, v in tiny.items() if k != "t"}))
        small = [s for s in ss if s["settled_bytes"] == 500_000][0]
        self.assertIn('"amount_usd":5e-05,"fee_usd":3e-06,', bwkit.canon_json(small).replace('"hop"', "").replace("", ""))


class Purchases(unittest.TestCase):
    """Purchases (spec, Section 15): posted by a payer, settled against with the premium split, the Steward's match under the cap."""

    WEEK = 7 * 86400

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def settlements(self):
        return [e for e in self.lab.mint.ledger_lines() if e["kind"] == "settlement"]

    def steward_key(self):
        """The Steward's key beside the Mint's, as `bwkit steward keygen` makes it."""
        from cryptography.hazmat.primitives import serialization
        priv = bwkit.Ed25519PrivateKey.generate()
        with open(self.lab.mint.path("steward.priv"), "wb") as f:
            f.write(priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
        self.lab.mint.load_index()
        self.assertEqual(self.lab.mint.index["steward_nym"], bwkit.nym_of_pub(priv.public_key()))
        return priv

    def test_payer_posts_and_windows_settle_against_it(self):
        import time
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)                        # before the purchase: no premium
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 3, 1.0, lab.t + self.WEEK, now=lab.t + 1)
        self.assertEqual((rec["kind"], rec["proto"], rec["program"], rec["poster"], rec["unit"], rec["matches"], rec["proving"]),
                         ("purchase", 1, "payer", lab.payer.nym, "USD", None, None))
        self.assertEqual(rec["route"], {"from": lab.payer.nym, "to": lab.hop.nym, "not_via": []})
        self.assertEqual((rec["min_bytes"], rec["premium_per_gb"], rec["windows"], rec["escrow"], rec["posted_at"]), (50_000_000, 0.02, 3, 1.0, lab.t + 1))
        self.assertEqual(rec["id"], bwkit.purchase_id(bwkit.purchase_body(rec)))
        self.assertTrue(bwkit.verify_purchase(rec))
        bwkit.check_purchase(rec)
        self.assertEqual((lab.payer.load_purchases(), lab.mint.load_purchases()), ([rec], [rec]))
        self.assertEqual([json.loads(line) for line in bwkit.http_get(lab.mint_url + "/purchases")[1].splitlines() if line], [rec])
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/status")[1])["purchases"], 1)
        lab.hour(200_000_000, 200_000_000)                        # running when the purchase was posted: governed, 100 MB above the 50 MB minimum
        s = self.settlements()[-1]
        self.assertEqual([s[k] for k in bwkit.PURCHASE_KEYS], [pid, None, 0.002, 0.0, 0.002, 0.0, 0.0])
        self.assertEqual((s["amount_usd"], s["fee_usd"]), (0.01, 0.0006))      # f is taken from the premium as from any fee
        lab.hour(300_000_000, 300_000_000)                        # the full premium again, from the poster
        self.assertEqual(self.settlements()[-1]["premium_usd"], 0.002)
        lab.hour(320_000_000, 320_000_000)                        # 20 MB, 40% of the minimum: the premium in proportion, the rest returns
        s = self.settlements()[-1]
        self.assertEqual([s[k] for k in bwkit.PURCHASE_KEYS], [pid, None, 0.0004, 0.0006, 0.0004, 0.0, 0.0])
        self.assertEqual(s["fee_usd"], 0.00012)
        lab.hour(420_000_000, 420_000_000)                        # the three windows are spent
        self.assertNotIn("purchase", self.settlements()[-1])
        lab.hour(520_000_000, 520_000_000)
        self.assertNotIn("purchase", self.settlements()[-1])
        book = lab.mint.index["book"]
        self.assertEqual(book.use[pid], {"windows": 3, "own": 0.0044, "steward": 0.0, "refund": 0.0006, "held": 0.0})
        self.assertEqual(book.pool(rec), 0.9956)
        self.assertEqual(book.fees_in[lab.payer.nym], 0.052)                   # five windows of 100 MB and one of 20
        month = time.strftime("%Y-%m", time.localtime(lab.t))
        rc, text = cli(["invoice", month], mint_env(lab))
        self.assertIn("6 windows (0 disputed), 520.00 MB, $0.0520 + $0.0044 premium on 3 purchased windows ($0.0000 of it the Steward's): "
                      "the relay's $0.0536, the Steward's $0.0028", text)
        self.assertIn("returned to bw-house on short windows: $0.0006", text)
        rc, text = cli(["purchase", "list"], mint_env(lab))
        self.assertIn(pid[:16], text)
        self.assertIn("3 windows, 3 used", text)
        # the rebuild with purchases.jsonl matches the Mint; without it the purchased windows differ
        files = {}
        for name, src in (("receipts.jsonl", lab.payer.path("receipts.jsonl")), ("acks.jsonl", lab.hop.path("acks.jsonl")),
                          ("purchases.jsonl", lab.mint.path("purchases.jsonl"))):
            files[name] = os.path.join(lab.root, name)
            shutil.copy(src, files[name])
        files["links.jsonl"] = os.path.join(lab.root, "links.jsonl")
        open(files["links.jsonl"], "w").close()
        read = lambda n: bwkit.read_jsonl(files[n])[0]   # noqa: E731
        entries, rep = bwkit.rebuild(read("receipts.jsonl"), read("acks.jsonl"), (), purchases=read("purchases.jsonl"), now=lab.t + 9)
        self.assertEqual((rep["purchases"], rep["settlements"], rep["bad"]), (1, 6, []))
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        entries2, _ = bwkit.rebuild(read("receipts.jsonl"), read("acks.jsonl"), (), now=lab.t + 9)
        agree, verdict, lines = bwkit.compare(entries2, lab.mint.ledger_lines())
        self.assertFalse(agree)
        self.assertEqual(sum(1 for line in lines if "purchase None here, '%s' on the Mint" % pid in line), 3)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = bwkit.main(["rebuild", files["receipts.jsonl"], files["acks.jsonl"], files["links.jsonl"], files["purchases.jsonl"],
                             "--compare", lab.mint.path("ledger.jsonl")])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("under 0 announcements and 1 purchases into 6 settlements", out.getvalue())

    def test_mint_refuses_what_it_must(self):
        import time
        lab = self.lab
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 3, 1.0, lab.t + self.WEEK, now=lab.t + 1, post=False)
        self.assertEqual(lab.payer.load_purchases(), [])
        post = lambda r: bwkit.http_post(lab.mint_url + "/purchase", r)   # noqa: E731
        self.assertEqual(post(rec), (200, {"stored": pid}))
        status, body = post(rec)
        self.assertEqual((status, body["error"]), (409, "duplicate"))
        self.assertEqual(post(dict(rec, escrow=2.0))[0], 400)            # the id and the signature no longer fit

        def resign(priv, **changes):
            body = bwkit.purchase_body(rec)
            body.update(changes)
            return dict(body, id=bwkit.purchase_id(body), sig=bwkit.sign_purchase(priv, body))

        stranger = bwkit.Ed25519PrivateKey.generate()
        snym = bwkit.nym_of_pub(stranger.public_key())
        self.assertEqual(post(resign(stranger, poster=snym, route=dict(rec["route"], **{"from": snym})))[0], 403)
        status, body = post(resign(lab.payer.priv, route=dict(rec["route"], to=snym), posted_at=lab.t + 2))
        self.assertEqual(status, 403)                                    # an unknown hop
        status, body = post(resign(lab.payer.priv, route=dict(rec["route"], to="nowhere"), posted_at=lab.t + 2))
        self.assertEqual((status, body["error"]), (409, "route"))        # a place not on the map
        status, body = post(resign(lab.payer.priv, posted_at=int(time.time()) - 60))
        self.assertEqual((status, body["error"]), (409, "since"))        # backdated
        status, body = post(resign(lab.payer.priv, program="first_link", route={"from": None, "to": "the-cabin", "not_via": []}, posted_at=lab.t + 2))
        self.assertEqual(status, 403)                                    # only the Steward posts its programs
        lab.hour(1000, 1000)                                             # a window the Mint holds, from lab.t - 3600
        status, body = post(resign(lab.payer.priv, posted_at=lab.t - 3600, windows=4))
        self.assertEqual((status, body["error"]), (409, "since"))
        self.assertIn("already held", body["detail"])
        for bad in (dict(rec, windows=0), dict(rec, unit="EUR"), dict(rec, program="bounty"), dict(rec, matches="a" * 64),
                    dict(rec, min_bytes=-1), dict(rec, proto=2), dict(rec, route={"from": None, "to": lab.hop.nym}),
                    dict(rec, id="0" * 64), dict(rec, premium_per_gb=True)):
            with self.assertRaises(ValueError):
                bwkit.check_purchase(bad)
        path = os.path.join(lab.root, "p.json")
        with open(path, "w") as f:
            json.dump(rec, f)
        rc, text = cli(["verify", path], {})
        self.assertEqual((rc, "purchase %s by %s (payer)" % (pid[:16], lab.payer.nym) in text), (0, True))

    def test_a_poster_tops_up_or_closes_its_purchase_and_the_mint_checks_who(self):
        import time
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 10, 0.001, lab.t + self.WEEK, now=lab.t + 1)   # half a premium's escrow
        lab.hour(200_000_000, 200_000_000)                        # the pool pays what it has and is spent
        self.assertEqual(self.settlements()[-1]["premium_usd"], 0.001)
        lab.hour(300_000_000, 300_000_000)                        # a spent purchase is passed over
        self.assertNotIn("purchase", self.settlements()[-1])
        top, tid = lab.payer.purchase_adjust("top-up", pid, 0.5, now=lab.t + 1)
        self.assertEqual((top["kind"], top["proto"], top["poster"], top["purchase"], top["escrow"], top["posted_at"]), ("top-up", 1, lab.payer.nym, pid, 0.5, lab.t + 1))
        self.assertEqual(top["id"], bwkit.purchase_id(bwkit.adjust_body(top)))
        self.assertTrue(bwkit.verify_adjust(top))
        bwkit.check_adjust(top)
        book = lab.mint.index["book"]
        self.assertEqual((book.topups_total(rec), book.total_escrow(rec), book.pool(rec)), (0.5, 0.501, 0.5))
        self.assertEqual((book.total_escrow(rec, lab.t), book.pool(rec, lab.t)), (0.001, 0.0))   # for a window ending before the top-up
        lab.hour(400_000_000, 400_000_000)                        # the topped-up pool pays the full premium again
        self.assertEqual((self.settlements()[-1]["purchase"], self.settlements()[-1]["premium_usd"]), (pid, 0.002))
        close, cid = lab.payer.purchase_adjust("close", pid, now=lab.t + 1)
        self.assertEqual((close["kind"], set(close)), ("close", set(bwkit.CLOSE_FIELDS)))
        self.assertEqual(book.closed[pid], lab.t + 1)
        lab.hour(500_000_000, 500_000_000)                        # closed before this window ended: not governed
        self.assertNotIn("purchase", self.settlements()[-1])
        self.assertEqual([r["kind"] for r in lab.mint.load_purchases()], ["purchase", "top-up", "close"])
        self.assertEqual([r["kind"] for r in lab.payer.load_purchases()], ["purchase", "top-up", "close"])
        # the Mint's checks
        post = lambda r: bwkit.http_post(lab.mint_url + "/purchase", r)   # noqa: E731
        status, body = post(top)
        self.assertEqual((status, body["error"]), (409, "duplicate"))
        rec2, pid2 = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 10, 0.01, lab.t + self.WEEK, now=lab.t + 1)
        stranger = bwkit.Ed25519PrivateKey.generate()
        other, _ = lab.payer.purchase_adjust("close", pid2, now=lab.t + 2, post=False, poster_priv=stranger)
        self.assertEqual(post(other)[0], 403)                            # only the poster
        again, _ = lab.payer.purchase_adjust("top-up", pid, 0.1, now=lab.t + 2, post=False)
        status, body = post(again)
        self.assertEqual((status, body["error"]), (409, "route"))        # the purchase is closed
        self.assertIn("closed", body["detail"])
        late, _ = lab.payer.purchase_adjust("close", pid2, now=int(time.time()) - 60, post=False)
        status, body = post(late)
        self.assertEqual((status, body["error"]), (409, "since"))        # backdated
        nowhere, _ = lab.payer.purchase_adjust("close", "0" * 64, now=lab.t + 2, post=False)
        status, body = post(nowhere)
        self.assertEqual((status, body["error"]), (409, "route"))
        self.assertEqual(post(dict(top, escrow=0.6))[0], 400)            # the id and the signature no longer fit
        for bad in (dict(top, escrow=0), dict(top, kind="purchase"), dict(top, proto=2), {k: v for k, v in top.items() if k != "escrow"}):
            with self.assertRaises(ValueError):
                bwkit.check_adjust(bad)
        # the command line, and the rebuild with the records
        rc, text = cli(["purchase", "close", pid2], payer_env(lab))
        self.assertEqual((rc, "posted close" in text), (0, True))
        rc, text = cli(["purchase", "list"], mint_env(lab))
        self.assertIn("closed", text)
        rc, text = cli(["purchase", "list"], payer_env(lab))
        self.assertEqual(text.count("\n"), 2)                              # the two purchases, not the adjustments
        entries, rep = bwkit.rebuild(bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0], bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0], (),
                                     purchases=bwkit.read_jsonl(lab.mint.path("purchases.jsonl"))[0], now=lab.t + 9)
        self.assertEqual((rep["purchases"], rep["bad"]), (2, []))
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        # a top-up by a stranger in the file is left out and named
        rows = bwkit.read_jsonl(lab.mint.path("purchases.jsonl"))[0] + [(99, other)]
        entries, rep = bwkit.rebuild(bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0], bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0], (),
                                     purchases=rows, now=lab.t + 9)
        self.assertEqual(len(rep["bad"]), 1)
        self.assertIn("posted by another", rep["bad"][0])

    def test_the_stewards_match_pays_after_the_poster_under_the_cap(self):
        lab = self.lab
        spriv = self.steward_key()
        lab.hour(100_000_000, 100_000_000)
        lab.hour(200_000_000, 200_000_000)                        # fees in so far: $0.02 gross
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 5, 0.001, lab.t + self.WEEK, now=lab.t + 1)   # half a window's premium
        match, mid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 5, 0.5, lab.t + self.WEEK, now=lab.t + 1, poster_priv=spriv,
                                             program="match", route_from=lab.payer.nym, matches=pid)
        self.assertEqual((match["program"], match["matches"], match["poster"]), ("match", pid, lab.mint.index["steward_nym"]))
        self.assertEqual(len(lab.mint.load_purchases()), 2)
        lab.hour(300_000_000, 300_000_000)                        # 100 MB: premium due 0.002; the poster's 0.001 first, then the Steward's under the cap
        s = self.settlements()[-1]
        # the cap: (f - margin) of the payer's $0.02 fees in = 0.0008, so 0.0002 of the match is held back
        self.assertEqual([s[k] for k in bwkit.PURCHASE_KEYS], [pid, mid, 0.0018, 0.0, 0.001, 0.0008, 0.0002])
        self.assertEqual(s["fee_usd"], round((0.01 + 0.0018) * 0.05, 6))
        book = lab.mint.index["book"]
        self.assertEqual((book.pool(rec), book.pool(match)), (0.0, 0.4992))
        self.assertEqual((book.paid_on[lab.payer.nym], book.use[mid]["steward"], book.use[mid]["held"]), (0.0008, 0.0008, 0.0002))
        lab.hour(400_000_000, 400_000_000)                        # the poster's pool is empty; the cap has grown by 0.0004 with the last window's fees
        s = self.settlements()[-1]
        self.assertEqual([s[k] for k in bwkit.PURCHASE_KEYS], [pid, mid, 0.0004, 0.0, 0.0, 0.0004, 0.0016])
        # the rebuild, from the Mint's purchases.jsonl, agrees
        entries, rep = bwkit.rebuild(bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0], bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0], (),
                                     purchases=bwkit.read_jsonl(lab.mint.path("purchases.jsonl"))[0], now=lab.t + 9)
        agree, verdict, lines = bwkit.compare(entries, lab.mint.ledger_lines())
        self.assertTrue(agree, (verdict, lines))
        # a match is never settled against on its own, and a payer cannot post one
        with self.assertRaises(SystemExit):
            lab.payer.purchase_post("bw-forest", 1, 0.02, 1, 0.1, lab.t + self.WEEK, now=lab.t + 1, program="match", matches=pid)


class StewardRole(unittest.TestCase):
    """The Steward on the Mint's host: its key, the three programs over a real ledger, the book and the feed."""

    WEEK = 7 * 86400

    def setUp(self):
        self.lab = Lab()
        self.map_path = os.path.join(self.lab.root, "map.json")
        with open(self.map_path, "w") as f:
            json.dump({"domains": {"earth": {"name": "Earth", "unit": "USD", "mint": "bw-mint"}},
                       "places": {"house": {"name": "the house", "domain": "earth", "medium": "wire", "range_class": "building", "mapped": True},
                                  "next-door": {"name": "next door", "domain": "earth", "medium": "wifi", "range_class": "building", "mapped": True},
                                  "the-cabin": {"name": "the cabin", "domain": "earth", "medium": "lora", "range_class": "hill", "mapped": True}},
                       "nodes": {"bw-house": "house", "bw-mint": "house", "bw-forest": "next-door"}}, f)
        self.lab.mint.config["map"] = self.map_path
        self.lab.mint.config["steward"] = {"m": 0.04, "margin": 0.01, "program_window_s": self.WEEK, "first_link_usd": 1.0,
                                           "first_link_premium": 0.05, "min_payer_age_s": 3600, "bounty_deadline_s": self.WEEK}
        self.lab.mint.config["steward_mint"] = self.lab.mint_url
        self.st = bwkit.Steward(self.lab.mint)
        self.st.keygen()
        self.lab.mint.load_index()                                 # the running Mint learns the Steward's NYM

    def tearDown(self):
        self.lab.close()

    def recs(self, program=None):
        self.lab.mint.load_index()
        book = self.lab.mint.index["book"]
        return [book.purchases[pid] for pid in book.order if program is None or book.purchases[pid]["program"] == program]

    def test_the_programs_over_a_ledger(self):
        lab, st = self.lab, self.st
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/status")[1])["steward"], st.nym)
        with self.assertRaises(SystemExit):
            st.keygen()                                            # never overwritten
        for i in range(3):
            lab.hour((i + 1) * 100_000_000, (i + 1) * 100_000_000)   # three windows of 100 MB, house -> next door: $0.03 carried, $0.0015 the Steward's
        now = lab.t + 300
        run = st.run(now)
        self.assertEqual((run["kind"], run["proto"], run["t"], run["steward"], run["income_usd"]), ("steward-run", 1, now, st.nym, 0.0015))
        # program 2 first: f of what the sole link carried, within the budget (income less the match reserve); the cabin gets nothing this run
        bridge = self.recs("second_bridge")
        self.assertEqual(len(bridge), 1)
        b = bridge[0]
        self.assertEqual((b["poster"], b["route"], b["windows"], b["deadline"], b["matches"]),
                         (st.nym, {"from": "house", "to": "next-door", "not_via": ["house", "next-door"]}, 168, now + self.WEEK, None))
        self.assertAlmostEqual(b["escrow"], 0.00144, places=6)                 # min(f x 0.03, 0.0015 - m x 0.0015)
        self.assertAlmostEqual(b["premium_per_gb"], 0.0048, places=6)          # 0.00144 over 0.3 GB
        self.assertEqual(b["min_bytes"], 300_000_000 // 168)
        self.assertEqual(self.recs("first_link"), [])
        self.assertEqual(run["posted"], [b["id"]])
        self.assertTrue(any(x.startswith("first link to the-cabin: the escrow is spent") for x in run["skipped"]), run["skipped"])
        self.assertEqual(len(lab.mint.read_lines("steward.jsonl")), 1)
        fd = st.feed(now)
        self.assertEqual((fd["nym"], fd["f"], fd["m"], fd["margin"]), (st.nym, 0.05, 0.04, 0.01))
        for k, v in (("income_usd", 0.0015), ("posted_usd", 0.00144), ("escrow_usd", 0.00006), ("in_offers_usd", 0.00144), ("reserve_usd", 0.00006),
                     ("paid_usd", 0.0), ("refunded_usd", 0.0), ("held_by_cap_usd", 0.0)):
            self.assertAlmostEqual(fd[k], v, places=6, msg=k)
        self.assertEqual(fd["last_run"], now)
        pu = fd["purchases"][0]
        self.assertEqual((pu["program"], pu["poster"], pu["route"], pu["status"], pu["windows_left"], pu["match_usd"]),
                         ("second_bridge", "steward", {"from": "house", "to": "next-door", "not_via": ["house", "next-door"]}, "open", 168, None))
        self.assertEqual(fd["links"], [{"from": "house", "to": "next-door", "payer": "bw-house", "hop": "bw-forest", "windows": 3,
                                        "bytes": 300_000_000, "fees_usd": 0.03, "take_usd": 0.0015}])
        self.assertEqual([(p["id"], p["linked"]) for p in fd["map"]["places"]], [("house", True), ("next-door", True), ("the-cabin", False)])
        text = json.dumps(fd)
        self.assertEqual(text.count("ed25519:"), 1)                           # the Steward's own NYM and no other
        bwkit.assert_public(text)
        book = st.book(now)
        self.assertIn("income     0.00150  escrow 0.00006  reserve 0.00006", book)
        self.assertIn("bridge house -> next-door !via house,next-door", book.replace("  ", " ").replace("  ", " "))
        self.assertIn("place the-cabin", book.replace("  ", " "))
        self.assertIn("no link yet", book)
        # the next hour: the bridge stands, the cabin gets what is left after the reserve
        lab.hour(400_000_000, 400_000_000)
        run2 = st.run(lab.t + 300)
        self.assertEqual(len(self.recs("second_bridge")), 1)
        fl = self.recs("first_link")
        self.assertEqual(len(fl), 1)
        self.assertEqual((fl[0]["route"], fl[0]["min_bytes"], fl[0]["premium_per_gb"], fl[0]["windows"]), ({"from": None, "to": "the-cabin", "not_via": []}, 0, 0.05, 168))
        self.assertAlmostEqual(fl[0]["escrow"], 0.00048, places=6)            # 0.0020 - 0.00144 - m x 0.0020
        self.assertEqual(run2["posted"], [fl[0]["id"]])
        # the match: the house's purchase, from a payer the Mint has known long enough, at m of the Steward's whole income
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 168, 1.0, lab.t + self.WEEK, now=lab.t + 1)
        st.params["min_payer_age_s"] = 10 ** 9
        run3 = st.run(lab.t + 300)
        self.assertEqual(run3["posted"], [])
        self.assertTrue(any("the program needs" in x for x in run3["skipped"]), run3["skipped"])
        st.params["min_payer_age_s"] = 3600
        run4 = st.run(lab.t + 301)
        match = self.recs("match")
        self.assertEqual(len(match), 1)
        self.assertEqual((match[0]["matches"], match[0]["route"], match[0]["windows"], match[0]["deadline"]), (pid, rec["route"], 168, rec["deadline"]))
        self.assertAlmostEqual(match[0]["escrow"], 0.00008, places=6)         # m of income 0.002, all the Steward had left
        self.assertEqual(run4["posted"], [match[0]["id"]])
        fd = st.feed(lab.t + 302)
        house = [p for p in fd["purchases"] if p["program"] == "payer"][0]
        self.assertEqual((house["poster"], house["route"], house["status"]), ("bw-house", {"from": "bw-house", "to": "bw-forest", "not_via": []}, "open"))
        self.assertAlmostEqual(house["match_usd"], 0.00008, places=6)
        self.assertAlmostEqual(fd["escrow_usd"], 0.0, places=6)
        # a window settles against it: the poster's pool covers the premium, the Steward's match is untouched
        lab.hour(500_000_000, 500_000_000)
        s = [e for e in lab.mint.ledger_lines() if e["kind"] == "settlement"][-1]
        self.assertEqual((s["purchase"], s["match"], s["premium_usd"], s["from_poster_usd"], s["from_steward_usd"]), (pid, match[0]["id"], 0.002, 0.002, 0.0))
        fd = st.feed(lab.t + 5)
        self.assertEqual(fd["payouts"][0]["payer"], "bw-house")
        self.assertEqual((fd["payouts"][0]["hop"], fd["payouts"][0]["premium_usd"], fd["payouts"][0]["window"]), ("bw-forest", 0.002, {"t_first": lab.t - 3600, "t_last": lab.t}))
        self.assertEqual(fd["paid_usd"], 0.0)
        self.assertEqual(house["returned_usd"], 0.0)                           # open: nothing has come back yet
        bwkit.assert_public(json.dumps(fd))
        # past its deadline the purchase is expired and the pool it did not spend returns to the poster, and the feed says so
        late = st.feed(rec["deadline"] + 1)
        house = [p for p in late["purchases"] if p["program"] == "payer"][0]
        self.assertEqual((house["status"], house["paid_usd"], house["refund_usd"]), ("expired", 0.002, 0.0))
        self.assertAlmostEqual(house["returned_usd"], 0.998, places=6)       # the dollar less the one premium drawn
        self.assertAlmostEqual(house["escrow_usd"], house["paid_usd"] + house["returned_usd"], places=6)
        m = [p for p in late["purchases"] if p["program"] == "match"][0]
        self.assertEqual((m["status"], m["paid_usd"]), ("expired", 0.0))
        self.assertAlmostEqual(m["returned_usd"], 0.00008, places=6)         # the untouched match, back to the Steward
        # the command line
        env = mint_env(lab)
        rc, text = cli(["steward", "book"], env)
        self.assertEqual(rc, 0)
        self.assertIn("payer bw-house -> bw-forest", text.replace("  ", " ").replace("  ", " "))
        rc, text = cli(["steward", "status"], env)
        self.assertIn("4 purchases", text)
        rc, text = cli(["steward", "map"], env)
        self.assertIn("the-cabin", text)
        rc, text = cli(["steward", "feed"], env)
        self.assertEqual(json.loads(text)["income_usd"], fd["income_usd"])
        rc, text = cli(["steward", "nym"], env)
        self.assertEqual(text.strip(), st.nym)
        # past every deadline: the postings expire, their escrow returns, and the cabin's offer is posted again from it
        far = lab.t + 8 * 86400
        fd = st.feed(far)
        self.assertEqual({p["status"] for p in fd["purchases"]}, {"expired"})
        self.assertAlmostEqual(fd["refunded_usd"], 0.00144 + 0.00048 + 0.00008, places=6)
        run5 = st.run(far)
        fl = self.recs("first_link")
        self.assertEqual(len(fl), 2)
        income = fd["income_usd"]
        self.assertAlmostEqual(fl[1]["escrow"], round(income - 0.04 * income + 0.00008, 6), places=6)   # all the Steward has, less the match reserve
        self.assertEqual(len(self.recs("second_bridge")), 1)      # no link carried fees in the last program window
        self.assertEqual(run5["posted"], [fl[1]["id"]])

    def test_one_standing_first_link_offer_topped_up_and_duplicates_consolidated(self):
        lab, st = self.lab, self.st
        with open(self.map_path) as f:
            m = json.load(f)
        m["nodes"]["bw-forest"] = "house"                          # the lab's link runs inside one place: no second bridge, the cabin gets the budget
        m["places"]["next-door"]["mapped"] = False                 # and no other place wants a first link
        with open(self.map_path, "w") as f:
            json.dump(m, f)
        lab.hour(100_000_000, 100_000_000)                        # income 0.0005
        run1 = st.run(lab.t + 300)
        fl = self.recs("first_link")
        self.assertEqual(len(fl), 1)
        self.assertAlmostEqual(fl[0]["escrow"], 0.00048, places=6)   # the budget: income less the match reserve
        self.assertEqual((len(run1["posted"]), run1["adjusted"]), (1, []))
        lab.hour(200_000_000, 200_000_000)                        # income 0.0010
        run2 = st.run(lab.t + 300)
        self.assertEqual(len(self.recs("first_link")), 1)        # the same offer stands, topped up
        self.assertEqual(run2["posted"], [])
        self.assertEqual([a["kind"] for a in run2["adjusted"]], ["top-up"])
        book = lab.mint.index["book"]
        self.assertAlmostEqual(book.topups_total(fl[0]), 0.00048, places=6)
        self.assertAlmostEqual(book.total_escrow(fl[0]), 0.00096, places=6)
        self.assertEqual([r["kind"] for r in lab.mint.load_purchases()], ["purchase", "top-up"])
        fd = st.feed(lab.t + 301)
        opened = [p for p in fd["purchases"] if p["program"] == "first_link" and p["status"] == "open"]
        self.assertEqual(len(opened), 1)
        self.assertAlmostEqual(opened[0]["escrow_usd"], 0.00096, places=6)
        self.assertAlmostEqual(opened[0]["topups_usd"], 0.00048, places=6)
        self.assertAlmostEqual(fd["in_offers_usd"], 0.00096, places=6)
        self.assertAlmostEqual(fd["posted_usd"], 0.00096, places=6)
        self.assertIn("of it top-ups", st.book(lab.t + 301))
        # two more offers posted the old way (one record per run): the next run keeps the oldest and closes the rest
        for i in range(2):
            st.node.purchase_post("the-cabin", 0, 0.05, 168, 0.0001, lab.t + self.WEEK, now=lab.t + 400 + i, poster_priv=st.priv,
                                  program="first_link", route_from=None, mint_url=lab.mint_url, keep=False)
        self.assertEqual(len([p for p in st.feed(lab.t + 500)["purchases"] if p["program"] == "first_link" and p["status"] == "open"]), 3)
        lab.hour(300_000_000, 300_000_000)
        run3 = st.run(lab.t + 300)
        self.assertEqual([a["kind"] for a in run3["adjusted"]], ["close", "close", "top-up"])
        fd = st.feed(lab.t + 301)
        first = [p for p in fd["purchases"] if p["program"] == "first_link"]
        self.assertEqual(sorted(p["status"] for p in first), ["closed", "closed", "open"])
        self.assertEqual([p["id"] for p in first if p["status"] == "open"], [fl[0]["id"][:16]])
        self.assertAlmostEqual(fd["refunded_usd"], 0.0002, places=6)      # the closed offers' escrow came back
        self.assertEqual(len(self.recs("first_link")), 3)
        self.assertEqual(len([r for r in lab.mint.load_purchases() if r["kind"] == "close"]), 2)
        # the book and the rebuild
        self.assertEqual(st.book(lab.t + 301).count("first  * -> the-cabin"), 1)
        peers = lab.mint.peers()
        entries, rep = bwkit.rebuild(bwkit.read_jsonl(lab.payer.path("receipts.jsonl"))[0], bwkit.read_jsonl(lab.hop.path("acks.jsonl"))[0], (),
                                     purchases=bwkit.read_jsonl(lab.mint.path("purchases.jsonl"))[0], place_of=bwkit.place_lookup(m, peers), now=lab.t + 9)
        self.assertEqual(rep["bad"], [])
        self.assertTrue(bwkit.compare(entries, lab.mint.ledger_lines())[0])

    def test_the_report_carries_the_mint_and_the_stewards_book_and_refuses_an_address(self):
        lab, st = self.lab, self.st
        lab.hour(100_000_000, 100_000_000)
        st.run(lab.t + 300)
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 168, 1.0, lab.t + self.WEEK, now=lab.t + 1)
        lab.hour(200_000_000, 200_000_000)
        rep = lab.mint.status_report(now=lab.t + 60, service=True)
        self.assertEqual(rep["mint"], lab.mint.nym)
        self.assertEqual(set(rep["steward"]), set(st.feed(lab.t + 60)))
        self.assertEqual(rep["steward"]["nym"], st.nym)
        self.assertEqual([p["program"] for p in rep["steward"]["purchases"]], ["second_bridge", "payer"])
        self.assertEqual(rep["steward"]["payouts"][0]["payer"], "bw-house")
        self.assertEqual(rep["steward"]["purchases"][1]["route"], {"from": "bw-house", "to": "bw-forest", "not_via": []})
        text = json.dumps(rep, sort_keys=True)
        bwkit.assert_public(text)
        self.assertLess(len(text), bwkit.REPORT_MAX)
        for nym in (lab.payer.nym, lab.hop.nym):                   # the book names nodes and places, never their keys
            self.assertNotIn(nym, json.dumps(rep["steward"]))
        # a map that carries an address (an operator's slip) never reaches the Worker: report() refuses it before sending
        with open(self.map_path) as f:
            m = json.load(f)
        m["places"]["the-cabin"]["name"] = "the cabin at 192.168.0.61"
        with open(self.map_path, "w") as f:
            json.dump(m, f)
        with self.assertRaises(ValueError) as cm:
            lab.mint.report("http://127.0.0.1:1/report", now=lab.t + 60)
        self.assertIn("192.168.0.61", str(cm.exception))
        # without a Steward key the report says so and still goes
        other = bwkit.Node(os.path.join(lab.root, "mint2"), {"role": "mint", "name": "m2"})
        other.keygen()
        self.assertIsNone(other.status_report(now=lab.t)["steward"])

    def test_the_steward_needs_the_mints_config_and_a_key(self):
        with self.assertRaises(SystemExit):
            bwkit.Steward(self.lab.hop)
        other = bwkit.Node(os.path.join(self.lab.root, "mint2"), {"role": "mint", "name": "m2"})
        st = bwkit.Steward(other)
        with self.assertRaises(SystemExit):
            st.nym   # noqa: B018


def get_raw(url, method="GET"):
    """(status, headers, body text) of one request, errors included."""
    req = bwkit.urlrequest.Request(url, headers={"User-Agent": "test", "Origin": "http://elsewhere:1"}, method=method)
    try:
        with bwkit.urlrequest.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except bwkit.urlerror.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


class LedgerSince(unittest.TestCase):
    """GET /ledger?since=<unix> on the Mint: the lines received at or after that second, as the file holds them."""

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_the_lines_at_or_after_since(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        first = [json.loads(line) for line in bwkit.http_get(lab.mint_url + "/ledger")[1].splitlines()]
        self.assertEqual([e["kind"] for e in first], ["receipt", "ack", "settlement", "commitment"])
        t1 = first[-1]["t"]
        time.sleep(1.1)                                                                   # the next hour lands in a later second of the Mint's clock
        lab.hour(200_000_000, 200_000_000)
        whole = bwkit.http_get(lab.mint_url + "/ledger")[1]
        self.assertEqual(len(whole.splitlines()), 8)
        self.assertEqual(bwkit.http_get(lab.mint_url + "/ledger?since=0")[1], whole)
        self.assertEqual(bwkit.http_get(lab.mint_url + "/ledger?since=1")[1], whole)
        later = bwkit.http_get(lab.mint_url + "/ledger?since=%d" % (t1 + 1))[1]
        self.assertEqual([json.loads(line)["kind"] for line in later.splitlines()], ["receipt", "ack", "settlement", "commitment"])
        self.assertTrue(whole.endswith(later))                                            # the file's own bytes, not re-serialised
        at = bwkit.http_get(lab.mint_url + "/ledger?since=%d" % t1)[1]                   # at or after: the first hour's second comes back too
        self.assertGreaterEqual(len(at.splitlines()), 5)
        self.assertEqual(bwkit.http_get(lab.mint_url + "/ledger?since=%d" % (int(time.time()) + 86400))[1], "")
        with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
            bwkit.http_get(lab.mint_url + "/ledger?since=yesterday")
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(lab.mint.ledger_text(since=None), whole.encode())


class NodeEndpoints(unittest.TestCase):
    """A hop's and a payer's own records served for their pages, and their Mint proxied on the same origin."""

    def setUp(self):
        self.lab = Lab()
        self.payer_srv = self.lab.payer.serve("127.0.0.1", 0, block=False)
        self.payer_url = "http://127.0.0.1:%d" % self.payer_srv.server_address[1]

    def tearDown(self):
        self.payer_srv.shutdown()
        self.payer_srv.server_close()
        self.lab.close()

    def test_the_hop_keeps_the_receipts_it_countersigns_and_both_serve_their_records(self):
        lab = self.lab
        out = lab.hour(100_000_000, 120_000_000)
        lab.hop.flush()
        hop_r = lab.hop.read_lines("receipts.jsonl")
        self.assertEqual([r["sig"] for r in hop_r], [out["receipt"]["sig"]])               # the payer's receipt as it came
        self.assertEqual(hop_r[0]["receipt"]["bytes"], 100_000_000)
        self.assertEqual(lab.hop.read_lines("acks.jsonl")[0]["receipt"]["bytes"], 120_000_000)
        self.assertEqual([(r["receipt"]["bytes"], a["receipt"]["bytes"]) for r, a in lab.hop.own_pairs()], [(100_000_000, 120_000_000)])
        for url, role in ((lab.hop_url, "hop"), (self.payer_url, "payer")):
            for path, name in (("/receipts", "receipts.jsonl"), ("/acks", "acks.jsonl"), ("/purchases", "purchases.jsonl")):
                status, headers, body = get_raw(url + path)
                self.assertEqual((status, headers["Content-Type"]), (200, "application/x-ndjson"), (role, path))
                self.assertEqual(body, open(getattr(lab, role).path(name)).read() if os.path.exists(getattr(lab, role).path(name)) else "", (role, path))
            self.assertEqual(json.loads(bwkit.http_get(url + "/outbox")[1]), [])
        self.assertEqual(get_raw(lab.hop_url + "/links")[0:1], (200,))
        self.assertEqual(bwkit.http_get(lab.hop_url + "/links")[1], "")                  # JSONL: nothing announced yet
        lab.hop.config["mint_nym"] = lab.mint.nym
        rec, h = lab.hop.announce(now=lab.t + 1)
        self.assertEqual(json.loads(bwkit.http_get(lab.hop_url + "/links")[1])["sig"], rec["sig"])
        with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
            bwkit.http_get(self.payer_url + "/links")                                     # a payer announces nothing
        self.assertEqual(cm.exception.code, 404)

    def test_the_outbox_listing(self):
        lab = self.lab
        port = lab.mint_srv.server_address[1]
        lab.mint_srv.shutdown()
        lab.mint_srv.server_close()
        lab.hour(5_000_000, 5_000_000)
        ob = json.loads(bwkit.http_get(self.payer_url + "/outbox")[1])
        self.assertEqual([(o["kind"], o["t"]) for o in ob], [("receipt", lab.t), ("ack", lab.t)])
        self.assertEqual(sorted(ob[0]), ["file", "kind", "t"])
        self.assertEqual(ob[0]["file"], sorted(os.listdir(lab.payer.path("outbox")))[0])
        self.assertEqual([o["kind"] for o in json.loads(bwkit.http_get(lab.hop_url + "/outbox")[1])], ["ack"])
        status, _, body = get_raw(self.payer_url + "/mint/ledger")                        # the Mint away: a 502, no address in it
        self.assertEqual((status, json.loads(body)), (502, {"error": "the Mint did not answer"}))
        self.assertNotIn("127.0.0.1", body)
        lab.mint_srv = lab.mint.serve("127.0.0.1", port, block=False)

    def test_the_mint_proxied_on_the_nodes_origin(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        time.sleep(1.1)
        lab.hour(200_000_000, 200_000_000)
        lab.hop.flush()
        w = bwkit.commit_hour(sorted(lab.mint.index["settled"].values(), key=lambda s: s["t_first"])[-1])
        mint_ledger = get_raw(lab.mint_url + "/ledger")
        t1 = json.loads(mint_ledger[2].splitlines()[3])["t"]
        for url, role in ((lab.hop_url, "hop"), (self.payer_url, "payer")):
            for path in ("/ledger", "/ledger?since=%d" % (t1 + 1), "/commitments", "/links", "/proof?window=%d" % w, "/proof?window=x", "/proof?window=1", "/map"):
                mine, theirs = get_raw(url + "/mint" + path), get_raw(lab.mint_url + path)
                self.assertEqual((mine[0], mine[2]), (theirs[0], theirs[2]), (role, path))             # the Mint's bytes and status, untouched
                self.assertEqual(mine[1]["Content-Type"], theirs[1]["Content-Type"], (role, path))
            self.assertEqual(get_raw(url + "/mint/ledger?since=%d" % (t1 + 1))[2].count("\n"), 4)
            self.assertEqual(get_raw(url + "/map")[0], 404)                                                # neither node has a map, nor the Mint
            self.assertEqual(json.loads(bwkit.http_get(url + "/status")[1])["mint_name"], "bw-mint")
        self.assertNotIn("mint_name", json.loads(bwkit.http_get(lab.mint_url + "/status")[1]))
        # a map on the Mint reaches a node without one through /map
        map_path = os.path.join(lab.root, "map.json")
        with open(map_path, "w") as f:
            json.dump({"domains": {}, "places": {"house": {"name": "the house", "domain": "earth"}}, "nodes": {"bw-house": "house"}}, f)
        lab.mint.config["map"] = map_path
        self.assertEqual(json.loads(bwkit.http_get(self.payer_url + "/map")[1])["nodes"], {"bw-house": "house"})
        self.assertEqual(json.loads(bwkit.http_get(self.payer_url + "/mint/map")[1])["nodes"], {"bw-house": "house"})
        # the Mint's name is remembered, and a configured one stands in
        lab.payer.config["mint_name"] = "the-mint-next-door"
        lab.payer._mint_info = None
        self.assertEqual(json.loads(bwkit.http_get(self.payer_url + "/status")[1])["mint_name"], "the-mint-next-door")
        fresh = bwkit.Node(os.path.join(lab.root, "fresh"), {"role": "payer", "name": "x", "iface": "file:" + lab.payer_meter, "mint": "http://127.0.0.1:1"})
        fresh.keygen()
        self.assertEqual(fresh.status_dict()["mint_name"], None)                                            # a Mint that never answered


class Served(unittest.TestCase):
    """What the three roles serve over GET: open to every origin (CORS), and never an address."""

    def setUp(self):
        self.lab = Lab()
        self.payer_srv = self.lab.payer.serve("127.0.0.1", 0, block=False)
        self.payer_url = "http://127.0.0.1:%d" % self.payer_srv.server_address[1]

    def tearDown(self):
        self.payer_srv.shutdown()
        self.payer_srv.server_close()
        self.lab.close()

    PAGE = ("/", "/fleet", "/snapshot", "/dash/data.js", "/dash/bsp.js", "/dash/style.css", "/dash/nothing.js", "/nothing")
    PATHS = {"mint": ("/status", "/ledger", "/ledger?since=1", "/commitments", "/purchases", "/links", "/map", "/steward", "/steward/history", "/prepay", "/balance?payer=bw-house", "/proof?window=1800000000",
                      "/proof?window=x") + PAGE,
             "hop": ("/status", "/purchases", "/map", "/ledger", "/acks", "/receipts", "/links", "/outbox", "/mint/ledger", "/mint/commitments",
                     "/mint/links", "/mint/proof?window=1800000000", "/mint/map", "/mint/balance?payer=bw-house", "/mint/prepay") + PAGE,
             "payer": ("/status", "/purchases", "/map", "/acks", "/receipts", "/outbox", "/mint/ledger?since=1", "/mint/commitments") + PAGE}

    def test_every_get_is_cors_open_and_address_free(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        lab.hop.flush()
        for url, role in ((lab.mint_url, "mint"), (lab.hop_url, "hop"), (self.payer_url, "payer")):
            for path in self.PATHS[role]:
                status, headers, body = get_raw(url + path)
                self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*", (role, path, status))
                self.assertIsNone(bwkit.assert_public(body), (role, path))              # the Worker's two patterns: an IPv4, a MAC
                self.assertNotIn("127.0.0.1", body, (role, path))
                if headers.get("Content-Type", "").startswith("application/json"):
                    json.loads(body)
            status, headers, body = get_raw(url + "/status", method="OPTIONS")
            self.assertEqual((status, headers.get("Access-Control-Allow-Origin"), headers.get("Access-Control-Allow-Methods"), body),
                             (204, "*", "GET, OPTIONS", ""), role)
            status, headers, _ = get_raw(url + "/receipt", method="POST")                   # an error answer is open too
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*", role)
        self.assertEqual(get_raw(lab.mint_url + "/receipt", method="POST")[0], 400)


class Health(unittest.TestCase):
    """/status.health on every role: the node's own verdicts in the page's wording (dashboard/PLAN.md 1.3)."""

    def setUp(self):
        self.lab = Lab()
        self.payer_srv = self.lab.payer.serve("127.0.0.1", 0, block=False)
        self.payer_url = "http://127.0.0.1:%d" % self.payer_srv.server_address[1]

    def tearDown(self):
        self.payer_srv.shutdown()
        self.payer_srv.server_close()
        self.lab.close()

    def test_every_role_serves_health_and_a_quiet_lab_has_no_items(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        lab.hop.flush()                                                                   # the hop's own copy of its ack, which it sends 5 s later
        for url in (lab.mint_url, lab.hop_url, self.payer_url):
            st = json.loads(bwkit.http_get(url + "/status")[1])
            self.assertEqual(set(st["health"]), {"items", "checked_at"})
            self.assertEqual(st["health"]["checked_at"], st["time"])
            for i in st["health"]["items"]:
                self.assertEqual(set(i), {"level", "text", "since"})
        for node in (lab.mint, lab.hop, lab.payer):
            self.assertEqual(node.health({"clock_offset_s": 0.0004, "disk_free_bytes": 50_000_000_000}, lab.t + 10),
                             {"items": [], "checked_at": lab.t + 10})

    def test_the_clock_and_the_disk(self):
        h = self.lab.hop.health({"clock_offset_s": -1.5, "disk_free_bytes": 400_000_000}, self.lab.t)
        self.assertEqual([(i["level"], i["text"], i["since"]) for i in h["items"]],
                         [("bad", "The clock is -1.50 s off its source; receipts are declined beyond the link's tolerance.", None),
                          ("bad", "Only 400.00 MB of disk is free for the ledger.", None)])
        self.assertEqual(self.lab.hop.health({"clock_offset_s": 0.99, "disk_free_bytes": 500_000_000}, self.lab.t)["items"], [])

    def test_a_receipt_waiting_for_its_ack_and_then_lost(self):
        lab = self.lab
        lab.payer.config["hop_url"] = "http://127.0.0.1:1"          # the hop does not answer; the receipt reaches the Mint alone
        out = lab.hour(100_000_000, 100_000_000)
        self.assertIsNone(out["ack"])
        t_first = lab.t - 3600
        waiting = "A receipt from bw-house for the %s window has waited 12 min for the hop's countersignature." % bwkit.page_tstamp(t_first)
        lost = "The %s window from bw-house is lost: two windows have passed and the hop never countersigned, so it is unpaid." % bwkit.page_tstamp(t_first)
        received = lab.mint.index["by_sig"][out["receipt"]["sig"]]["received_at"]   # the Mint's clock; the payer counts from the window's end
        for node, t0 in ((lab.mint, received), (lab.payer, lab.t)):
            self.assertEqual(node.health({}, t0 + 599)["items"], [], node.role)
            self.assertEqual(node.health({}, t0 + 720)["items"], [{"level": "warn", "text": waiting, "since": t0}], node.role)
            self.assertEqual(node.health({}, t0 + 7201)["items"], [{"level": "warn", "text": lost, "since": t0}], node.role)
            self.assertEqual(node.health({}, t0 + 86400)["items"], [{"level": "warn", "text": lost, "since": t0}], node.role)
            self.assertEqual(node.health({}, t0 + 86401)["items"], [], node.role)       # after a day the ledger and the open-windows table hold it
        self.assertEqual(lab.hop.health({}, lab.t + 720)["items"], [])                   # the hop never saw it

    def test_the_outbox_and_the_hops_patience(self):
        lab = self.lab
        port = lab.mint_srv.server_address[1]
        lab.mint_srv.shutdown()
        lab.mint_srv.server_close()
        lab.hour(5_000_000, 5_000_000)                                                     # receipt and ack wait on the payer, the ack on the hop
        self.assertEqual(lab.payer.health({}, lab.t + 5)["items"],
                         [{"level": "warn", "text": "2 records wait in the outbox for the Mint; nothing is lost, they go when it answers.", "since": lab.t}])
        self.assertEqual(lab.hop.health({}, lab.t + 5)["items"],
                         [{"level": "warn", "text": "1 record waits in the outbox for the Mint; nothing is lost, they go when it answers.", "since": lab.t}])
        first = lab.t
        lab.hour(10_000_000, 10_000_000)
        self.assertEqual([(i["level"], i["since"]) for i in lab.payer.health({}, lab.t + 5)["items"]], [("bad", first)])
        self.assertIn("4 records wait", lab.payer.health({}, lab.t + 5)["items"][0]["text"])
        lab.mint_srv = lab.mint.serve("127.0.0.1", port, block=False)
        lab.payer.flush()
        lab.hop.flush()
        self.assertEqual(lab.payer.health({}, lab.t + 5)["items"], [])
        # patience: a payer counted short is information, a declined one is bad
        st = lab.hop.state()
        st["patience"] = {lab.payer.nym: {"short": 2, "declined": False, "declined_at": None}}
        lab.hop.write_json("state.json", st)
        self.assertEqual(lab.hop.health({}, lab.t + 5)["items"],
                         [{"level": "info", "text": "Payer bw-house has 2 windows short beyond the margin against a patience of 0.", "since": None}])
        st["patience"][lab.payer.nym].update({"declined": True, "declined_at": lab.t + 1})
        lab.hop.write_json("state.json", st)
        self.assertEqual(lab.hop.health({}, lab.t + 5)["items"],
                         [{"level": "bad", "text": "Payer bw-house is declined since %s after 2 short windows; service to it has stopped." % bwkit.page_tstamp(lab.t + 1),
                           "since": lab.t + 1}])

    def test_an_hour_settled_and_not_committed_and_the_public_status(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        lab.hour(200_000_000, 200_000_000)
        w = bwkit.commit_hour(sorted(lab.mint.index["settled"].values(), key=lambda s: s["t_first"])[-1])
        self.assertEqual(lab.mint.health({}, w + 3600 + 301)["items"], [])
        del lab.mint.index["commitments"][w]                                              # as if the Mint had settled and not signed
        self.assertEqual(lab.mint.health({}, w + 3600 + 299)["items"], [])               # five minutes of slack after the hour closes
        self.assertEqual(lab.mint.health({}, w + 3600 + 301)["items"],
                         [{"level": "bad", "text": "The %s hour has 1 settlement and no commitment." % bwkit.page_tstamp(w), "since": w + 3600}])
        lab.mint.load_index()                                                             # the ledger has the commitment; the index again
        self.assertEqual(lab.mint.health({}, w + 3600 + 301)["items"], [])
        self.assertEqual(lab.mint.health({"last_report_at": lab.t}, lab.t + 1499)["items"], [])   # two heartbeats may be missed
        self.assertEqual(lab.mint.health({"last_report_at": lab.t}, lab.t + 1501)["items"],
                         [{"level": "warn", "text": "The public status was last posted 25 min ago.", "since": lab.t}])
        self.assertEqual(lab.payer.health({"last_report_at": lab.t}, lab.t + 1501)["items"], [])   # only the Mint posts

    def test_a_link_whose_gap_runs_past_its_margin(self):
        lab = self.lab
        lab.hour(100_000_000, 120_000_000)                                                # the hop counts a fifth more, every window
        lab.hour(200_000_000, 240_000_000)
        self.assertEqual(lab.mint.health({}, lab.t + 5)["items"], [])                    # not before three windows
        lab.hour(300_000_000, 360_000_000)
        text = ("bw-house → bw-forest: the gap runs at +20.0% over the last 3 windows against a margin of 1%, so 3 of them settled disputed; "
                "raise the margin in the link's announcement or mend the path.")
        self.assertEqual(lab.mint.health({}, lab.t + 5)["items"], [{"level": "warn", "text": text, "since": None}])
        self.assertEqual(lab.payer.health({}, lab.t + 5)["items"], [{"level": "warn", "text": text, "since": None}])   # from its own receipts and acks
        lab.hop.flush()                                                                   # its own copies of the acks, sent 5 s later otherwise
        self.assertEqual(lab.hop.health({}, lab.t + 5)["items"],                         # and the hop's, against its own margin; it counted the payer short too
                         [{"level": "warn", "text": text, "since": None},
                          {"level": "info", "text": "Payer bw-house has 3 windows short beyond the margin against a patience of 0.", "since": None}])
        self.assertEqual(json.loads(bwkit.http_get(self.payer_url + "/status")[1])["health"]["items"][0]["text"], text)

    def test_more_than_one_open_first_link_offer_for_a_place(self):
        lab = self.lab
        map_path = os.path.join(lab.root, "map.json")
        with open(map_path, "w") as f:
            json.dump({"domains": {"earth": {"name": "Earth", "unit": "USD", "mint": "bw-mint"}},
                       "places": {"house": {"name": "the house", "domain": "earth", "medium": "wire", "range_class": "building", "mapped": True},
                                  "the-cabin": {"name": "the cabin", "domain": "earth", "medium": "lora", "range_class": "hill", "mapped": True}},
                       "nodes": {"bw-house": "house", "bw-mint": "house", "bw-forest": "house"}}, f)
        lab.mint.config["map"] = map_path
        lab.mint.config["steward_mint"] = lab.mint_url
        st = bwkit.Steward(lab.mint)
        st.keygen()
        lab.mint.load_index()
        week = lab.t + 7 * 86400
        for i in range(2):
            st.node.purchase_post("the-cabin", 0, 0.05, 168, 0.0001, week, now=lab.t + 10 + i, poster_priv=st.priv,
                                  program="first_link", route_from=None, mint_url=lab.mint_url, keep=False)
        self.assertEqual(lab.mint.health({}, lab.t + 20)["items"],
                         [{"level": "warn", "text": "2 first-link offers are open for the-cabin; the rule should hold one standing offer and top it up.",
                           "since": lab.t + 11}])
        self.assertEqual(lab.mint.health({}, week + 1)["items"], [])                     # past the deadline
        pid = lab.mint.index["book"].order[0]
        st.node.purchase_adjust("close", pid, now=lab.t + 30, poster_priv=st.priv, mint_url=lab.mint_url, keep=False)
        self.assertEqual(lab.mint.health({}, lab.t + 40)["items"], [])


class Dashboard(unittest.TestCase):
    """The node's own page at /, its snapshot, and the endpoints the page reads, on every role."""

    def setUp(self):
        self.lab = Lab()
        self.map_path = os.path.join(self.lab.root, "map.json")
        with open(self.map_path, "w") as f:
            json.dump({"domains": {"earth": {"name": "Earth", "unit": "USD", "mint": "bw-mint"}},
                       "places": {"house": {"name": "the house", "domain": "earth", "medium": "wire", "range_class": "building", "mapped": True},
                                  "the-cabin": {"name": "the cabin", "domain": "earth", "medium": "lora", "range_class": "hill", "mapped": True}},
                       "nodes": {"bw-house": "house", "bw-mint": "house", "bw-forest": "house"}}, f)
        self.lab.mint.config["map"] = self.map_path
        self.lab.mint.config["steward_mint"] = self.lab.mint_url
        self.payer_srv = self.lab.payer.serve("127.0.0.1", 0, block=False)
        self.payer_url = "http://127.0.0.1:%d" % self.payer_srv.server_address[1]

    def tearDown(self):
        self.payer_srv.shutdown()
        self.payer_srv.server_close()
        self.lab.close()

    @staticmethod
    def snapshot_of(html):
        a = html.index('<script id="snapshot" type="application/json">') + len('<script id="snapshot" type="application/json">')
        b = html.index("</script>", a)
        return json.loads(html[a:b].replace("<\\/", "</"))

    def test_every_role_serves_the_page_and_the_mint_its_data(self):
        lab = self.lab
        lab.hour(100_000_000, 100_000_000)
        rec, pid = lab.payer.purchase_post("bw-forest", 50_000_000, 0.02, 168, 1.0, lab.t + 7 * 86400, now=lab.t + 1)
        st = bwkit.Steward(lab.mint)
        st.keygen()
        lab.mint.load_index()
        st.run(lab.t + 300)
        lab.hop.flush()                                                                             # its own copy of the ack, otherwise sent 5 s later
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard")
        shapes = {"mint": ["taken_at", "status", "ledger", "commitments", "purchases", "prepay", "steward", "steward_runs", "map", "proofs"],
                  "hop": ["taken_at", "status", "acks", "receipts", "links", "outbox", "prepay", "mint", "map", "proofs"],
                  "payer": ["taken_at", "status", "receipts", "acks", "purchases", "outbox", "prepay", "mint", "map", "proofs"]}
        w = bwkit.commit_hour(list(lab.mint.index["settled"].values())[0])
        proof_text = bwkit.http_get(lab.mint_url + "/proof?window=%d" % w)[1]
        mint_ledger = bwkit.http_get(lab.mint_url + "/ledger")[1]
        for url, role in ((lab.mint_url, "mint"), (lab.hop_url, "hop"), (self.payer_url, "payer")):
            for path in ("/", "/index.html", "/fleet"):
                status, headers, html = get_raw(url + path)
                self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"), (role, path))
                self.assertIn('<script id="snapshot" type="application/json"></script>', html)   # the live page: empty, it fetches
                self.assertIn('<script src="dash/data.js"></script>', html)                      # the directory's modules, as index.html names them
                self.assertEqual(html, open(os.path.join(here, "index.html")).read())
            for name in ("style.css", "data.js", "rules.js", "charts.js", "view-mint.js", "view-node.js", "view-fleet.js", "app.js", "bsp.js"):
                status, headers, body = get_raw(url + "/dash/" + name)
                self.assertEqual(status, 200, (role, name))
                self.assertEqual(body, open(os.path.join(here, name)).read(), (role, name))
                self.assertTrue(headers["Content-Type"].startswith("text/css" if name.endswith(".css") else "application/javascript"), (role, name))
            for bad in ("/dash/", "/dash/nothing.js", "/dash/PLAN.md", "/dash/fixtures/mint.json", "/dash/..%2Fbwkit.py", "/dash/index.html/"):
                self.assertEqual(get_raw(url + bad)[0], 404, (role, bad))
            sd = json.loads(bwkit.http_get(url + "/status")[1])
            self.assertEqual(sd["role"], role)
            for k in ("clock_offset_s", "stratum", "disk_free_bytes", "last_report_at", "health"):
                self.assertIn(k, sd, (role, k))
            self.assertTrue(sd["disk_free_bytes"] is None or sd["disk_free_bytes"] > 0)
            self.assertIsNone(sd["last_report_at"])
            status, headers, html = get_raw(url + "/snapshot")
            self.assertEqual(status, 200)
            self.assertIn('filename="%s-snapshot-' % sd["name"], headers["Content-Disposition"])
            # one self-contained file: no file of the directory is referred to, every module is inside, the verifier as an inline module
            self.assertNotIn('href="dash/', html)
            self.assertNotIn('src="dash/', html)
            self.assertNotIn("from './dash/", html)
            for name in ("style.css", "data.js", "rules.js", "charts.js", "view-mint.js", "view-node.js", "view-fleet.js", "app.js"):
                self.assertIn(open(os.path.join(here, name)).read()[:400], html, (role, name))
            self.assertIn("export async function verifyProof", html)
            self.assertIn("window.bsp = {", html)
            self.assertIn("verifyProof, ", html)
            self.assertIn('<style>\n/* The node\'s own dashboard', html)
            snap = self.snapshot_of(html)
            self.assertEqual(list(snap), shapes[role], role)                                 # the shape dashboard/fixtures/<role>.json has
            self.assertEqual((snap["status"]["role"], snap["taken_at"]), (role, snap["status"]["time"]))
            self.assertEqual(set(snap["proofs"]), {str(w)}, role)
            self.assertEqual(snap["proofs"][str(w)], proof_text, role)                          # the Mint's own text, byte for byte
            self.assertEqual(snap["map"]["places"]["the-cabin"]["name"], "the cabin", role)    # the Mint's map, proxied to the nodes
            if role != "mint":
                invoices = {m: lab.mint.invoice_text(m) + "the month so far, computed now; the Mint writes %s.txt on the first of the next month\n" % m
                            for m in (bwkit.previous_month(), time.strftime("%Y-%m"))}      # the Mint's invoice for last month and this one, through the node
                self.assertEqual(snap["mint"], {"ledger": mint_ledger, "commitments": lab.mint.commitments(), "name": "bw-mint", "invoice": invoices}, role)
                self.assertEqual(snap["outbox"], [], role)
                self.assertEqual(snap["acks"], open(getattr(lab, role).path("acks.jsonl")).read(), role)
                self.assertEqual(snap["receipts"], open(getattr(lab, role).path("receipts.jsonl")).read(), role)
        # the Mint's snapshot carries its ledger, commitments, purchases, the Steward's book and the map, all self-contained
        snap = self.snapshot_of(bwkit.http_get(lab.mint_url + "/snapshot")[1])
        self.assertIn('"kind": "settlement"', snap["ledger"])
        self.assertEqual(len(snap["commitments"]), 1)
        recs = [json.loads(line) for line in snap["purchases"].splitlines() if line]
        self.assertEqual(recs[0]["id"], pid)
        self.assertEqual({r["program"] for r in recs}, {"payer", "match", "first_link"})   # the house's purchase, its match, the cabin's offer
        self.assertEqual(snap["steward"]["nym"], st.nym)
        self.assertIn("skipped", snap["steward"])
        self.assertIn("the-cabin", snap["map"]["places"])
        # the endpoints the page reads live
        text = bwkit.http_get(lab.mint_url + "/purchases")[1]
        self.assertEqual([json.loads(line)["id"] for line in text.splitlines() if line][0], pid)      # JSONL, the file itself
        own = [json.loads(line) for line in bwkit.http_get(self.payer_url + "/purchases")[1].splitlines() if line]
        self.assertEqual([r["id"] for r in own], [pid])                                                # the payer's own copies
        view = json.loads(bwkit.http_get(lab.mint_url + "/steward")[1])
        self.assertEqual((view["nym"], view["last_run"], view["skipped"] is not None, "adjusted" in view), (st.nym, lab.t + 300, True, True))
        runs = json.loads(bwkit.http_get(lab.mint_url + "/steward/history")[1])       # the runs, for the page's as-of control
        self.assertEqual([r["t"] for r in runs], [lab.t + 300])
        self.assertEqual(sorted(runs[-1]), ["escrow_usd", "held_by_cap_usd", "income_usd", "paid_usd", "posted", "posted_usd", "refunded_usd", "skipped", "t"])
        self.assertEqual((runs[-1]["income_usd"], runs[-1]["posted"] > 0), (view["income_usd"], True))   # the run's income is the feed's; it posted something
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/steward/history?since=%d" % (lab.t + 301))[1]), [])
        self.assertEqual(lab.mint.snapshot_data()["steward_runs"], runs)
        self.assertIn("the-cabin", json.loads(bwkit.http_get(lab.mint_url + "/map")[1])["places"])
        for path in ("/steward", "/ledger", "/commitments"):
            with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
                bwkit.http_get(lab.hop_url + path)
            self.assertEqual(cm.exception.code, 404, path)
        self.assertIn("the-cabin", json.loads(bwkit.http_get(lab.hop_url + "/map")[1])["places"])    # the hop has no map: its Mint's
        self.assertEqual(bwkit.http_post(self.payer_url + "/receipt", {"kind": "receipt"})[0], 404)    # a payer takes no records
        # a successful report leaves last_report_at behind
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                data = b'{"stored": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            lab.mint.report("http://127.0.0.1:%d/report" % srv.server_address[1], now=lab.t + 9)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(json.loads(bwkit.http_get(lab.mint_url + "/status")[1])["last_report_at"], lab.t + 9)
        # without the page installed, / says so
        with mock.patch.object(bwkit, "DASHBOARD_DIRS", ()):
            for path in ("/", "/fleet", "/snapshot", "/dash/data.js"):
                with self.assertRaises(bwkit.urlerror.HTTPError) as cm:
                    bwkit.http_get(lab.hop_url + path)
                self.assertEqual(cm.exception.code, 404, path)
        lab.hop.config["dashboard"] = here
        with mock.patch.object(bwkit, "DASHBOARD_DIRS", ()):
            self.assertEqual(bwkit.http_get(lab.hop_url + "/")[0], 200)                                # the config's directory
        # a hop whose Mint is away still gives a snapshot: its own records, and the Mint's part empty
        lab.hop.config["mint"] = "http://127.0.0.1:1"
        lab.hop._mint_info = None
        snap = self.snapshot_of(bwkit.http_get(lab.hop_url + "/snapshot")[1])
        self.assertEqual((snap["mint"], snap["proofs"], snap["map"]), ({"ledger": "", "commitments": [], "name": None, "invoice": {}}, {}, None))
        self.assertIn('"kind": "ack"', snap["acks"])


class PageUnderNode(unittest.TestCase):
    """dashboard/test.mjs: the page's modules fed the real snapshots in dashboard/fixtures/, when node is on the PATH."""

    def test_the_pages_numbers_on_the_fixtures(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed; run `node dashboard/test.mjs` where it is")
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        out = subprocess.run([node, os.path.join(here, "dashboard", "test.mjs")], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("checks passed on fleet.json, hop.json, mint.json, payer.json", out.stdout)


class Rules(unittest.TestCase):
    """steward_rules.py with the floats the Mint's Steward feeds it; the simulator holds the same functions to exact figures."""

    def test_the_rules_with_floats(self):
        import steward_rules as rules
        self.assertAlmostEqual(rules.allowance(0.05, 0.01, 4.194, 0.0), 0.16776)
        self.assertEqual(rules.allowance(0.05, 0.01, 1.0, 0.05), 0)
        self.assertEqual(rules.draw(0.01, 0.004, 0.1, 0.002), (0.004, 0.002, 0.004))
        self.assertEqual(rules.draw(0.01, 0.1, 0.0, 0.0), (0.01, 0, 0))
        self.assertAlmostEqual(rules.match_size(0.04, 1.0, 0.0021, 0.0, 0.0021), 0.000084)   # m of the Steward's whole income
        self.assertEqual(rules.match_size(0.04, 0.0, 1.0, 0.0, 1.0), 0)
        self.assertAlmostEqual(rules.bounty_budget(0.0021, 0.04, 0.0021, 0.0), 0.0021 * 0.96)
        self.assertAlmostEqual(rules.second_bridge_size(0.05, 0.03752, 1.0), 0.001876)
        self.assertAlmostEqual(rules.second_bridge_premium(0.001876, 375_190_000), 0.005, places=4)
        self.assertEqual(rules.second_bridge_premium(0.1, 0), 0)
        self.assertAlmostEqual(rules.first_link_size(1.0, 0.00012, 0.0), 0.00012)
        self.assertAlmostEqual(rules.first_link_size(1.0, 5.0, 0.4), 0.6)
        paid, back = rules.premium_split(21_990_000, 50_000_000, 0.02)
        self.assertAlmostEqual(paid, 0.0004398)
        self.assertAlmostEqual(back, 0.0005602)
        paid, back = rules.premium_split(117_430_000, 50_000_000, 0.02)
        self.assertAlmostEqual(paid, 0.0023486)
        self.assertEqual(back, 0)
        self.assertEqual(rules.premium_split(0, 50_000_000, 0.02), (0, 0.001))


if __name__ == "__main__":
    unittest.main(verbosity=2)
