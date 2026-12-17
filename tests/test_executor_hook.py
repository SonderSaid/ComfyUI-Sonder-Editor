"""The cache pipeline's executor hook against ComfyUI's real ``execution`` module.

The shape gate must pass on the installed source and fail on each mutation it
exists to catch; install must be idempotent and never stack on a foreign
replacement; the guard must never let a pipeline fault or ComfyUI's interrupt
escape, and must re-arm the interrupt; ``NullCache`` bypasses the pipeline.

ComfyUI's ``nodes`` and ``execution`` collide with this repository's packages,
so the checks run in a subprocess from the ComfyUI root (``SONDER_COMFYUI_ROOT``
or the install whose venv runs this test), and skip without one.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _comfy_root() -> Path | None:
    candidates = []
    if os.environ.get("SONDER_COMFYUI_ROOT"):
        candidates.append(Path(os.environ["SONDER_COMFYUI_ROOT"]))
    candidates.extend(Path(sys.executable).resolve().parents[:3])
    for root in candidates:
        if (root / "execution.py").is_file() and (root / "comfy_api").is_dir():
            return root
    return None


SCRIPT = r'''
import importlib, json, sys, tempfile, textwrap, types
repo, comfy_root = sys.argv[1], sys.argv[2]
sys.path[:0] = [comfy_root, repo + "/tests/helpers"]
import executor_compat
executor_compat.use_cpu()
import execution
import comfy.model_management as mm
from comfy_execution.graph import DynamicPrompt

package = types.ModuleType("sonder_hook_pkg")
package.__path__ = [repo]
sys.modules["sonder_hook_pkg"] = package
hook = importlib.import_module("sonder_hook_pkg.server.executor_hook")
pipeline = importlib.import_module("sonder_hook_pkg.server.cache_pipeline")
out = {}
stock = execution.IsChangedCache

out["gate_installed"] = hook.check_shape(execution)


def fake(**overrides):
    module = types.ModuleType("execution")
    module.__dict__.update(execution.__dict__)
    module.__dict__.update(overrides)
    return module


SCRATCH = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # kept to the end: the gates read these files


def from_source(name, source):
    path = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, dir=SCRATCH.name)
    path.write(textwrap.dedent(source))
    path.close()
    spec = importlib.util.spec_from_file_location(f"mutant_{name}", path.name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reordered = from_source("order", """
    class PromptExecutor:
        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):
            nodes.interrupt_processing(False)
            self.server.client_id = extra_data["client_id"]
            is_changed_cache = IsChangedCache(prompt_id, dynamic_prompt, self.caches.outputs)
            add_progress_handler(WebUIProgressHandler(self.server))
            await cache.set_prompt(dynamic_prompt, prompt.keys(), is_changed_cache)
""")
signature = from_source("signature", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt):
            pass
""")
signature.IsChangedCache.__module__ = "execution"
optional = from_source("optional", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt, outputs_cache, extra=None):
            pass
""")
optional.IsChangedCache.__module__ = "execution"
foreign = from_source("foreign", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt, outputs_cache):
            pass
""")
input_data = from_source("input_data", """
    def get_input_data(inputs, class_def, unique_id, execution_list=None, extra_data={}):
        return input_data_all, missing_keys, v3_data
""")
no_override = type("DynamicPrompt", (), {k: v for k, v in vars(DynamicPrompt).items() if k != "override_node"})
context = from_source("context", """
    class CurrentNodeContext:
        def __init__(self, node_id, list_index=None):
            pass
""")
mutants = {
    "order": fake(PromptExecutor=reordered.PromptExecutor),
    "signature": fake(IsChangedCache=signature.IsChangedCache),
    "optional_param": fake(IsChangedCache=optional.IsChangedCache),
    "foreign": fake(IsChangedCache=foreign.IsChangedCache),
    "get_input_data": fake(get_input_data=input_data.get_input_data),
    "override_node": fake(DynamicPrompt=no_override),
    "context": fake(CurrentNodeContext=context.CurrentNodeContext),
    "null_cache": fake(NullCache=None),
}
out["gate_mutants"] = {name: hook.check_shape(module) for name, module in mutants.items()}

no_get = from_source("no_get", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt, outputs_cache):
            self.is_changed = {}
            self.dynprompt = dynprompt
        async def get(self, node_id, extra=None):
            pass
""")
no_fields = from_source("no_fields", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt, outputs_cache):
            self.memo = {}
            self.dynprompt = dynprompt
        async def get(self, node_id):
            pass
""")
for name, module in (("get", no_get), ("is_changed_fields", no_fields)):
    module.IsChangedCache.__module__ = "execution"
    out["gate_mutants"][name] = hook.check_shape(fake(IsChangedCache=module.IsChangedCache))

# The V3 call gate: passes on the installed source, names each mutation, and only
# a passing gate hands bridge preparation the V3 call.
out["v3_gate_installed"] = hook.check_v3_call(execution)
mapper_source = textwrap.dedent(hook._source(execution._async_map_node_over_list))
no_clone = from_source("no_clone", mapper_source.replace(
    "class_clone = obj.PREPARE_CLASS_CLONE(v3_data)", "class_clone = obj"))
# Stock passes an instance: a change to that branch alone must fail the gate too.
no_instance_clone = from_source("no_instance_clone", mapper_source.replace(
    "class_clone = type_obj.PREPARE_CLASS_CLONE(v3_data)", "class_clone = type_obj"))
v3_mutants = {
    "no_clone": fake(_async_map_node_over_list=no_clone._async_map_node_over_list),
    "no_instance_clone": fake(_async_map_node_over_list=no_instance_clone._async_map_node_over_list),
    "locked": fake(make_locked_method_func=lambda type_obj, func: None),
    "nested": fake(_io=types.SimpleNamespace(build_nested_inputs=None)),
    "output": fake(_NodeOutputInternal=None),
}
out["v3_gate_mutants"] = {name: hook.check_v3_call(module) for name, module in v3_mutants.items()}
out["v3_runtime_fields"] = sorted(hook._v3_runtime(execution))
out["v3_runtime_mutant"] = sorted(hook._v3_runtime(v3_mutants["output"]))

# The identity gate (Phase 3): a bridge finds its run through the same executing
# context the executor sets; another CurrentNodeContext turns identity off.
out["identity_gate_installed"] = hook.check_identity_context(execution)
out["identity_gate_mutant"] = hook.check_identity_context(fake(CurrentNodeContext=context.CurrentNodeContext))
out["identity_runtime"] = sorted(hook._identity_runtime(execution))
out["identity_runtime_mutant"] = sorted(hook._identity_runtime(fake(CurrentNodeContext=context.CurrentNodeContext)))

# The carrier gate (Phase 4a): passes on the installed source, names each mutation.
from comfy_execution import caching
out["carrier_gate_installed"] = hook.check_carrier(execution, stock)
no_loop = from_source("no_loop", """
    class PromptExecutor:
        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):
            is_changed_cache = IsChangedCache(prompt_id, dynamic_prompt, self.caches.outputs)
            await self.caches.outputs.set_prompt(dynamic_prompt, prompt.keys(), is_changed_cache)
""")
cache_set = from_source("cache_set", """
    class CacheSet:
        def __init__(self, cache_type=None, cache_args={}):
            self.all = [self.objects, self.outputs]
""")
real_execute = from_source("real_execute", """
    async def execute(server, dynprompt, caches, current_item, *rest):
        real_node_id = current_item
""")
validate = from_source("validate", """
    async def validate_prompt(prompt_id, prompt, partial_execution_list):
        return (True, None, [], {})
""")
no_memo = from_source("no_memo", """
    class IsChangedCache:
        def __init__(self, prompt_id, dynprompt, outputs_cache):
            self.memo = {}
""")
import collections
no_real = type("DynamicPrompt", (), {k: v for k, v in vars(DynamicPrompt).items() if k != "get_real_node_id"})
carrier_mutants = {
    "order": hook.check_carrier(fake(PromptExecutor=no_loop.PromptExecutor), stock),
    "cache_set": hook.check_carrier(fake(CacheSet=cache_set.CacheSet), stock),
    "entry": hook.check_carrier(fake(CacheEntry=collections.namedtuple("CacheEntry", "outputs ui")), stock),
    "real_node_id": hook.check_carrier(fake(execute=real_execute.execute), stock),
    "dynprompt": hook.check_carrier(fake(DynamicPrompt=no_real), stock),
    "is_changed": hook.check_carrier(execution, no_memo.IsChangedCache),
    "validate": hook.check_carrier(fake(validate_prompt=validate.validate_prompt), stock),
}
real_set_prompt = caching.BasicCache.set_prompt


set_prompt_mutants = from_source("set_prompt_mutants", """
    async def reordered_set_prompt(self, dynprompt, node_ids, is_changed_cache):
        await self.cache_key_set.add_keys(node_ids)
        self.cache_key_set = self.key_class(dynprompt, node_ids, is_changed_cache)

    async def lru_without_super(self, dynprompt, node_ids, is_changed_cache):
        self.generation += 1
""")
caching.BasicCache.set_prompt = set_prompt_mutants.reordered_set_prompt
carrier_mutants["set_prompt"] = hook.check_carrier(execution, stock)
caching.BasicCache.set_prompt = real_set_prompt
real_lru = caching.LRUCache.set_prompt


