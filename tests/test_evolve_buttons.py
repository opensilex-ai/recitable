import contextlib
import itertools
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from memsync import StoreBusy, ontology as on
from memsync.evolve import buttons, card, cardindex, cli
from test_ontology import Fixture, doc, git

WEEK = "2026-W47"
OPEN_ID = "ou_paired"


def event(key="memory/manual", action="retract", week=WEEK, operator=OPEN_ID, ref="om_1", event_id="ev1", **extra):
    value = {"kind": "evolve", "week": week, "key": key, "action": action, **extra}
    return SimpleNamespace(header=SimpleNamespace(event_id=event_id),
                           event=SimpleNamespace(operator=SimpleNamespace(open_id=operator),
                                                 context=SimpleNamespace(open_message_id=ref),
                                                 action=SimpleNamespace(value=value)))


class FakeChannel:
    def __init__(self, fail_update=False, fail_notices=0):
        self.updates, self.notices, self.fail_update, self.fail_notices = [], [], fail_update, fail_notices

    def update_card(self, ref, card_json):
        if self.fail_update:
            raise RuntimeError("update refused")
        self.updates.append((ref, json.loads(card_json)))

    def notice(self, text):
        if self.fail_notices:
            self.fail_notices -= 1
            raise RuntimeError("notice refused")
        self.notices.append(text)


class Parse(unittest.TestCase):
    def test_a_well_formed_press_from_the_paired_user(self):
        self.assertEqual(buttons.parse(event(), OPEN_ID), buttons.Press("ev1", OPEN_ID, "om_1", WEEK, "memory/manual", "retract"))

    def test_every_malformed_or_foreign_press_is_refused(self):
        for bad in (event(operator="ou_other"), event(week="2026-47"), event(key="../etc"), event(action="publish"),
                    event(ref=""), event(event_id="bad id!"), event(extra="x")):
            with self.subTest(bad=bad):
                self.assertIsNone(buttons.parse(bad, OPEN_ID))
        wrong_kind = event()
        wrong_kind.event.action.value["kind"] = "review"
        self.assertIsNone(buttons.parse(wrong_kind, OPEN_ID))

    def test_a_redelivered_event_is_queued_once(self):
        f = Fixture()
        self.addCleanup(f.tmp.cleanup)
        press = buttons.parse(event(), OPEN_ID)
        self.assertTrue(buttons.enqueue(f.state, press))
        self.assertFalse(buttons.enqueue(f.state, press))
        self.assertEqual(len(buttons.pending(f.state)), 1)


