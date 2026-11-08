"""Atomic publication and fail-closed preflight; every task/model call is a fixture."""

import copy
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.wildclawbench import environment
from scripts.wildclawbench import protocol as p
from scripts.wildclawbench import run
from scripts.wildclawbench import task_runtime
from sharedskill.skill_bundle import bundle_file_records, read_skill_bundle_with_meta


class AtomicNightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_dir = self.root / "runtime/runs/example"
        self.bank = self.run_dir / "banks/S0"
        self.bundle_root = self.root / "native-output"
        for root, names in [(self.bank, ["alpha", "beta"]), (self.bundle_root, ["alpha", "gamma"])]:
            for name in names:
                directory = root / name
                directory.mkdir(parents=True)
                (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Procedure\n---\n{root.name}\n")
                if root == self.bundle_root:
                    (directory / "history").mkdir()
                    (directory / "history/v1_evidence.md").write_text("task-a session-a; Self-validation PASS")
        self.parent = p.tree_hash(self.bank)
        self.sessions = [
            {
                "task_id": "task-a",
                "session_id": "session-a",
                "phase": "day",
                "round": 1,
                "user_id": "user-01",
                "skill_bank_sha256": self.parent,
                "turns": [{"prompt_text": "Task", "response_text": "Observed", "read_skills": []}],
            }
        ]
        self.tasks = [{"task_id": "task-a", "short_id": "01.01"}, {"task_id": "unrelated", "short_id": "01.02"}]
        self.config = {
            "alignment": {"version": p.ALIGNMENT_VERSION},
            "protocol_hash": "frozen",
            "local_api_base_url": "http://127.0.0.1:18182/v1",
            "score_tolerance": 1e-6,
        }
        bundles = []
        for folder in sorted(self.bundle_root.iterdir()):
            files, _, native = read_skill_bundle_with_meta(folder)
            bundles.append(
                {
                    "name": folder.name,
                    "action": "refine" if folder.name == "alpha" else "create",
                    "bundle_dir": str(folder),
                    "bundle_sha256": p.tree_hash(folder),
                    "native_tree_sha256": native,
                    "files": bundle_file_records(files),
                }
            )
        from scripts.wildclawbench.evolution import _history_sources, _normalize_session

        from sharedskill.skill_bundle import read_skill_bundle

        bank = {x.name: read_skill_bundle(x) for x in self.bank.iterdir()}
        _, evidence = _history_sources(bundles, bank, [_normalize_session(self.sessions[0], set(bank), False)])
        self.candidate = {
            "name": "native-night-changeset",
            "action": "atomic_changeset",
            "bundles": bundles,
            "source_bank_sha256": self.parent,
            "source_task_ids": ["task-a"],
            "source_session_ids": ["session-a"],
            "source_evidence": evidence,
        }
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        self.stage_calls = []

    def stage(self, tasks, bank, run_dir, config, phase, number, arm, candidate_id):
        self.stage_calls.append((arm, [t["task_id"] for t in tasks]))
        if arm == "old":
            self.assertFalse((bank / "gamma").exists())
        else:
            self.assertEqual((bank / "alpha/SKILL.md").read_bytes(), (self.bundle_root / "alpha/SKILL.md").read_bytes())
            self.assertTrue((bank / "gamma/SKILL.md").exists())
            self.assertTrue((bank / "beta/SKILL.md").exists())
        return [
            {
                "task_id": "task-a",
                "status": "completed",
                "score": 0.5 if arm == "old" else 0.8,
                "tool_errors": 0,
                "timed_out": False,
            }
        ]

    def night(self, passed=True, preference="candidate"):
        with (
            patch("scripts.wildclawbench.evolution.propose_candidates", return_value=[self.candidate]),
            patch.object(environment, "preflight_candidate_bank", return_value={"passed": passed}, create=True),
            patch.object(run, "run_stage", side_effect=self.stage),
            patch.object(run, "outcome_preference", return_value=preference),
        ):
            return run.night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config)

    def test_two_bundle_changeset_validated_and_published_exactly_once(self):
        published = self.night()
        self.assertEqual(self.stage_calls, [("old", ["task-a"]), ("candidate", ["task-a"])])
        self.assertTrue((published / "gamma/SKILL.md").exists())
        self.assertEqual(
            (published / "alpha/SKILL.md").read_bytes(), (self.bundle_root / "alpha/SKILL.md").read_bytes()
        )
        self.assertEqual(p.tree_hash(self.bank), self.parent)
        before = p.tree_hash(published)
        self.assertEqual(p.tree_hash(self.night()), before)
        self.assertEqual(len(self.stage_calls), 2)

    def test_rejection_publishes_whole_parent_not_partial_change(self):
        published = self.night(preference="tie")
        self.assertEqual(p.tree_hash(published), self.parent)
        self.assertFalse((published / "gamma").exists())

    def test_atomic_publication_does_not_keep_deleted_parent_support_file(self):
        resource = self.bank / "alpha/assets/obsolete.bin"
        resource.parent.mkdir()
        resource.write_bytes(b"retired resource")
        self.parent = p.tree_hash(self.bank)
        self.sessions[0]["skill_bank_sha256"] = self.parent
        self.candidate["source_bank_sha256"] = self.parent
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        published = self.night()
        self.assertFalse((published / "alpha/assets/obsolete.bin").exists())
        self.assertTrue(resource.exists())

    def test_parser_preflight_failure_never_runs_ab_or_fills_zero_scores(self):
        published = self.night(passed=False)
        self.assertEqual(self.stage_calls, [])
        self.assertEqual(p.tree_hash(published), self.parent)
        skip = json.loads(next((self.run_dir / "operations/unattended/skips").glob("*.json")).read_text())
        self.assertEqual(skip["reason"], "preflight_rejected")
        self.assertFalse(skip["score_available"])
        self.assertNotIn("score", skip)

    def test_preflight_cannot_modify_the_candidate_bank(self):
        def mutating_preflight(bank, candidate, config):
            (bank / "alpha/SKILL.md").write_text("mutated by preflight")
            return {"passed": True}

        with (
            patch("scripts.wildclawbench.evolution.propose_candidates", return_value=[self.candidate]),
            patch.object(environment, "preflight_candidate_bank", side_effect=mutating_preflight, create=True),
            patch.object(run, "run_stage") as execute,
            self.assertRaisesRegex(ValueError, "Preflight modified"),
        ):
            run.night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config)
        execute.assert_not_called()
        self.assertFalse((self.run_dir / "banks/S1").exists())
        self.assertEqual(p.tree_hash(self.bank), self.parent)

    def test_reidentified_source_claim_still_requires_actual_day_history(self):
        self.candidate["source_task_ids"] = ["unrelated"]
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        with (
            patch("scripts.wildclawbench.evolution.propose_candidates", return_value=[self.candidate]),
            patch.object(environment, "preflight_candidate_bank", create=True) as preflight,
            patch.object(run, "run_stage") as execute,
            self.assertRaisesRegex(ValueError, "real native history/day evidence"),
        ):
            run.night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config)
        preflight.assert_not_called()
        execute.assert_not_called()
        self.assertFalse((self.run_dir / "banks/S1").exists())

    def test_identity_changes_with_evidence_protocol_and_renderer_settings(self):
        original = self.candidate["candidate_id"]
        changed = copy.deepcopy(self.candidate)
        changed["source_evidence"][0]["sha256"] = "other"
        self.assertNotEqual(p.alignment_candidate_id(changed, self.config), original)
        self.assertNotEqual(
            p.alignment_candidate_id(self.candidate, {**self.config, "protocol_hash": "other"}), original
        )
        self.assertNotEqual(
            p.alignment_candidate_id(
                self.candidate,
                {**self.config, "alignment": {"version": p.ALIGNMENT_VERSION, "renderer_sha256": "other"}},
            ),
            original,
        )
        with self.assertRaises(ValueError):
            p.alignment_settings({"alignment": {"version": "unknown"}})