caching.LRUCache.set_prompt = set_prompt_mutants.lru_without_super
carrier_mutants["lru"] = hook.check_carrier(execution, stock)
caching.LRUCache.set_prompt = real_lru

# The rest of the gate's tokens, one mutant each: patched on the real classes, then restored.
more = from_source("more_mutants", """
    async def set_prompt_extra(self, dynprompt, node_ids, is_changed_cache, extra=None):
        self.cache_key_set = self.key_class(dynprompt, node_ids, is_changed_cache)
        await self.cache_key_set.add_keys(node_ids)

    async def own_set_prompt(self, dynprompt, node_ids, is_changed_cache):
        self.cache_key_set = self.key_class(dynprompt, node_ids, is_changed_cache)
        await self.cache_key_set.add_keys(node_ids)

    async def ram_without_super(self, dynprompt, node_ids, is_changed_cache):
        self.active_evictions = False

    def set_local_renamed(self, key, value):
        pass

    async def add_keys_unchecked(self, node_ids):
        for node_id in node_ids:
            self.keys[node_id] = None

    def get_data_key_other(self, node_id):
        return self.keys[node_id]

    class NoEphemeral:
        def __init__(self, original_prompt):
            self.original_prompt = original_prompt
            self.node_overrides = {}
            self.ephemeral_display = {}

        def has_node(self, node_id):
            return node_id in self.original_prompt

        def get_display_node_id(self, node_id):
            return node_id

        def get_real_node_id(self, node_id):
            return node_id

    async def execute_unique_id(server, dynprompt, caches, current_item, *rest):
        real_node_id = dynprompt.get_real_node_id(unique_id)
        error_details = {"node_id": unique_id}
        error_details = {"node_id": unique_id}

    class Handler:
        def handle_execution_error(self, prompt_id, prompt, current_outputs, executed, error, ex):
            node_id = error["node_id"]
            class_type = "unknown"
""")


def patched(owner, name, value, **gate):
    original = owner.__dict__.get(name, None)
    had = name in owner.__dict__
    setattr(owner, name, value)
    try:
        return hook.check_carrier(gate.get("module", execution), stock)
    finally:
        if had:
            setattr(owner, name, original)
        else:
            delattr(owner, name)


carrier_mutants["set_prompt_signature"] = patched(caching.BasicCache, "set_prompt", more.set_prompt_extra)
carrier_mutants["hierarchical_override"] = patched(caching.HierarchicalCache, "set_prompt", more.own_set_prompt)
carrier_mutants["ram"] = patched(caching.RAMPressureCache, "set_prompt", more.ram_without_super)
carrier_mutants["set_local"] = patched(caching.LRUCache, "set_local", more.set_local_renamed)
carrier_mutants["add_keys"] = patched(caching.CacheKeySetInputSignature, "add_keys", more.add_keys_unchecked)
carrier_mutants["get_data_key"] = patched(caching.CacheKeySet, "get_data_key", more.get_data_key_other)
carrier_mutants["dynprompt_init"] = hook.check_carrier(fake(DynamicPrompt=more.NoEphemeral), stock)
carrier_mutants["error_node_id"] = hook.check_carrier(fake(execute=more.execute_unique_id), stock)
handler_executor = type("PromptExecutor", (execution.PromptExecutor,),
                        {"handle_execution_error": more.Handler.handle_execution_error})
carrier_mutants["handler"] = hook.check_carrier(fake(PromptExecutor=handler_executor), stock)
out["carrier_gate_mutants"] = carrier_mutants

# The deferral gate (Phase 4b): passes on the installed source, names each mutation.
out["deferral_gate_installed"] = hook.check_deferral(execution)
deferral = from_source("deferral_mutants", """
    class PromptExecutor:
        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):
            for cache in self.caches.all:
                cache.clean_unused()
                await cache.set_prompt(dynamic_prompt, prompt.keys(), is_changed_cache)

    def get_local_extra(self, node_id, default=None):
        cache_key = self.cache_key_set.get_data_key(node_id)
        return self.cache[cache_key]

    def get_local_elsewhere(self, node_id):
        cache_key = self.cache_key_set.get_data_key(node_id)
        return self.store.get(cache_key)

    def get_local_unkeyed(self, node_id):
        return self.cache[node_id]

    def hierarchical_get_local(self, node_id):
        return None

    def lru_get_local(self, node_id):
        return None

    def init_without_cache(self, key_class, enable_providers=False):
        self.key_class = key_class
        self.store = {}
""")


def deferral_patched(owner, name, value):
    original = owner.__dict__.get(name, None)
    had = name in owner.__dict__
    setattr(owner, name, value)
    try:
        return hook.check_deferral(execution)
    finally:
        if had:
            setattr(owner, name, original)
        else:
            delattr(owner, name)


out["deferral_gate_mutants"] = {
    "order": hook.check_deferral(fake(PromptExecutor=deferral.PromptExecutor)),
    "signature": deferral_patched(caching.BasicCache, "get_local", deferral.get_local_extra),
    "lookup": deferral_patched(caching.BasicCache, "get_local", deferral.get_local_elsewhere),
    "keyed": deferral_patched(caching.BasicCache, "get_local", deferral.get_local_unkeyed),
    "hierarchical": deferral_patched(caching.HierarchicalCache, "get_local", deferral.hierarchical_get_local),
    "lru": deferral_patched(caching.LRUCache, "get_local", deferral.lru_get_local),
    "ram": deferral_patched(caching.RAMPressureCache, "get_local", deferral.lru_get_local),
    "cache_dict": deferral_patched(caching.BasicCache, "__init__", deferral.init_without_cache),
    "entry": hook.check_deferral(fake(CacheEntry=collections.namedtuple("CacheEntry", "outputs ui"))),
}
# A failed deferral gate keeps the carriers: the carrier runtime still exists, with defer off.
real_get_local = caching.BasicCache.get_local
caching.BasicCache.get_local = deferral.get_local_unkeyed
try:
    runtime_without_deferral = hook._carrier_runtime(execution, stock)
finally:
    caching.BasicCache.get_local = real_get_local
out["deferral_off_keeps_carriers"] = (runtime_without_deferral is not None
                                      and runtime_without_deferral.get("defer") is False)
out["deferral_on"] = bool((hook._carrier_runtime(execution, stock) or {}).get("defer"))

# The early-release gate: passes on the installed source, names each mutation.
out["early_gate_installed"] = hook.check_early_release(execution)
early_mut = from_source("early_mutants", """
    class PromptExecutor:
        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):
            ram_inactive_headroom = int(self.cache_args["ram_inactive"] * (1024 ** 3))
            ram_release_callback = self.caches.outputs.ram_release if self.cache_type == CacheType.RAM_PRESSURE else None
            for cache in self.caches.all:
                await cache.set_prompt(dynamic_prompt, prompt.keys(), is_changed_cache)
                cache.clean_unused()

    def init_without_args(self, server, cache_type=False, cache_args=None, asset_manager=None):
        self.cache_type = cache_type
        self.reset()

    def init_without_type(self, server, cache_type=False, cache_args=None, asset_manager=None):
        self.cache_args = cache_args
        self.reset()

    def ram_release_active_default(self, target, free_active=True, min_entry_size=0):
        for key in list(self.cache):
            if not free_active and self.used_generation[key] == self.generation:
                continue
        return 0

    async def ram_set_prompt_unmarked(self, dynprompt, node_ids, is_changed_cache):
        self.active_evictions = False

    def reset_elsewhere(self):
        self.caches = CacheSet(cache_type=self.cache_type, cache_args={})

    def basic_clean_cache_only(self):
        assert self.initialized
        self._clean_cache()

    def own_clean_unused(self):
        self._clean_cache()
        self._clean_subcaches()

    def lru_clean_everything(self):
        while len(self.cache) > self.max_size:
            self.cache.clear()

    async def lru_set_prompt_unmarked(self, dynprompt, node_ids, is_changed_cache):
        await super().set_prompt(dynprompt, node_ids, is_changed_cache)

    def ram_clean_all(self):
        self._clean_cache()
        self._clean_subcaches()

    def ram_release_short(self, target, free_active=False):
        return 0

    def ram_release_all(self, target, free_active=False, min_entry_size=0):
        for key in list(self.cache):
            del self.cache[key]
        return 0
""")
import enum


def early_patched(owner, name, value):
    had = name in owner.__dict__
    original = owner.__dict__.get(name, None)
    setattr(owner, name, value)
    try:
        return hook.check_early_release(execution)
    finally:
        if had:
            setattr(owner, name, original)
        else:
            delattr(owner, name)


def executor_with(name, value):
    return fake(PromptExecutor=type("PromptExecutor", (execution.PromptExecutor,), {name: value}))


def without_order_token(index):
    """execute_async with every early-release order token except one."""
    kept = [token for at, token in enumerate(hook._EARLY_RELEASE_EXECUTE_ASYNC_ORDER) if at != index]
    body = "\n".join("            " + token for token in kept)
    module = from_source(f"early_order_{index}", (
        "\n    class PromptExecutor:\n"
        "        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):\n"
        + body + "\n"))
    return hook.check_early_release(fake(PromptExecutor=module.PromptExecutor))