class Apply(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.tmp.cleanup)
        repo, state = self.f.repo, self.f.state
        (repo / "memory" / "other.md").write_text(doc("Another record"))
        (repo / on.HOST_FILE).parent.mkdir(parents=True, exist_ok=True)
        (repo / on.HOST_FILE).write_bytes(on.host_record(state, "test-mac"))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed host")
        self.busy = False

        @contextlib.contextmanager
        def nowait():
            if self.busy:
                raise StoreBusy("held")
            yield

        self.ctx = cli.Context(repo, state, repo.parent / "home", lambda: None, contextlib.nullcontext,
                               today="2026-11-16", lock_nowait=nowait)
        self.keys = ("memory/manual", "memory/other")
        payload = {"title": "t", "sections": [], "items": [{"key": k, "heading": "manual: global", "lines": [k]} for k in self.keys]}
        hashes = {k: cardindex.text_hash((repo / f"{k}.md").read_text()) for k in self.keys}
        cardindex.write_index(state, cardindex.CardIndex(WEEK, "om_1", self.keys, hashes, time.time(), payload))

    def press(self, **kw):
        p = buttons.parse(event(**kw), OPEN_ID)
        self.assertTrue(buttons.enqueue(self.f.state, p))
        return buttons.pending(self.f.state)[-1]

    def done(self, event_id="ev1"):
        return json.loads((cardindex.lark_root(self.f.state) / "done" / f"{event_id}.json").read_text())

    def test_retract_then_restore_gives_identical_bytes_and_lark_rules(self):
        record = self.f.repo / "memory" / "manual.md"
        original = record.read_bytes()
        channel = FakeChannel()
        self.assertEqual(buttons.process(self.ctx, self.press(), channel), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertFalse(record.exists())
        _, sent = channel.updates[-1]
        texts = json.dumps(sent, ensure_ascii=False)
        self.assertIn("状态: 已撤回", texts)
        self.assertIn('"action":"restore"', texts.replace(" ", ""))
        self.assertEqual(buttons.process(self.ctx, self.press(action="restore", event_id="ev2"), channel), "done")
        self.assertEqual(record.read_bytes(), original)
        rules = [json.loads(l)["rule"] for l in (self.f.repo / on.actions_path(self.ctx.store().host)).read_text().splitlines()]
        self.assertEqual(rules[-2:], ["lark-retract", "lark-restore"])
        self.assertEqual(self.f.status(), "")

    def test_a_second_press_is_already(self):
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        buttons.process(self.ctx, self.press(event_id="ev2"), channel)
        self.assertEqual(self.done("ev2")["outcome"], "already")

    def test_an_uncommitted_user_edit_is_skipped_and_kept(self):
        record = self.f.repo / "memory" / "manual.md"
        record.write_text(doc("A manual record", body="The user's own edit."))
        edited = record.read_bytes()
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        self.assertEqual(self.done()["outcome"], "skipped")
        self.assertEqual(record.read_bytes(), edited)
        self.assertTrue(channel.notices)
        self.assertNotIn("memory/manual.md", channel.notices[-1])

    def test_a_record_changed_since_the_card_is_refused_with_its_reason(self):
        record = self.f.repo / "memory" / "manual.md"
        record.write_text(doc("A manual record", body="Reworded and published."))
        git(self.f.repo, "commit", "-qam", "memsync: publish")
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        self.assertEqual(self.done()["outcome"], "refused")
        self.assertIn("changed since the card was sent", channel.notices[-1])
        self.assertTrue(record.exists())

    def test_an_old_button_does_not_act_on_a_new_record_that_reused_the_name(self):
        from memsync.evolve import retire
        store = self.ctx.store()
        retire.retract(store, "memory/manual", lambda: None)
        (self.f.repo / "memory" / "manual.md").write_text(doc("A different record", body="Saved later under the same name."))
        git(self.f.repo, "add", "-A")
        git(self.f.repo, "commit", "-qm", "memsync: publish from b: memory/manual")
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        self.assertEqual(self.done()["outcome"], "refused")
        self.assertIn("Saved later under the same name.", (self.f.repo / "memory" / "manual.md").read_text())

    def test_restore_checks_the_tombstone_it_would_restore(self):
        from memsync.evolve import retire
        store = self.ctx.store()
        record = self.f.repo / "memory" / "manual.md"
        retire.retract(store, "memory/manual", lambda: None)
        record.write_text(doc("A different record", body="Second version."))
        git(self.f.repo, "add", "-A")
        git(self.f.repo, "commit", "-qm", "memsync: publish from b: memory/manual")
        retire.retract(self.ctx.store(), "memory/manual", lambda: None)
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(action="restore"), channel)
        self.assertEqual(self.done()["outcome"], "refused")
        self.assertFalse(record.exists())

    def test_a_refusal_the_store_states_is_recorded_at_once(self):
        (self.f.repo / on.HOST_FILE).write_bytes(on.host_record(self.f.repo.parent / "elsewhere", "other-mac"))
        git(self.f.repo, "commit", "-qam", "another host")
        channel = FakeChannel()
        self.assertEqual(buttons.process(self.ctx, self.press(), channel), "done")
        self.assertEqual(self.done()["outcome"], "refused")
        self.assertIn("evolve host", self.done()["detail"])
        self.assertIn("could not be changed here", channel.notices[-1])
        self.assertNotIn("evolve host", channel.notices[-1])

    def test_a_crash_after_the_commit_is_not_applied_twice_on_replay(self):
        from memsync.evolve import retire
        path = self.press()
        buttons.apply_press(self.ctx, buttons.parse(event(), OPEN_ID))   # committed, then "crashed" before done
        retire.restore(self.ctx.store(), "memory/manual", lambda: None)  # the user restores it in the terminal
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertTrue((self.f.repo / "memory" / "manual.md").exists())
        rules = [json.loads(l)["rule"] for l in (self.f.repo / on.actions_path(self.ctx.store().host)).read_text().splitlines()]
        self.assertEqual(rules[-2:], ["lark-retract", "user-restore"])

    def test_an_index_failure_after_the_commit_is_applied_and_its_text_stays_local(self):
        import dataclasses
        from memsync import MemsyncError

        def broken():
            raise MemsyncError(5, "index failed at /Users/someone/.memu/silex/gen/x with record text")
        ctx = dataclasses.replace(self.ctx, reindex=broken)
        channel = FakeChannel(fail_update=True)
        buttons.process(ctx, self.press(), channel)
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertFalse((self.f.repo / "memory" / "manual.md").exists())
        self.assertIn("rebuild", channel.notices[-1])
        self.assertNotIn("/Users/someone", channel.notices[-1])
        self.assertIn("/Users/someone", self.done()["detail"])

    def test_a_commit_that_fails_after_the_writes_stays_queued_until_recovery_then_is_applied_once(self):
        lock = self.f.repo / ".git" / "index.lock"
        lock.write_text("")   # a git command the user is running holds the index
        channel = FakeChannel()
        path = self.press()
        self.assertEqual(buttons.process(self.ctx, path, channel, now=1000.0), "busy")
        self.assertTrue(self.ctx.store().local.journal.exists())
        self.assertEqual(buttons.process(self.ctx, path, channel, now=1000.0 + 1801), "busy")
        self.assertFalse((cardindex.lark_root(self.f.state) / "done" / "ev1.json").exists())
        self.assertEqual(json.loads(path.read_text()).get("failures", 0), 0)
        self.assertEqual(len(channel.notices), 1)
        lock.unlink()
        self.assertEqual(buttons.process(self.ctx, path, channel), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertFalse((self.f.repo / "memory" / "manual.md").exists())
        self.assertEqual(git(self.f.repo, "status", "--porcelain"), "")
        rules = [json.loads(l)["rule"] for l in (self.f.repo / on.actions_path(self.ctx.store().host)).read_text().splitlines()]
        self.assertEqual(rules.count("lark-retract"), 1)

    def test_a_filesystem_failure_after_the_writes_waits_uncounted_and_keeps_its_reason(self):
        path = self.press()
        with mock.patch.object(on.Store, "_commit", side_effect=OSError("disk full")):
            for when in (1000.0, 1001.0, 1002.0, 1003.0):
                self.assertEqual(buttons.process(self.ctx, path, FakeChannel(), now=when), "busy")
        self.assertFalse((cardindex.lark_root(self.f.state) / "done" / "ev1.json").exists())
        queued = json.loads(path.read_text())
        self.assertEqual(queued["failures"], 0)
        self.assertIn("disk full", queued["waiting"])
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        rules = [json.loads(l)["rule"] for l in (self.f.repo / on.actions_path(self.ctx.store().host)).read_text().splitlines()]
        self.assertEqual(rules.count("lark-retract"), 1)

    def test_a_card_index_pruned_or_replaced_while_its_transition_waits_does_not_refuse_the_press(self):
        for meanwhile in ("pruned", "replaced"):
            with self.subTest(meanwhile=meanwhile):
                self.setUp()
                lock = self.f.repo / ".git" / "index.lock"
                lock.write_text("")
                channel = FakeChannel()
                path = self.press()
                self.assertEqual(buttons.process(self.ctx, path, channel), "busy")
                index = cardindex.read_index(self.f.state, WEEK)
                if meanwhile == "pruned":   # the card passed 30 days
                    cardindex.index_path(self.f.state, WEEK).unlink()
                else:                       # the week's card was sent again
                    cardindex.write_index(self.f.state, cardindex.CardIndex(WEEK, "om_2", index.keys, index.hashes,
                                                                            index.sent, index.payload))
                self.assertEqual(buttons.process(self.ctx, path, channel), "busy")
                lock.unlink()
                self.assertEqual(buttons.process(self.ctx, path, channel), "done")
                self.assertEqual(self.done()["outcome"], "applied")
                self.assertFalse((self.f.repo / "memory" / "manual.md").exists())
                self.assertEqual(channel.updates, [])
                self.assertIn("retract done", channel.notices[-1])

    def test_a_busy_notice_that_fails_is_sent_again_on_a_later_pass(self):
        self.busy = True
        channel = FakeChannel(fail_notices=1)
        path = self.press()
        for when in (1000.0, 2801.0, 2802.0, 2803.0):
            self.assertEqual(buttons.process(self.ctx, path, channel, now=when), "busy")
        self.assertEqual(len(channel.notices), 1)
        self.assertEqual(json.loads(path.read_text())["failures"], 0)

    def test_an_unreadable_queue_file_waits_for_its_transition_and_is_closed_by_its_marker(self):
        lock = self.f.repo / ".git" / "index.lock"
        lock.write_text("")
        path = self.press()
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "busy")
        path.write_text("not json")
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "busy")
        self.assertFalse((cardindex.lark_root(self.f.state) / "done" / "ev1.json").exists())
        lock.unlink()
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertFalse((self.f.repo / "memory" / "manual.md").exists())

    def test_a_landed_press_is_applied_even_when_the_store_cannot_be_read_after(self):
        for landed in ("crash before the outcome", "recovered journal", "records unreadable"):
            with self.subTest(landed=landed):
                self.setUp()
                path = self.press()
                if landed != "recovered journal":
                    buttons.apply_press(self.ctx, buttons.parse(event(), OPEN_ID))
                else:
                    lock = self.f.repo / ".git" / "index.lock"
                    lock.write_text("")
                    self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "busy")
                    lock.unlink()
                (self.f.repo / on.HOST_FILE).write_text("{not json")
                channel = FakeChannel()
                broken_view = mock.patch.object(on.Store, "view", side_effect=RuntimeError("a record cannot be parsed"))
                with broken_view if landed == "records unreadable" else contextlib.nullcontext():
                    self.assertEqual(buttons.process(self.ctx, path, channel), "done")
                self.assertEqual(self.done()["outcome"], "applied")
                shown = json.dumps(channel.updates, ensure_ascii=False) + " ".join(channel.notices)
                self.assertTrue(card.STATE_TEXT["retracted"] in shown or "retract done" in shown, shown)
                self.assertNotIn("could not be done", shown)

    def test_a_card_sent_again_between_the_change_and_the_patch_is_not_drawn_on_the_old_card(self):
        real = buttons.apply_press

        def apply_then_resend(ctx, press):
            result = real(ctx, press)
            index = cardindex.read_index(self.f.state, WEEK)
            cardindex.write_index(self.f.state, cardindex.CardIndex(WEEK, "om_2", index.keys, index.hashes, index.sent,
                                                                    {**index.payload, "title": "resent"}))
            return result
        channel = FakeChannel()
        with mock.patch.object(buttons, "apply_press", apply_then_resend):
            self.assertEqual(buttons.process(self.ctx, self.press(), channel), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertEqual(channel.updates, [])
        self.assertIn("retract done", channel.notices[-1])

    def test_a_damaged_card_index_does_not_stop_a_landed_or_waiting_press_and_starts_nothing_fresh(self):
        damages = {"a field missing": lambda data: data.pop("hashes"),
                   "a number out of range": lambda data: data.update(sent=10 ** 400)}
        for damage, spoil in damages.items():
            for landed in ("crash before the outcome", "journal waiting", "fresh"):
                with self.subTest(damage=damage, landed=landed):
                    self.setUp()
                    path = self.press()
                    lock = self.f.repo / ".git" / "index.lock"
                    if landed == "crash before the outcome":
                        buttons.apply_press(self.ctx, buttons.parse(event(), OPEN_ID))
                    elif landed == "journal waiting":
                        lock.write_text("")
                        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "busy")
                        lock.unlink()
                    index_file = cardindex.index_path(self.f.state, WEEK)
                    data = json.loads(index_file.read_text())
                    spoil(data)
                    index_file.write_text(json.dumps(data))
                    self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
                    if landed == "fresh":
                        self.assertEqual(self.done()["outcome"], "refused")
                        self.assertTrue((self.f.repo / "memory" / "manual.md").exists())
                    else:
                        self.assertEqual(self.done()["outcome"], "applied")
                        self.assertFalse((self.f.repo / "memory" / "manual.md").exists())

    def test_a_landed_press_waits_uncounted_while_its_action_log_cannot_be_read_then_is_applied_once(self):
        for blocked, queue in itertools.product(("the log", "its host folder"), ("readable", "unreadable")):
            with self.subTest(blocked=blocked, queue=queue):
                self.setUp()
                path = self.press()
                buttons.apply_press(self.ctx, buttons.parse(event(), OPEN_ID))
                if queue == "unreadable":
                    path.write_text("not json")
                logs = sorted(self.f.repo.glob("evolve/*/actions.jsonl"))
                self.assertTrue(logs)
                if blocked == "the log":
                    logs += [log for log in [on.local_for(self.f.state).actions] if log.exists()]
                    targets, mode = logs, 0o600
                else:
                    targets, mode = [log.parent for log in logs], 0o700
                channel = FakeChannel()
                for target in targets:
                    target.chmod(0)
                try:
                    for _ in range(buttons.RETRY_LIMIT + 1):
                        self.assertEqual(buttons.process(self.ctx, path, channel), "busy")
                finally:
                    for target in targets:
                        target.chmod(mode)
                self.assertFalse((cardindex.lark_root(self.f.state) / "done" / "ev1.json").exists())
                self.assertEqual(buttons.process(self.ctx, path, channel), "done")
                self.assertEqual(self.done()["outcome"], "applied")
                self.assertFalse((self.f.repo / "memory" / "manual.md").exists())
                self.assertFalse(any("could not" in n for n in channel.notices))
                self.assertEqual(len(channel.updates) + len(channel.notices), 1 if queue == "readable" else 0)

    def test_a_press_that_waited_keeps_its_place_so_the_later_press_wins(self):
        retract = self.press()
        time.sleep(0.01)
        restore = self.press(action="restore", event_id="ev2")
        self.busy = True
        self.assertEqual(buttons.process(self.ctx, retract, FakeChannel()), "busy")
        os.utime(retract, None)
        self.busy = False
        self.assertEqual(buttons.pending(self.f.state), [retract, restore])
        for path in buttons.pending(self.f.state):
            self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual((self.done()["outcome"], self.done("ev2")["outcome"]), ("applied", "applied"))
        self.assertTrue((self.f.repo / "memory" / "manual.md").exists())

    def test_a_queue_folder_that_cannot_be_listed_raises_and_status_says_so(self):
        self.press()
        folder = cardindex.lark_root(self.f.state) / "queue"
        folder.chmod(0)
        try:
            with self.assertRaises(PermissionError):
                buttons.pending(self.f.state)
            lines = buttons.status_lines(self.f.state, self.f.repo.parent / "home")
        finally:
            folder.chmod(0o700)
        self.assertTrue(any(line.startswith("lark presses: FAIL the press queue cannot be read") for line in lines), lines)
        self.assertEqual(len(buttons.pending(self.f.state)), 1)

    def test_a_done_folder_that_cannot_be_read_never_applies_a_closed_press_again(self):
        record = self.f.repo / "memory" / "manual.md"
        record.write_text(doc("A manual record", body="The user's own edit."))
        path = self.press()
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "skipped")
        git(self.f.repo, "checkout", "--", "memory/manual.md")
        kept = record.read_bytes()
        unreadable = self.f.repo / "memory" / "other.md"
        unreadable_press = self.press(event_id="ev2", key="memory/other")
        unreadable_press.write_text("not json")
        folder = cardindex.lark_root(self.f.state) / "done"
        folder.chmod(0)
        try:
            with self.assertRaises(PermissionError):
                buttons.pending(self.f.state)
            for queued in (path, unreadable_press):
                with self.assertRaises(PermissionError):
                    buttons.process(self.ctx, queued, FakeChannel())
            lines = buttons.status_lines(self.f.state, self.f.repo.parent / "home")
        finally:
            folder.chmod(0o700)
        self.assertEqual(record.read_bytes(), kept)
        self.assertTrue(unreadable.exists())
        self.assertEqual(self.done()["outcome"], "skipped")
        self.assertTrue(any(line.startswith("lark presses: FAIL the press queue cannot be read") for line in lines), lines)

    def test_status_reports_an_unreadable_done_folder_while_the_queue_is_empty(self):
        path = self.press()
        buttons.process(self.ctx, path, FakeChannel())
        path.unlink()
        folder = cardindex.lark_root(self.f.state) / "done"
        folder.chmod(0)
        try:
            lines = buttons.status_lines(self.f.state, self.f.repo.parent / "home")
        finally:
            folder.chmod(0o700)
        self.assertTrue(any(line.startswith("lark presses: FAIL the press outcomes cannot be read") for line in lines), lines)

    def test_a_press_queued_before_its_card_turned_30_days_old_still_applies(self):
        path = self.press()
        old = time.time() - 31 * 86400
        for stale in (path, cardindex.index_path(self.f.state, WEEK)):
            os.utime(stale, (old, old))
        cardindex.prune(self.f.state)
        self.assertEqual(buttons.pending(self.f.state), [path])
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertFalse((self.f.repo / "memory" / "manual.md").exists())

    def test_an_unreadable_queue_file_is_closed(self):
        path = self.press()
        path.write_text("not json")
        self.assertEqual(buttons.process(self.ctx, path, FakeChannel()), "done")
        self.assertEqual(self.done()["outcome"], "needs-terminal")

    def test_an_unknown_card_or_a_key_not_on_it_is_refused(self):
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(ref="om_other"), channel)
        self.assertEqual(self.done()["outcome"], "refused")
        self.assertEqual(json.loads((cardindex.lark_root(self.f.state) / "unknown.json").read_text())["count"], 1)
        buttons.process(self.ctx, self.press(key="memory/absent", event_id="ev2"), channel)
        self.assertEqual(self.done("ev2")["outcome"], "refused")
        self.assertIn("is not on this card", self.done("ev2")["detail"])

    def test_a_busy_store_keeps_the_press_queued_and_uncounted_then_says_so_once(self):
        self.busy = True
        channel = FakeChannel()
        path = self.press()
        self.assertEqual(buttons.process(self.ctx, path, channel, now=1000.0), "busy")
        self.assertEqual(buttons.process(self.ctx, path, channel, now=1000.0 + 1801), "busy")
        self.assertEqual(buttons.process(self.ctx, path, channel, now=1000.0 + 3600), "busy")
        self.assertEqual(json.loads(path.read_text())["failures"], 0)
        self.assertEqual(len(channel.notices), 1)
        self.busy = False
        self.assertEqual(buttons.process(self.ctx, path, channel), "done")
        self.assertEqual(self.done()["outcome"], "applied")

    def test_three_other_failures_close_the_press_as_needs_terminal(self):
        channel = FakeChannel()
        path = self.press()
        with mock.patch.object(buttons, "apply_press", side_effect=RuntimeError("boom")):
            self.assertEqual(buttons.process(self.ctx, path, channel), "retry")
            self.assertEqual(buttons.process(self.ctx, path, channel), "retry")
            self.assertEqual(buttons.process(self.ctx, path, channel), "done")
        self.assertEqual(self.done()["outcome"], "needs-terminal")
        self.assertIn("run `", channel.notices[-1])

    def test_a_failed_card_update_after_the_change_replies_in_text_and_never_reopens(self):
        channel = FakeChannel(fail_update=True)
        path = self.press()
        self.assertEqual(buttons.process(self.ctx, path, channel), "done")
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertIn("retract done", channel.notices[-1])
        self.assertEqual(buttons.pending(self.f.state), [])
        self.assertEqual(buttons.process(self.ctx, path, channel), "done")
        self.assertEqual(len(channel.notices), 1)

    def test_a_press_on_another_item_keeps_the_first_items_state(self):
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        buttons.process(self.ctx, self.press(key="memory/other", event_id="ev2"), channel)
        _, sent = channel.updates[-1]
        states = [e["text"]["content"] for e in sent["elements"] if e.get("tag") == "div" and e["text"]["content"].startswith("状态")]
        self.assertEqual(states, ["状态: 已撤回", "状态: 已撤回"])


    def test_a_key_with_two_tombstones_is_indexed_by_the_one_restore_would_choose(self):
        from memsync.evolve import retire, digest as dg
        record = self.f.repo / "memory" / "manual.md"
        retire.retract(self.ctx.store(), "memory/manual", lambda: None)
        record.write_text(doc("Second version", body="The second text."))
        git(self.f.repo, "add", "-A")
        git(self.f.repo, "commit", "-qm", "memsync: publish")
        retire.retract(self.ctx.store(), "memory/manual", lambda: None)
        item = dg.Item("memory/manual", "retracted", "user-retract", "d", "b", None, (), (), ())
        d = dg.Digest(WEEK, None, "2026-11-16", (item,), dg.Counts(None, None, None, None, None, None, 0, 1),
                      dg.Retirement(True, 0, 60, (), True), (), (), "memsync")
        payload, _, hashes = cli._card_with_buttons(self.ctx, d)
        second = doc("Second version", body="The second text.")
        self.assertEqual(hashes["memory/manual"], cardindex.text_hash(second))
        cardindex.write_index(self.f.state, cardindex.CardIndex(WEEK, "om_1", ("memory/manual",), hashes, time.time(), payload))
        buttons.process(self.ctx, self.press(action="restore"), FakeChannel())
        self.assertEqual(self.done()["outcome"], "applied")
        self.assertEqual(record.read_text(), second)

    def test_a_state_change_on_a_full_card_keeps_every_item(self):
        items = [{"key": f"memory/r{i}", "heading": "fact: x", "lines": ["y" * 500]} for i in range(80)]
        payload = card.fit({"title": "t", "sections": [], "items": items},
                           {"week": WEEK, "states": {i["key"]: card.WORST_STATE for i in items}})
        kept = len(payload["items"])
        payload["items"][0] = {"key": "memory/manual", "heading": "manual: global", "lines": ["memory/manual"]}
        keys = tuple(i["key"] for i in payload["items"])
        hashes = {"memory/manual": cardindex.text_hash((self.f.repo / "memory" / "manual.md").read_text())}
        cardindex.write_index(self.f.state, cardindex.CardIndex(WEEK, "om_1", keys, hashes, time.time(), payload))
        channel = FakeChannel()
        buttons.process(self.ctx, self.press(), channel)
        _, sent = channel.updates[-1]
        self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False, separators=(",", ":")).encode()), card.CARD_LIMIT)
        heads = [e for e in sent["elements"] if e.get("tag") == "div" and e["text"]["content"].startswith(("fact: x", "manual: global"))]
        self.assertEqual(len(heads), kept)