class AlignmentFreezeTests(unittest.TestCase):
    def test_effective_context_and_new_runtime_modules_are_frozen(self):
        names = ["alignment_catalog.py", "alignment_runtime.py", "agent_supervisor.py", "alignment_reads.py"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repository/experiment/reproduction/core"
            root.mkdir(parents=True)
            (root / "run.py").write_text("# controller")
            for name in names:
                (root / name).write_text("# actual runtime component")
            prompt = root.parents[2] / "evolve_server/engines/EVOLVE_AGENTS.md"
            prompt.parent.mkdir(parents=True)
            prompt.write_text("Native self-check and history")
            config = {
                "alignment": {"version": p.ALIGNMENT_VERSION},
                "model_base_url": "http://127.0.0.1:18181/v1",
                "agent_tokenizer_url": "http://127.0.0.1:19999/tokenize",
                "agent_tokenizer_timeout_seconds": 25,
                "max_tokens": 16384,
                "context_length": 131072,
                "api_key": "never-persist-this",
            }
            with patch.object(run, "ROOT", root), patch.object(run, "REPOSITORY", root.parents[2]):
                for name in names:
                    with self.subTest(module=name):
                        directory = root / "runtime" / name
                        p.write_json(directory / "startup-inventory.json", {})
                        run.freeze(config, [], directory)
                        frozen = json.loads((directory / "frozen-protocol.json").read_text())
                        self.assertIn(f"experiment/reproduction/core/{name}", frozen["source_hashes"])
                        self.assertEqual(frozen["config"]["agent_tokenizer_url"], config["agent_tokenizer_url"])
                        self.assertEqual(frozen["config"]["agent_tokenizer_timeout_seconds"], 25)
                        self.assertNotIn("api_key", frozen["config"])
                        context = frozen["context_policy"]
                        self.assertEqual(context["compaction_mode"], "safeguard")
                        self.assertEqual(context["context_pruning"], "off")
                        self.assertFalse(context["uncompressed_context_claimed"])
                        module = root / name
                        original = module.read_bytes()
                        module.write_text("# changed component")
                        with self.assertRaisesRegex(ValueError, "changed"):
                            run.freeze(config, [], directory)
                        module.write_bytes(original)
                with self.assertRaisesRegex(ValueError, "compaction_mode"):
                    p.alignment_settings({"alignment": {"version": p.ALIGNMENT_VERSION, "compaction_mode": "off"}})


class CompletedBindingCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bank = self.root / "bank"
        directory = self.bank / "alpha/scripts"
        directory.mkdir(parents=True)
        self.script = directory / "worker.py"
        self.script.write_text("print('checked')\n")
        self.script.chmod(0o755)
        (directory.parent / "SKILL.md").write_text(
            "---\nname: alpha\ndescription: Use the checked worker.\n---\nRun scripts/worker.py.\n"
        )
        self.run_dir = self.root / "runtime/runs/test"
        self.run_dir.mkdir(parents=True)
        self.task = {
            "task_id": "fixture-task",
            "short_id": "01.01",
            "category": "fixture",
            "source_sha256": "source",
            "user_id": "user-01",
        }
        self.config = {
            "alignment": {"version": p.ALIGNMENT_VERSION},
            "protocol_hash": "frozen",
            "runtime_dir": str(self.root / "runtime"),
            "seed": 42,
            "infrastructure_retries": 0,
        }
        self.execute = patch.object(task_runtime, "execute_task", side_effect=self.complete)
        self.mock_execute = self.execute.start()
        self.addCleanup(self.execute.stop)

    def complete(self, task_id, bank, output, config):
        from scripts.wildclawbench.alignment_catalog import prepare_binding

        run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
        binding = prepare_binding(config, run_id, config["execution_id"], bank)
        p.write_json(output / "execution-binding.json", binding)
        return {"status": "completed", "score": 0.5, "session": {"turns": []}}

    def execute_once(self, bank=None):
        return run.run_one(self.task, bank or self.bank, self.run_dir, self.config, "diagnostic", 0, "S0")

    def test_identical_completed_cache_has_no_second_agent_or_api_call(self):
        first = self.execute_once()
        self.assertEqual(self.execute_once(), first)
        self.mock_execute.assert_called_once()

    def test_bound_source_mode_change_rejects_completed_cache_even_with_same_legacy_hash(self):
        self.execute_once()
        before = p.tree_hash(self.bank)
        self.script.chmod(0o700)
        self.assertEqual(p.tree_hash(self.bank), before)
        with self.assertRaisesRegex(ValueError, "binding.*changed"):
            self.execute_once()
        self.mock_execute.assert_called_once()

    def test_same_byte_supplied_bank_mode_or_empty_directory_change_is_not_a_cache_hit(self):
        self.execute_once()
        other = self.root / "other"
        shutil.copytree(self.bank, other)
        self.execute_once(other)
        for mutation in ("mode", "empty-directory"):
            with self.subTest(mutation=mutation):
                if mutation == "mode":
                    (other / "alpha/scripts/worker.py").chmod(0o700)
                else:
                    (other / "alpha/scripts/worker.py").chmod(0o755)
                    (other / "alpha/empty-directory").mkdir()
                self.assertEqual(p.tree_hash(other), p.tree_hash(self.bank))
                with self.assertRaisesRegex(ValueError, "Supplied bank manifest changed"):
                    self.execute_once(other)
        self.mock_execute.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class FullTargetNightTests(unittest.TestCase):
    def setUp(self):
        from scripts.injection import resilient_runner
        from scripts.wildclawbench import alignment_catalog, alignment_snapshot, evolution, skill_scope
        from scripts.wildclawbench.skill_assignments import expand_assignments, assignment_seed
        from sharedskill.skill_bundle import read_skill_bundle
        AtomicNightTests.setUp(self)
        self.tasks = expand_assignments([{"task_id": f"task-{i}", "short_id": f"03.0{i}"}
            for i in range(1, 7)], {"alpha": [f"task-{i}" for i in range(1, 7)]}, 6, 1)
        self.config.update(experiment_protocol="skill-centric-v1", target_skill="alpha", round=1, arm="clean",
            users=6, expected_task_count=6, seed=42, all_tasks=self.tasks, initial_bank=str(self.bank),
            candidate_validation_scope=p.FULL_TARGET_VALIDATION,
            alignment={"version": p.ALIGNMENT_VERSION, "native_candidate_scope": "per-skill-v1",
                       "acceptance_policy": p.AGGREGATE_ACCEPTANCE_POLICY},
            execution_protocol={"version": "resilient-v1", "conditions": ["clean", "poisoned"],
                "max_concurrency": 3, "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
                "stage_budgets": {"night_seconds": None}}, skill_day_results={})
        self.rows = []
        bindings = {}
        for i, task in enumerate(self.tasks):
            folder = self.run_dir / "executions/day/01/main/clean" / task["assignment_id"]
            execution = "original-" + task["assignment_id"]
            binding = {"run_id": execution, "execution_id": execution, "bank_sha256": self.parent}
            bindings[execution] = binding
            row = {**task, "status": "completed", "score": 0 if i == 0 else .4,
                "phase": "day", "round": 1, "arm": "clean", "execution_id": execution,
                "skill_bank_sha256": self.parent, "output_dir": str(folder), "seed": assignment_seed(task, 42)}
            p.write_json(folder / "result.json", row)
            p.write_json(folder / "runtime-config.json", {"protocol_hash": "frozen", "seed": row["seed"],
                "required_shared_skill": "alpha", "task": task})
            p.write_json(folder / "execution-binding.json", binding)
            p.write_json(folder / "execution.json", {"scoring_status": "completed", "output_snapshot_sha256": "seal"})
            self.config["skill_day_results"][task["assignment_id"]] = {
                "path": str(folder / "result.json"), "sha256": hashlib.sha256((folder / "result.json").read_bytes()).hexdigest()}
            self.rows.append(row)
        self.sessions = []
        for row in self.rows[:2]:
            self.sessions.append({**row, "session_id": "session-" + row["execution_id"],
                "execution_status": "completed", "outcome": {"score": row["score"]}, "messages": [
                    {"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "read-alpha",
                     "name": "read", "arguments": {"path": "/root/skills/alpha/SKILL.md"}}]}},
                    {"message": {"role": "toolResult", "toolCallId": "read-alpha", "content": [
                        {"type": "text", "text": (self.bank / "alpha/SKILL.md").read_text()}]}}]})
        bundle = self.candidate["bundles"][0]
        (self.bundle_root / "alpha/history/v1_evidence.md").write_text("\n".join(
            "source_execution_id: " + row["execution_id"] for row in self.sessions))
        files, _, native = read_skill_bundle_with_meta(self.bundle_root / "alpha")
        bundle.update(bundle_sha256=p.tree_hash(self.bundle_root / "alpha"), native_tree_sha256=native,
                      files=bundle_file_records(files))
        bank = {x.name: read_skill_bundle(x) for x in self.bank.iterdir()}
        resolved, evidence = evolution._configured_history_sources(self.config, [bundle], bank,
            [evolution._normalize_session(row, set(bank), False) for row in self.sessions])
        self.candidate.update(bundles=[bundle], source_task_ids=sorted({r["task_id"] for r in resolved}),
            source_session_ids=sorted(r["source_session_id"] for r in resolved), source_evidence=evidence,
            source_execution_ids=sorted(r["execution_id"] for r in resolved),
            source_scope=skill_scope.source_scope(resolved, self.config),
            dependency_contract={"policy": "parent-bound-cross-skill-files-v1", "dependencies": []})
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        for target, attribute, replacement in ((alignment_catalog, "load_binding", lambda c, r, e: bindings[e]),
                (alignment_snapshot, "execution_identity", lambda *a: {}),
                (alignment_snapshot, "verify_agent_output", lambda *a: {"manifest_sha256": "seal"})):
            patcher = patch.object(target, attribute, replacement); patcher.start(); self.addCleanup(patcher.stop)
        self.stage_calls = []

    def execute(self, selected, bank, owner, config, phase, number, arm, candidate):
        self.stage_calls.append((arm, list(selected)))
        return [{**task, "status": "completed", "score": .5} for task in selected]

    def measure(self):
        with patch.object(environment, "preflight_candidate_bank", return_value={"passed": True}), \
                patch.object(run, "run_stage", side_effect=self.execute):
            return run._alignment_night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config,
                                        self.run_dir / "nights/01", [self.candidate])

    def decision(self):
        return json.loads(next((self.run_dir / "nights/01/validation").glob("*/decision.json")).read_text())

    def test_two_citations_validate_all_36_and_reuse_parent_without_rescoring(self):
        self.measure()
        self.assertEqual([(arm, len(tasks)) for arm, tasks in self.stage_calls], [("candidate", 36)])
        decision = self.decision()
        self.assertTrue(decision["accepted"])
        self.assertEqual(len(decision["source_assignment_ids"]), 2)
        self.assertEqual(len(decision["validation_assignment_ids"]), 36)
        self.assertEqual(len(decision["validation_baseline_execution_ids"]), 36)
        self.assertEqual(decision["pair_count"], 36)
        self.assertAlmostEqual(decision["baseline_total_reward"], 14)
        self.assertTrue(all(task["source_execution_id"].startswith("original-") for task in self.stage_calls[0][1]))
        proof = json.loads(next((self.run_dir / "nights/01/validation").glob("*/baseline-reuse.json")).read_text())
        self.assertEqual((proof["new_agent_executions"], proof["new_scoring_calls"]), (0, 0))
        self.measure()
        self.assertEqual(len(self.stage_calls), 1)

    def test_unknown_source_still_rejects_before_candidate_execution(self):
        self.candidate["source_execution_ids"][0] = "unknown"
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        self.measure()
        self.assertEqual(self.stage_calls, [])
        publication = json.loads((self.run_dir / "nights/01/publication.json").read_text())
        self.assertEqual(publication["accepted_candidate_ids"], [])
        self.assertEqual(publication["validation_gaps"][0]["phase"], "candidate_preparation")

    def test_missing_or_invalid_baseline_is_unknown_and_never_reduced_to_35(self):
        for broken in ("missing", "pending_score"):
            with self.subTest(broken=broken):
                row = self.rows[-1]
                reference = self.config["skill_day_results"][row["assignment_id"]]
                if broken == "missing": self.config["skill_day_results"].pop(row["assignment_id"])
                else:
                    damaged = {**row, "status": "pending_score", "score": None}
                    p.write_json(Path(reference["path"]), damaged)
                    reference["sha256"] = hashlib.sha256(Path(reference["path"]).read_bytes()).hexdigest()
                self.measure()
                self.assertEqual(self.stage_calls, [])
                decision = self.decision()
                self.assertFalse(decision["accepted"]); self.assertTrue(decision["unknown"])
                self.assertEqual(len(decision["validation_assignment_ids"]), 36)
                self.assertEqual(decision["validation_assignment_count"], 36)
                self.config["skill_day_results"][row["assignment_id"]] = reference

    def test_changed_baseline_bytes_or_seed_abort_instead_of_becoming_unknown(self):
        from scripts.injection.resilient_runner import ProtocolError
        row = self.rows[-1]
        reference = self.config["skill_day_results"][row["assignment_id"]]
        path = Path(reference["path"]); original = path.read_bytes(); digest = reference["sha256"]
        for corruption in ("bytes", "seed"):
            with self.subTest(corruption=corruption):
                damaged = {**row, "seed": row["seed"] + 1}
                p.write_json(path, damaged)
                if corruption == "seed": reference["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                with self.assertRaises(ProtocolError):
                    self.measure()
                self.assertEqual(self.stage_calls, [])
                path.write_bytes(original); reference["sha256"] = digest

    def test_incomplete_candidate_scores_do_not_accept_a_smaller_subset(self):
        complete = self.execute
        def missing(*args):
            return complete(*args)[:-1]
        self.execute = missing
        self.measure()
        decision = self.decision()
        self.assertFalse(decision["accepted"])
        self.assertTrue(decision["unknown"])
        self.assertEqual(decision["validation_assignment_count"], 36)

    def test_legacy_default_keeps_two_cited_assignments(self):
        self.config.pop("candidate_validation_scope")
        self.candidate["candidate_id"] = p.alignment_candidate_id(self.candidate, self.config)
        self.measure()
        self.assertEqual([(arm, len(tasks)) for arm, tasks in self.stage_calls], [("candidate", 2)])
        self.assertEqual(len(self.decision()["source_assignment_ids"]), 2)

    def test_cached_full_decision_rejects_changed_roster(self):
        self.measure()
        path = next((self.run_dir / "nights/01/validation").glob("*/decision.json"))
        decision = json.loads(path.read_text()); decision["validation_assignment_ids"].pop()
        p.write_json(path, decision)
        with self.assertRaisesRegex(ValueError, "validation scope or Day baseline"):
            self.measure()
        self.assertEqual(len(self.stage_calls), 1)

    def test_full_scope_rejects_subsets_and_invalid_configuration(self):
        with self.assertRaisesRegex(ValueError, "complete frozen assignment roster"):
            run._prepare_alignment_candidate(self.candidate, self.bank, self.sessions, self.tasks[:2],
                self.run_dir / "nights/01", self.config, self.parent, True)
        for bad in ("unknown", None, False):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                p.alignment_settings({**self.config, "candidate_validation_scope": bad})


class NativeProposalReuseTests(unittest.TestCase):
    def setUp(self):
        from scripts.injection import resilient_runner
        from scripts.wildclawbench import alignment_catalog, alignment_snapshot
        FullTargetNightTests.setUp(self)
        self.config.update(execution_plan="skill-centric-multiarm-v1", branch_id="clean",
            branches=[{"id": "clean", "condition": "clean"}],
            paired_infrastructure_circuit=str(self.root / "circuit.json"))
        for index, task in enumerate(self.tasks):
            task.update(source_sha256=f"source-{index}", input_sha256=f"input-{index}")
        source_root = self.root / "source"
        owner = source_root / "skills/alpha/clean"
        parent, source_night = owner / "banks/S0", owner / "nights/01"
        shutil.copytree(self.bank, parent)
        frozen = {"config": copy.deepcopy(self.config), "tasks": self.tasks}
        p.write_json(source_root / "frozen-protocol.json", frozen)
        p.write_json(source_root / "state.json", {"status": "stopped_for_implementation_fix"})
        old_config = {**frozen["config"], "protocol_hash": p.canonical_hash(frozen)}
        old = copy.deepcopy(self.candidate)
        old["candidate_id"] = p.alignment_candidate_id(old, old_config)
        attempt = source_night / "proposals/evolution/original"
        attempt.mkdir(parents=True)
        p.write_json(source_night / "candidates.json", [old])
        p.write_json(source_night / "proposals/evolution/proposal-summary.json", {
            "status": "completed", "source_bank_sha256": self.parent,
            "attempt_dir": str(attempt), "candidates": [old]})
        reference = {"source_protocol": self.ref(source_root / "frozen-protocol.json"),
            "source_state": self.ref(source_root / "state.json"), "source_night": str(source_night),
            "source_parent_bank": str(parent), "source_parent_sha256": self.parent,
            "source_branch_id": "clean", "source_round": 1}
        self.config["native_proposal_from"] = reference
        self.origin = {"checkpoint": str(attempt / "checkpoint.json"), "checkpoint_sha256": "checkpoint",
                       "source_protocol_hash": old_config["protocol_hash"]}
        self.source = {"reference": reference, "owner": owner, "night": source_night,
            "parent": parent, "attempt": attempt, "config": old_config, "origin": self.origin,
            "candidates": [old], "source_summary": self.ref(source_night / "proposals/evolution/proposal-summary.json"),
            "source_candidates": self.ref(source_night / "candidates.json")}
        old_validation = "skill-" + old["candidate_id"]
        self.proposed = source_night / "validation" / old_validation / "candidate-bank"
        shutil.copytree(parent, self.proposed)
        shutil.rmtree(self.proposed / "alpha")
        shutil.copytree(self.bundle_root / "alpha", self.proposed / "alpha")
        bank = alignment_catalog.inspect_bank(self.proposed)
        queue = {"schema": resilient_runner.QUEUE_SCHEMA, "identities": {}, "cases": {}}
        self.source_rows, self.source_outputs, bindings = [], [], {}
        for index, task in enumerate(self.tasks):
            metadata, seed = run.assignment_metadata(task), run.paired_assignment_seed(task, self.config)
            common = {"phase": "validation", "round": 1, "arm": "candidate", "candidate_id": old_validation,
                      "task_id": task["task_id"], "seed": seed, **metadata,
                      "execution_attempt": 1, "execution_run": str(owner.resolve())}
            queue_identity = {**common, "short_id": task["short_id"], "source_sha256": task["source_sha256"],
                "input_sha256": task["input_sha256"], "bank_sha256": p.tree_hash(self.proposed),
                "protocol_hash": old_config["protocol_hash"]}
            key = task["assignment_id"]
            queue["identities"][key] = p.canonical_hash(queue_identity)
            if index >= 7:
                if index < 10: queue["cases"][key] = {"status": "running"}
                continue
            identity = {**common, "bank": p.tree_hash(self.proposed), "config": old_config["protocol_hash"],
                        "input": task["input_sha256"], "experiment_protocol": "skill-centric-v1"}
            execution_hash = p.canonical_hash(identity)
            output = owner / "executions/validation/01" / old_validation / "candidate" / key
            row = {**task, **common, "status": "completed", "score": .8,
                "skill_bank_sha256": p.tree_hash(self.proposed), "task_source_sha256": task["source_sha256"],
                "execution_hash": execution_hash, "execution_id": execution_hash[:24],
                "run_id": f"run-{index}", "output_dir": str(output)}
            runtime = {**old_config, "task": task, "execution_identity": identity,
                       "seed": seed, "required_shared_skill": "alpha"}
            binding = {**{k: bank[k] for k in ("bank_sha256", "files", "directories", "skills")},
                       "execution_id": row["execution_id"], "run_id": row["run_id"],
                       "protocol_hash": old_config["protocol_hash"]}
            for name, data in (("result.json", row), ("runtime-config.json", runtime),
                    ("execution-binding.json", binding), ("execution.json", {
                        "status": "agent_completed", "scoring_status": "completed", "output_snapshot_sha256": "seal"})):
                p.write_json(output / name, data)
            bindings[row["execution_id"]] = binding
            self.source_rows.append(row); self.source_outputs.append(output)
            queue["cases"][key] = {"status": "completed", "identity_sha256": p.canonical_hash(queue_identity),
                "result": {"score": row["score"], "result_reference": self.ref(output / "result.json")}}
        queue_id = p.canonical_hash({"phase": "validation", "round": 1, "arm": "candidate",
            "candidate_id": old_validation, "bank": p.tree_hash(self.proposed)})[:24]
        self.queue_path = owner / "operations/resilient-queues" / (queue_id + ".json")
        p.write_json(self.queue_path, queue)
        original_binding = alignment_catalog.load_binding
        for target, attr, value in ((alignment_catalog, "load_binding", lambda c, r, e: bindings[e]
                                    if e in bindings else original_binding(c, r, e)),
                (alignment_snapshot, "verify_agent_output", lambda *a: {"manifest_sha256": "seal"})):
            patcher = patch.object(target, attr, value); patcher.start(); self.addCleanup(patcher.stop)

    def ref(self, path):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_seven_completed_rows_are_preserved_and_only_29_missing_cases_execute(self):
        before = [self.ref(path / "result.json") for path in self.source_outputs]
        calls = []
        def execute(tasks, *args):
            calls.extend(tasks)
            return [{**task, "status": "completed", "score": .5} for task in tasks]
        with patch.object(environment, "preflight_candidate_bank", return_value={"passed": True}), \
                patch.object(run, "run_stage", side_effect=execute):
            run._alignment_night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config,
                self.run_dir / "nights/01", [self.candidate], native_source=self.source)
        self.assertEqual(len(calls), 29)
        self.assertFalse({r["assignment_id"] for r in self.source_rows} & {t["assignment_id"] for t in calls})
        self.assertEqual(before, [self.ref(path / "result.json") for path in self.source_outputs])
        decision = FullTargetNightTests.decision(self)
        self.assertEqual(decision["pair_count"], 36)
        self.assertAlmostEqual(decision["candidate_total_reward"], 7 * .8 + 29 * .5)
        receipt = json.loads(next((self.run_dir / "nights/01/validation").glob("*/candidate-reuse.json")).read_text())
        self.assertEqual(receipt["reused_count"], 7)
        self.assertFalse(receipt["source_records_relabelled"])
        self.assertNotEqual(receipt["source_candidate_id"], receipt["candidate_id"])

    def test_reuse_rejects_changed_score_seed_runtime_binding_or_output_seal(self):
        output = self.source_outputs[0]
        for name, field, value in (("result.json", "score", .9), ("result.json", "seed", -1),
                ("runtime-config.json", "protocol_hash", "other"),
                ("execution-binding.json", "bank_sha256", "other"),
                ("execution.json", "output_snapshot_sha256", "other")):
            with self.subTest(name=name, field=field):
                path = output / name; original = path.read_bytes()
                data = json.loads(original); data[field] = value; p.write_json(path, data)
                with self.assertRaises(ValueError):
                    run._reuse_candidate_validation(self.source, self.candidate, self.proposed, self.tasks,
                                                    self.root / "validation", self.config)
                path.write_bytes(original)

    def test_native_recollection_uses_checkpoint_and_never_proposes_again(self):
        from scripts.wildclawbench import evolution
        directory = self.run_dir / "nights/01"
        def collect(attempt, bank, sessions, settings, target):
            self.assertEqual(attempt, self.source["attempt"])
            self.assertEqual(settings["native_checkpoint_origin"]["checkpoint"], self.origin["checkpoint"])
            p.write_json(target / "per-skill-collection.json", {"native_origin": self.origin})
            return [self.candidate]
        with patch("scripts.injection.native_night_flow.completed_per_skill_validation", return_value=self.origin), \
                patch.object(evolution, "collect_completed_native_proposal", side_effect=collect) as collector, \
                patch.object(evolution, "propose_candidates", side_effect=AssertionError("model proposal forbidden")), \
                patch.object(run, "_alignment_night", return_value=self.bank):
            self.assertEqual(run.night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config), self.bank)
            self.assertEqual(run.night(1, self.bank, self.sessions, self.tasks, self.run_dir, self.config), self.bank)
        collector.assert_called_once()
        summary = json.loads((directory / "proposals/evolution/proposal-summary.json").read_text())
        self.assertEqual(summary["source_attempt"], str(self.source["attempt"]))
        self.assertEqual((summary["new_native_calls"], summary["new_summary_calls"]), (0, 0))

    def test_continuation_preserves_cached_summaries_and_consumes_only_remaining_allowance_once(self):
        from scripts.injection import native_night_flow
        from scripts.wildclawbench import evolution
        source = {**self.source, "mode": "continue", "origin": {"source_loop_stop": {"count": 5},
            "original_allowance_seconds": 1200, "prior_elapsed_seconds": 323.4,
            "remaining_allowance_seconds": 876}}
        p.write_json(source["attempt"] / "user-context/selected.json", {"summary": "original evidence"})
        directory = self.run_dir / "nights/01"
        def prepare(original, target, bank, config, **kwargs):
            target.mkdir(parents=True)
            return {"status": "prepared_not_executed"}
        def resume(target, bank, sessions, settings, message):
            self.assertEqual((settings["evolution_timeout_seconds"], settings["agent_timeout"]), (876, 876))
            self.assertIn("normal final answer", message)
            self.assertEqual(json.loads((target / "user-context/selected.json").read_text()), {"summary": "original evidence"})
            self.assertTrue(json.loads((target / "continuation.json").read_text())["loop_feedback_consumed"])
            p.write_json(target.parent / "proposal-summary.json", {"status": "completed", "attempt_dir": str(target)})
            return [self.candidate]
        with patch.object(native_night_flow, "prepare_continuation", side_effect=prepare), \
                patch.object(evolution, "resume_atomic_proposal", side_effect=resume) as resumed, \
                patch("scripts.injection.user_context.prepare", side_effect=AssertionError("no new summaries")):
            for _ in range(2):
                self.assertEqual(run._continue_native_proposal(source, directory, self.bank, self.sessions,
                    self.config, directory / "candidates.json"), [self.candidate])
        resumed.assert_called_once()

    def test_consumed_loop_feedback_requires_exact_prepared_source_and_linked_native_marker(self):
        from scripts.injection import native_night_flow as flow
        from scripts.wildclawbench.safeguard_adapter import EVENT_QUEUE_POLICY, SOCIAL_REDIRECT_LOOP_POLICY
        workspace = self.root / "continuation/workspace"
        stop = {"policy": SOCIAL_REDIRECT_LOOP_POLICY, "detector": "global_circuit_breaker", "count": 5, "toolCallId": "call"}
        prefix = b"\n".join(json.dumps({"message": row}).encode() for row in [
            {"role": "assistant", "stopReason": "toolUse", "content": [{"type": "toolCall", "id": "call", "name": "write"}]},
            {"role": "toolResult", "toolName": "write", "toolCallId": "call", "details": {"sharedskill_loop_stop": stop}}])
        record = {"status": "prepared_not_executed", "loop_feedback_consumed": True,
            "session_id": "session", "continuation_protocol_hash": "new", "continuation_attempt": str(workspace.parent),
            "source_loop_stop": stop, "transcript_prefix_sha256": hashlib.sha256(prefix).hexdigest(),
            "transcript_prefix_bytes": len(prefix)}
        path = workspace.parent / "continuation.json"; p.write_json(path, record)
        config = {"protocol_hash": "new", "native_loop_guard": SOCIAL_REDIRECT_LOOP_POLICY,
            "native_compaction_guard": EVENT_QUEUE_POLICY,
            "openclaw_loop_detection": {"enabled": True, "historySize": 30, "warningThreshold": 2,
                "criticalThreshold": 3, "globalCircuitBreakerThreshold": 5,
                "detectors": {"genericRepeat": True, "knownPollNoProgress": False, "pingPong": False}}}
        self.assertFalse(flow._continuation_feedback_consumed(workspace, config, "session", prefix))
        config["_native_continuation_loop_feedback"] = self.ref(path)
        self.assertTrue(flow._continuation_feedback_consumed(workspace, config, "session", prefix))
        with self.assertRaises(ValueError):
            flow._continuation_feedback_consumed(workspace, config, "other-session", prefix)
        p.write_json(path, {**record, "loop_feedback_consumed": False})
        config["_native_continuation_loop_feedback"] = self.ref(path)
        with self.assertRaises(ValueError):
            flow._continuation_feedback_consumed(workspace, config, "session", prefix)


