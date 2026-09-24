#!/usr/bin/env python3
"""Tests for the rebuilt عیار release system.

Runs entirely on scratch repositories and scratch databases in a temp dir —
it never reads or writes the live repo, the live ledger or the live control
plane. That isolation is not politeness: an earlier generation of these suites
seeded the real work tracker, and a release suite that can touch production is
a release suite that will eventually publish something.
"""

import json
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

# This suite runs in two places: on the host, where everything exists, and
# inside a release image during the publish rehearsal, where `git` is not
# installed and the host-only modules (ayar_lanes, ayar_gate, ayar_publish) are
# deliberately absent. Rather than fail 26 tests with a wall of tracebacks that
# says nothing about the build, each group states what it needs and skips
# politely when it is not there — and the run prints what it skipped, so a
# silently-hollow pass is not possible.
HAVE_GIT = shutil.which("git") is not None


def _have(*modules):
    for name in modules:
        try:
            __import__(name)
        except ImportError:
            return False
    return True


HAVE_LANES = _have("ayar_lanes")
HAVE_GATE = _have("ayar_gate")
HAVE_PUBLISH = _have("ayar_publish")

needs_git = unittest.skipUnless(HAVE_GIT, "git is not installed here")
needs_lanes = unittest.skipUnless(HAVE_LANES, "ayar_lanes is host-only")
needs_gate = unittest.skipUnless(HAVE_GATE, "ayar_gate is host-only")
needs_publish = unittest.skipUnless(
    HAVE_GIT and HAVE_PUBLISH and HAVE_LANES, "needs git and the host modules")


def run(*args, cwd, env=None, check=True):
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(args, cwd=str(cwd), env=e, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and p.returncode != 0:
        raise AssertionError("%s failed:\n%s" % (" ".join(args), p.stdout))
    return p


CATALOGUE_SEED = {
    "schema": 2,
    "updates": [
        {"id": "alpha", "title": "آلفا", "detail": "اولی", "area": "دفتر",
         "risk": "low", "added": "2026-09-01", "dependencies": []},
        {"id": "beta", "title": "بتا", "detail": "دومی", "area": "دفتر",
         "risk": "low", "added": "2026-09-02", "dependencies": []},
        {"id": "gamma", "title": "گاما", "detail": "سومی", "area": "حساب",
         "risk": "high", "added": "2026-09-03", "dependencies": []},
        {"id": "delta", "title": "دلتا", "detail": "چهارمی", "area": "دفتر",
         "risk": "low", "added": "2026-09-04", "dependencies": []},
    ],
}


# What Mohsen types into «یادداشت این نسخه»: one bullet per line.
NOTES = "* ثبت چند واریزی در یک فرم\n- رفع اشکال نرخ در پیش‌نمایش"


class Repo:
    """A scratch git repo shaped like the real one, for queue tests."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        run("git", "init", "-q", "-b", "main", cwd=self.path)
        run("git", "config", "user.email", "t@example.invalid", cwd=self.path)
        run("git", "config", "user.name", "Test", cwd=self.path)
        run("git", "config", "commit.gpgsign", "false", cwd=self.path)
        self.write("ayar_features.json",
                   json.dumps(CATALOGUE_SEED, ensure_ascii=False, indent=1))
        self.write("gold.html", "start\n")
        self.commit("seed", update=None, allow_loose=True)

    def write(self, name, text):
        p = self.path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def append(self, name, text):
        p = self.path / name
        p.write_text(p.read_text(encoding="utf-8") + text, encoding="utf-8")

    def commit(self, subject, update=None, revert=False, allow_loose=False):
        run("git", "add", "-A", cwd=self.path)
        msg = subject
        if update:
            msg += "\n\nAyar-Update: %s" % update
            if revert:
                msg += "\nAyar-Revert: 1"
        elif not allow_loose:
            raise AssertionError("commit without an update id")
        run("git", "commit", "-q", "-m", msg, cwd=self.path)
        return run("git", "rev-parse", "HEAD", cwd=self.path).stdout.strip()

    def head(self):
        return run("git", "rev-parse", "HEAD", cwd=self.path).stdout.strip()


class TestDeployGatewaySyncTests(unittest.TestCase):
    """The one supported test deploy path also owns gateway freshness."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "ayar_deploy_cli_for_tests", ROOT / "deploy" / "ayar.py")
        cls.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cli)

    @staticmethod
    def result(code, output=""):
        return subprocess.CompletedProcess([], code, stdout=output)

    def test_current_gateway_is_left_running_without_extra_work(self):
        with mock.patch.object(self.cli, "gateway_check",
                               return_value=self.result(0)), \
             mock.patch.object(self.cli.subprocess, "run") as execute:
            ok, why = self.cli.sync_gateway_after_test()
        self.assertTrue(ok)
        self.assertEqual(why, "")
        execute.assert_not_called()

    def test_drift_outside_the_official_sudo_path_is_a_clear_refusal(self):
        with mock.patch.object(self.cli, "gateway_check",
                               return_value=self.result(1, "ayar_queue.py differs")), \
             mock.patch.object(self.cli.os, "geteuid", return_value=996), \
             mock.patch.object(self.cli.subprocess, "run") as execute:
            ok, why = self.cli.sync_gateway_after_test()
        self.assertFalse(ok)
        self.assertIn("sudo ayar-test-deploy", why)
        execute.assert_not_called()

    def test_failed_release_tests_never_install_gateway_code(self):
        with mock.patch.object(self.cli, "gateway_check",
                               return_value=self.result(1, "differs")), \
             mock.patch.object(self.cli.os, "geteuid", return_value=0), \
             mock.patch.object(self.cli.subprocess, "run",
                               return_value=self.result(1, "broken test")) as execute:
            ok, why = self.cli.sync_gateway_after_test()
        self.assertFalse(ok)
        self.assertIn("نسخهٔ نصب‌شده دست نخورد", why)
        self.assertEqual(execute.call_count, 1)
        self.assertIn("test-ayar-release.py", str(execute.call_args))

    def test_proven_gateway_is_installed_and_compared_again(self):
        with mock.patch.object(
                self.cli, "gateway_check",
                side_effect=[self.result(1, "differs"), self.result(0)]), \
             mock.patch.object(self.cli.os, "geteuid", return_value=0), \
             mock.patch.object(
                 self.cli.subprocess, "run",
                 side_effect=[self.result(0, "51 tests OK"),
                              self.result(0, "installed")]) as execute:
            ok, why = self.cli.sync_gateway_after_test()
        self.assertTrue(ok)
        self.assertEqual(why, "")
        self.assertEqual(execute.call_count, 2)
        self.assertIn("test-ayar-release.py", str(execute.call_args_list[0]))
        self.assertIn("--install", str(execute.call_args_list[1]))