class SendFit(Apply.__bases__[0]):
    def test_the_sent_card_leaves_room_for_any_later_state(self):
        from memsync.evolve import digest as dg
        f = Fixture()
        self.addCleanup(f.tmp.cleanup)
        ctx = cli.Context(f.repo, f.state, f.repo.parent / "home", lambda: None, contextlib.nullcontext, today="2026-11-16")
        # Many short items, so the slack a whole-item fit leaves is smaller than the states' size difference summed.
        items = tuple(dg.Item(f"memory/r{i}", "promoted", "m1-recurrence", "d", "b", "fact", ("p",), ("quote",), ())
                      for i in range(600))
        d = dg.Digest(WEEK, None, "2026-11-16", items, dg.Counts(None, None, None, None, None, None, 0, 80),
                      dg.Retirement(True, 0, 60, (), True), (), (), "memsync")
        with mock.patch.object(card, "fit", wraps=card.fit) as fitted:
            payload, _, _ = cli._card_with_buttons(ctx, d)
        self.assertEqual(set(fitted.call_args.args[1]["states"].values()), {card.WORST_STATE})
        worst = {"week": WEEK, "states": {i["key"]: card.WORST_STATE for i in payload["items"]}}
        self.assertLessEqual(len(card.card_json(payload, worst).encode()), card.CARD_LIMIT)
        self.assertGreater(payload.get("left_out", 0), 0)


