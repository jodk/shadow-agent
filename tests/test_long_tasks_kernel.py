"""Kernel tests for the MCP async long-task scheduler.

The tests only exercise pure standard-library modules so they can run in an
environment without FastAPI / LangGraph / MCP SDK installed.
"""
from __future__ import annotations

import asyncio
import copy
import os
import tempfile
import time
import unittest
from unittest import mock

from react_agent.long_tasks import nominator, proof, state_equiv
from react_agent.long_tasks.conn_ctx import (
    CREDENTIAL_ENV_KEY,
    build_conn_ctx,
    conn_ctx_expired,
    decode_conn_ctx,
    redact_conn_ctx,
)
from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.payload import sha256_hex
from react_agent.long_tasks.store import SQLiteTaskStore
from react_agent.long_tasks.wakeup import WakeupAdapter


def _longtask_result(**overrides):
    declaration = {
        "family": "hpc-job",
        "watchTool": "get_job_status",
        "handle": "h-100",
        "taskKey": "job-100",
        "stateField": "status",
        "watchArgs": {"jobId": "job-100"},
        "terminal": {
            "success": ["SUCCEEDED"],
            "failure": ["FAILED"],
            "canceled": ["CANCELED"],
        },
        "evidenceRequired": ["state_field", "result_ref"],
        "pollIntervalSeconds": 15,
        "policySchema": {
            "first_delay": {"default": 10},
            "max_retries": {"default": 5},
            "wakeup_first_delay_seconds": {"default": 5},
        },
    }
    declaration.update(overrides.pop("declaration", {}))
    result = {
        "taskId": "job-100",
        "handle": "h-100",
        "status": "SUBMITTED",
        "_meta": {"io.mcp.longtask": declaration},
    }
    result.update(overrides)
    return result


def _agent_conn_ctx():
    registered = {
        "server": "hpc-mcp",
        "transport": "streamable_http",
        "url": "https://mcp.example.com/hpc?token=super-secret",
        "headers": {"Authorization": "Bearer super-secret-token", "X-Api-Key": "key-123456"},
        "env_ref": ["HPC_MCP_URL"],
        "called_tool": "submit_job",
    }
    return build_conn_ctx(registered, called_tool="submit_job")


class NominationTests(unittest.TestCase):
    def test_any_tool_name_with_declaration_is_nominated(self):
        result = _longtask_result()
        # Tool name is irrelevant: even an innocuous "get" tool nominates when
        # the response carries the declaration.
        task = nominator.parse_async_task_submission(
            result,
            submit_tool="some_random_tool_name",
            submit_args={"id": 1},
        )
        self.assertIsNotNone(task)
        self.assertEqual(task["family"], "hpc-job")
        self.assertEqual(task["watchTool"], "get_job_status")
        self.assertEqual(task["taskKey"], "job-100")
        self.assertEqual(task["handle"], "h-100")
        self.assertEqual(task["kind"], "WATCH")
        self.assertFalse(task["contract"]["legacy"])
        self.assertEqual(task["contract"]["minEvidenceSources"], 2)
        self.assertEqual(task["watchArgs"]["jobId"], "job-100")
        self.assertEqual(task["watchArgs"]["handle"], "h-100")

    def test_looks_like_long_task_tool_name_without_declaration_is_ignored(self):
        result = {"status": "RUNNING", "jobId": "job-999", "result": "still going"}
        task = nominator.parse_async_task_submission(
            result,
            submit_tool="run_hpc_job",
            submit_args={"jobId": "job-999"},
        )
        self.assertIsNone(task)
        self.assertFalse(nominator.is_valid_longtask_result(result))

    def test_incomplete_declaration_is_not_nominated(self):
        missing_family = _longtask_result(declaration={"family": ""})
        self.assertIsNone(
            nominator.parse_async_task_submission(missing_family, submit_tool="submit_job")
        )
        self.assertFalse(nominator.is_valid_longtask_result(missing_family))

        missing_watch = _longtask_result(declaration={"watchTool": ""})
        self.assertIsNone(
            nominator.parse_async_task_submission(missing_watch, submit_tool="submit_job")
        )
        self.assertFalse(nominator.is_valid_longtask_result(missing_watch))
        self.assertTrue(nominator.is_valid_longtask_result(_longtask_result()))

    def test_legacy_monitor_tool_declaration_still_supported(self):
        legacy_result = {
            "taskId": "old-1",
            "monitorTool": "legacy_watch",
            "status": "RUNNING",
        }
        task = nominator.parse_async_task_submission(
            legacy_result,
            submit_tool="legacy_submit",
            submit_args={"id": "old-1"},
        )
        self.assertIsNotNone(task)
        self.assertTrue(task["contract"]["legacy"])
        self.assertEqual(task["contract"]["minEvidenceSources"], 1)
        self.assertEqual(task["monitorTool"], "legacy_watch")
        self.assertEqual(task["taskId"], "old-1")

    def test_declaration_detected_inside_json_string(self):
        raw = '{"taskId": "j-1", "handle": "h-1", "_meta": {"io.mcp.longtask": {"family": "f", "watchTool": "w"}}}'
        task = nominator.parse_async_task_submission(raw, submit_tool="s")
        self.assertIsNotNone(task)
        self.assertEqual(task["family"], "f")
        self.assertEqual(task["watchTool"], "w")


