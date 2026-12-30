import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import gardener
from gardener import plan, relocate, recover_positions


def workspace(wid, monitor="eDP-1", **kw):
    return dict(id=wid, name=str(wid), windows=1, monitor=monitor, ispersistent=False, **kw)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(gardener, "STATE_DIR", Path(self.enterContext(tempfile.TemporaryDirectory())) / "gardener"))

    def state(self, scores):
        return {"day": dt.date.today().isoformat(), "seconds": scores}

    def test_per_monitor_blocks_skip_guests_and_protected_slots(self):
        path = gardener.STATE_DIR.parent / "monitors/workspaces"
        path.parent.mkdir()
        path.write_text("0\t\told\n1\teDP-1\tPanel\n2\tDP-1\tTV\n")
        ws = [workspace(15), workspace(13), workspace(1), workspace(26, "DP-1")]
        rows = plan(ws, self.state({"15": 100}), pinned=[11], blocks=gardener.monitor_blocks())
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(15, 12), (13, 13), (26, 21)])
        with self.assertRaisesRegex(ValueError, "No Omarchy"):
            plan(ws, self.state({}), blocks={})

    def test_guest_reserves_slot_on_connected_home_display(self):
        ws = [workspace(15), workspace(11, "DP-1")]
        rows = plan(ws, self.state({"15": 50}), blocks={"eDP-1": 1, "DP-1": 0})
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(15, 12)])

    def test_cleanup_preserves_merged_and_return_slots(self):
        directory = gardener.STATE_DIR.parent / "monitors"
        directory.mkdir()
        (directory / "workspaces").write_text("0\tDP-1\tTV\n1\teDP-1\tPanel\n")
        (directory / "workspaces-merged").write_text("11\t1\tTV\n")
        ws = [workspace(11), workspace(15), workspace(6, "DP-1")]
        with patch.object(gardener, "cleanup_config", return_value={}), patch.object(gardener, "hypr", return_value=[]):
            rows = gardener.cleanup_plan(ws, self.state({}))
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(6, 2), (15, 12)])

    def test_invalid_monitor_assignments_stop_cleanup(self):
        path = gardener.STATE_DIR.parent / "monitors/workspaces"
        path.parent.mkdir()
        for data in ("broken", "0\tA\tPanel\n0\tB\tTV", "0\tA\tPanel\n1\tA\tTV"):
            path.write_text(data)
            with self.assertRaises(ValueError):
                gardener.monitor_blocks()

    def test_ranks_usage_and_breaks_ties_by_original_number(self):
        rows = plan([workspace(i) for i in (13, 5, 12)], self.state({"12": 10800, "5": 5400, "13": 1200}))
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(12, 1), (5, 2), (13, 3)])
        rows = plan([workspace(i) for i in (13, 5, 12)], self.state({}))
        self.assertEqual([r["from"] for r in rows], [5, 12, 13])

    def test_reserves_pins_named_persistent_empty_and_rule_bound(self):
        ws = [workspace(i) for i in (1, 2, 3, 4, 8, 12)]
        ws[0]["name"] = "inbox"
        ws[1]["ispersistent"] = True
        ws[2]["windows"] = 0
        rows = plan(ws, self.state({"12": 100}), pinned=[5], rules=[{"workspaceString": "4", "monitor": "HDMI-A-1"}])
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(12, 6), (8, 7)])

    def test_ignores_yesterday_and_special_workspaces(self):
        rows = plan([workspace(-99), workspace(7), workspace(8)], {"day": "2000-01-01", "seconds": {"8": 999}})
        self.assertEqual([r["from"] for r in rows], [7, 8])

    def test_cleanup_monitor_preserves_other_monitors_and_reserves_their_numbers(self):
        ws = [workspace(1), workspace(3), workspace(8, monitor="DP-1"), workspace(12, monitor="DP-1")]
        rows = plan(ws, self.state({"1": 999, "12": 100}), monitor="DP-1", pinned=[4])
        self.assertEqual([(r["from"], r["to"]) for r in rows], [(12, 2), (8, 5)])
        self.assertTrue(all(r["monitor"] == "DP-1" for r in rows))

    def test_preview_and_tidy_use_configured_monitor(self):
        ws = [workspace(1), workspace(2, monitor="DP-1")]
        state = self.state({"1": 999})
        status = {"ready": True, "counting": True, "state": state}
        def query(name):
            return {"workspaces": ws, "workspacerules": [], "monitors": [{"name": "DP-1"}]}[name]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"cleanup_monitor": "DP-1"}))
            with patch.object(gardener, "CONFIG", config), patch.object(gardener, "JOURNAL", Path(directory) / "journal.json"), patch.object(gardener, "ensure_unlocked"), patch.object(gardener, "hypr", side_effect=query), patch.object(gardener, "ipc", return_value=json.dumps(status)):
                preview = gardener.report("preview")["workspaces"]
                self.assertEqual([(r["from"], r["to"]) for r in preview], [(2, 2)])
                self.assertEqual(gardener.tidy()["workspaces"], preview)
                self.assertEqual(len(gardener.report("stats")["workspaces"]), 2)

    def test_disconnected_cleanup_monitor_stops_preview_and_cancels_tidy(self):
        status = {"ready": True, "counting": True, "state": self.state({})}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"cleanup_monitor": "DP-1"}))
            journal = Path(directory) / "journal.json"
            with patch.object(gardener, "CONFIG", config), patch.object(gardener, "JOURNAL", journal), patch.object(gardener, "ensure_unlocked"), patch.object(gardener, "hypr", return_value=[]), patch.object(gardener, "ipc", return_value=json.dumps(status)) as ipc:
                for command in (lambda: gardener.report("preview"), gardener.tidy):
                    with self.assertRaisesRegex(ValueError, "DP-1.*not connected"):
                        command()
                self.assertEqual(ipc.call_args.args[0], "cancel")
                self.assertFalse(journal.exists())

    def test_rejects_ambiguous_selector_rules(self):
        with self.assertRaises(ValueError):
            plan([], self.state({}), rules=[{"workspaceString": "r[1-5]", "monitor": "DP-1"}])

    def test_swap_and_cycle_have_no_collisions(self):
        for mapping in ({1: 2, 2: 1}, {1: 2, 2: 3, 3: 1}, {12: 1, 13: 2}):
            live = set(mapping) | {10001}
            positions = {i: i for i in mapping}
            def move(old, new):
                self.assertIn(old, live)
                self.assertNotIn(new, live)
                live.remove(old)
                live.add(new)
            relocate(mapping, positions, move, live)
            self.assertEqual(positions, mapping)
            self.assertEqual(live, set(mapping.values()) | {10001})

    def test_recovery_finds_mid_transaction_positions(self):
        journal = {"members": {"a": 1, "b": 2}}
        clients = [{"address": "a", "workspace": {"id": 10002}}, {"address": "b", "workspace": {"id": 1}}]
        self.assertEqual(recover_positions(journal, clients), {1: 10002, 2: 1})
        clients.append({"address": "new", "workspace": {"id": 1}})
        with self.assertRaises(RuntimeError):
            recover_positions(journal, clients)

    def test_stats_include_named_and_persistent_workspace_usage(self):
        ws = [workspace(1), workspace(2)]
        ws[0]["name"] = "Inbox"
        ws[1]["ispersistent"] = True
        status = {"ready": True, "counting": True, "state": self.state({"1": 120, "2": 60})}
        with patch.object(gardener, "ipc", return_value=json.dumps(status)), patch.object(gardener, "hypr", side_effect=lambda name: ws if name == "workspaces" else []):
            rows = gardener.report("stats")["workspaces"]
        self.assertEqual([(r["from"], r["seconds"]) for r in rows], [(1, 120), (2, 60)])

    def test_cleanup_restrictions_do_not_block_usage_reports(self):
        def query(name):
            if name == "workspaces":
                return [workspace(7)]
            return [{"workspaceString": "r[1-10]", "monitor": "DP-1"}]
        status = {"ready": True, "counting": False, "state": self.state({"7": 3600})}
        with patch.object(gardener, "ipc", return_value=json.dumps(status)), patch.object(gardener, "hypr", side_effect=query), patch.object(gardener, "cleanup_config", return_value={"pinned": [7]}):
            self.assertEqual(gardener.report("stats")["workspaces"][0]["seconds"], 3600)
            with self.assertRaises(ValueError):
                gardener.report("preview")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(gardener, "STATE_DIR", Path(self.enterContext(tempfile.TemporaryDirectory())) / "gardener"))

    def test_ensure_unlocked_checks_live_lock_state(self):
        with patch.object(gardener, "run", return_value="false"):
            gardener.ensure_unlocked()
        with patch.object(gardener, "run", return_value="true"):
            with self.assertRaisesRegex(RuntimeError, "screen is locked"):
                gardener.ensure_unlocked()
        with patch.object(gardener, "run", return_value="unexpected"):
            with self.assertRaisesRegex(RuntimeError, "Could not read the screen lock state"):
                gardener.ensure_unlocked()

    def test_tidy_resumes_and_refreshes_bar_without_restarting_shell(self):
        ws = [workspace(5), workspace(3)]
        clients = [{"address": "a", "workspace": {"id": 5}}, {"address": "b", "workspace": {"id": 3}}]
        monitors = [{"name": "eDP-1", "focused": True, "activeWorkspace": {"id": 1}}]
        ipc_calls = []

        def fake_ipc(method, *args):
            ipc_calls.append((method, args))
            if method == "freeze":
                return json.dumps({"state": {"day": dt.date.today().isoformat(), "seconds": {"5": 300, "3": 60}}})
            return "ok"

        def fake_relocate(mapping, positions, occupied=None):
            for client in clients:
                wid = client["workspace"]["id"]
                if wid in mapping:
                    client["workspace"]["id"] = mapping[wid]
                    positions[wid] = mapping[wid]

        def fake_hypr(query):
            if query == "workspaces":
                return ws
            if query == "workspacerules":
                return []
            if query == "clients":
                return clients
            if query == "monitors":
                return monitors
            raise AssertionError(f"unexpected hypr query: {query}")

        with tempfile.TemporaryDirectory() as directory:
            journal = gardener.Path(directory) / "transaction.json"
            with patch.object(gardener, "JOURNAL", journal), \
                    patch.object(gardener, "ensure_unlocked"), \
                    patch.object(gardener, "cleanup_config", return_value={}), \
                    patch.object(gardener, "hypr", side_effect=fake_hypr), \
                    patch.object(gardener, "ipc", side_effect=fake_ipc), \
                    patch.object(gardener, "relocate", side_effect=fake_relocate), \
                    patch.object(gardener, "refresh_workspace_bar") as refresh, \
                    patch.object(gardener, "run") as run_cmd:
                result = gardener.tidy()
            self.assertFalse(journal.exists())
        self.assertIn("Organized 2 workspaces", result["message"])
        refresh.assert_called_once_with()
        run_cmd.assert_not_called()
        finish_calls = [args for method, args in ipc_calls if method == "finish"]
        self.assertEqual(len(finish_calls), 1)
        self.assertEqual(json.loads(finish_calls[0][1]), {"5": 1, "3": 2})
        self.assertEqual(finish_calls[0][2], "1")

    def test_recover_without_journal_resumes_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = gardener.Path(directory) / "transaction.json"
            stdout = io.StringIO()
            ipc_calls = []

            def fake_ipc(method, *args):
                ipc_calls.append((method, args))
                if method == "status":
                    return json.dumps({"frozen": True})
                return "ok"

            with patch.object(gardener, "STATE_DIR", gardener.Path(directory)), \
                    patch.object(gardener, "JOURNAL", journal), \
                    patch.object(gardener, "ensure_unlocked"), \
                    patch.object(gardener, "focused_workspace_id", return_value=3), \
                    patch.object(gardener, "ipc", side_effect=fake_ipc), \
                    patch.object(gardener, "refresh_workspace_bar") as refresh, \
                    patch.object(gardener.sys, "argv", ["gardener", "recover"]), \
                    contextlib.redirect_stdout(stdout):
                code = gardener.main()
        self.assertEqual(code, 0)
        self.assertIn(("resume", ("3",)), ipc_calls)
        refresh.assert_called_once_with()

    def test_notify_is_best_effort_on_success_and_error(self):
        with tempfile.TemporaryDirectory() as directory:
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(gardener, "STATE_DIR", gardener.Path(directory)), \
                    patch.object(gardener, "tidy", return_value={"message": "Organized 2 workspaces.", "workspaces": []}), \
                    patch.object(gardener.subprocess, "run", side_effect=subprocess.TimeoutExpired(["notify-send"], 3)), \
                    patch.object(gardener.sys, "argv", ["gardener", "tidy", "--notify"]), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = gardener.main()
            self.assertEqual(code, 0)
            self.assertEqual(stderr.getvalue(), "")

            stderr = io.StringIO()
            with patch.object(gardener, "STATE_DIR", gardener.Path(directory)), \
                    patch.object(gardener, "tidy", side_effect=RuntimeError("cleanup failed")), \
                    patch.object(gardener.subprocess, "run", side_effect=subprocess.TimeoutExpired(["notify-send"], 3)), \
                    patch.object(gardener.sys, "argv", ["gardener", "tidy", "--notify"]), \
                    contextlib.redirect_stderr(stderr):
                code = gardener.main()
            self.assertEqual(code, 1)
            self.assertIn("cleanup failed", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
