"""The gate at ComfyUI's queue for the Sonder App's jobs (Jobs, feature break Plan D).

A job is sent with an ordinary ``/prompt`` request, and an HTTP answer cannot say
whether it got into ComfyUI's queue: the answer can get lost, and a request given up can
still be in ComfyUI's validation. Every prompt enters the queue through one method,
``prompt_queue.put``, which Sonder wraps (``nodes/io_nodes.py``). The wrap asks `admit`
first, so for a job the answer to "did it arrive?" is a record, never a guess
(``sdk_runs``, *Attempts*).

A job's try gets in once, and only as it was sent:

* it was not given up (`sdk_runs.withdraw_attempt`), and its prompt id was not used;
* its Editor still carries its run token and its cutoff stamp and names its project
  (another pack may rewrite a prompt before it is queued);
* one of the outputs ComfyUI accepted runs a Sonder save of that Editor. ComfyUI queues a
  prompt when any output is valid, and skips the others without failing the run.

Anything else is not queued, so no node of it runs; ComfyUI still answers 200, and only
the record says otherwise. Every other prompt passes untouched, after one lookup.
"""

from __future__ import annotations

import logging
import types
from typing import Any

from . import prompt_graph, sdk_runs

logger = logging.getLogger("sonder_editor")

REFUSED_CHANGED = "changed"
REFUSED_NO_SAVE = "no_save"
REFUSED_ERROR = "error"


def admit(item: Any) -> bool:
    """Whether ``prompt_queue.put`` may queue ``item``. Never raises."""
    prompt_id = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else ""
    record = sdk_runs.attempt_of(prompt_id)
    if record is None:
        if not sdk_runs.attempt_settled(prompt_id):
            return True
        logger.info("A Sonder App job's earlier try (%s) arrived late and was not queued", prompt_id)
        return False
    if record["state"] == sdk_runs.ATTEMPT_REGISTERED:
        try:
            reason = _refusal(record, item)
        except Exception:
            logger.exception("Checking a Sonder App job at the queue failed")
            reason = REFUSED_ERROR
        if reason:
            sdk_runs.decide_attempt(prompt_id, sdk_runs.ATTEMPT_REFUSED, reason)
        elif sdk_runs.admit_attempt(prompt_id):
            return True
    record = sdk_runs.attempt_of(prompt_id) or record
    logger.info("A Sonder App job's try (%s) was not queued: %s", prompt_id,
                "it is in the queue already, or was" if record["state"] == sdk_runs.ATTEMPT_ADMITTED
                else f"{record['state']} {record['reason']}".strip())
    return False


def _refusal(record: dict[str, Any], item: Any) -> str:
    prompt = item[2] if len(item) > 2 else None
    outputs = item[4] if len(item) > 4 else None
    editor_key = record["editor_key"]
    editor = prompt.get(editor_key) if isinstance(prompt, dict) else None
    if not isinstance(editor, dict) or editor.get("class_type") != prompt_graph.SONDER_EDITOR_CLASS_TYPE:
        return REFUSED_CHANGED
    meta = editor.get("_meta")
    if (not isinstance(meta, dict) or meta.get("sonder_run") != record["token"]
            or sdk_runs.token_state(record["token"]) is None  # forgotten: its Editor would refuse it
            or sdk_runs.cutoff_stamp(editor) is None
            or prompt_graph.node_inputs(prompt, editor_key).get("project") != record["project"]):
        return REFUSED_CHANGED
    return "" if runs_a_save(prompt, editor_key, outputs) else REFUSED_NO_SAVE


def runs_a_save(prompt: dict, editor_key: str, outputs: Any) -> bool:
    """Whether running these outputs runs a Sonder save of this Editor."""
    if not isinstance(outputs, (list, tuple, set, frozenset)):
        return False
    scope = prompt_graph.upstream_set(prompt, outputs)
    return bool(prompt_graph.nodes_reaching(prompt, editor_key, prompt_graph.SONDER_SAVE_CLASS_TYPES, scope))


def put_failed(item: Any, prompt_queue: Any) -> None:
    """The queue's own ``put`` raised. ComfyUI may have added the item before that, so a
    job's try counts as not queued only when the queue does not hold it and it was never
    started. Never raises: the queue's own error is the one to show."""
    try:
        prompt_id = str(item[1]) if isinstance(item, (tuple, list)) and len(item) > 1 else ""
        if sdk_runs.attempt_of(prompt_id) is None:
            return
        from . import run_outputs
        queued = run_outputs.queued_prompt_ids(prompt_queue)
        if (queued is not None and prompt_id not in queued
                and sdk_runs.release_state_for_prompt(prompt_id) == sdk_runs.RELEASE_UNKNOWN):
            sdk_runs.attempt_not_queued(prompt_id)
            sdk_runs.release_cutoff_prompts([prompt_id])
    except Exception:
        logger.exception("Could not tell whether a Sonder App job was queued")


def in_place(prompt_queue: Any) -> bool:
    """Whether ``prompt_queue.put`` still goes through the gate, directly or through a
    wrapper another pack put around it. Without it no job may be sent."""
    return _reaches_gate(getattr(prompt_queue, "put", None), 6)


def _reaches_gate(function: Any, depth: int) -> bool:
    if depth <= 0 or not callable(function):
        return False
    if getattr(function, "_sonder_job_gate", False):
        return True
    inner = [getattr(function, "__wrapped__", None), getattr(function, "__func__", None),
             getattr(function, "func", None)]
    for cell in getattr(function, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        if isinstance(value, (types.FunctionType, types.MethodType)):
            inner.append(value)
    return any(_reaches_gate(candidate, depth - 1) for candidate in inner if candidate is not None)