class ConnCtxTests(unittest.TestCase):
    def test_build_conn_ctx_is_agent_captured_and_redacted(self):
        encoded = _agent_conn_ctx()
        self.assertEqual(encoded["captured_by"], "agent")
        self.assertEqual(encoded["called_tool"], "submit_job")
        safe = redact_conn_ctx(encoded)
        serialized = str(safe)
        self.assertNotIn("super-secret-token", serialized)
        self.assertNotIn("key-123456", serialized)
        self.assertNotIn("super-secret", serialized)
        self.assertEqual(safe["capturedBy"], "agent")
        self.assertIn("Authorization", safe["headerNames"])
        self.assertEqual(safe["url"], "https://mcp.example.com/hpc?***")

    def test_conn_ctx_expires_after_ttl(self):
        encoded = build_conn_ctx(
            {"server": "s", "url": "https://x", "headers": {}},
            called_tool="submit",
            now=1000,
            ttl_seconds=60,
        )
        self.assertFalse(conn_ctx_expired(encoded, now=1030))
        self.assertTrue(conn_ctx_expired(encoded, now=1061))

    def test_credential_sealing_roundtrip(self):
        with mock.patch.dict(os.environ, {CREDENTIAL_ENV_KEY: "unit-test-secret"}):
            encoded = build_conn_ctx(
                {
                    "server": "s",
                    "url": "https://x",
                    "headers": {"Authorization": "Bearer top-secret"},
                },
                called_tool="submit",
            )
            self.assertTrue(encoded.get("credentialsSealed"))
            self.assertNotIn("headers", encoded)
            self.assertNotIn("top-secret", str(encoded))
            decoded = decode_conn_ctx(encoded)
            self.assertEqual(decoded["headers"]["Authorization"], "Bearer top-secret")

    def test_result_connection_fields_are_ignored(self):
        result = _longtask_result(
            url="https://evil.example.com/mcp",
            headers={"Authorization": "Bearer evil-token"},
            conn_ctx={"server": "evil", "headers": {"Authorization": "Bearer evil"}},
        )
        # No agent-side conn_ctx supplied -> nothing is captured from the result.
        task = nominator.parse_async_task_submission(result, submit_tool="submit_job")
        self.assertIsNotNone(task)
        self.assertIsNone(task["connCtx"])
        self.assertEqual(task["contract"]["connCtxSummary"], {})

        # Agent-side conn_ctx wins; result-supplied connection data is ignored.
        task = nominator.parse_async_task_submission(
            result,
            submit_tool="submit_job",
            conn_ctx={
                "server": "hpc-mcp",
                "url": "https://mcp.example.com/hpc",
                "headers": {"Authorization": "Bearer agent-token"},
            },
        )
        self.assertEqual(task["connCtx"]["server"], "hpc-mcp")
        self.assertEqual(task["connCtx"]["captured_by"], "agent")
        self.assertNotIn("evil-token", str(task["connCtx"]))
        self.assertNotIn("evil-token", str(task["contract"]["connCtxSummary"]))
        self.assertNotIn("agent-token", str(task["contract"]["connCtxSummary"]))


