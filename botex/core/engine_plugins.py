# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Dynamic Creator Mode plugin synthesis and execution helpers for BoteX engine."""

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

try:
    from botex.server.plugins import (
        BoteXPluginDefinition,
        ContractInvariantValidator,
        PluginError,
        PluginExecutionTimeout,
        PluginPermissionError,
        PluginValidationError,
        PluginVaultManager,
        TaskLocalPluginRegistry,
        ZeroTrustSubprocessRunner,
        plugin_code_sha256,
    )
except (ImportError, ValueError):
    from plugins import (
        BoteXPluginDefinition,
        ContractInvariantValidator,
        PluginError,
        PluginExecutionTimeout,
        PluginPermissionError,
        PluginValidationError,
        PluginVaultManager,
        TaskLocalPluginRegistry,
        ZeroTrustSubprocessRunner,
        plugin_code_sha256,
    )


async def _execute_dynamic_plugin(
    plugin_def: BoteXPluginDefinition,
    args: Dict[str, Any],
    *,
    runner: ZeroTrustSubprocessRunner,
    allow_net: bool = False,
    approval_confirmed: bool = False,
) -> Dict[str, Any]:
    """Invoke a registered/vaulted plugin through the Zero-Trust runner and
    translate every PluginError into a tool-result contract for the model."""
    try:
        return await runner.run(
            plugin_def,
            input_data=args,
            allow_net=allow_net,
            approval_confirmed=approval_confirmed,
        )
    except PluginExecutionTimeout as exc:
        return {"ok": False, "status": "PLUGIN_TIMEOUT", "error": str(exc)}
    except PluginError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": f"Plugin '{plugin_def.name}' execution failed: {exc}"}


async def _synthesize_plugin_tool(
    args: Dict[str, Any],
    *,
    plugin_registry: Optional[TaskLocalPluginRegistry],
    plugin_vault: Optional[PluginVaultManager],
    runner: ZeroTrustSubprocessRunner,
    allow_net: bool = False,
    approval_confirmed: bool = False,
) -> Tuple[Dict[str, Any], Optional[BoteXPluginDefinition]]:
    """
    Creator Mode synthesis pipeline for one ``synthesize_plugin`` call:
    budget gate -> contract validation -> in-memory compile -> materialize
    in the task's ephemeral dir -> sandboxed smoke test -> registry +
    optional staging promotion. Returns (tool_result, registered_def).
    """
    from botex.core import engine as _eng

    if plugin_registry is None:
        return {
            "ok": False,
            "error": "Plugin synthesis is not enabled for this run.",
        }, None

    blocked = plugin_registry.begin_synthesis_attempt()
    if blocked is not None:
        return blocked, None

    try:
        validator = ContractInvariantValidator(runner)
        name = validator.validate_name(
            str(args.get("name") or ""), reserved=frozenset(_eng._TOOL_ARG_SCHEMAS)
        )
        description = str(args.get("description") or "").strip()
        if not description:
            raise PluginValidationError("Plugin description must be non-empty.")
        code = str(args.get("code") or "")
        if not code.strip():
            raise PluginValidationError("Plugin 'code' must be a non-empty Python source string.")
        parameters_schema = validator.validate_parameters_schema(args.get("parameters_schema"))
        example_usage = args.get("example_usage")
        if example_usage is None:
            example_usage = {}
        if not isinstance(example_usage, dict):
            raise PluginValidationError(
                "example_usage must be a JSON object {'input': ..., 'output': ...}."
            )
        reusability = str(args.get("reusability") or "ephemeral").strip().lower()
        if reusability not in ("ephemeral", "reusable"):
            raise PluginValidationError(
                f"Invalid reusability '{reusability}' — expected 'ephemeral' or 'reusable'."
            )
        requires_net = bool(args.get("requires_net"))
        if requires_net and not (allow_net and approval_confirmed):
            raise PluginPermissionError(
                f"Plugin '{name}' declares requires_net=True but this run has no "
                "approved network grant. Synthesize an offline variant instead."
            )

        validator.compile_check(code)

        plugin_def = BoteXPluginDefinition(
            name=name,
            description=description,
            parameters_schema=parameters_schema,
            example_usage=example_usage,
            reusability=reusability,
            requires_net=requires_net,
            scope="ephemeral",
        )
        if plugin_vault is not None:
            script_path = plugin_vault.write_ephemeral_plugin(plugin_registry.task_id, name, code)
            plugin_def.script_path = str(script_path)
        else:
            # No vault bound (unit tests / embedded runs): stage the script in
            # a per-task temp dir so the subprocess contract still holds.
            import tempfile

            tmp_dir = Path(tempfile.mkdtemp(prefix="botex_plugin_"))
            script_path = tmp_dir / f"{name}.py"
            script_path.write_text(code, encoding="utf-8")
            plugin_def.script_path = str(script_path)
        plugin_def.sha256 = plugin_code_sha256(code)

        smoke = await validator.smoke_test(
            plugin_def,
            allow_net=allow_net,
            approval_confirmed=approval_confirmed,
        )
        plugin_registry.register(plugin_def)

        staged_path = ""
        if plugin_def.reusability == "reusable" and plugin_vault is not None:
            staged_path = str(plugin_vault.promote_to_staging(plugin_def, code))

        result: Dict[str, Any] = {
            "ok": True,
            "name": name,
            "reusability": reusability,
            "message": (
                f"Plugin '{name}' validated and registered — it is now callable "
                f"as a tool for the rest of this task."
            ),
            "smoke_output": smoke.get("output"),
            "attempts_left": max(
                0,
                TaskLocalPluginRegistry.MAX_SYNTHESIS_ATTEMPTS - plugin_registry.synthesis_attempts,
            ),
        }
        if staged_path:
            result["staged_at"] = staged_path
        return result, plugin_def
    except PluginExecutionTimeout as exc:
        return {"ok": False, "status": "PLUGIN_TIMEOUT", "error": str(exc)}, None
    except PluginError as exc:
        return {"ok": False, "error": str(exc)}, None
    except Exception as exc:
        return {"ok": False, "error": f"Plugin synthesis failed: {exc}"}, None