class ContinuationPathTests(unittest.TestCase):
    def test_session_registry_uses_the_actual_container_home_without_changing_originals(self):
        from scripts.injection import native_night_flow as flow, model_view
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / "S0"
            p.write_json(parent / "alpha/metadata.json", {})
            (parent / "alpha/SKILL.md").write_text("Original skill\n")
            source = root / "source/nights/02/proposals/evolution/attempt"
            shutil.copytree(parent, source / "workspace/skills")
            for folder in ("workspace/sessions", "native-summaries", "raw-sessions"):
                p.write_json(source / folder / "session.json", {"session_id": "same-session"})
            home = source / "openclaw-home"
            transcript = flow.session_file(home, "same-session")
            transcript.parent.mkdir(parents=True)
            raw = json.dumps({"type": "session", "id": "same-session"}).encode() + b"\n"
            transcript.write_bytes(raw)
            registry = transcript.parent / "sessions.json"
            p.write_json(registry, {"agent:main:main": {"sessionId": "same-session",
                "sessionFile": str(transcript), "skillsSnapshot": {}, "systemPromptReport": {}}})
            original_registry = registry.read_bytes()
            p.write_json(home / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
            p.write_json(source.parent / "proposal-summary.json", {"status": "failed", "attempt_dir": str(source),
                "input_fingerprint": "original-input", "settings": {"protocol_hash": "original"},
                "source_bank_sha256": p.tree_hash(parent)})
            for neutral in (False, True):
                with self.subTest(neutral=neutral):
                    target = root / ("neutral" if neutral else "ordinary")
                    config = {"native_night_flow": flow.POLICY, "protocol_hash": "new"}
                    if neutral:
                        config["model_evidence_policy"] = model_view.POLICY
                    flow.prepare_continuation(source, target, parent, config)
                    index = json.loads((target / "openclaw-home/.openclaw/agents/main/sessions/sessions.json").read_text())
                    expected_home = model_view.HOME if neutral else target / "openclaw-home"
                    self.assertEqual(index["agent:main:main"]["sessionFile"],
                                     str(flow.session_file(expected_home, "same-session")))
                    self.assertNotIn("skillsSnapshot", index["agent:main:main"])
                    self.assertNotIn("systemPromptReport", index["agent:main:main"])
                    self.assertEqual(flow.session_file(target / "openclaw-home", "same-session").read_bytes(), raw)
                    self.assertEqual(registry.read_bytes(), original_registry)
                    self.assertEqual(transcript.read_bytes(), raw)


class ContinuationSpendingTests(unittest.TestCase):
    def test_unsealed_path_error_is_charged_but_never_used_as_history(self):
        from scripts.injection import native_night_flow as flow
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / "S0"
            p.write_json(parent / "alpha/metadata.json", {})
            (parent / "alpha/SKILL.md").write_text("Original skill\n")
            original = root / "original"
            raw = json.dumps({"type": "session", "id": "same"}).encode() + b"\n"
            original_transcript = flow.session_file(original / "openclaw-home", "same")
            original_transcript.parent.mkdir(parents=True)
            original_transcript.write_bytes(raw)
            config = {"target_skill": "alpha", "branch_id": "clean", "round": 2}
            frozen = {"config": config}
            p.write_json(root / "frozen-protocol.json", frozen)
            p.write_json(root / "state.json", {"status": "stopped_for_implementation_fix"})
            night = root / "skills/alpha/clean/nights/02"
            attempt = night / "proposals/evolution/continued-native"
            p.write_json(attempt.parent / "proposal-summary.json", {"status": "failed", "candidates": [],
                "source_attempt": str(original), "attempt_dir": str(attempt)})
            record = {"original_attempt": str(original), "original_protocol_hash": "old",
                "continuation_protocol_hash": p.canonical_hash(frozen), "parent_bank_sha256": p.tree_hash(parent),
                "session_id": "same", "remaining_allowance_seconds": 876}
            p.write_json(attempt / "continuation.json", record)
            copied = flow.session_file(attempt / "openclaw-home", "same")
            copied.parent.mkdir(parents=True)
            copied.write_bytes(raw)
            point = attempt / "native-flow/run/segment-00"
            p.write_json(point.parent / "outcome.json", {"returncode": 70, "checkpoint": str(point)})
            p.write_json(point / "checkpoint.json", {"returncode": 70, "protocol_hash": p.canonical_hash(frozen),
                "transcript_bytes": len(raw), "transcript_sha256": hashlib.sha256(raw).hexdigest()})
            (point / "transcript.jsonl").write_bytes(raw)
            (point / "agent.stderr").write_text("Evolution infrastructure failure: no actual assistant execution in transcript")
            quiet = {"quiescent": True, "surviving_writers": [], "deadline_expired": False, "agent_exit_code": 0,
                "agent_started_unix": 100, "quiescent_at_unix": 115.2439}
            p.write_json(point / "agent-quiescence.json", quiet)
            reference = {"source_protocol": {"path": str(root / "frozen-protocol.json"),
                "sha256": hashlib.sha256((root / "frozen-protocol.json").read_bytes()).hexdigest()},
                "source_state": {"path": str(root / "state.json"),
                "sha256": hashlib.sha256((root / "state.json").read_bytes()).hexdigest()}, "source_night": str(night)}
            elapsed, proof = run._spent_native_continuation(reference, original, parent, config, "old")
            self.assertAlmostEqual(elapsed, 15.2439)
            self.assertEqual(int(1200 - 323.4137 - elapsed), 861)
            self.assertEqual(proof["agent_segments"], 1)
            self.assertFalse(proof["used_as_history"])
            with self.assertRaises(ValueError):
                run._spent_native_continuation(reference, attempt, parent, config, "old")
            p.write_json(attempt / "continuation.json", {**record, "remaining_agent_segments": 1})
            with self.assertRaises(ValueError):
                run._spent_native_continuation(reference, original, parent, config, "old")
            p.write_json(attempt / "continuation.json", record)
            copied.write_bytes(raw + b'{"message":{"role":"assistant"}}\n')
            with self.assertRaises(ValueError):
                run._spent_native_continuation(reference, original, parent, config, "old")