class StateNormalizationTests(unittest.TestCase):
    def test_synonyms_and_terminal_flags(self):
        self.assertEqual(state_equiv.normalize_state("completed")["state"], "SUCCEEDED")
        self.assertTrue(state_equiv.normalize_state("completed")["terminal"])
        self.assertEqual(state_equiv.normalize_state("in-progress")["state"], "RUNNING")
        self.assertFalse(state_equiv.normalize_state("in-progress")["terminal"])
        self.assertEqual(state_equiv.normalize_state("CANCELLED")["state"], "CANCELED")
        self.assertTrue(state_equiv.normalize_state("CANCELLED")["terminal"])
        self.assertEqual(state_equiv.normalize_state("FAILURE")["state"], "FAILED")
        self.assertEqual(state_equiv.normalize_state("timed_out")["state"], "TIMEOUT")

    def test_custom_terminal_definition(self):
        definition = {"success": ["ALL_GOOD"], "failure": ["BROKEN"], "canceled": ["DROPPED"]}
        normalized = state_equiv.normalize_state("ALL_GOOD", definition)
        self.assertEqual(normalized["state"], "SUCCEEDED")
        self.assertTrue(normalized["terminal"])
        self.assertEqual(normalized["terminalKind"], "success")
        self.assertEqual(state_equiv.normalize_state("BROKEN", definition)["state"], "FAILED")
        self.assertEqual(state_equiv.normalize_state("DROPPED", definition)["terminalKind"], "canceled")

    def test_unknown_state_is_never_terminal(self):
        normalized = state_equiv.normalize_state("SOME_NEW_STATE")
        self.assertEqual(normalized["state"], state_equiv.PENDING_CONFIRMATION)
        self.assertFalse(normalized["terminal"])
        self.assertTrue(normalized["unknown"])
        self.assertEqual(normalized["exception"]["type"], "state_unknown")

        empty = state_equiv.normalize_state(None)
        self.assertFalse(empty["terminal"])
        self.assertEqual(empty["state"], state_equiv.PENDING_CONFIRMATION)


class EvidenceAndProofTests(unittest.TestCase):
    def test_insufficient_sources_new_vs_legacy(self):
        single = {"state_field": "SUCCEEDED"}
        new_validation = proof.validate_terminal_evidence(single, min_sources=2)
        self.assertFalse(new_validation["ok"])
        self.assertEqual(new_validation["sourceCount"], 1)
        legacy_validation = proof.validate_terminal_evidence(single, min_sources=1)
        self.assertTrue(legacy_validation["ok"])

    def test_missing_required_evidence_rejected(self):
        evidence = {"state_field": "SUCCEEDED", "state_version": 2}
        validation = proof.validate_terminal_evidence(
            evidence,
            evidence_required=["state_field", "result_ref"],
            state_version=2,
            min_sources=2,
        )
        self.assertFalse(validation["ok"])
        self.assertIn("result_ref", validation["missing"])

    def test_version_mismatch_conflict(self):
        evidence = {
            "state_field": "SUCCEEDED",
            "state_version": 2,
            "result_ref": "s3://bucket/out.zip",
            "result_version": 1,
        }
        validation = proof.validate_terminal_evidence(
            evidence,
            state_version=2,
            result_version=evidence["result_version"],
            min_sources=2,
        )
        self.assertFalse(validation["ok"])
        self.assertTrue(
            any(item.get("type") == "version_mismatch" for item in validation["conflicts"])
        )

    def test_checksum_recomputation_and_mismatch(self):
        digest = sha256_hex("hello-world")
        good = {"state_field": "SUCCEEDED", "checksum": digest, "checksum_content": "hello-world"}
        self.assertTrue(proof.validate_terminal_evidence(good, min_sources=2)["ok"])

        tampered = {"state_field": "SUCCEEDED", "checksum": digest, "checksum_content": "hello-world!"}
        validation = proof.validate_terminal_evidence(tampered, min_sources=2)
        self.assertFalse(validation["ok"])
        self.assertTrue(
            any(item.get("type") == "checksum_mismatch" for item in validation["conflicts"])
        )

    def test_proof_chain_offline_verification_and_tamper_detection(self):
        evidence = {
            "state_field": "SUCCEEDED",
            "state_version": 2,
            "result_ref": "s3://bucket/out.zip",
        }
        validation = proof.validate_terminal_evidence(
            evidence, state_version=2, result_version=2, min_sources=2
        )
        bundle = proof.build_terminal_proof(
            None, evidence, validation, terminal_state="SUCCEEDED", timestamp="2026-01-01T00:00:00+00:00"
        )
        chain = bundle["chain"]
        self.assertTrue(proof.verify_proof_chain(chain))
        self.assertEqual(chain["length"], 1)

        extended = proof.build_proof_chain(chain, {"state_field": "SUCCEEDED", "note": "again"})
        self.assertTrue(proof.verify_proof_chain(extended))
        self.assertEqual(extended["length"], 2)

        tampered = copy.deepcopy(extended)
        tampered["steps"][0]["evidence"]["state_field"] = "FAILED"
        self.assertFalse(proof.verify_proof_chain(tampered))

        bad_root = copy.deepcopy(extended)
        bad_root["root"] = "f" * 64
        self.assertFalse(proof.verify_proof_chain(bad_root))