out["early_order_mutants"] = [without_order_token(index)
                              for index in range(len(hook._EARLY_RELEASE_EXECUTE_ASYNC_ORDER))]
out["early_order_tokens"] = list(hook._EARLY_RELEASE_EXECUTE_ASYNC_ORDER)
out["early_gate_mutants"] = {
    "order": hook.check_early_release(fake(PromptExecutor=early_mut.PromptExecutor)),
    "init": hook.check_early_release(executor_with("__init__", early_mut.init_without_args)),
    "init_type": hook.check_early_release(executor_with("__init__", early_mut.init_without_type)),
    "ram_free_active": early_patched(caching.RAMPressureCache, "ram_release", early_mut.ram_release_active_default),
    "ram_keys": early_patched(caching.RAMPressureCache, "set_prompt", early_mut.ram_set_prompt_unmarked),
    "reset": hook.check_early_release(executor_with("reset", early_mut.reset_elsewhere)),
    "basic_clean": early_patched(caching.BasicCache, "clean_unused", early_mut.basic_clean_cache_only),
    "hierarchical": early_patched(caching.HierarchicalCache, "clean_unused", early_mut.own_clean_unused),
    "lru_clean": early_patched(caching.LRUCache, "clean_unused", early_mut.lru_clean_everything),
    "lru_keys": early_patched(caching.LRUCache, "set_prompt", early_mut.lru_set_prompt_unmarked),
    "ram_clean": early_patched(caching.RAMPressureCache, "clean_unused", early_mut.ram_clean_all),
    "ram_signature": early_patched(caching.RAMPressureCache, "ram_release", early_mut.ram_release_short),
    "ram_current": early_patched(caching.RAMPressureCache, "ram_release", early_mut.ram_release_all),
    "cache_type": hook.check_early_release(fake(CacheType=enum.Enum("CacheType", "CLASSIC LRU NONE"))),
    "interrupted": hook.check_early_release(fake(comfy=types.SimpleNamespace(model_management=types.SimpleNamespace()))),
}
# A failed early-release gate keeps deferral and carriers; a passing one arms the release.
real_ram_release = caching.RAMPressureCache.ram_release
caching.RAMPressureCache.ram_release = early_mut.ram_release_all
try:
    runtime_without_early = hook._carrier_runtime(execution, stock)
finally:
    caching.RAMPressureCache.ram_release = real_ram_release
out["early_off_keeps_deferral"] = (runtime_without_early is not None and runtime_without_early.get("defer") is True
                                   and runtime_without_early.get("early_release") is None)
early = (hook._carrier_runtime(execution, stock) or {}).get("early_release")
out["early_on"] = early is not None and early["code"] is execution.PromptExecutor.execute_async.__code__

# The release: what it calls on each cache type, and never raising.
GIB = 1024 ** 3


def ram_cache(release_result=123, raise_release=False, raise_clean=False):
    cache = caching.RAMPressureCache(execution.CacheKeySetInputSignature)
    calls = []

    def ram_release(*args, **kwargs):
        calls.append([list(args), sorted(kwargs)])
        if raise_release:
            raise RuntimeError("ram_release")
        return release_result

    def clean_unused():
        calls.append("clean_unused")
        if raise_clean:
            raise RuntimeError("clean_unused")

    cache.ram_release, cache.clean_unused = ram_release, clean_unused
    return cache, calls


ram_executor = types.SimpleNamespace(cache_type=execution.CacheType.RAM_PRESSURE, cache_args={"ram_inactive": 2.5})
classic_executor = types.SimpleNamespace(cache_type=execution.CacheType.CLASSIC, cache_args={"ram_inactive": 2.5})
release = {}
cache, calls = ram_cache()
release["ram"] = [hook._release_obsolete(early, cache, ram_executor), calls]
cache, calls = ram_cache()
release["ram_interrupted"] = [hook._release_obsolete(dict(early, interrupted=lambda: True), cache, ram_executor), calls]
cache, calls = ram_cache()
release["ram_no_executor"] = [hook._release_obsolete(early, cache, None), calls]
cache, calls = ram_cache()
release["ram_wrong_type"] = [hook._release_obsolete(early, cache, classic_executor), calls]
cache, calls = ram_cache(raise_release=True)
release["ram_raises"] = [hook._release_obsolete(early, cache, ram_executor), calls]
cache, calls = ram_cache(raise_clean=True)
release["clean_raises"] = [hook._release_obsolete(early, cache, ram_executor), calls]
classic_cache = execution.HierarchicalCache(execution.CacheKeySetInputSignature)
classic_cache.cache.update(old=1, kept=2)
classic_cache.clean_unused = lambda: classic_cache.cache.pop("old")
release["classic"] = [hook._release_obsolete(early, classic_cache, classic_executor), sorted(classic_cache.cache)]
lru_cache = execution.LRUCache(execution.CacheKeySetInputSignature, 2)
lru_calls = []
lru_cache.clean_unused = lambda: lru_calls.append("clean_unused")
lru_cache.ram_release = lambda *a, **k: lru_calls.append("ram_release")
release["lru"] = [hook._release_obsolete(early, lru_cache, ram_executor), lru_calls]
out["early_release"] = release

# The executor is read only from a frame running the stock execute_async for this outputs cache.
owner = types.SimpleNamespace(caches=types.SimpleNamespace(outputs=classic_cache))
frame = lambda code, owner: types.SimpleNamespace(f_code=code, f_locals={"self": owner})  # noqa: E731
out["awaiting_executor"] = {
    "match": hook._awaiting_executor(early, frame(early["code"], owner), classic_cache) is owner,
    "other_code": hook._awaiting_executor(early, frame(hook.check_shape.__code__, owner), classic_cache),
    "other_cache": hook._awaiting_executor(early, frame(early["code"], owner), lru_cache),
    "no_frame": hook._awaiting_executor(early, None, classic_cache),
    "no_self": hook._awaiting_executor(early, types.SimpleNamespace(f_code=early["code"], f_locals={}), classic_cache),
}

# --- The two executor forms. Each mutant is one change to the INSTALLED source, asserted to have
# changed it, so every build tests the form it has.
out["form"] = hook._executor_form(execution)


def mutated(function, *changes):
    """``function`` recompiled with ``changes`` (old, new, count) made in its installed source.

    The gates only read these functions; they never run.
    """
    inner = function.fget if isinstance(function, property) else function
    source = textwrap.dedent(hook._source(inner))
    for old, new, count in changes:
        assert old in source, (inner.__qualname__, old)
        source = source.replace(old, new, count)
    path = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, dir=SCRATCH.name, encoding="utf-8")
    path.write(source)
    path.close()
    namespace = {}
    exec(compile(source, path.name, "exec"), dict(inner.__globals__), namespace)
    return namespace[inner.__name__]  # a property's source carries its decorator


def executor_mutant(name, *changes):
    """A subclass: the mutant keeps every other method, and with them its form."""
    function = mutated(getattr(execution.PromptExecutor, name), *changes)
    return fake(PromptExecutor=type("PromptExecutor", (execution.PromptExecutor,), {name: function}))


def cache_mutant(gate, owner, name, *changes, value=None):
    original = owner.__dict__[name]
    setattr(owner, name, value if value is not None else mutated(original, *changes))
    try:
        return gate()
    finally:
        setattr(owner, name, original)


def carrier_gate():
    return hook.check_carrier(execution, stock)


def early_gate():
    return hook.check_early_release(execution)


def renamed(token):
    return token.replace("(", "_renamed(", 1) if "(" in token else token.replace("client_id", "renamed_id")


# Every occurrence goes, so a later one cannot stand in for the one that is missing.
out["order_tokens"] = list(dict.fromkeys(hook._EXECUTE_ASYNC_ORDER[out["form"]]))
out["order_mutants"] = [hook.check_shape(executor_mutant("execute_async", (token, renamed(token), -1)))
                        for token in out["order_tokens"]]
