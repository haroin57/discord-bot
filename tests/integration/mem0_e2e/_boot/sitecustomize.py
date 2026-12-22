"""Install the Mem0 E2E fakes inside a lane subprocess (ADR-0068).

The lane puts this directory first on ``PYTHONPATH`` of the subprocesses it
starts, so Python imports this module at startup and the command line itself
stays exactly what the bot or systemd would run. It does nothing unless
``MEM0_E2E_FAKES=1``.

Patches are applied right after the target module executes (a meta-path hook),
so the bot's own import order is untouched:

* ``mem0.embeddings.openai``  -> deterministic ``FakeEmbedding``
* ``services.mem0.client``    -> ``get_anthropic_client`` returns the scripted
  fake client, *before* the alpha facade copies the function in ``bind()``
* every socket connect / DNS lookup outside loopback raises ``NetworkBlocked``
"""

from __future__ import annotations

import importlib.abc
import os
import socket
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _install() -> None:
    sys.path.insert(0, os.path.dirname(_HERE))
    import _mem0e2e_fakes as fakes  # noqa: PLC0415

    socket.socket.connect = fakes.guarded_connect(socket.socket.connect)
    socket.getaddrinfo = fakes.guarded_getaddrinfo(socket.getaddrinfo)
    script = fakes.subprocess_script()

    def patch_client(module) -> None:
        fakes.install_fake_llm([module], script)

    hooks = {
        "mem0.embeddings.openai": fakes.install_fake_embedder,
        "services.mem0.client": patch_client,
    }

    class _PostImport(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name not in hooks:
                return None
            for finder in sys.meta_path:
                if finder is self:
                    continue
                spec = finder.find_spec(name, path, target) if hasattr(finder, "find_spec") else None
                if spec is not None and spec.loader is not None:
                    original_exec = spec.loader.exec_module

                    def exec_module(module, _exec=original_exec, _name=name):
                        _exec(module)
                        hooks[_name](module)

                    spec.loader.exec_module = exec_module
                    return spec
            return None

    sys.meta_path.insert(0, _PostImport())


if os.environ.get("MEM0_E2E_FAKES") == "1":
    _install()