class CardWithButtons(unittest.TestCase):
    def test_buttons_are_plain_text_one_per_key_and_the_fit_drops_whole_items(self):
        items = [{"key": f"memory/r{i}", "heading": "fact: x", "lines": ["y" * 900]} for i in range(60)]
        payload = {"title": "t", "sections": [{"heading": "Counts", "lines": ["n"]}], "items": items}
        states = {i["key"]: "active" for i in items}
        fitted = card.fit(payload, {"week": WEEK, "states": states})
        built = card.card(fitted, {"week": WEEK, "states": states})
        self.assertLessEqual(len(json.dumps(built, ensure_ascii=False, separators=(",", ":")).encode()), card.CARD_LIMIT)
        self.assertGreater(fitted["left_out"], 0)
        self.assertEqual(len(fitted["items"]) + fitted["left_out"], 60)
        actions = [e for e in built["elements"] if e.get("tag") == "action"]
        self.assertEqual(len(actions), len(fitted["items"]))
        self.assertTrue(built["config"]["update_multi"])
        for e in built["elements"]:
            if e.get("tag") == "div":
                self.assertEqual(e["text"]["tag"], "plain_text")
        self.assertEqual(card.offer("pending"), None)
        self.assertEqual(card.offer("candidate"), None)


if __name__ == "__main__":
    unittest.main()