form_mutants = {}
Basic, Lru, Ram = caching.BasicCache, caching.LRUCache, caching.RAMPressureCache
if out["form"] == "turns":
    lines = textwrap.dedent(hook._source(execution.PromptExecutor.execute_async)).splitlines()
    registry = next(line for line in lines if "add_progress_handler(" in line)
    turn = next(line for line in lines if "await self.acquire_turn(run)" in line)
    opening = next(line for line in lines if "IsChangedCache(" in line)
    keys = next(line for line in lines if "await cache.set_prompt(" in line)

    def before(line, added):
        indent = line[:len(line) - len(line.lstrip())]
        return hook.check_shape(executor_mutant("execute_async", (line, f"{indent}{added}\n{line}", 1)))

    for token in hook._ACQUIRE_TURN_ORDER:
        form_mutants["acquire_turn: " + token] = hook.check_shape(executor_mutant("acquire_turn", (token, "pass", 1)))
    form_mutants["release_turn keeps no cancel"] = hook.check_shape(executor_mutant("release_turn", (
        "run.interrupted = comfy.model_management.processing_interrupted()", "pass", 1)))
    # Order alone: these still hold every token.
    form_mutants["turn taken before the registry"] = hook.check_shape(executor_mutant(
        "execute_async", (registry + "\n", "", 1),
        (turn + "\n", f"{turn}\n{turn[:len(turn) - len(turn.lstrip())]}{registry.strip()}\n", 1)))
    form_mutants["prompt ended before the settle"] = hook.check_shape(executor_mutant(
        "execute_async", ("cache.end_prompt()", "pass", 1), (keys.strip(), f"cache.end_prompt(); {keys.strip()}", 1)))
    # Something let into the window, at its start and right before the keys.
    for name, line in (("await", "await asyncio.sleep(0)"), ("async with", "async with self.turn_changed: pass"),
                       ("async for", "async for _ in self.runs: pass"),
                       ("flag reset", "nodes.interrupt_processing(False)"),
                       ("prompt id", "current_prompt_id.set(None)")):
        form_mutants[f"window, {name}"] = [before(opening, line), before(keys, line)]
    for name, args in (("missing", types.SimpleNamespace()),
                       ("text", types.SimpleNamespace(max_concurrent_workflows="1")),
                       ("bool", types.SimpleNamespace(max_concurrent_workflows=True))):
        form_mutants["limit " + name] = hook.check_shape(fake(args=args))
    for token in hook._SET_PROMPT_ORDER["turns"]:
        form_mutants["BasicCache.set_prompt: " + token.strip()] = cache_mutant(
            carrier_gate, Basic, "set_prompt", (token.strip(), "pass", 1))
    form_mutants["BasicCache.cache_key_set"] = cache_mutant(
        carrier_gate, Basic, "cache_key_set", ("current_prompt_id.get()", "None", 1))
    for owner, name, old, new in (
            (Basic, "_clean_cache", "self.prompts.values()", "list(self.prompts.values())[-1:]"),
            (Basic, "set_prompt", "for prompt_id in self.ended:", "for prompt_id in ():"),
            (Basic, "set_prompt", "self.prompts.pop(prompt_id, None)", "pass"),
            (Basic, "set_prompt", "self.ended.clear()", "pass"),
            (Basic, "end_prompt", "self.ended.add(current_prompt_id.get())", "pass"),
            (Lru, "clean_unused", "self.min_generation < self.active_generation()", "self.min_generation < self.generation"),
            (Lru, "set_prompt", "self.bound_generation[current_prompt_id.get()] = self.generation", "pass"),
            (Lru, "active_generation", "if prompt_id not in self.ended", ""),
            (Lru, "active_generation", "default=self.generation", "default=0"),
            (Ram, "ram_release", "active_generation = self.active_generation()", "active_generation = self.generation"),
            (Ram, "ram_release", "if not free_active and self.used_generation[key] >= active_generation:",
             "if not free_active:")):
        form_mutants[f"early {owner.__name__}.{name}: {old}"] = cache_mutant(early_gate, owner, name, (old, new, 1))
    form_mutants["early execute_async: cache.end_prompt()"] = hook.check_early_release(
        executor_mutant("execute_async", ("cache.end_prompt()", "pass", 1)))
    # A build that mixes the forms: an executor with turns over 0.47's caches, and the reverse.
    old = from_source("old_caches", """
        async def set_prompt(self, dynprompt, node_ids, is_changed_cache):
            self.cache_key_set = self.key_class(dynprompt, node_ids, is_changed_cache)
            await self.cache_key_set.add_keys(node_ids)
            self.is_changed_cache = is_changed_cache
            self.initialized = True

        def clean_unused(self):
            while len(self.cache) > self.max_size and self.min_generation < self.generation:
                self.min_generation += 1
            self._clean_subcaches()
    """)
    without_turns = fake(PromptExecutor=type("PromptExecutor", (), {
        key: value for key, value in vars(execution.PromptExecutor).items() if key != "acquire_turn"}))
    form_mutants["mixed: turns, old set_prompt"] = cache_mutant(carrier_gate, Basic, "set_prompt", value=old.set_prompt)
    form_mutants["mixed: turns, old clean_unused"] = cache_mutant(early_gate, Lru, "clean_unused", value=old.clean_unused)
    form_mutants["mixed: no turns, new caches"] = [
        hook.check_shape(without_turns), hook.check_carrier(without_turns, stock), hook.check_early_release(without_turns)]
else:
    with_turns = fake(PromptExecutor=type("PromptExecutor", (execution.PromptExecutor,), {"acquire_turn": None}))
    form_mutants["mixed: turns, old caches"] = [
        hook.check_shape(with_turns), hook.check_carrier(with_turns, stock), hook.check_early_release(with_turns)]
out["form_mutants"] = form_mutants

# What the pipeline is told per prompt about overlapping workflows.
out["single_workflow"] = {}
for name, args in (("1", {"max_concurrent_workflows": 1}), ("2", {"max_concurrent_workflows": 2}),
                   ("0", {"max_concurrent_workflows": 0}), ("-1", {"max_concurrent_workflows": -1}), ("missing", {}),
                   ("text", {"max_concurrent_workflows": "1"}), ("none", {"max_concurrent_workflows": None})):
    asked = hook._single_workflow(fake(args=types.SimpleNamespace(**args)))
    out["single_workflow"][name] = asked() if asked is not None else "not asked"
live_args = types.SimpleNamespace(max_concurrent_workflows=1)
live = hook._single_workflow(fake(args=live_args))
if live is not None:
    first_answer = live()
    live_args.max_concurrent_workflows = 2
    out["single_workflow_live"] = [first_answer, live()]

# --- A pending cancel is kept out of IS_CHANGED: the override, over a stand-in with stock's shape.
import asyncio


class Stand:
    def __init__(self, prompt_id, dynprompt, outputs_cache):
        self.dynprompt = dynprompt
        self.is_changed = {}

    async def get(self, node_id):
        if node_id in self.is_changed:
            return self.is_changed[node_id]
        if node_id == "outside":
            BEHAVIOUR()  # past the code that turns a raise into a missing 'is_changed'
        node = self.dynprompt.get_node(node_id)
        try:
            node["is_changed"] = BEHAVIOUR()
        except Exception:
            if node_id == "passes":
                raise
            node["is_changed"] = "failed"
        finally:
            self.is_changed[node_id] = node["is_changed"]
        return self.is_changed[node_id]


def interrupting():
    mm.interrupt_current_processing(True)
    mm.throw_exception_if_processing_interrupted()


def raising(error):
    def behaviour():
        raise error
    return behaviour


def missing_key_while_interrupted():
    try:
        interrupting()
    except BaseException:
        raise KeyError("other")


hook._INSTALLED["execution"] = execution  # no runtime: the constructor prepares nothing
touched = []
real_set, real_read = mm.interrupt_current_processing, mm.processing_interrupted
out["get"] = {}
for name, pending, behaviour, node in (
        ("hidden", True, lambda: mm.processing_interrupted(), "a"),
        ("not pending", False, lambda: mm.processing_interrupted(), "a"),
        ("node error", True, raising(ValueError("x")), "a"),
        ("stock error", True, raising(LookupError("x")), "passes"),
        ("exits", True, raising(KeyboardInterrupt()), "a"),
        ("arrives inside", False, interrupting, "a"),
        ("missing for another reason", False, missing_key_while_interrupted, "passes"),
        ("another missing key", False, missing_key_while_interrupted, "outside"),
        ("remembered", True, raising(AssertionError("evaluated")), "kept")):
    BEHAVIOUR = behaviour
    node_dict = {}
    instance = hook._make_subclass(Stand)("p", types.SimpleNamespace(get_node=lambda node_id: node_dict), None)
    instance.is_changed["kept"] = 7
    mm.interrupt_current_processing(pending)
    touched.clear()
    if name in ("remembered", "not pending"):
        mm.interrupt_current_processing = lambda value=True: touched.append(value) or real_set(value)
    try:
        answer = ["value", asyncio.run(instance.get(node))]
    except BaseException as exc:
        answer = ["raised", type(exc).__name__, [str(arg) for arg in exc.args]]
    finally:
        mm.interrupt_current_processing = real_set
    if answer[0] == "value" and answer[1] != answer[1]:
        answer[1] = "nan"
        assert instance.is_changed[node] != instance.is_changed[node] and node_dict["is_changed"] != node_dict["is_changed"]
    out["get"][name] = answer + [mm.processing_interrupted(), list(touched)]
mm.interrupt_current_processing(False)
hook._INSTALLED.clear()

