"""ComfyUI's own graph readers against Sonder's run scope (cache-gaps plan, D1).

Run by ``tests/test_run_scope_reader.py``: ``python run_scope_reader.py <comfy> <repo>``.
Loads ComfyUI's built-in extra and API nodes as a server does, with a stand-in
``PromptServer`` that has a route table (Chat Input adds routes when it loads),
then asks ``run_scope`` about every listed reader, ComfyUI's loop nodes and
stand-ins. Prints one ``SONDER_RUN_SCOPE_READER_REPORT=`` line.
"""
import asyncio
import dataclasses
import importlib
import inspect
import json
from pathlib import Path
import sys
import types

comfy, repo = sys.argv[1:]
sys.path.insert(0, comfy)
sys.path.append(str(Path(__file__).parent))  # "python -I" leaves the script's folder out
import executor_compat as compat  # noqa: E402
compat.use_cpu()

from aiohttp import web  # noqa: E402
import server  # noqa: E402


class FakeServer:
    """Enough of a running server for node modules that register routes or send events at load."""

    def __init__(self):
        self.routes = web.RouteTableDef()
        self.client_id = None
        self.last_node_id = None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


server.PromptServer.instance = FakeServer()

import comfyui_version  # noqa: E402
import nodes  # noqa: E402
from comfy_api.latest import io  # noqa: E402

asyncio.run(nodes.init_extra_nodes(init_custom_nodes=False, init_api_nodes=True))

pkg = types.ModuleType("sonder_run_scope_reader_pkg")
pkg.__path__ = [str(Path(repo))]
sys.modules[pkg.__name__] = pkg
run_scope = importlib.import_module(f"{pkg.__name__}.server.run_scope")

mappings = nodes.NODE_CLASS_MAPPINGS
listed = sorted(run_scope.GRAPH_READERS)
report = {"version": comfyui_version.__version__, "listed": listed,
          "registered": {class_id: class_id in mappings for class_id in listed}}


def ask(class_id):
    run_scope.reset_for_tests()
    return {"sees_graph": run_scope._class_sees_runtime_graph(class_id),
            "reads_only": run_scope._reads_graph_only(class_id, mappings[class_id])}


report["readers"] = {class_id: ask(class_id) for class_id in listed if class_id in mappings}
report["files"] = {class_id: inspect.getfile(mappings[class_id]) for class_id in listed if class_id in mappings}
report["helpers_file"] = str(Path(comfy) / "comfy_api_nodes" / "util" / "_helpers.py")
READER_FOLDERS = [Path(comfy, name).resolve() for name in ("comfy_extras", "comfy_api_nodes")]


def under_reader_folders(path):
    resolved = Path(path).resolve()
    return any(resolved.is_relative_to(folder) for folder in READER_FOLDERS)


# Every file a listed reader is built from (its MRO inside ComfyUI's node folders).
report["mro_files"] = sorted({str(Path(inspect.getfile(klass)).resolve())
                              for class_id in listed if class_id in mappings
                              for klass in mappings[class_id].__mro__
                              if klass is not object and under_reader_folders(inspect.getfile(klass))})
# Files in ComfyUI's node folders that mention the dynamic prompt, and the files of
# registered classes there that see the runtime graph and stay refused (the loops).
report["dynprompt_files"] = sorted(str(path.resolve()) for folder in READER_FOLDERS for path in folder.rglob("*.py")
                                   if "dynprompt" in path.read_text(encoding="utf-8", errors="replace").lower())
report["refused_files"] = sorted({str(Path(inspect.getfile(class_def)).resolve())
                                  for class_id, class_def in mappings.items()
                                  if class_id not in run_scope.GRAPH_READERS and isinstance(class_def, type)
                                  and under_reader_folders(inspect.getfile(class_def))
                                  and run_scope._class_sees_runtime_graph(class_id)})
run_scope.reset_for_tests()
report["loops"] = {name: ask(name)["sees_graph"] for name in ("StartLoop", "EndLoop", "LoopResult") if name in mappings}


class OutsideReader(io.ComfyNode):
    """A V3 reader defined outside ComfyUI's folders, registered under a listed id."""

    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="TextGenerate", display_name="Outside reader", category="tests",
                         inputs=[], outputs=[io.String.Output()], hidden=[io.Hidden.dynprompt])

    @classmethod
    def execute(cls):
        return io.NodeOutput("")


def swapped(class_id, class_def):
    real = mappings[class_id]
    mappings[class_id] = class_def
    try:
        return ask(class_id)
    finally:
        mappings[class_id] = real


real_reader = mappings["TextGenerateV2"]


class Subclass(real_reader):
    """A subclass of a real reader, defined here: one class of its MRO is outside ComfyUI's folders."""


report["outside_listed_id"] = swapped("TextGenerate", OutsideReader)
report["outside_subclass"] = swapped("TextGenerateV2", Subclass)


class OutsideMixin:
    """A mixin defined outside ComfyUI's folders."""


# Only the MRO walk catches this one: the class names a ComfyUI module, a base does not.
MixedIn = type("TextGenerateV2", (OutsideMixin, real_reader), {"__module__": real_reader.__module__})


class BaseFolderReader(io.ComfyNode):
    """Only the last check catches this one: a listed id on a class filed under comfy_api."""

    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="TextGenerate", display_name="Base folder reader", category="tests",
                         inputs=[], outputs=[io.String.Output()], hidden=[io.Hidden.dynprompt])

    @classmethod
    def execute(cls):
        return io.NodeOutput("")


BaseFolderReader.__module__ = io.ComfyNode.__module__
report["mixed_in"] = swapped("TextGenerateV2", MixedIn)
report["base_folder"] = swapped("TextGenerate", BaseFolderReader)


def patched(name, value):
    """Ask about the real TextGenerateV2 with one classmethod replaced for the call."""
    had = name in real_reader.__dict__
    saved = real_reader.__dict__.get(name)
    setattr(real_reader, name, value)
    try:
        return ask("TextGenerateV2")
    finally:
        if had:
            setattr(real_reader, name, saved)
        else:
            delattr(real_reader, name)


schema = real_reader.GET_SCHEMA()
report["with_expand"] = patched("GET_SCHEMA", classmethod(lambda cls: dataclasses.replace(schema, enable_expand=True)))
stock_types = real_reader.INPUT_TYPES()


def with_execution_list(cls):
    types_ = dict(stock_types)
    types_["hidden"] = {**(types_.get("hidden") or {}), "execution_list": ("EXECUTION_LIST",)}
    return types_


report["with_execution_list"] = patched("INPUT_TYPES", classmethod(with_execution_list))
report["after"] = ask("TextGenerateV2")  # every patch undone
print("SONDER_RUN_SCOPE_READER_REPORT=" + json.dumps(report))
