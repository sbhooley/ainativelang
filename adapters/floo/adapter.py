from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

from runtime.adapters.base import AdapterError, RuntimeAdapter


class FlooAdapter(RuntimeAdapter):
    """
    Floo sandbox adapter.

    Floo runs isolated code-execution sandboxes: a sandbox's files live in a
    workspace (no machine needed to read or edit them) and a micro-VM attaches
    while a command runs. This adapter wraps the published ``floo-sandbox``
    Python SDK (``pip install floo-sandbox``), whose ``App`` / ``Sandbox`` /
    ``Image`` surface mirrors Modal's.

    Configuration mirrors the other provider adapters: pass ``api_key`` or set
    ``FLOO_KEY`` (the SDK's own ``FLOO_API_KEY`` is also honored, and
    ``FLOO_ORG_ID`` for a personal key). Mutating verbs, including command
    execution, require ``allow_write=True``.
    """

    _READ_VERBS = {
        "sandbox_list",
        "sandbox_read_file",
        "sandbox_list_files",
    }
    _WRITE_VERBS = {
        "app_lookup",
        "sandbox_create",
        "sandbox_exec",
        "sandbox_run",
        "sandbox_write_file",
        "sandbox_terminate",
    }
    _ALL_VERBS = _READ_VERBS | _WRITE_VERBS

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        app_name: Optional[str] = None,
        timeout_s: int = 300,
        allow_write: bool = False,
        allow_apps: Optional[Iterable[str]] = None,
        sdk: Any = None,
    ):
        self.api_key = (
            api_key
            or os.environ.get("FLOO_KEY")
            or os.environ.get("FLOO_API_KEY")
            or ""
        ).strip() or None
        self.app_name = (
            app_name or os.environ.get("AINL_FLOO_APP") or "ainl"
        ).strip()
        self.timeout_s = int(timeout_s)
        self.allow_write = bool(allow_write)
        self.allow_apps = {
            str(a).strip() for a in (allow_apps or []) if str(a).strip()
        }
        # Injectable for tests; otherwise the floo_sandbox module is imported
        # lazily on first use so hosts without the SDK can still load AINL.
        self._sdk = sdk
        self._sandboxes: Dict[str, Any] = {}

    def _load_sdk(self) -> Any:
        if self._sdk is not None:
            return self._sdk
        if self.api_key and not os.environ.get("FLOO_API_KEY"):
            # The SDK reads FLOO_API_KEY at call time.
            os.environ["FLOO_API_KEY"] = self.api_key
        try:
            import floo_sandbox
        except Exception as e:  # pragma: no cover
            raise AdapterError(
                "floo adapter requires the floo-sandbox SDK. "
                "Install with: pip install 'floo-sandbox'"
            ) from e
        if not (self.api_key or os.environ.get("FLOO_API_KEY")):
            raise AdapterError(
                "floo api key missing (set FLOO_KEY or FLOO_API_KEY)"
            )
        self._sdk = floo_sandbox
        return self._sdk

    def _check_write(self, verb: str) -> None:
        if verb in self._WRITE_VERBS and not self.allow_write:
            raise AdapterError("floo write blocked: allow_write is false")

    def _check_app_allowed(self, app_name: str) -> None:
        if self.allow_apps and app_name not in self.allow_apps:
            raise AdapterError(f"floo app blocked by allowlist: {app_name}")

    def _app(self, app_name: Optional[str], *, create_if_missing: bool) -> Any:
        name = (app_name or self.app_name).strip()
        self._check_app_allowed(name)
        sdk = self._load_sdk()
        return sdk.App.lookup(name, create_if_missing=create_if_missing)

    def _sandbox(self, sandbox_id: str) -> Any:
        sandbox = self._sandboxes.get(sandbox_id)
        if sandbox is None:
            sdk = self._load_sdk()
            sandbox = sdk.Sandbox.from_id(sandbox_id)
            self._sandboxes[sandbox_id] = sandbox
        return sandbox

    @staticmethod
    def _argv(args: List[Any]) -> List[str]:
        if len(args) == 1 and isinstance(args[0], list):
            return [str(a) for a in args[0]]
        return [str(a) for a in args]

    def _exec(self, sandbox: Any, argv: List[str]) -> Dict[str, Any]:
        if not argv:
            raise AdapterError("floo sandbox_exec requires a command")
        process = sandbox.exec(*argv)
        stdout = process.stdout.read()
        stderr = process.stderr.read()
        returncode = process.wait()
        return {
            "ok": returncode == 0,
            "stdout": stdout,
            "stderr": stderr,
            "returncode": returncode,
            "error": None,
        }

    def call(self, target: str, args: List[Any], context: Dict[str, Any]) -> Any:
        verb = str(target or "").strip().lower().replace(".", "_")
        if verb not in self._ALL_VERBS:
            raise AdapterError(f"unsupported floo target: {target}")
        self._check_write(verb)
        args = list(args or [])

        try:
            if verb == "app_lookup":
                name = str(args[0]) if args else self.app_name
                create = bool(args[1]) if len(args) > 1 else True
                app = self._app(name, create_if_missing=create)
                return {
                    "ok": True,
                    "app": getattr(app, "name", name),
                    "app_id": getattr(app, "app_id", None),
                    "error": None,
                }

            if verb == "sandbox_create":
                name = str(args[0]) if args and args[0] else self.app_name
                timeout = int(args[1]) if len(args) > 1 and args[1] else self.timeout_s
                sdk = self._load_sdk()
                app = self._app(name, create_if_missing=True)
                sandbox = sdk.Sandbox.create(
                    app=app, image=sdk.Image.debian_slim(), timeout=timeout
                )
                self._sandboxes[sandbox.object_id] = sandbox
                return {
                    "ok": True,
                    "sandbox_id": sandbox.object_id,
                    "app": name,
                    "error": None,
                }

            if verb == "sandbox_run":
                # One-shot: create a sandbox, run one command, terminate it.
                created = self.call("sandbox_create", [], context)
                sandbox_id = created["sandbox_id"]
                try:
                    out = self._exec(self._sandbox(sandbox_id), self._argv(args))
                finally:
                    self.call("sandbox_terminate", [sandbox_id], context)
                out["sandbox_id"] = sandbox_id
                return out

            if verb == "sandbox_list":
                sdk = self._load_sdk()
                ids = [s.object_id for s in sdk.Sandbox.list()]
                return {"ok": True, "sandbox_ids": ids, "error": None}

            if not args:
                raise AdapterError(f"floo {verb} requires sandbox_id argument")
            sandbox_id = str(args[0])
            sandbox = self._sandbox(sandbox_id)

            if verb == "sandbox_exec":
                out = self._exec(sandbox, self._argv(args[1:]))
                out["sandbox_id"] = sandbox_id
                return out

            if verb == "sandbox_write_file":
                if len(args) < 3:
                    raise AdapterError(
                        "floo sandbox_write_file requires sandbox_id, path, content"
                    )
                sandbox.filesystem.write_text(str(args[2]), str(args[1]))
                return {"ok": True, "sandbox_id": sandbox_id, "path": str(args[1]), "error": None}

            if verb == "sandbox_read_file":
                if len(args) < 2:
                    raise AdapterError(
                        "floo sandbox_read_file requires sandbox_id and path"
                    )
                content = sandbox.filesystem.read_text(str(args[1]))
                return {"ok": True, "data": {"content": content}, "error": None}

            if verb == "sandbox_list_files":
                path = str(args[1]) if len(args) > 1 and args[1] else "/"
                entries = sandbox.filesystem.list_files(path)
                files = [
                    {
                        "name": getattr(e, "name", str(e)),
                        "path": getattr(e, "path", None),
                        "size": getattr(e, "size", None),
                    }
                    for e in entries
                ]
                return {"ok": True, "data": files, "error": None}

            # sandbox_terminate
            sandbox.terminate()
            self._sandboxes.pop(sandbox_id, None)
            return {"ok": True, "sandbox_id": sandbox_id, "terminated": True, "error": None}
        except AdapterError:
            raise
        except Exception as e:
            return {"ok": False, "error": {"message": str(e)}, "data": None}