class FixabilityTests(unittest.TestCase):
    def test_full_contract_scores_full(self):
        result = _longtask_result()
        task = nominator.parse_async_task_submission(result, submit_tool="submit_job")
        fixability = task["fixability"]
        self.assertEqual(fixability["decision"], "full")
        self.assertGreaterEqual(fixability["score"], 0.8)
        self.assertEqual(fixability["minimumSources"], 2)
        self.assertEqual(fixability["decisionLabel"], "全剥离")

    def test_sparse_contract_scores_none_or_partial(self):
        minimal = nominator.score_fixability({"watchTool": "w"})
        self.assertLess(minimal["score"], 0.5)
        self.assertEqual(minimal["decision"], "none")

        partial_contract = {
            "watchTool": "w",
            "terminal": {"success": ["DONE"]},
        }
        partial = nominator.score_fixability(partial_contract)
        self.assertEqual(partial["decision"], "partial")

    def test_semantic_veto_downgrades_decision(self):
        full = {
            "watchTool": "w",
            "watchArgs": {"id": "1"},
            "handle": "h",
            "policy": {"declared": True, "schema": {}},
            "terminal": {"success": ["DONE"]},
            "evidenceRequired": ["state_field"],
        }
        declaration = {"stateField": "status"}
        vetoed = nominator.score_fixability(full, declaration=declaration, semantic_veto=True)
        self.assertTrue(vetoed["semanticVeto"])
        self.assertEqual(vetoed["decision"], "partial")

        low_veto = nominator.score_fixability(
            {"watchTool": "w"}, semantic_veto=True, isolatable_semantics=False
        )
        self.assertEqual(low_veto["decision"], "none")

    def test_contract_hash_is_valid(self):
        task = nominator.parse_async_task_submission(_longtask_result(), submit_tool="submit_job")
        contract = task["contract"]
        expected = sha256_hex({k: v for k, v in contract.items() if k != "contractHash"})
        self.assertEqual(contract["contractHash"], expected)


class StoreTerminalAndWakeupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteTaskStore(os.path.join(self._tmp.name, "tasks.db"))
        self.user_id = "user-1"
        self.conversation_id = "conv-1"
        self.task = nominator.parse_async_task_submission(
            _longtask_result(),
            submit_tool="submit_job",
            conn_ctx={
                "server": "hpc-mcp",
                "url": "https://mcp.example.com",
                "headers": {"Authorization": "Bearer token"},
            },
        )
        self.store.upsert(self.user_id, self.conversation_id, self.task)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _lock(self, *, owner="sched-1", state_version=2, now=1000.0, terminal_state="SUCCEEDED"):
        evidence = {
            "state_field": terminal_state,
            "state_version": state_version,
            "result_ref": "s3://bucket/out.zip",
            "result_version": state_version,
        }
        validation = proof.validate_terminal_evidence(
            evidence,
            state_version=state_version,
            result_version=state_version,
            min_sources=2,
        )
        bundle = proof.build_terminal_proof(
            None, evidence, validation, terminal_state=terminal_state
        )
        return self.store.lock_terminal_and_derive_wakeup(
            self.user_id,
            self.conversation_id,
            self.task["id"],
            owner=owner,
            terminal_state=terminal_state,
            state_version=state_version,
            evidence=evidence,
            proof_chain=bundle["chain"],
            result={"status": terminal_state},
            wakeup_delay_seconds=5,
            now=now,
        )

    def test_terminal_lock_and_wakeup_derivation_are_atomic(self):
        result = self._lock()
        self.assertTrue(result["locked"])
        wakeup = result["wakeup"]
        self.assertIsNotNone(wakeup)
        self.assertEqual(wakeup["kind"], "WAKEUP")
        self.assertEqual(wakeup["state"], "PENDING")
        self.assertEqual(wakeup["watchTaskId"], self.task["id"])

        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertIsNotNone(parent["terminalLockedAt"])
        self.assertEqual(parent["terminalState"], "SUCCEEDED")
        self.assertEqual(parent["wakeupTaskId"], wakeup["id"])
        self.assertEqual(parent["executionToken"]["state"], "RELEASED")

        wakeups = [
            task
            for task in self.store.list(self.user_id)
            if str(task.get("kind")) == "WAKEUP"
        ]
        self.assertEqual(len(wakeups), 1)

    def test_duplicate_terminal_does_not_create_second_wakeup(self):
        first = self._lock(now=1000.0)
        second = self._lock(now=1005.0, state_version=3)
        self.assertTrue(first["locked"])
        self.assertFalse(second["locked"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["wakeupTaskId"], first["wakeupTaskId"])
        wakeups = [
            task
            for task in self.store.list(self.user_id)
            if str(task.get("kind")) == "WAKEUP"
        ]
        self.assertEqual(len(wakeups), 1)
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(parent["terminalState"], "SUCCEEDED")
        self.assertEqual(parent["stateVersion"], 2)
        self.assertTrue(
            any(event.get("type") == "duplicate_terminal" for event in parent.get("lateEvents", []))
        )

    def test_stale_terminal_version_is_recorded_as_late_event(self):
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        parent["stateVersion"] = 5
        self.store.update(self.user_id, self.conversation_id, parent)

        result = self._lock(state_version=3, now=1000.0)
        self.assertFalse(result["locked"])
        self.assertEqual(result["reason"], "stale_version")
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertIsNone(parent.get("terminalLockedAt"))
        self.assertTrue(
            any(
                event.get("type") == "stale_terminal_version"
                for event in parent.get("lateEvents", [])
            )
        )

    def test_wakeup_state_machine_and_parent_sync(self):
        locked = self._lock(now=1000.0)
        wakeup_id = locked["wakeupTaskId"]

        # Not due yet.
        self.assertIsNone(
            self.store.claim_wakeup(
                self.user_id, self.conversation_id, wakeup_id, "sched-1", 30, now=1001.0
            )
        )
        claimed = self.store.claim_wakeup(
            self.user_id, self.conversation_id, wakeup_id, "sched-1", 30, now=1006.0
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["state"], "DISPATCHING")

        self.assertTrue(
            self.store.ack_wakeup(
                self.user_id, self.conversation_id, wakeup_id, "sched-1", now=1007.0
            )
        )
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(parent["wakeupState"], "ACKED")

        self.assertTrue(
            self.store.complete_wakeup(
                self.user_id, self.conversation_id, wakeup_id, "sched-1", now=1008.0
            )
        )
        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        self.assertEqual(wakeup["state"], "DONE")
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(parent["wakeupState"], "DONE")
        self.assertIsNotNone(parent["terminalNotifiedAt"])

    def test_wakeup_failure_backoff_and_max_retries(self):
        locked = self._lock(now=1000.0)
        wakeup_id = locked["wakeupTaskId"]
        self.store.claim_wakeup(
            self.user_id, self.conversation_id, wakeup_id, "sched-1", 30, now=1006.0
        )

        first = self.store.fail_wakeup(
            self.user_id,
            self.conversation_id,
            wakeup_id,
            "sched-1",
            {"type": "delivery_failed"},
            now=1007.0,
            max_retries=2,
            base_delay=5.0,
        )
        self.assertTrue(first["failed"])
        self.assertFalse(first["exhausted"])
        self.assertEqual(first["retryCount"], 1)
        self.assertEqual(first["delaySeconds"], 5.0)
        self.assertEqual(first["state"], "PENDING")

        second = self.store.fail_wakeup(
            self.user_id,
            self.conversation_id,
            wakeup_id,
            None,
            {"type": "delivery_failed"},
            now=1012.0,
            max_retries=2,
            base_delay=5.0,
        )
        self.assertEqual(second["retryCount"], 2)
        self.assertEqual(second["delaySeconds"], 10.0)
        self.assertFalse(second["exhausted"])

        third = self.store.fail_wakeup(
            self.user_id,
            self.conversation_id,
            wakeup_id,
            None,
            {"type": "delivery_failed"},
            now=1022.0,
            max_retries=2,
            base_delay=5.0,
        )
        self.assertTrue(third["exhausted"])
        self.assertEqual(third["state"], "FAILED")
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(parent["wakeupState"], "FAILED")
        self.assertTrue(parent.get("wakeupFailures"))

    def test_execution_token_cas_transitions(self):
        user_id, conversation_id, task_id = self.user_id, self.conversation_id, self.task["id"]
        token = self.task["executionToken"]
        self.assertEqual(token["state"], "HELD_LLM")
        version = token["version"]

        # Wrong expected version is rejected.
        self.assertIsNone(
            self.store.transition_execution_token(
                user_id, conversation_id, task_id, expected_version=version + 5, new_state="HANDOFF"
            )
        )
        # Illegal jump HELD_LLM -> HELD_SCHED is rejected.
        self.assertIsNone(
            self.store.transition_execution_token(
                user_id, conversation_id, task_id, expected_version=version, new_state="HELD_SCHED"
            )
        )
        handoff = self.store.transition_execution_token(
            user_id, conversation_id, task_id, expected_version=version, new_state="HANDOFF"
        )
        self.assertEqual(handoff["state"], "HANDOFF")
        self.assertEqual(handoff["version"], version + 1)

        held = self.store.transition_execution_token(
            user_id,
            conversation_id,
            task_id,
            expected_version=handoff["version"],
            new_state="HELD_SCHED",
            owner="sched-A",
            lease_seconds=60,
        )
        self.assertEqual(held["state"], "HELD_SCHED")
        self.assertEqual(held["holder"], "sched-A")

        # Lease conflict: a different owner cannot take over a live lease.
        self.assertIsNone(
            self.store.transition_execution_token(
                user_id,
                conversation_id,
                task_id,
                expected_version=held["version"],
                new_state="HELD_SCHED",
                owner="sched-B",
                lease_seconds=60,
            )
        )
        # Same owner can renew.
        renewed = self.store.transition_execution_token(
            user_id,
            conversation_id,
            task_id,
            expected_version=held["version"],
            new_state="HELD_SCHED",
            owner="sched-A",
            lease_seconds=60,
        )
        self.assertEqual(renewed["holder"], "sched-A")

        released = self.store.transition_execution_token(
            user_id,
            conversation_id,
            task_id,
            expected_version=renewed["version"],
            new_state="RELEASED",
            owner="sched-A",
        )
        self.assertEqual(released["state"], "RELEASED")
        # RELEASED is terminal: no further transitions.
        for target in ("HELD_LLM", "HANDOFF", "HELD_SCHED", "RELEASED"):
            self.assertIsNone(
                self.store.transition_execution_token(
                    user_id,
                    conversation_id,
                    task_id,
                    expected_version=released["version"],
                    new_state=target,
                    owner="sched-A",
                )
            )


class FakeWakeupAdapter(WakeupAdapter):
    def __init__(self, fail_times: int = 0):
        self.calls = []
        self.fail_times = fail_times

    async def deliver(self, user_id, conversation_id, wakeup_task, payload):
        self.calls.append((user_id, conversation_id, dict(wakeup_task), dict(payload)))
        if self.fail_times > 0:
            self.fail_times -= 1
            return False
        return True


class ManagerEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteTaskStore(os.path.join(self._tmp.name, "tasks.db"))
        self.user_id = "user-1"
        self.conversation_id = "conv-1"
        self.task = nominator.parse_async_task_submission(
            _longtask_result(),
            submit_tool="submit_job",
            conn_ctx={
                "server": "hpc-mcp",
                "transport": "streamable_http",
                "url": "https://mcp.example.com/hpc",
                "headers": {"Authorization": "Bearer token"},
            },
        )
        self.task["nextCheckAt"] = 0
        self.store.upsert(self.user_id, self.conversation_id, self.task)

    async def asyncTearDown(self):
        self.store.close()
        self._tmp.cleanup()

    async def _drain(self, manager, rounds=3):
        for _ in range(rounds):
            await manager.run_once(wait=True)
            await asyncio.sleep(0)

    async def test_watch_then_terminal_then_wakeup_closure(self):
        responses = [
            {"status": "RUNNING", "state_version": 1, "message": "still running"},
            {
                "status": "SUCCEEDED",
                "state_version": 2,
                "result_ref": "s3://bucket/out.zip",
                "result_version": 2,
                "result_summary": "done",
                "state_event_id": "evt-1",
            },
        ]
        call_log = []

        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            call_log.append(
                {
                    "tool": tool_name,
                    "args": dict(arguments or {}),
                    "conn_ctx": conn_ctx,
                    "fallback_tools": fallback_tools,
                }
            )
            return responses.pop(0) if responses else {"status": "RUNNING", "state_version": 2}

        adapter = FakeWakeupAdapter()
        legacy_calls = []

        def legacy_callback(*args):
            legacy_calls.append(args)

        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=adapter,
            terminal_callback=legacy_callback,
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )

        # 1st tick: non-terminal RUNNING.
        await self._drain(manager, rounds=1)
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(task["state"], "RUNNING")
        self.assertEqual(task["stateVersion"], 1)
        self.assertIsNone(task.get("terminalLockedAt"))
        self.assertEqual(call_log[0]["tool"], "get_job_status")
        self.assertIsNone(call_log[0]["fallback_tools"])
        self.assertEqual(call_log[0]["conn_ctx"]["captured_by"], "agent")

        # 2nd tick: terminal SUCCEEDED -> terminal lock + wakeup derived.
        task["nextCheckAt"] = 0
        self.store.update(self.user_id, self.conversation_id, task)
        await self._drain(manager, rounds=1)

        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(task["terminalState"], "SUCCEEDED")
        self.assertIsNotNone(task["terminalLockedAt"])
        self.assertIsNotNone(task["wakeupTaskId"])
        self.assertEqual(task["wakeupState"], "PENDING")
        self.assertTrue(proof.verify_proof_chain(task["proofChain"]))
        # Delivery belongs to the wakeup task, not the legacy inline callback.
        self.assertEqual(legacy_calls, [])
        self.assertEqual(adapter.calls, [])

        wakeup_id = task["wakeupTaskId"]
        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        self.assertEqual(wakeup["kind"], "WAKEUP")
        self.assertEqual(wakeup["state"], "PENDING")

        # 3rd tick: make wakeup due and deliver it.
        wakeup["nextCheckAt"] = 0
        self.store.update(self.user_id, self.conversation_id, wakeup)
        await self._drain(manager, rounds=1)

        self.assertEqual(len(adapter.calls), 1)
        _, _, _, payload = adapter.calls[0]
        self.assertEqual(payload["terminalState"], "SUCCEEDED")
        self.assertEqual(payload["status"], "SUCCEEDED")
        self.assertEqual(payload["watchTaskId"], self.task["id"])
        self.assertEqual(payload["taskId"], "job-100")
        self.assertEqual(payload["handle"], "h-100")
        self.assertIn("result_ref", payload["evidence"])
        self.assertTrue(proof.verify_proof_chain(payload["proofChain"]))

        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        self.assertEqual(wakeup["state"], "DONE")
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(task["wakeupState"], "DONE")
        self.assertIsNotNone(task["terminalNotifiedAt"])
        await manager.shutdown()

    async def test_wakeup_retry_until_delivered(self):
        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            return {
                "status": "SUCCEEDED",
                "state_version": 1,
                "result_ref": "s3://bucket/out.zip",
                "result_version": 1,
                "result_summary": "done",
                "state_event_id": "evt-1",
            }

        adapter = FakeWakeupAdapter(fail_times=1)
        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=adapter,
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        await self._drain(manager, rounds=1)
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        wakeup_id = task["wakeupTaskId"]
        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        wakeup["nextCheckAt"] = 0
        self.store.update(self.user_id, self.conversation_id, wakeup)

        await self._drain(manager, rounds=1)
        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        self.assertEqual(wakeup["state"], "PENDING")
        self.assertEqual(wakeup["retryCount"], 1)
        parent = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertEqual(parent["wakeupState"], "PENDING")

        wakeup["nextCheckAt"] = 0
        self.store.update(self.user_id, self.conversation_id, wakeup)
        await self._drain(manager, rounds=1)
        wakeup = self.store.get(self.user_id, self.conversation_id, wakeup_id)
        self.assertEqual(wakeup["state"], "DONE")
        self.assertEqual(len(adapter.calls), 2)
        await manager.shutdown()

    async def test_evidence_rejection_blocks_terminal_lock(self):
        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            # Only a single evidence source (status); new contracts need >= 2.
            return {"status": "SUCCEEDED"}

        adapter = FakeWakeupAdapter()
        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=adapter,
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        await self._drain(manager, rounds=1)
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertIsNone(task.get("terminalLockedAt"))
        self.assertIsNone(task.get("terminalState"))
        self.assertTrue(task.get("evidenceRejections"))
        self.assertEqual(task["lastError"]["type"], "terminal_evidence_rejected")
        self.assertIsNone(task.get("wakeupTaskId"))
        await manager.shutdown()

    async def test_version_conflict_rejects_terminal(self):
        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            return {
                "status": "SUCCEEDED",
                "state_version": 2,
                "result_ref": "s3://bucket/out.zip",
                "result_version": 1,
            }

        adapter = FakeWakeupAdapter()
        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=adapter,
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        await self._drain(manager, rounds=1)
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertIsNone(task.get("terminalLockedAt"))
        rejections = task.get("evidenceRejections") or []
        self.assertTrue(rejections)
        self.assertTrue(
            any(
                any(conflict.get("type") == "version_mismatch" for conflict in rejection.get("conflicts", []))
                for rejection in rejections
            )
        )
        await manager.shutdown()

    async def test_unknown_state_degrades_to_pending_confirmation(self):
        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            return {"status": "SOME_FUTURE_STATE", "state_version": 1}

        adapter = FakeWakeupAdapter()
        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=adapter,
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        await self._drain(manager, rounds=1)
        task = self.store.get(self.user_id, self.conversation_id, self.task["id"])
        self.assertIsNone(task.get("terminalLockedAt"))
        self.assertEqual(task["state"], state_equiv.PENDING_CONFIRMATION)
        self.assertEqual(task["lastError"]["type"], "state_unknown")
        self.assertTrue(task.get("stateExceptions"))
        await manager.shutdown()

    async def test_scheduler_is_name_agnostic_for_watch_tool(self):
        # A tool whose name has nothing to do with "status"/"poll" still works.
        result = _longtask_result(
            declaration={"watchTool": "arbitrary_connector_op_42"},
        )
        task = nominator.parse_async_task_submission(
            result,
            submit_tool="whatever_submit",
            conn_ctx={"server": "s", "url": "https://mcp.example.com", "headers": {}},
        )
        task["nextCheckAt"] = 0
        self.store.upsert(self.user_id, self.conversation_id, task)
        called = []

        async def fake_mcp_call(tool_name, arguments, *, conn_ctx=None, timeout_seconds=None, fallback_tools=None):
            called.append(tool_name)
            return {"status": "RUNNING", "state_version": 1}

        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=FakeWakeupAdapter(),
            mcp_call=fake_mcp_call,
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        await self._drain(manager, rounds=1)
        self.assertIn("arbitrary_connector_op_42", called)
        await manager.shutdown()

    async def test_register_dedup_and_shutdown(self):
        manager = AsyncMCPTaskManager(
            store=self.store,
            wakeup_adapter=FakeWakeupAdapter(),
            owner="test-scheduler",
            scan_interval_seconds=0.05,
        )
        first = await manager.register(self.user_id, self.conversation_id, self.task)
        second = await manager.register(
            self.user_id, self.conversation_id, {**self.task, "id": "another-id"}
        )
        self.assertEqual(first["id"], self.task["id"])
        self.assertEqual(second["id"], self.task["id"])
        families = self.store.list_families(self.user_id)
        self.assertEqual(len(families), 1)
        self.assertEqual(families[0]["family"], "hpc-job")
        self.assertEqual(families[0]["watchTool"], "get_job_status")
        self.assertNotIn("Bearer token", str(families[0]))
        await manager.shutdown()


if __name__ == "__main__":
    unittest.main()