# Per-prompt preconditions: the outputs cache must be a stock type, unarmed, with the carrier registered.
import nodes as comfy_nodes
carrier_runtime = hook._carrier_runtime(execution, stock)
carrier_module = importlib.import_module("sonder_hook_pkg.nodes.media_carrier")
classic = execution.HierarchicalCache(execution.CacheKeySetInputSignature)
preconditions = {"unregistered": hook._carrier_precondition(carrier_runtime, classic)}
comfy_nodes.NODE_CLASS_MAPPINGS["SonderMediaCarrier"] = carrier_module.SonderMediaCarrier
preconditions["classic"] = hook._carrier_precondition(carrier_runtime, classic)
preconditions["lru"] = hook._carrier_precondition(carrier_runtime, execution.LRUCache(execution.CacheKeySetInputSignature, 4))
preconditions["ram"] = hook._carrier_precondition(carrier_runtime, caching.RAMPressureCache(execution.CacheKeySetInputSignature))
preconditions["id_keys"] = hook._carrier_precondition(carrier_runtime, execution.HierarchicalCache(caching.CacheKeySetID))
subclass = type("Sub", (execution.HierarchicalCache,), {})
preconditions["subclass"] = hook._carrier_precondition(carrier_runtime, subclass(execution.CacheKeySetInputSignature))
armed = execution.HierarchicalCache(execution.CacheKeySetInputSignature)
armed.set_prompt = lambda *args: None
preconditions["armed"] = hook._carrier_precondition(carrier_runtime, armed)
preconditions["no_gate"] = hook._carrier_precondition(None, classic)
comfy_nodes.NODE_CLASS_MAPPINGS["SonderMediaCarrier"] = object
preconditions["foreign_class"] = hook._carrier_precondition(carrier_runtime, classic)
comfy_nodes.NODE_CLASS_MAPPINGS.pop("SonderMediaCarrier", None)
out["carrier_preconditions"] = preconditions

# --- Retention (cache gaps Phase 2): the gate of the installed form, a mutant per token,
# the per-prompt preconditions, and the armed set_prompt against the real caches.
import copy
retention = importlib.import_module("sonder_hook_pkg.server.cache_retention")


def retention_gate():
    return hook.check_retention(execution)


def spaced(token):
    """The token, still valid Python, no longer found: one extra space (or one before its call)."""
    token = token.strip()
    return token.replace(" ", "  ", 1) if " " in token else token.replace("(", " (", 1)


def retention_patched(owner, name, value):
    had = name in owner.__dict__
    original = owner.__dict__.get(name, None)
    setattr(owner, name, value)
    try:
        return retention_gate()
    finally:
        if had:
            setattr(owner, name, original)
        else:
            delattr(owner, name)


out["retention_gate_installed"] = retention_gate()
token_mutants = {}
for owner, name, tokens in ((Basic, "_clean_cache", hook._RETENTION_CLEAN_CACHE[out["form"]]),
                            (Lru, "set_prompt", hook._RETENTION_LRU_SET_PROMPT[out["form"]]),
                            (Lru, "clean_unused", hook._RETENTION_LRU_CLEAN[out["form"]]),
                            (Ram, "ram_release", hook._RETENTION_RAM_RELEASE[out["form"]]),
                            (Basic, "set_prompt", hook._SET_PROMPT_ORDER[out["form"]])):
    for token in tokens:
        token_mutants[f"{owner.__name__}.{name}: {token.strip()}"] = cache_mutant(
            retention_gate, owner, name, (token.strip(), spaced(token), 1))
out["retention_token_mutants"] = token_mutants
retention_more = from_source("retention_mutants", """
    class PromptExecutor:
        async def execute_async(self, prompt, prompt_id, extra_data={}, execute_outputs=[]):
            for cache in self.caches.all:
                cache.clean_unused()
                await cache.set_prompt(dynamic_prompt, prompt.keys(), is_changed_cache)

    def get_used_keys_none(self):
        return ()

    def clean_cache_elsewhere(self):
        pass

    def ram_clean_all(self):
        self._clean_cache()
        self._clean_subcaches()
""")
real_source = hook._source


def source_with_caller(target):
    text = real_source(target)
    return text + "\nkeep = key_set.get_used_keys()\n" if target is caching else text


hook._source = source_with_caller
try:
    callers = retention_gate()
finally:
    hook._source = real_source
retention_mutants = {
    "order": hook.check_retention(fake(PromptExecutor=retention_more.PromptExecutor)),
    "used_keys": cache_mutant(retention_gate, caching.CacheKeySet, "get_used_keys",
                              ("return self.keys.values()", "return list(self.keys)", 1)),
    "used_keys_override": retention_patched(caching.CacheKeySetInputSignature, "get_used_keys",
                                            retention_more.get_used_keys_none),
    "basic_clean": cache_mutant(retention_gate, Basic, "clean_unused", ("self._clean_cache()", "pass", 1)),
    "hierarchical_clean": retention_patched(caching.HierarchicalCache, "_clean_cache",
                                            retention_more.clean_cache_elsewhere),
    "hierarchical_set_prompt": retention_patched(caching.HierarchicalCache, "set_prompt", more.own_set_prompt),
    "set_prompt_signature": retention_patched(Basic, "set_prompt", more.set_prompt_extra),
    "get_data_key": retention_patched(caching.CacheKeySet, "get_data_key", more.get_data_key_other),
    "lru_init": cache_mutant(retention_gate, Lru, "__init__",
                             ("self.used_generation = {}", "self.used_generation = dict()", 1)),
    "lru_mark": cache_mutant(retention_gate, Lru, "_mark_used",
                             ("self.used_generation[cache_key] = self.generation", "self.used_generation[cache_key] = 0", 1)),
    "ram_set_prompt": retention_patched(Ram, "set_prompt", more.ram_without_super),
    "ram_clean": retention_patched(Ram, "clean_unused", retention_more.ram_clean_all),
    "callers": callers,
}
if out["form"] == "turns":
    retention_mutants["cache_key_set"] = cache_mutant(retention_gate, Basic, "cache_key_set",
                                                      ("current_prompt_id.get()", "None", 1))
out["retention_mutants"] = retention_mutants

# A failed retention gate disables only retention.
retention_runtime = hook._retention_runtime(execution)
out["retention_on"] = retention_runtime is not None
original_mark = Lru.__dict__["_mark_used"]
Lru._mark_used = mutated(original_mark, ("self.used_generation[cache_key] = self.generation", "pass", 1))
try:
    out["retention_off"] = [hook._retention_runtime(execution) is None,
                            hook._carrier_runtime(execution, stock) is not None]
finally:
    Lru._mark_used = original_mark

# Per-prompt preconditions, checked by every arm itself.
prompt_r = {"a": {"class_type": "EmptyImage", "inputs": {"width": 8, "height": 8, "batch_size": 1, "color": 0}},
            "b": {"class_type": "ImageInvert", "inputs": {"image": ["a", 0]}},
            "c": {"class_type": "EmptyImage", "inputs": {"width": 16, "height": 8, "batch_size": 1, "color": 0}}}
dyn_r = DynamicPrompt(copy.deepcopy(prompt_r))
key_class = execution.CacheKeySetInputSignature
rp = {"classic": hook._retention_precondition(retention_runtime, classic, dyn_r),
      "lru": hook._retention_precondition(retention_runtime, execution.LRUCache(key_class, 4), dyn_r),
      "ram": hook._retention_precondition(retention_runtime, caching.RAMPressureCache(key_class), dyn_r),
      "id_keys": hook._retention_precondition(retention_runtime, execution.HierarchicalCache(caching.CacheKeySetID), dyn_r),
      "subclass": hook._retention_precondition(retention_runtime, subclass(key_class), dyn_r),
      "armed": hook._retention_precondition(retention_runtime, armed, dyn_r),
      "no_gate": hook._retention_precondition(None, classic, dyn_r)}
own = execution.HierarchicalCache(key_class)
hook._armed_for(own, dyn_r)
rp["own_arm"] = hook._retention_precondition(retention_runtime, own, dyn_r)
rp["another_prompts_arm"] = hook._retention_precondition(retention_runtime, own, DynamicPrompt({}))
for owner, name in ((Lru, "clean_unused"), (Ram, "ram_release"), (caching.HierarchicalCache, "_clean_cache")):
    had, original = name in owner.__dict__, owner.__dict__.get(name)
    setattr(owner, name, lambda self, *args, **kwargs: None)
    try:
        target = {Lru: execution.LRUCache(key_class, 4), Ram: caching.RAMPressureCache(key_class)}.get(
            owner, execution.HierarchicalCache(key_class))
        rp[f"replaced {owner.__name__}.{name}"] = hook._retention_precondition(retention_runtime, target, dyn_r)
    finally:
        if had:
            setattr(owner, name, original)
        else:
            delattr(owner, name)
foreign_wrapped = execution.HierarchicalCache(key_class)
foreign_set_prompt = lambda *args: None  # noqa: E731
foreign_wrapped.set_prompt = foreign_set_prompt
rp["foreign_arm_refused"] = [hook._arm_retention(retention_runtime, foreign_wrapped, dyn_r, "prepared", ""),
                             foreign_wrapped.__dict__["set_prompt"] is foreign_set_prompt]
retention.reset_for_tests()
nothing = execution.HierarchicalCache(key_class)
rp["skipped_with_nothing_remembered"] = [hook._arm_retention(retention_runtime, nothing, dyn_r, "not_certain", ""),
                                         "set_prompt" in nothing.__dict__]
out["retention_preconditions"] = rp

# The armed set_prompt on the real caches: a prepared run is remembered; a later run that keys
# "a" with a NaN (as a partial run keys the Editor) keeps "a" and "b"'s earlier entries alive
# through each cache's own decision, and no node id holds them.
try:
    from comfy_execution.utils import current_prompt_id
except ImportError:
    current_prompt_id = None


class Changed:
    def __init__(self, nan=()):
        self.nan, self.is_changed = set(nan), {}

    async def get(self, node_id):
        return float("nan") if node_id in self.nan else False


