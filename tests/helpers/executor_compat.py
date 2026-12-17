"""Run ComfyUI's real executor the way the ComfyUI under test runs it (helper subprocesses).

ComfyUI 0.48 lets several prompts be in flight: the results moved from the
executor to the returned run, the worker enters ``torch.inference_mode`` and
runs each prompt as its own task, a cancel goes through ``PromptExecutor.interrupt``,
and the progress registry is per prompt. These functions hide that difference
only; every check stays in the helper that calls them.

Expiry: the branches for a build without turns go when the pack's oldest
supported ComfyUI is 0.48 (with ``executor_hook``'s ``single`` form).
"""
import asyncio
import sys


def use_cpu():
    """Make ``--cpu`` count: ComfyUI reads ``sys.argv`` only after ``enable_args_parsing``.

    Call with the ComfyUI root on ``sys.path``, before any other ComfyUI import.
    """
    assert "comfy.cli_args" not in sys.modules, "ComfyUI has already read its arguments"
    sys.argv = [sys.argv[0], "--cpu"]
    import comfy.options
    comfy.options.enable_args_parsing()
    import comfy.model_management
    device = comfy.model_management.get_torch_device()
    assert device.type == "cpu", device


def has_turns(execution):
    """True on ComfyUI 0.48 and newer."""
    return hasattr(execution.PromptExecutor, "acquire_turn")


async def execute(execution, executor, prompt, prompt_id, extra_data=None, outputs=(), prompt_queue=None):
    """Run one prompt; returns the object holding success, status_messages and history_result.

    One prompt at a time: inference mode belongs to the thread, so overlapping
    calls would need it entered once around them, as ComfyUI's worker does.
    """
    if not has_turns(execution):
        # execute_async enters inference mode itself here; adding it would hide a build that does not.
        await executor.execute_async(prompt, prompt_id, extra_data or {}, outputs)
        return executor
    import torch
    if prompt_queue is not None:
        prompt_queue.interrupt_prompt = executor.interrupt
    with torch.inference_mode():
        return await asyncio.create_task(executor.execute_async(prompt, prompt_id, extra_data or {}, outputs))


def start_progress(prompt_id, dynprompt, client_id=None):
    """Make this prompt's progress registry the one ComfyUI reports to."""
    from comfy_execution import progress, utils
    if not hasattr(progress, "activate_progress_state"):
        progress.reset_progress_state(prompt_id, dynprompt)
        return
    utils.current_prompt_id.set(prompt_id)
    progress.reset_progress_state(prompt_id, dynprompt, client_id)
    progress.activate_progress_state(prompt_id)