@needs_git
class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarq-"))
        self.repo = Repo(self.tmp / "repo")
        os.environ["AYAR_REPO"] = str(self.repo.path)
        import importlib
        import ayar_queue
        importlib.reload(ayar_queue)
        self.q = ayar_queue
        self.base = self.repo.head()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("AYAR_REPO", None)

    def _three(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha work", update="alpha")
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta work", update="beta")
        self.repo.append("gold.html", "g\n")
        self.repo.commit("gamma work", update="gamma")

    def test_queue_is_in_commit_order(self):
        self._three()
        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual([u.id for u in updates], ["alpha", "beta", "gamma"])
        self.assertEqual(loose, [])
        self.assertEqual(updates[0].title, "آلفا")
        self.assertEqual(updates[2].risk, "high")

    def test_several_commits_fold_into_one_update(self):
        self.repo.append("gold.html", "a1\n")
        self.repo.commit("alpha part 1", update="alpha")
        self.repo.append("gold.html", "a2\n")
        last = self.repo.commit("alpha part 2", update="alpha")
        updates, _ = self.q.build(self.base, "HEAD")
        self.assertEqual(len(updates), 1)
        self.assertEqual(len(updates[0].commits), 2)
        self.assertEqual(updates[0].last, last)

    def test_publishing_a_prefix_returns_the_last_commit_of_the_last_update(self):
        self._three()
        updates, _ = self.q.build(self.base, "HEAD")
        target, selected = self.q.select(self.base, "HEAD", ["alpha", "beta"])
        self.assertEqual(target, updates[1].last)
        self.assertEqual(selected, ["alpha", "beta"])

    def test_a_gap_in_the_middle_is_refused_and_names_the_blocker(self):
        self._three()
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.select(self.base, "HEAD", ["alpha", "gamma"])
        self.assertEqual(self.q.blocked_by(cm.exception), "beta")
        self.assertIn("بتا", self.q.message(cm.exception))

    def test_ticking_out_of_order_still_resolves_to_the_prefix(self):
        self._three()
        target, selected = self.q.select(self.base, "HEAD", ["beta", "alpha"])
        self.assertEqual(selected, ["alpha", "beta"])

    def test_interleaved_commits_pull_the_earlier_update_along(self):
        # alpha, beta, then alpha again: publishing alpha means reaching its
        # LAST commit, which sits after beta's — so beta comes too, and the
        # refusal must say so rather than quietly shipping beta.
        self.repo.append("gold.html", "a1\n")
        self.repo.commit("alpha 1", update="alpha")
        self.repo.append("gold.html", "b1\n")
        self.repo.commit("beta 1", update="beta")
        self.repo.append("gold.html", "a2\n")
        self.repo.commit("alpha 2", update="alpha")
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.select(self.base, "HEAD", ["alpha"])
        self.assertEqual(self.q.blocked_by(cm.exception), "beta")

    def test_a_commit_with_no_update_blocks_everything_after_it(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha", update="alpha")
        self.repo.append("gold.html", "sneak\n")
        self.repo.commit("undeclared change", allow_loose=True)
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta", update="beta")
        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual(len(loose), 1)
        # alpha alone is still publishable: the loose commit is after it.
        target, _ = self.q.select(self.base, "HEAD", ["alpha"])
        self.assertEqual(target, updates[0].last)
        # but nothing past the loose commit may go.
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.select(self.base, "HEAD", ["alpha", "beta"])
        self.assertIn("شناسنامه", str(cm.exception))

    def test_a_loose_commit_named_later_in_the_catalogue_stops_blocking(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha", update="alpha")
        self.repo.append("gold.html", "sneak\n")
        sneak = self.repo.commit("undeclared change", allow_loose=True)
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta", update="beta")
        cat = json.loads(json.dumps(CATALOGUE_SEED))
        cat["updates"].append({"id": "adopter", "title": "پذیرنده",
                               "detail": "نام کامیت بی‌شناسه", "area": "زیرساخت",
                               "risk": "low", "adopts": [sneak]})
        self.repo.write("ayar_features.json", json.dumps(cat, ensure_ascii=False))
        self.repo.commit("name the loose commit", update="adopter")
        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual(loose, [])
        self.assertEqual([u.id for u in updates], ["alpha", "adopter", "beta"])
        # the adopted commit now blocks by NAME, so it can be ticked or removed
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.select(self.base, "HEAD", ["alpha", "beta"])
        self.assertEqual(self.q.blocked_by(cm.exception), "adopter")
        target, _ = self.q.select(self.base, "HEAD", ["alpha", "adopter", "beta"])
        self.assertEqual(target, self.repo.head())

    def test_a_trailer_always_beats_an_adoption_and_bad_shas_are_refused(self):
        self.repo.append("gold.html", "a\n")
        sha = self.repo.commit("alpha", update="alpha")
        cat = json.loads(json.dumps(CATALOGUE_SEED))
        cat["updates"][1]["adopts"] = [sha]
        updates, _ = self.q.build(self.base, "HEAD", cat)
        self.assertEqual([u.id for u in updates], ["alpha"])
        cat["updates"][1]["adopts"] = [sha[:7]]
        self.repo.write("ayar_features.json", json.dumps(cat, ensure_ascii=False))
        with self.assertRaises(self.q.QueueError):
            self.q.catalogue()

    def test_ticking_a_split_update_ships_all_of_it(self):
        # alpha 1, beta, alpha 2: alpha is listed first, but ticking both must
        # reach alpha's LAST commit — not stop at beta and leave alpha 2 behind.
        self.repo.append("gold.html", "a1\n")
        self.repo.commit("alpha 1", update="alpha")
        self.repo.append("gold.html", "b1\n")
        self.repo.commit("beta 1", update="beta")
        self.repo.append("gold.html", "a2\n")
        a2 = self.repo.commit("alpha 2", update="alpha")
        target, selected = self.q.select(self.base, "HEAD", ["alpha", "beta"])
        self.assertEqual(target, a2)
        self.assertEqual(selected, ["alpha", "beta"])

    def test_an_id_absent_from_the_catalogue_cannot_be_published(self):
        self.repo.append("gold.html", "x\n")
        self.repo.commit("ghost work", update="ghost")
        updates, _ = self.q.build(self.base, "HEAD")
        self.assertFalse(updates[0].known)
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.select(self.base, "HEAD", ["ghost"])
        self.assertIn("کاتالوگ", str(cm.exception))

    def test_a_removed_update_is_marked_and_not_offered(self):
        self._three()
        self.repo.append("gold.html", "undo beta\n")
        self.repo.commit("revert beta", update="beta", revert=True)
        updates, _ = self.q.build(self.base, "HEAD")
        beta = next(u for u in updates if u.id == "beta")
        self.assertTrue(beta.removed)
        alpha = next(u for u in updates if u.id == "alpha")
        self.assertFalse(alpha.removed)

    def test_two_ids_on_one_commit_is_treated_as_tampering(self):
        self.repo.append("gold.html", "x\n")
        run("git", "add", "-A", cwd=self.repo.path)
        run("git", "commit", "-q", "-m",
            "two\n\nAyar-Update: alpha\nAyar-Update: beta", cwd=self.repo.path)
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.build(self.base, "HEAD")
        self.assertIn("دستکاری", str(cm.exception))

    def test_empty_selection_is_refused(self):
        self._three()
        with self.assertRaises(self.q.QueueError):
            self.q.select(self.base, "HEAD", [])

    def test_revert_plan_lists_the_update_commits_newest_first(self):
        self.repo.append("gold.html", "a1\n")
        first = self.repo.commit("alpha 1", update="alpha")
        self.repo.append("gold.html", "a2\n")
        second = self.repo.commit("alpha 2", update="alpha")
        plan = self.q.revert_plan("alpha", self.base, "HEAD")
        self.assertEqual([c.sha for c in plan], [second, first])

    def test_conflict_blockers_name_the_update_in_the_way(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha", update="alpha")
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta same file", update="beta")
        self.repo.write("other.txt", "g\n")
        self.repo.commit("gamma other file", update="gamma")
        plan = self.q.revert_plan("alpha", self.base, "HEAD")
        blockers = self.q.conflict_blockers(
            "alpha", [c.sha for c in plan], self.base, "HEAD")
        self.assertEqual([b.id for b in blockers], ["beta"])

    def test_non_ayar_commits_do_not_become_loose_and_do_not_block_publishing(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha work", update="alpha")
        self.repo.write("deploy/tool.sh", "echo hello\n")
        self.repo.commit("non ayar change 1", allow_loose=True)
        self.repo.write("notes.txt", "some notes\n")
        self.repo.commit("non ayar change 2", allow_loose=True)
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta work", update="beta")

        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual([u.id for u in updates], ["alpha", "beta"])
        self.assertEqual(loose, [], "Non-Ayar commits must not be marked as loose")

        target, selected = self.q.select(self.base, "HEAD", ["alpha", "beta"])
        self.assertEqual(selected, ["alpha", "beta"])

        # But a loose commit touching an Ayar file DOES become loose and blocks
        self.repo.append("gold.html", "sneak ayar\n")
        self.repo.commit("sneaky ayar change", allow_loose=True)
        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual(len(loose), 1)
        self.assertEqual(loose[0].subject, "sneaky ayar change")

    def test_remove_update_with_untracked_files_and_non_ayar_commits(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha work", update="alpha")
        self.repo.write("deploy/agent.sh", "# agent\n")
        non_ayar_sha = self.repo.commit("agent tooling update", allow_loose=True)
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta work", update="beta")

        # Untracked artifact must NOT block remove, and must NOT be deleted
        stray = self.repo.path / "database.sqlite"
        stray.write_text("untracked-test-content")

        rev_sha, n = self.q.remove("beta", self.base, "HEAD")
        self.assertEqual(n, 1)
        self.assertTrue(stray.exists(), "Untracked artifact must be preserved")
        self.assertEqual(stray.read_text(), "untracked-test-content")

        # Non-Ayar commit must still be in git log
        commits_in_log = run("git", "log", "--format=%H", cwd=self.repo.path).stdout
        self.assertIn(non_ayar_sha, commits_in_log, "Non-Ayar commits must not be modified or dropped")

        # Check queue: beta is removed, alpha is intact
        updates, loose = self.q.build(self.base, "HEAD")
        self.assertEqual(loose, [])
        beta = next(u for u in updates if u.id == "beta")
        self.assertTrue(beta.removed)
        alpha = next(u for u in updates if u.id == "alpha")
        self.assertFalse(alpha.removed)

        # But a REAL dirty tracked modification must still safely block
        self.repo.append("gold.html", "dirty modification\n")
        with self.assertRaises(self.q.QueueError) as cm:
            self.q.remove("alpha", self.base, "HEAD")
        self.assertIn("درخت کار تمیز نیست", str(cm.exception))
        self.assertIn("gold.html", str(cm.exception))
        run("git", "checkout", "--", "gold.html", cwd=self.repo.path)


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarc-"))
        os.environ["AYAR_STATE"] = str(self.tmp)
        import importlib
        import ayar_control
        importlib.reload(ayar_control)
        self.m = ayar_control
        self.store = ayar_control.Store(self.tmp / "control.sqlite")
        self.store.initialize(published_commit="a" * 40)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("AYAR_STATE", None)

    def test_initialize_is_idempotent_and_seeds_the_pointer(self):
        self.store.initialize(published_commit="b" * 40)
        st = self.store.state()
        self.assertEqual(st["published_commit"], "a" * 40)
        self.assertEqual(sorted(st["lanes"]), ["previous", "stable", "test"])

    def test_a_code_opens_and_spends_exactly_once(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())
        self.assertTrue(self.store.consume_approval("publish", payload, code))
        with self.assertRaises(self.m.ControlError):
            self.store.consume_approval("publish", payload, code)

    def test_the_code_is_never_stored_in_the_clear(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        blob = (self.tmp / "control.sqlite").read_bytes()
        self.assertNotIn(code.encode(), blob)

    def test_changing_what_is_published_voids_the_code(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        moved = {"target": "d" * 40, "updates": ["alpha"]}
        with self.assertRaises(self.m.ControlError) as cm:
            self.store.consume_approval("publish", moved, code)
        self.assertIn("عوض شده", str(cm.exception))
        # and the original is dead too, so the operator must look again
        with self.assertRaises(self.m.ControlError):
            self.store.consume_approval("publish", payload, code)

    def test_a_different_set_of_ticks_voids_the_code(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        with self.assertRaises(self.m.ControlError):
            self.store.consume_approval(
                "publish", {"target": "c" * 40, "updates": ["alpha", "beta"]}, code)

    def test_the_code_has_no_clock(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        with self.store.write() as c:
            c.execute("UPDATE approval SET created=created-86400*30")
        self.assertTrue(self.store.consume_approval("publish", payload, code))

    def test_guessing_burns_the_code(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload)
        wrong = "111111" if code != "111111" else "222222"
        for _ in range(10):
            with self.assertRaises(self.m.ControlError):
                self.store.consume_approval("publish", payload, wrong)
        with self.assertRaises(self.m.ControlError) as cm:
            self.store.consume_approval("publish", payload, code)
        self.assertIn("سوخت", str(cm.exception))

    def test_a_new_request_supersedes_the_old_code(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        first = self.store.request_approval("publish", payload)
        second = self.store.request_approval("publish", payload)
        self.assertNotEqual(first, second)
        with self.assertRaises(self.m.ControlError):
            self.store.consume_approval("publish", payload, first)
        self.assertTrue(self.store.consume_approval("publish", payload, second))

    def test_publish_records_the_move_and_bumps_the_revision(self):
        before = self.store.state()["revision"]
        rev = self.store.record_publish(9, "c" * 40, "a" * 40, ["alpha", "beta"])
        self.assertEqual(rev, before + 1)
        st = self.store.state()
        self.assertEqual(st["published_commit"], "c" * 40)
        self.assertEqual(st["previous_commit"], "a" * 40)
        log = self.store.update_log()
        self.assertTrue(log["alpha"]["published_at"] > 0)

    def test_a_stale_revision_cannot_publish(self):
        self.store.record_publish(9, "c" * 40, "a" * 40, ["alpha"])
        with self.assertRaises(self.m.ControlError) as cm:
            self.store.record_publish(9, "d" * 40, "c" * 40, ["beta"], revision=0)
        self.assertIn("عوض شده", str(cm.exception))

    def test_first_publish_date_is_not_overwritten_by_a_later_one(self):
        self.store.record_publish(9, "c" * 40, "a" * 40, ["alpha"])
        first = self.store.update_log()["alpha"]["published_at"]
        self.store.record_publish(9, "d" * 40, "c" * 40, ["alpha", "beta"])
        self.assertEqual(self.store.update_log()["alpha"]["published_at"], first)

    def test_only_account_nine_is_the_publisher(self):
        self.assertTrue(self.m.is_publisher(
            {"actor_id": 9, "admin": True, "viewing": False}))
        self.assertFalse(self.m.is_publisher(
            {"actor_id": 9, "admin": True, "viewing": True}))
        self.assertFalse(self.m.is_publisher(
            {"actor_id": 9, "admin": False, "viewing": False}))
        self.assertFalse(self.m.is_publisher(
            {"actor_id": 10, "admin": True, "viewing": False}))
        self.assertFalse(self.m.is_publisher(None))

    def test_every_approval_step_lands_in_the_audit(self):
        payload = {"target": "c" * 40, "updates": ["alpha"]}
        code = self.store.request_approval("publish", payload, actor=9)
        try:
            self.store.consume_approval("publish", payload, "000000", actor=9)
        except self.m.ControlError:
            pass
        self.store.consume_approval("publish", payload, code, actor=9)
        actions = [h["action"] for h in self.store.history()]
        self.assertIn("approval-requested", actions)
        self.assertIn("approval-wrong-code", actions)
        self.assertIn("approval-used", actions)




class OutboxTests(unittest.TestCase):
    """The test site must not be able to reach a customer. Ever."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarо-"))
        os.environ["AYAR_OUTBOX"] = str(self.tmp)
        import importlib, ayar_outbox
        importlib.reload(ayar_outbox)
        self.o = ayar_outbox

    def tearDown(self):
        os.environ.pop("AYAR_OUTBOX", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_email_is_filed_not_sent(self):
        import gold_shop
        status, parsed, err = gold_shop._resend_post(
            {"to": ["customer@example.com"], "subject": "کد", "html": "<b>۱۲۳</b>"},
            "idem-1", 5)
        self.assertEqual(status, 200)
        self.assertEqual(err, "")
        self.assertTrue(parsed["id"].startswith("outbox-"))
        filed = self.o.read()
        self.assertEqual(filed[0]["kind"], "email")
        self.assertEqual(filed[0]["to"], "customer@example.com")

    def test_test_lane_pages_name_the_outbox_and_point_to_stable(self):
        import gold_shop
        for name in ("gold-login.html", "gold.html"):
            source = (ROOT / "public" / name).read_bytes()
            self.assertEqual(source.count(gold_shop._TEST_LANE_MARK), 1, name)
            with mock.patch.dict(os.environ, {"AYAR_LANE": "test"}):
                served = gold_shop._test_lane_notice(source)
            self.assertNotIn(gold_shop._TEST_LANE_MARK, served, name)
            self.assertIn(gold_shop._TEST_LANE_NOTICE, served, name)
            self.assertIn(b'href="https://ayardevelop.com"', served, name)

    def test_customer_lanes_never_receive_the_test_warning(self):
        import gold_shop
        source = (ROOT / "public" / "gold-login.html").read_bytes()
        for lane in ("stable", "previous"):
            with mock.patch.dict(os.environ, {"AYAR_LANE": lane}):
                served = gold_shop._test_lane_notice(source)
            self.assertNotIn(gold_shop._TEST_LANE_MARK, served, lane)
            self.assertNotIn(gold_shop._TEST_LANE_NOTICE, served, lane)

    def test_bot_message_is_filed_and_reads_answer_empty(self):
        import gold_bot
        sent = gold_bot._tg("sendMessage", {"chat_id": 55, "text": "سلام"})
        self.assertTrue(sent["ok"])
        self.assertTrue(sent["result"]["outbox"])
        read = gold_bot._tg("getUpdates", {})
        self.assertEqual(read["result"], [])
        kinds = [m["kind"] for m in self.o.read()]
        self.assertEqual(kinds, ["bot"])       # the read was not filed

    def test_push_is_filed_before_it_needs_any_key(self):
        import gold_push
        status = gold_push.send(
            {"endpoint": "https://push.example/x",
             "keys": {"p256dh": "not-a-real-key", "auth": "nor-this"}},
            {"title": "اعلان"}, {"private": "", "public": ""})
        self.assertEqual(status, 201)
        self.assertEqual(self.o.read()[0]["kind"], "push")

    def test_the_outbox_cannot_fill_the_disk(self):
        for i in range(self.o.KEEP + 25):
            self.o.capture("bot", to=str(i), body="x")
        self.assertLessEqual(len(list(self.tmp.glob("*.json"))), self.o.KEEP)

    def test_a_huge_body_is_truncated(self):
        self.o.capture("email", to="a@b.c", body="x" * (self.o.MAX_BODY * 2))
        self.assertLessEqual(len(self.o.read()[0]["body"]), self.o.MAX_BODY)


class ProductionPathTests(unittest.TestCase):
    """With no outbox configured NOTHING changes — this runs in the live app."""

    def test_capture_is_inert_without_the_env(self):
        os.environ.pop("AYAR_OUTBOX", None)
        import importlib, ayar_outbox
        importlib.reload(ayar_outbox)
        self.assertFalse(ayar_outbox.active())
        self.assertIs(ayar_outbox.capture("email", to="x"), False)
        self.assertEqual(ayar_outbox.read(), [])
        self.assertEqual(ayar_outbox.clear(), 0)


@needs_gate
class HostRoutingTests(unittest.TestCase):
    def test_a_production_host_can_never_be_named_a_test_host(self):
        import importlib, ayar_gate
        importlib.reload(ayar_gate)
        os.environ["AYAR_TEST_HOSTS"] = (
            "app.adaniamzo.com,ayardevelop.com,WWW.AYARDEVELOP.COM")
        try:
            hosts = ayar_gate.test_hosts()
        finally:
            os.environ.pop("AYAR_TEST_HOSTS", None)
        self.assertEqual(hosts, {"app.adaniamzo.com"})
        self.assertNotIn("ayardevelop.com", hosts)
        self.assertNotIn("www.ayardevelop.com", hosts)

    def test_publisher_predicate_is_the_only_gate_name(self):
        import ayar_control
        self.assertEqual(ayar_control.PUBLISHER_UID, 9)

class SchemaDigestTests(unittest.TestCase):
    """ayar_web refuses to boot on a digest mismatch, so the two
    implementations must agree byte for byte. When they did not, every lane
    container exited at startup with «Ayar schema mismatch» and looked exactly
    like a broken build."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayard-"))
        self.db = self.tmp / "sample.sqlite"
        import sqlite3
        con = sqlite3.connect(self.db)
        con.executescript(
            "CREATE TABLE gs_user(id INTEGER PRIMARY KEY, username TEXT);"
            "CREATE INDEX gs_user_name ON gs_user(username);"
            "CREATE TABLE gs_txn(id INTEGER PRIMARY KEY, owner INTEGER);")
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @needs_lanes
    def test_lanes_and_web_agree(self):
        import ayar_lanes, ayar_web
        self.assertEqual(ayar_lanes.schema_digest(self.db),
                         ayar_web.schema_digest(self.db))

    @needs_lanes
    def test_a_schema_change_changes_the_digest(self):
        import ayar_lanes, sqlite3
        before = ayar_lanes.schema_digest(self.db)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE gs_new(id INTEGER PRIMARY KEY)")
        con.commit(); con.close()
        self.assertNotEqual(before, ayar_lanes.schema_digest(self.db))

    @needs_lanes
    def test_rows_alone_do_not_change_it(self):
        import ayar_lanes, sqlite3
        before = ayar_lanes.schema_digest(self.db)
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO gs_user(username) VALUES('someone')")
        con.commit(); con.close()
        self.assertEqual(before, ayar_lanes.schema_digest(self.db))


@needs_lanes
class LaneFeatureContractTests(unittest.TestCase):
    """Every serving image exposes the features that its own commit carries.

    The new queue publishes commits rather than toggling the retired per-feature
    control database.  Keeping this contract explicit prevents legacy F() gates
    from making an entire shipped screen disappear again.
    """

    def test_every_serving_lane_enables_its_carried_features(self):
        import unittest.mock
        import ayar_lanes
        import ayar_releases

        base = ({"SESSION_SECRET": "test", "GOLD_ADMINS": "mohsenadmin"}, {})
        with unittest.mock.patch.object(ayar_lanes, "base_env", return_value=base), \
             unittest.mock.patch.object(ayar_lanes, "schema_digest",
                                        return_value="schema"):
            for lane in ("test", "stable", "previous"):
                env = ayar_lanes.lane_env(lane, "a" * 40, "/unused")
                self.assertEqual(env["AYAR_PREVIEW_ALL"], "1", lane)
                self.assertEqual(env["AYAR_LANE"], lane)
                with unittest.mock.patch.dict(
                        os.environ,
                        {"AYAR_PREVIEW_ALL": env["AYAR_PREVIEW_ALL"]}):
                    flags = ayar_releases.feature_state()
                for key in ("pro_badge", "pro_billing", "pro_hub"):
                    self.assertTrue(flags[key], "%s hid %s" % (lane, key))


@needs_lanes
class TestDataRefreshTests(unittest.TestCase):
    """The test site is useful only if the separate Pro book follows its ledger."""

    def setUp(self):
        import sqlite3
        self.tmp = Path(tempfile.mkdtemp(prefix="ayar-data-copy-"))
        self.live = self.tmp / "live"
        self.test = self.tmp / "test"
        self.snaps = self.tmp / "snapshots"
        self.live.mkdir()
        for name, value in (("gold-shop.sqlite", "ledger-live"),
                            ("ayar-billing.sqlite", "billing-live")):
            with sqlite3.connect(self.live / name) as c:
                c.execute("CREATE TABLE marker(value TEXT)")
                c.execute("INSERT INTO marker VALUES(?)", (value,))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _value(self, path):
        import sqlite3
        with sqlite3.connect(path) as c:
            return c.execute("SELECT value FROM marker").fetchone()[0]

    def test_refresh_copies_ledger_prices_credit_and_invoices_book(self):
        import unittest.mock
        import ayar_lanes
        with unittest.mock.patch.multiple(
                ayar_lanes,
                LIVE_LEDGER=self.live / "gold-shop.sqlite",
                LIVE_BILLING=self.live / "ayar-billing.sqlite",
                TEST_DATA=self.test, SNAPSHOTS=self.snaps):
            ayar_lanes.refresh_test_data(keep_snapshot=False)
        self.assertEqual(self._value(self.test / "gold-shop.sqlite"), "ledger-live")
        self.assertEqual(self._value(self.test / "ayar-billing.sqlite"),
                         "billing-live")
        self.assertFalse((self.test / "ayar-billing").exists(),
                         "receipt images must not be copied")

    def test_refresh_preserves_both_old_test_books_before_replacing(self):
        import sqlite3
        import unittest.mock
        import ayar_lanes
        self.test.mkdir()
        for name, value in (("gold-shop.sqlite", "ledger-test"),
                            ("ayar-billing.sqlite", "billing-test")):
            with sqlite3.connect(self.test / name) as c:
                c.execute("CREATE TABLE marker(value TEXT)")
                c.execute("INSERT INTO marker VALUES(?)", (value,))
        with unittest.mock.patch.multiple(
                ayar_lanes,
                LIVE_LEDGER=self.live / "gold-shop.sqlite",
                LIVE_BILLING=self.live / "ayar-billing.sqlite",
                TEST_DATA=self.test, SNAPSHOTS=self.snaps):
            ayar_lanes.refresh_test_data(keep_snapshot=True)
        old_ledger = next(self.snaps.glob("test-ledger-before-*.sqlite"))
        old_billing = next(self.snaps.glob("test-billing-before-*.sqlite"))
        self.assertEqual(self._value(old_ledger), "ledger-test")
        self.assertEqual(self._value(old_billing), "billing-test")


@needs_publish
class PublishGateTests(unittest.TestCase):
    """Nothing reaches a customer without passing all four gates."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarp-"))
        self.repo = Repo(self.tmp / "repo")
        os.environ["AYAR_REPO"] = str(self.repo.path)
        os.environ["AYAR_STATE"] = str(self.tmp / "state")
        # ayar_notify.send() checks for credentials BEFORE it reaches the
        # transport, so a stubbed transport alone captures nothing.
        os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
        os.environ["TELEGRAM_ADMIN_ID"] = "1"
        import importlib
        import ayar_queue, ayar_control, ayar_lanes, ayar_notify, ayar_publish
        for m in (ayar_queue, ayar_control, ayar_lanes, ayar_notify, ayar_publish):
            importlib.reload(m)
        self.q, self.c, self.n, self.p = (ayar_queue, ayar_control,
                                          ayar_notify, ayar_publish)
        self.sent = []
        ayar_notify.TRANSPORT = lambda t, c, text: self.sent.append(text)
        ayar_notify.SYNC = True
        self.base = self.repo.head()
        self.store = ayar_control.Store(self.tmp / "state" / "control.sqlite")
        self.store.initialize(published_commit=self.base)
        self.me = {"actor_id": 9, "admin": True, "viewing": False}

    def tearDown(self):
        self.n.TRANSPORT = None
        for k in ("AYAR_REPO", "AYAR_STATE", "TELEGRAM_BOT_TOKEN",
                  "TELEGRAM_ADMIN_ID"):
            os.environ.pop(k, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _work(self):
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha", update="alpha")
        self.repo.append("gold.html", "b\n")
        self.repo.commit("beta", update="beta")
        head = self.repo.head()
        self.store.set_lane("test", commit_sha=head, container="c", port=1)
        return head

    def test_only_account_nine_may_ask(self):
        self._work()
        for who in ({"actor_id": 10, "admin": True, "viewing": False},
                    {"actor_id": 9, "admin": True, "viewing": True},
                    None):
            with self.assertRaises(self.p.PublishError):
                self.p.request(self.store, who, ["alpha"])
        self.assertTrue(any("بدون اجازه" in m for m in self.sent))

    def test_nothing_ticked_is_a_clear_refusal_not_a_crash(self):
        self._work()
        with self.assertRaises(self.p.PublishError) as cm:
            self.p.request(self.store, self.me, [])
        self.assertIn("انتخاب نشده", str(cm.exception))

    def test_republishing_what_customers_already_have_says_so(self):
        self.store.set_lane("test", commit_sha=self.base, container="c", port=1)
        with self.assertRaises(self.p.PublishError) as cm:
            self.p.request(self.store, self.me, ["alpha"])
        self.assertTrue("در صف نیستند" in str(cm.exception)
                        or "دست مشتری" in str(cm.exception))

    def test_a_version_never_served_on_the_test_site_is_refused(self):
        self._work()
        # The test lane is pushed back to the published base: the target is now
        # something it has never run.
        self.store.set_lane("test", commit_sha=self.base)
        updates, _ = self.q.build(self.base, self.repo.head())
        with self.assertRaises(self.p.PublishError) as cm:
            self.p.check_seen_on_test(self.store, updates[0].last)
        self.assertIn("سایت تست نبوده", str(cm.exception))

    def test_a_descendant_on_the_test_site_satisfies_the_gate(self):
        head = self._work()
        updates, _ = self.q.build(self.base, head)
        # test lane runs beta; publishing only alpha is still allowed, because
        # the site HAS been running at least that much code.
        self.assertEqual(
            self.p.check_seen_on_test(self.store, updates[0].last), head)

    def test_request_sends_a_code_and_publishing_needs_that_exact_code(self):
        self._work()
        result = self.p.request(self.store, self.me, ["alpha"], notes=NOTES)
        self.assertTrue(result["ok"])
        code_msgs = [m for m in self.sent if "کد تأیید" in m]
        self.assertTrue(code_msgs)
        import re
        code = re.search(r"<code>(\d{6})</code>", code_msgs[-1]).group(1)
        payload = self.p.payload_for(result["target"], result["selected"],
                                     result["revision"], result["version"],
                                     result["notes"])
        with self.assertRaises(self.c.ControlError):
            self.store.consume_approval("publish", payload, "000000")
        self.assertTrue(self.store.consume_approval("publish", payload, code))

    def test_a_removal_between_asking_and_typing_voids_the_code(self):
        self._work()
        result = self.p.request(self.store, self.me, ["alpha"], notes=NOTES)
        code_msgs = [m for m in self.sent if "کد تأیید" in m]
        import re
        code = re.search(r"<code>(\d{6})</code>", code_msgs[-1]).group(1)
        # anything that bumps the revision changes the payload it was bound to
        self.store.record_publish(9, result["target"], self.base, [])
        newer = self.p.payload_for(result["target"], result["selected"],
                                   self.store.state()["revision"],
                                   result["version"], result["notes"])
        with self.assertRaises(self.c.ControlError) as cm:
            self.store.consume_approval("publish", newer, code)
        self.assertIn("عوض شده", str(cm.exception))

    def test_rollback_without_a_previous_version_is_refused(self):
        self._work()
        with self.assertRaises(self.p.PublishError) as cm:
            self.p.rollback(self.store, self.me)
        self.assertIn("قبلی", str(cm.exception))

    def test_the_authority_is_the_database_not_the_git_ref(self):
        head = self._work()
        # An agent moving the mirror must not change what the queue believes.
        self.q.set_ref(self.q.PUBLISHED_REF, head)
        self.assertEqual(self.p.published_base(self.store), self.base)


class VersionTests(unittest.TestCase):
    """«دست مشتری ورژن فلان، دست خودمون ورژن فلان» — every publish has a name."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarv-"))
        os.environ["AYAR_STATE"] = str(self.tmp)
        import importlib
        import ayar_control
        importlib.reload(ayar_control)
        self.m = ayar_control
        self.store = ayar_control.Store(self.tmp / "control.sqlite")
        self.store.initialize(published_commit="a" * 40)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("AYAR_STATE", None)

    def publish(self, target, previous, version, notes=("یک",), bump="minor"):
        return self.store.record_publish(
            9, target, previous, ["alpha"],
            release={"version": version, "notes": list(notes), "bump": bump})

    def test_what_customers_run_on_day_one_already_has_a_number(self):
        self.assertEqual(self.store.release_for("a" * 40)["version"], "1.0.0")
        self.assertEqual(self.store.next_versions(),
                         {"minor": "1.1.0", "patch": "1.0.1", "major": "2.0.0"})

    def test_past_publishes_are_numbered_in_order_and_rollbacks_skipped(self):
        store = self.m.Store(self.tmp / "old.sqlite")
        store.initialize(published_commit="c" * 40)
        with store.write() as c:
            c.execute("DELETE FROM release")
            for target, updates in (("b" * 40, ["alpha"]), ("a" * 40, []),
                                    ("b" * 40, ["alpha"]), ("c" * 40, ["beta"])):
                store._audit(c, 9, "publish", {"target": target, "updates": updates})
        store.initialize()
        named = {r["commit_sha"]: r["version"] for r in store.releases()}
        self.assertEqual(named, {"b" * 40: "1.0.0", "c" * 40: "1.1.0"})
        # and it only ever happens once
        store.initialize()
        self.assertEqual(len(store.releases()), 2)

    def test_the_three_kinds_of_next_number(self):
        b = self.m.bump_version
        self.assertEqual(b("1.7.0", "minor"), "1.8.0")
        self.assertEqual(b("1.7.3", "minor"), "1.8.0")
        self.assertEqual(b("1.7.3", "patch"), "1.7.4")
        self.assertEqual(b("1.7.3", "major"), "2.0.0")
        self.assertEqual(b(None, "minor"), "1.0.0")
        with self.assertRaises(self.m.ControlError):
            b("1.7.0", "huge")

    def test_a_publish_is_named_with_its_notes_in_the_same_write(self):
        rev = self.publish("c" * 40, "a" * 40, "1.1.0", ["ثبت چند واریزی"])
        named = self.store.release_for("c" * 40)
        self.assertEqual(named["version"], "1.1.0")
        self.assertEqual(named["notes"], ["ثبت چند واریزی"])
        self.assertEqual(named["updates"], ["alpha"])
        self.assertEqual(self.store.state()["revision"], rev)
        audit = [h for h in self.store.history() if h["action"] == "publish"][0]
        self.assertEqual(audit["detail"]["version"], "1.1.0")

    def test_a_number_is_never_given_twice_even_after_a_rollback(self):
        self.publish("c" * 40, "a" * 40, "1.1.0")
        self.store.record_publish(9, "a" * 40, "c" * 40, [])       # rollback
        self.assertEqual(self.store.release_for("a" * 40)["version"], "1.0.0")
        # customers are on 1.0.0 again, but 1.1.0 is taken: count on from it
        self.assertEqual(self.store.next_version("minor", "d" * 40), "1.2.0")
        with self.assertRaises(self.m.ControlError):
            self.publish("d" * 40, "a" * 40, "1.1.0")
        self.assertIsNone(self.store.release_for("d" * 40))

    def test_the_same_commit_published_again_keeps_its_number(self):
        self.publish("c" * 40, "a" * 40, "1.1.0", ["اول"])
        self.store.record_publish(9, "a" * 40, "c" * 40, [])
        self.assertEqual(self.store.next_version("minor", "c" * 40), "1.1.0")
        self.publish("c" * 40, "a" * 40, "1.1.0", ["دوم"])
        named = self.store.release_for("c" * 40)
        self.assertEqual((named["version"], named["notes"]), ("1.1.0", ["دوم"]))
        self.assertEqual(len(self.store.releases()), 2)

    def test_a_rollback_never_mints_a_number(self):
        self.store.record_publish(9, "e" * 40, "a" * 40, [])
        self.assertIsNone(self.store.release_for("e" * 40))

    def test_notes_are_cleaned_the_way_they_are_typed(self):
        clean = self.m.clean_notes
        self.assertEqual(
            clean("* اول\n- دوم\n• سوم\n۱. چهارم\n2) پنجم\n\n   \n۱۵ ثانیه ضبط"),
            ["اول", "دوم", "سوم", "چهارم", "پنجم", "۱۵ ثانیه ضبط"])
        # ZWNJ is Persian spelling; a bidi override is a paste accident
        self.assertEqual(clean(["می‌بینی‮"]), ["می‌بینی"])
        self.assertEqual(clean(["  چند   فاصله  "]), ["چند فاصله"])

    def test_notes_are_required_and_bounded(self):
        clean = self.m.clean_notes
        for empty in (None, "", "   \n * \n", [], ["", "-"]):
            with self.assertRaises(self.m.ControlError) as cm:
                clean(empty)
            self.assertIn("یادداشت", str(cm.exception))
        with self.assertRaises(self.m.ControlError):
            clean(["مورد %d" % i for i in range(self.m.NOTES_MAX + 1)])
        with self.assertRaises(self.m.ControlError):
            clean(["ا" * (self.m.NOTE_MAX + 1)])
        self.assertEqual(len(clean(["ا" * self.m.NOTE_MAX])[0]), self.m.NOTE_MAX)

    def test_releases_are_readable_before_the_table_exists(self):
        store = self.m.Store(self.tmp / "missing.sqlite")
        self.assertEqual(store.releases(), [])
        self.assertIsNone(store.release_for("a" * 40))
        self.assertEqual(store.next_versions()["minor"], "1.0.0")


class ReleaseNotesTelegramTests(unittest.TestCase):
    """The code must always arrive, however long the notes are."""

    def setUp(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
        os.environ["TELEGRAM_ADMIN_ID"] = "1"
        import importlib, ayar_notify
        importlib.reload(ayar_notify)
        self.n = ayar_notify
        self.sent = []
        ayar_notify.TRANSPORT = lambda t, c, text: self.sent.append(text)
        ayar_notify.SYNC = True

    def tearDown(self):
        self.n.TRANSPORT = None
        for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID"):
            os.environ.pop(k, None)

    def test_twenty_long_notes_and_titles_never_push_the_code_out(self):
        notes = ["مورد %d " % i + "ب" * 290 for i in range(20)]
        titles = ["آپدیت %d " % i + "ع" * 110 for i in range(40)]
        self.n.approval_code("123456", "انتشار نسخهٔ 1.8.0", titles, notes=notes)
        text = self.sent[-1]
        self.assertLess(len(text), 4000)
        self.assertIn("<code>123456</code>", text)
        self.assertIn("مورد دیگر", text)
        self.assertEqual(text.count("<i>"), text.count("</i>"))
        self.assertIn("مورد 0", text)

    def test_published_names_both_versions(self):
        self.n.published("c" * 40, "a" * 40, ["alpha"], ["آلفا"],
                         version="1.8.0", previous_version="1.7.0",
                         notes=["ثبت چند واریزی"])
        text = self.sent[-1]
        self.assertIn("1.8.0", text)
        self.assertIn("1.7.0", text)
        self.assertIn("ثبت چند واریزی", text)


@needs_publish
class ReleaseNotesGateTests(unittest.TestCase):
    """«منتشر نشه … این چیز اجباری باید باشه» — no notes, no code."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ayarn-"))
        self.repo = Repo(self.tmp / "repo")
        os.environ["AYAR_REPO"] = str(self.repo.path)
        os.environ["AYAR_STATE"] = str(self.tmp / "state")
        os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
        os.environ["TELEGRAM_ADMIN_ID"] = "1"
        import importlib
        import ayar_queue, ayar_control, ayar_lanes, ayar_notify, ayar_publish
        for m in (ayar_queue, ayar_control, ayar_lanes, ayar_notify, ayar_publish):
            importlib.reload(m)
        self.c, self.n, self.p = ayar_control, ayar_notify, ayar_publish
        self.sent = []
        ayar_notify.TRANSPORT = lambda t, c, text: self.sent.append(text)
        ayar_notify.SYNC = True
        self.base = self.repo.head()
        self.store = ayar_control.Store(self.tmp / "state" / "control.sqlite")
        self.store.initialize(published_commit=self.base)
        self.me = {"actor_id": 9, "admin": True, "viewing": False}
        self.repo.append("gold.html", "a\n")
        self.repo.commit("alpha", update="alpha")
        self.store.set_lane("test", commit_sha=self.repo.head(), container="c",
                            port=1)

    def tearDown(self):
        self.n.TRANSPORT = None
        for k in ("AYAR_REPO", "AYAR_STATE", "TELEGRAM_BOT_TOKEN",
                  "TELEGRAM_ADMIN_ID"):
            os.environ.pop(k, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def code(self):
        import re
        msgs = [m for m in self.sent if "کد تأیید" in m]
        return re.search(r"<code>(\d{6})</code>", msgs[-1]).group(1)

    def test_no_notes_means_no_code_is_sent(self):
        for empty in (None, "", "  \n* \n"):
            with self.assertRaises(self.c.ControlError) as cm:
                self.p.request(self.store, self.me, ["alpha"], notes=empty)
            self.assertIn("یادداشت", str(cm.exception))
        self.assertFalse([m for m in self.sent if "کد تأیید" in m])
        self.assertIsNone(self.store.open_approval("publish"))

    def test_publishing_without_notes_is_refused_before_the_code_is_spent(self):
        self.p.request(self.store, self.me, ["alpha"], notes=NOTES)
        with self.assertRaises(self.c.ControlError):
            self.p.publish(self.store, self.me, ["alpha"], self.code(), notes="")
        self.assertIsNotNone(self.store.open_approval("publish"))

    def test_the_code_approves_the_words_and_the_number(self):
        result = self.p.request(self.store, self.me, ["alpha"], notes=NOTES)
        self.assertEqual(result["version"], "1.1.0")
        self.assertEqual(result["notes"],
                         ["ثبت چند واریزی در یک فرم", "رفع اشکال نرخ در پیش‌نمایش"])
        msg = [m for m in self.sent if "کد تأیید" in m][-1]
        self.assertIn("1.1.0", msg)
        self.assertIn("ثبت چند واریزی در یک فرم", msg)
        code = self.code()
        payload = self.p.payload_for(result["target"], result["selected"],
                                     result["revision"], "1.1.0", result["notes"])
        edited = dict(payload, notes=result["notes"] + ["یک مورد بعد از کد"])
        with self.assertRaises(self.c.ControlError) as cm:
            self.store.consume_approval("publish", edited, code)
        self.assertIn("عوض شده", str(cm.exception))

    def test_a_patch_is_a_different_approval_from_a_minor(self):
        result = self.p.request(self.store, self.me, ["alpha"], notes=NOTES,
                                bump="patch")
        self.assertEqual(result["version"], "1.0.1")
        payload = self.p.payload_for(result["target"], result["selected"],
                                     result["revision"], "1.1.0", result["notes"])
        with self.assertRaises(self.c.ControlError):
            self.store.consume_approval("publish", payload, self.code())

    def test_an_unknown_kind_of_version_is_refused(self):
        with self.assertRaises(self.p.PublishError):
            self.p.request(self.store, self.me, ["alpha"], notes=NOTES, bump="x")


@needs_gate
class ReleaseInjectionTests(unittest.TestCase):
    """What the page is told: the number, the gap, and notes that cannot
    break out of the <script> they ride in."""

    def setUp(self):
        import importlib, ayar_gate
        importlib.reload(ayar_gate)
        self.g = ayar_gate

    def parse(self, blob):
        text = blob.decode("utf-8")
        self.assertTrue(text.startswith("<script>window.__AYAR_RELEASE__="))
        self.assertEqual(text.count("</script>"), 1)
        raw = text[len("<script>window.__AYAR_RELEASE__="):text.index(";(function")]
        return json.loads(raw), text

    def test_notes_cannot_close_the_script_and_arrive_intact(self):
        evil = "</script><script>alert(1)</script> & <!--     نسخه"
        view = {"version": "1.8.0", "release": {
            "seq": 9, "version": "1.8.0", "notes": [evil], "at": 1}}
        config, text = self.parse(self.g.Handler.inject("abc:1", "stable", view))
        self.assertNotIn("<script>alert", text)
        self.assertNotIn(" ", text)
        self.assertEqual(config["release"]["notes"], [evil])
        self.assertEqual(config["token"], "abc:1")
        self.assertEqual(config["lane"], "stable")

    def test_a_page_without_a_number_still_gets_its_token(self):
        config, _ = self.parse(self.g.Handler.inject("abc:1", "test"))
        self.assertEqual(config, {"token": "abc:1", "lane": "test"})

    @needs_git
    def test_the_view_per_lane(self):
        import threading, types, importlib
        tmp = Path(tempfile.mkdtemp(prefix="ayarg-"))
        try:
            repo = Repo(tmp / "repo")
            os.environ["AYAR_REPO"] = str(repo.path)
            os.environ["AYAR_STATE"] = str(tmp / "state")
            import ayar_queue, ayar_control
            importlib.reload(ayar_queue)
            importlib.reload(ayar_control)
            importlib.reload(self.g)
            base = repo.head()
            store = ayar_control.Store(tmp / "state" / "control.sqlite")
            store.initialize(published_commit=base)
            store.record_publish(9, base, "", [], release=None)
            repo.append("gold.html", "a\n")
            repo.commit("alpha", update="alpha")
            repo.append("gold.html", "b\n")
            repo.commit("beta", update="beta")
            head = repo.head()
            state = {"revision": 1, "lanes": {
                "stable": {"commit_sha": base}, "test": {"commit_sha": head}}}
            fake = types.SimpleNamespace(
                store=store, lock=threading.Lock(), _release={},
                state=lambda: state)
            view = self.g.Gateway.release_view
            stable = view(fake, "stable")
            self.assertEqual(stable["version"], "1.0.0")
            self.assertEqual(stable["release"]["notes"], [])
            self.assertNotIn("ahead", stable)
            test = view(fake, "test")
            self.assertEqual((test["version"], test["ahead"]), ("1.0.0", 2))
            self.assertEqual(view(fake, None), {})
            # a publish changes the revision, and the view follows it
            store.record_publish(9, head, base, ["alpha", "beta"], release={
                "version": "1.1.0", "notes": ["تازه"], "bump": "minor"})
            state["revision"] = 2
            state["lanes"]["stable"]["commit_sha"] = head
            after = view(fake, "stable")
            self.assertEqual((after["version"], after["release"]["notes"]),
                             ("1.1.0", ["تازه"]))
            self.assertGreater(after["release"]["seq"],
                               stable["release"]["seq"])
            self.assertNotIn("ahead", view(fake, "test"))
        finally:
            for k in ("AYAR_REPO", "AYAR_STATE"):
                os.environ.pop(k, None)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    missing = [name for name, present in (
        ("git", HAVE_GIT), ("ayar_lanes", HAVE_LANES),
        ("ayar_gate", HAVE_GATE), ("ayar_publish", HAVE_PUBLISH)) if not present]
    if missing:
        print("NOTE: running a reduced suite — not available here: %s"
              % ", ".join(missing))
    unittest.main(verbosity=2)