def new_cache(kind):
    if kind == "classic":
        return execution.HierarchicalCache(key_class)
    if kind == "lru":
        return execution.LRUCache(key_class, 0)
    return caching.RAMPressureCache(key_class)


def release(cache, kind):
    cache.clean_unused()
    if kind == "ram":
        cache.ram_release(10 ** 18)  # more than any machine has: everything inactive goes


def carrier_plan(dyn, keyed, settle=None):
    plan = pipeline.CarrierPlan(key="", editor_id="a", carrier_ids=["sonder-media:a:0"], carriers={
        "sonder-media:a:0": {"class_type": "SonderMediaCarrier", "inputs": {"token": "t"}}},
        overrides={}, restore={}, payloads={}, deferred={"sonder-media:a:0": 0} if settle else {}, settle=settle)
    if keyed:
        pipeline.apply_carriers(dyn, plan)
    return plan


async def retention_round(kind, arm=True, fault=None):
    retention.reset_for_tests()
    cache = new_cache(kind)
    outcome = {}

    async def in_prompt(prompt_id, body):
        token = current_prompt_id.set(prompt_id) if current_prompt_id is not None else None
        try:
            return await body()
        finally:
            if token is not None:
                current_prompt_id.reset(token)

    dyn1 = DynamicPrompt(copy.deepcopy(prompt_r))

    async def first():
        if arm:
            hook._arm_retention(retention_runtime, cache, dyn1, "prepared", "")
        await cache.set_prompt(dyn1, list(prompt_r), Changed())
        for node_id in prompt_r:
            cache.set_local(node_id, execution.CacheEntry(ui=None, outputs=[[node_id]]))
        outcome["old"] = {node_id: cache.cache_key_set.get_data_key(node_id) for node_id in prompt_r}
        if hasattr(cache, "end_prompt"):
            cache.end_prompt()

    await in_prompt("p1", first)
    outcome["remembered"] = list(retention.size())
    dyn2 = DynamicPrompt(copy.deepcopy(prompt_r))

    async def second():
        path = "prepared" if fault in ("keying", "settle", "settle_fault", "settled") else "not_certain"
        outcome["armed"] = hook._arm_retention(retention_runtime, cache, dyn2, path, "") if arm else "off"
        comfy_nodes.NODE_CLASS_MAPPINGS["SonderMediaCarrier"] = carrier_module.SonderMediaCarrier
        real_select = retention.select
        try:
            if fault == "keying":  # the carrier is not in the graph: it gets no key, keying rolls back
                hook._arm_carriers(carrier_runtime, cache, dyn2, carrier_plan(dyn2, keyed=False))
            elif fault == "settle":  # a render failure or a cancel while settling
                hook._arm_carriers(carrier_runtime, cache, dyn2,
                                   carrier_plan(dyn2, keyed=True, settle=lambda *args: "rollback"))
            elif fault in ("settle_fault", "settled"):  # a pipeline fault while settling, and a clean settle
                outcome_of_settle = "fault" if fault == "settle_fault" else ""
                hook._arm_carriers(carrier_runtime, cache, dyn2,
                                   carrier_plan(dyn2, keyed=True, settle=lambda *args: outcome_of_settle))
            elif fault == "retention":
                def broken(*args):
                    raise RuntimeError("retention bug")
                retention.select = broken
            remembered_before = list(retention.size())
            await cache.set_prompt(dyn2, list(prompt_r), Changed(nan={"a"}))
            outcome["memory_unchanged"] = list(retention.size()) == remembered_before
        finally:
            retention.select = real_select
            comfy_nodes.NODE_CLASS_MAPPINGS.pop("SonderMediaCarrier", None)
        key_set = cache.cache_key_set
        outcome["own_keys_only"] = "get_used_keys" not in key_set.__dict__
        outcome["ids_hold_old_keys"] = sorted(node_id for node_id, key in key_set.keys.items()
                                              if key in (outcome["old"]["a"], outcome["old"]["b"]))
        if kind != "classic":
            outcome["old_marked_current"] = sorted(
                node_id for node_id in "ab" if cache.used_generation.get(outcome["old"][node_id]) == cache.generation)
        release(cache, kind)
        outcome["kept"] = sorted(node_id for node_id, key in outcome["old"].items() if key in cache.cache)

    await in_prompt("p2", second)
    del outcome["old"]
    return outcome


arm_rounds = {}
for kind in ("classic", "lru", "ram"):
    arm_rounds[kind] = asyncio.run(retention_round(kind))
    arm_rounds[kind + " stock"] = asyncio.run(retention_round(kind, arm=False))
    for fault in ("keying", "settle", "retention", "settle_fault", "settled"):
        arm_rounds[f"{kind} {fault}"] = asyncio.run(retention_round(kind, fault=fault))
retention.reset_for_tests()
out["retention_rounds"] = arm_rounds

# Install: idempotent, not stacked.
first = hook.install(execution)
hooked = execution.IsChangedCache
second = hook.install(execution)
out["install"] = {"first": first, "second": second, "same_class": execution.IsChangedCache is hooked,
                  "subclass": issubclass(hooked, stock), "status": hook.status()}

calls = []
real_prepare = pipeline.prepare
dyn = DynamicPrompt({"1": {"class_type": "SaveImage", "inputs": {}}})


def spy(runtime, prompt_id, dynprompt, *media):
    calls.append(prompt_id)
    return {}


pipeline.prepare = spy
hooked("p-null", dyn, execution.NullCache())
hooked("p-real", dyn, execution.HierarchicalCache(execution.CacheKeySetInputSignature))
out["null_cache_bypass"] = list(calls)

# The guard: a pipeline fault and an interrupt outside the Editor never escape.
escaped = []
for kind in ("fault", "interrupt"):
    def broken(runtime, prompt_id, dynprompt, *media, kind=kind):
        if kind == "fault":
            raise ValueError("pipeline bug")
        raise mm.InterruptProcessingException()

    pipeline.prepare = broken
    mm.interrupt_current_processing(False)
    try:
        instance = hooked("p-" + kind, dyn, execution.HierarchicalCache(execution.CacheKeySetInputSignature))
        escaped.append([kind, None, instance.dynprompt is dyn])
    except BaseException as exc:
        escaped.append([kind, type(exc).__name__, False])
    out["rearmed_" + kind] = mm.processing_interrupted()
mm.interrupt_current_processing(False)
out["guard"] = escaped

# A changed constructor call reaches the stock class unchanged, never a
# TypeError from the subclass (which would sit outside the guard).
pipeline.prepare = spy
calls.clear()
try:
    hooked("p-4", dyn, execution.HierarchicalCache(execution.CacheKeySetInputSignature), "extra")
    out["four_args"] = "accepted"
except TypeError as exc:
    out["four_args"] = "stock TypeError" if "positional" in str(exc) else repr(exc)
out["four_args_prepared"] = list(calls)

# Another BaseException still propagates as in stock.
def exiting(runtime, prompt_id, dynprompt, *media):
    raise KeyboardInterrupt()

pipeline.prepare = exiting
try:
    hooked("p-exit", dyn, execution.HierarchicalCache(execution.CacheKeySetInputSignature))
    out["keyboard_interrupt"] = "swallowed"
except KeyboardInterrupt:
    out["keyboard_interrupt"] = "propagated"
pipeline.prepare = real_prepare

# A later restore reads as degraded; a foreign replacement is never stacked on.
execution.IsChangedCache = stock
out["status_after_restore"] = hook.status()["state"]
hook.uninstall_for_tests()
execution.IsChangedCache = foreign.IsChangedCache
out["install_over_foreign"] = hook.install(execution)
execution.IsChangedCache = stock
hook.uninstall_for_tests()
out["restored_stock"] = execution.IsChangedCache is stock
print("HOOK_RESULT " + json.dumps(out))
'''


@pytest.fixture(scope="module")
def result():
    comfy_root = _comfy_root()
    if comfy_root is None:
        pytest.skip("needs a ComfyUI install (SONDER_COMFYUI_ROOT or the test install's venv)")
    completed = subprocess.run(
        # By stdin: Windows caps a command line at 32,767 characters.
        [sys.executable, "-", str(REPO_ROOT), str(comfy_root)], input=SCRIPT,
        cwd=str(comfy_root), capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    line = next((item for item in completed.stdout.splitlines() if item.startswith("HOOK_RESULT ")), None)
    assert line is not None, completed.stderr[-4000:]
    return json.loads(line[len("HOOK_RESULT "):])


def test_the_gate_passes_on_the_installed_comfyui(result):
    assert result["gate_installed"] is None


def test_the_gate_names_each_mutation(result):
    assert result["gate_mutants"] == {
        # The handler now follows IsChangedCache, so no IsChangedCache( follows it.
        "order": "execute_async order: IsChangedCache(",
        "signature": "IsChangedCache.__init__ signature",
        "optional_param": "IsChangedCache.__init__ signature",
        "foreign": "foreign IsChangedCache",
        "get_input_data": "get_input_data signature",
        "override_node": "DynamicPrompt.override_node",
        "context": "CurrentNodeContext signature",
        "null_cache": "NullCache",
        "get": "IsChangedCache.get signature",
        "is_changed_fields": "IsChangedCache.__init__ fields",
    }


def test_the_gate_names_each_missing_execute_async_token_of_the_installed_form(result):
    assert len(result["order_tokens"]) == {"single": 5, "turns": 9}[result["form"]]
    assert result["order_mutants"] == [f"execute_async order: {token}" for token in result["order_tokens"]]


def test_the_gate_for_executors_with_turns_names_each_mutation(result):
    """ComfyUI 0.48 and newer. Expiry of the skip: with the ``single`` form."""
    if result["form"] != "turns":
        pytest.skip("this ComfyUI's executor has no turns: there is nothing to mutate")
    assert result["form_mutants"] == {
        "acquire_turn: self.turn_holder = run": "acquire_turn order: self.turn_holder = run",
        "acquire_turn: nodes.interrupt_processing(run.interrupted)":
            "acquire_turn order: nodes.interrupt_processing(run.interrupted)",
        "acquire_turn: activate_progress_state(run.prompt_id)": "acquire_turn order: activate_progress_state(run.prompt_id)",
        "acquire_turn: self.server.client_id = run.client_id": "acquire_turn order: self.server.client_id = run.client_id",
        "release_turn keeps no cancel": "release_turn keeps no cancel",
        # The per-node acquire_turn stands in for the moved one, so nothing is constructed after it.
        "turn taken before the registry": "execute_async order: IsChangedCache(",
        "prompt ended before the settle": "execute_async order: cache.end_prompt()",
        "window, await": ["execute_async window: await"] * 2,
        "window, async with": ["execute_async window: async"] * 2,
        "window, async for": ["execute_async window: async"] * 2,
        "window, flag reset": ["execute_async window: interrupt_processing("] * 2,
        "window, prompt id": ["execute_async window: current_prompt_id.set("] * 2,
        "limit missing": "args.max_concurrent_workflows",
        "limit text": "args.max_concurrent_workflows",
        "limit bool": "args.max_concurrent_workflows",
        "BasicCache.set_prompt: cache_key_set = self.key_class(dynprompt, node_ids, is_changed_cache)":
            "BasicCache.set_prompt keys",
        "BasicCache.set_prompt: await cache_key_set.add_keys(node_ids)": "BasicCache.set_prompt keys",
        "BasicCache.set_prompt: self.prompts[current_prompt_id.get()] = (dynprompt, cache_key_set, is_changed_cache)":
            "BasicCache.set_prompt keys",
        "BasicCache.cache_key_set": "BasicCache.cache_key_set",
        "early BasicCache._clean_cache: self.prompts.values()": "BasicCache._clean_cache",
        "early BasicCache.set_prompt: for prompt_id in self.ended:": "BasicCache.set_prompt",
        "early BasicCache.set_prompt: self.prompts.pop(prompt_id, None)": "BasicCache.set_prompt",
        "early BasicCache.set_prompt: self.ended.clear()": "BasicCache.set_prompt",
        "early BasicCache.end_prompt: self.ended.add(current_prompt_id.get())": "BasicCache.end_prompt",
        "early LRUCache.clean_unused: self.min_generation < self.active_generation()": "LRUCache.clean_unused",
        "early LRUCache.set_prompt: self.bound_generation[current_prompt_id.get()] = self.generation":
            "LRUCache.set_prompt",
        "early LRUCache.active_generation: if prompt_id not in self.ended": "LRUCache.active_generation",
        "early LRUCache.active_generation: default=self.generation": "LRUCache.active_generation",
        "early RAMPressureCache.ram_release: active_generation = self.active_generation()":
            "RAMPressureCache.ram_release keeps the current generation",
        "early RAMPressureCache.ram_release: if not free_active and self.used_generation[key] >= active_generation:":
            "RAMPressureCache.ram_release keeps the current generation",
        "early execute_async: cache.end_prompt()": "PromptExecutor.execute_async",
        # Half of one build and half of the other is refused, never adapted.
        "mixed: turns, old set_prompt": "BasicCache.set_prompt keys",
        "mixed: turns, old clean_unused": "LRUCache.clean_unused",
        "mixed: no turns, new caches": ["execute_async order: interrupt_processing(False)",
                                        "BasicCache.set_prompt keys", "LRUCache.clean_unused"],
    }


def test_an_executor_with_turns_over_the_old_caches_is_refused(result):
    if result["form"] != "single":
        pytest.skip("this ComfyUI's executor has turns: the old form is not installed")
    assert result["form_mutants"] == {"mixed: turns, old caches": [
        "execute_async order: current_prompt_id.set(prompt_id)", "BasicCache.set_prompt keys",
        "early release gate error: AttributeError"]}


def test_the_workflow_limit_is_read_per_prompt(result):
    if result["form"] == "single":
        assert set(result["single_workflow"].values()) == {"not asked"}
        return
    assert result["single_workflow"] == {"1": True, "2": False, "0": False, "-1": False, "missing": False,
                                         "text": False, "none": False}
    assert result["single_workflow_live"] == [True, False]


def test_a_pending_cancel_is_kept_out_of_is_changed(result):
    """(answer), ComfyUI's flag afterwards, and the writes to it where they were counted."""
    assert result["get"] == {
        "hidden": ["value", False, True, []],
        "not pending": ["value", False, False, []],
        "node error": ["value", "failed", True, []],
        "stock error": ["raised", "KeyError", ["is_changed"], True, []],
        "exits": ["raised", "KeyError", ["is_changed"], True, []],
        # The interrupt raised inside becomes a miss and a pending cancel.
        "arrives inside": ["value", "nan", True, []],
        # Not the cancel: the right key without the interrupt behind it, and the reverse.
        "missing for another reason": ["raised", "KeyError", ["is_changed"], False, []],
        "another missing key": ["raised", "KeyError", ["other"], False, []],
        "remembered": ["value", 7, True, []],
    }


def test_the_identity_gate_passes_installed_and_fails_on_another_context(result):
    assert result["identity_gate_installed"] is None
    assert result["identity_gate_mutant"] == "CurrentNodeContext is not comfy_execution.utils'"
    assert result["identity_runtime"] == ["identity"]
    assert result["identity_runtime_mutant"] == []


def test_the_v3_call_gate_passes_installed_and_names_each_mutation(result):
    assert result["v3_gate_installed"] is None
    assert result["v3_gate_mutants"] == {
        "no_clone": "V3 call order: class_clone = obj.PREPARE_CLASS_CLONE(v3_data)",
        "no_instance_clone": "V3 call order: class_clone = type_obj.PREPARE_CLASS_CLONE(v3_data)",
        "locked": "make_locked_method_func signature",
        "nested": "build_nested_inputs signature",
        "output": "_NodeOutputInternal",
    }
    # Only a passing gate gives bridge preparation the V3 call; telling V3 from V1
    # needs only ComfyUI's V3 base, so a failed gate never makes a V3 class look V1.
    assert result["v3_runtime_fields"] == ["call_v3", "is_v3", "node_output_type", "own_lazy_status"]
    assert result["v3_runtime_mutant"] == ["is_v3"]


def test_the_carrier_gate_passes_installed_and_names_each_mutation(result):
    assert result["carrier_gate_installed"] is None
    assert result["carrier_gate_mutants"] == {
        "order": "carrier execute_async order: for cache in self.caches.all:",
        "cache_set": "CacheSet.all order",
        "entry": "CacheEntry fields",
        "real_node_id": "execute real_node_id",
        "dynprompt": "DynamicPrompt.get_real_node_id",
        "is_changed": "IsChangedCache.is_changed",
        "validate": "validate_prompt validates submitted outputs",
        "set_prompt": "BasicCache.set_prompt keys",
        "lru": "LRUCache.set_prompt",
        "set_prompt_signature": "BasicCache.set_prompt signature",
        "hierarchical_override": "HierarchicalCache.set_prompt overridden",
        "ram": "RAMPressureCache.set_prompt",
        "set_local": "LRUCache.set_local signature",
        "add_keys": "CacheKeySetInputSignature.add_keys",
        "get_data_key": "CacheKeySet.get_data_key",
        "dynprompt_init": "DynamicPrompt.__init__: self.ephemeral_prompt = {}",
        "error_node_id": "execute error node_id",
        "handler": "handle_execution_error lookup",
    }


def test_the_deferral_gate_passes_installed_and_names_each_mutation(result):
    assert result["deferral_gate_installed"] is None
    assert result["deferral_gate_mutants"] == {
        "order": "deferral execute_async order: cache.clean_unused()",
        "signature": "BasicCache.get_local signature",
        "lookup": "BasicCache.get_local: return self.cache[cache_key]",
        "keyed": "BasicCache.get_local: cache_key = self.cache_key_set.get_data_key(node_id)",
        "hierarchical": "HierarchicalCache.get_local",
        "lru": "LRUCache.get_local overridden",
        "ram": "RAMPressureCache.get_local overridden",
        "cache_dict": "BasicCache.cache",
        "entry": "CacheEntry fields",
    }


def test_a_failed_deferral_gate_disables_only_deferral(result):
    assert result["deferral_on"] is True
    assert result["deferral_off_keeps_carriers"] is True


def test_the_early_release_gate_passes_installed_and_names_each_mutation(result):
    assert result["early_gate_installed"] is None
    assert result["early_gate_mutants"] == {
        "order": "early release execute_async order: ram_release_callback(ram_inactive_headroom)",
        "init": "PromptExecutor.__init__: self.cache_args = cache_args",
        "init_type": "PromptExecutor.__init__: self.cache_type = cache_type",
        "ram_free_active": "RAMPressureCache.ram_release free_active default",
        "ram_keys": "RAMPressureCache.set_prompt",
        "reset": "PromptExecutor.reset",
        "basic_clean": "BasicCache.clean_unused",
        "hierarchical": "HierarchicalCache.clean_unused overridden",
        "lru_clean": "LRUCache.clean_unused",
        "lru_keys": "LRUCache.set_prompt",
        "ram_clean": "RAMPressureCache.clean_unused",
        "ram_signature": "RAMPressureCache.ram_release signature",
        "ram_current": "RAMPressureCache.ram_release keeps the current generation",
        "cache_type": "CacheType.RAM_PRESSURE",
        "interrupted": "model_management.processing_interrupted",
    }


def test_the_early_release_gate_names_each_missing_execute_async_token(result):
    tokens = result["early_order_tokens"]
    assert len(tokens) == 5
    assert result["early_order_mutants"] == [f"early release execute_async order: {token}" for token in tokens]


def test_a_failed_early_release_gate_disables_only_the_early_release(result):
    assert result["early_on"] is True
    assert result["early_off_keeps_deferral"] is True


def test_the_early_release_makes_comfyuis_next_calls_and_never_raises(result):
    release = result["early_release"]
    # RAM: clean_unused, then ram_release to the executor's live inactive headroom, free_active left False.
    assert release["ram"] == [{"cleaned": 0, "ram_freed": 123, "ram": "released"},
                              ["clean_unused", [[int(2.5 * 1024 ** 3)], []]]]
    # A pending cancel, an unknown or non-RAM executor: clean_unused only.
    assert release["ram_interrupted"] == [{"cleaned": 0, "ram": "interrupted"}, ["clean_unused"]]
    assert release["ram_no_executor"] == [{"cleaned": 0, "ram": "executor_unknown"}, ["clean_unused"]]
    assert release["ram_wrong_type"] == [{"cleaned": 0, "ram": "executor_unknown"}, ["clean_unused"]]
    # Faults are recorded, never raised; a failed clean still lets the RAM release run.
    assert release["ram_raises"][0] == {"cleaned": 0, "ram": "error", "ram_error": "RuntimeError"}
    assert release["clean_raises"][0] == {"clean_error": "RuntimeError", "ram_freed": 123, "ram": "released"}
    # Classic and LRU: clean_unused only (LRU's own call evicts only generations over capacity).
    assert release["classic"] == [{"cleaned": 1}, ["kept"]]
    assert release["lru"] == [{"cleaned": 0}, ["clean_unused"]]


def test_the_executor_is_read_only_from_the_stock_execute_async_frame_of_this_cache(result):
    assert result["awaiting_executor"] == {"match": True, "other_code": None, "other_cache": None,
                                           "no_frame": None, "no_self": None}


def test_carriers_are_planned_only_on_a_stock_unarmed_cache_with_the_carrier_registered(result):
    assert result["carrier_preconditions"] == {
        "unregistered": "carrier_class_missing", "classic": "", "lru": "", "ram": "", "id_keys": "cache_type",
        "subclass": "cache_type", "armed": "set_prompt_armed", "no_gate": "carrier_gate",
        "foreign_class": "carrier_class_missing",
    }


def test_the_retention_gate_passes_installed_and_names_each_token_of_the_installed_form(result):
    assert result["retention_gate_installed"] is None
    owners = {"BasicCache._clean_cache": "retention BasicCache._clean_cache",
              "LRUCache.set_prompt": "retention LRUCache.set_prompt",
              "LRUCache.clean_unused": "retention LRUCache.clean_unused",
              "RAMPressureCache.ram_release": "retention RAMPressureCache.ram_release",
              "BasicCache.set_prompt": "retention BasicCache.set_prompt keys"}
    mutants = result["retention_token_mutants"]
    assert len(mutants) >= 11  # 11 tokens on the single form, 15 on turns
    for name, reason in mutants.items():
        assert reason == owners[name.split(":")[0]], name


def test_the_retention_gate_names_each_other_mutation(result):
    expected = {
        "order": "retention execute_async order",
        "used_keys": "retention CacheKeySet.get_used_keys",
        "used_keys_override": "retention CacheKeySetInputSignature.get_used_keys overridden",
        "basic_clean": "retention BasicCache.clean_unused",
        "hierarchical_clean": "retention HierarchicalCache._clean_cache overridden",
        "hierarchical_set_prompt": "retention HierarchicalCache.set_prompt overridden",
        "set_prompt_signature": "retention BasicCache.set_prompt signature",
        "get_data_key": "retention CacheKeySet.get_data_key",
        "lru_init": "retention LRUCache.used_generation",
        "lru_mark": "retention LRUCache._mark_used",
        "ram_set_prompt": "retention RAMPressureCache.set_prompt",
        "ram_clean": "retention RAMPressureCache.clean_unused",
        "callers": "retention get_used_keys callers",
    }
    if result["form"] == "turns":
        expected["cache_key_set"] = "retention BasicCache.cache_key_set"
    assert result["retention_mutants"] == expected


def test_a_failed_retention_gate_disables_only_retention(result):
    assert result["retention_on"] is True
    assert result["retention_off"] == [True, True]


def test_retention_arms_only_on_a_stock_cache_nothing_else_wrapped(result):
    assert result["retention_preconditions"] == {
        "classic": "", "lru": "", "ram": "", "id_keys": "cache_type", "subclass": "cache_type",
        "armed": "set_prompt_armed", "no_gate": "retention_gate", "own_arm": "",
        "another_prompts_arm": "set_prompt_armed",
        "replaced LRUCache.clean_unused": "cache_type", "replaced RAMPressureCache.ram_release": "cache_type",
        "replaced HierarchicalCache._clean_cache": "cache_type",
        # A foreign wrapper is never replaced; a skipped run with nothing remembered arms nothing.
        "foreign_arm_refused": ["set_prompt_armed", True],
        "skipped_with_nothing_remembered": ["nothing_remembered", False],
    }


def test_retention_keeps_earlier_entries_by_key_and_every_fault_leaves_stock(result):
    rounds = result["retention_rounds"]
    for kind in ("classic", "lru", "ram"):
        kept = rounds[kind]
        # Remembered from the prepared run; "a" and "b" (keyed with the NaN now) are kept, and
        # no node id holds their keys.
        assert kept["remembered"] == [3, 0] and kept["armed"] == ""
        assert kept["kept"] == ["a", "b", "c"] and kept["ids_hold_old_keys"] == [], (kind, kept)
        if kind == "classic":
            assert kept["own_keys_only"] is False  # the keep set answers the kept keys too
        else:
            assert kept["own_keys_only"] is True and kept["old_marked_current"] == ["a", "b"], (kind, kept)
        # Stock (no arm), and each fault: only "c", which holds its own key, stays; the key set
        # and the generation marks are stock's, and the memory is as before.
        for name in ("stock", "keying", "settle", "retention"):
            row = rounds[f"{kind} {name}"]
            assert row["kept"] == ["c"] and row["own_keys_only"] is True and row["ids_hold_old_keys"] == [], (
                kind, name, row)
            assert row["memory_unchanged"] is True, (kind, name, row)
            if kind != "classic":
                assert row["old_marked_current"] == [], (kind, name, row)
        # A pipeline fault while settling: what was kept stays kept (harmless), but nothing
        # is remembered. A clean settle remembers the carrier too (the control).
        faulted, settled = rounds[f"{kind} settle_fault"], rounds[f"{kind} settled"]
        assert faulted["kept"] == ["a", "b", "c"] and faulted["ids_hold_old_keys"] == [], (kind, faulted)
        assert faulted["memory_unchanged"] is True, (kind, faulted)
        assert settled["kept"] == ["a", "b", "c"] and settled["memory_unchanged"] is False, (kind, settled)


def test_install_is_idempotent_and_subclasses_the_stock_class(result):
    install = result["install"]
    assert install["first"]["state"] == "ok" and install["second"]["state"] == "ok"
    assert install["same_class"] and install["subclass"]
    assert install["status"]["state"] == "ok"


def test_a_changed_constructor_call_is_passed_to_the_stock_class(result):
    # The stock class itself rejects the extra argument; the hook adds no error
    # of its own and does not prepare a call it does not understand.
    assert result["four_args"] == "stock TypeError"
    assert result["four_args_prepared"] == []


def test_null_cache_bypasses_the_pipeline(result):
    assert result["null_cache_bypass"] == ["p-real"]


def test_a_pipeline_fault_or_interrupt_never_escapes_and_the_interrupt_is_rearmed(result):
    assert result["guard"] == [["fault", None, True], ["interrupt", None, True]]
    assert result["rearmed_fault"] is False
    assert result["rearmed_interrupt"] is True
    assert result["keyboard_interrupt"] == "propagated"


def test_a_restored_or_foreign_class_is_reported_and_never_stacked_on(result):
    assert result["status_after_restore"] == "degraded"
    assert result["install_over_foreign"] == {"state": "unsupported", "reason": "foreign IsChangedCache"}
    assert result["restored_stock"] is True
