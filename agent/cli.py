"""
CBETAfetch 2.0 - Non-interactive JSON CLI for AI agents and scripts
===================================================================

Every tool in ``agent.tools.TOOLS`` becomes a sub-command whose flags are
generated from the tool's typed signature. Output is always one JSON document
on stdout; progress logs go to stderr.

Examples::

    python cbeta_cli.py list-tools                       # tool names, descriptions, JSON schemas
    python cbeta_cli.py parse_sutra_ids --id-list "T1585, T1500-T1502"
    python cbeta_cli.py run_pipeline --id-list T1585 --formats txt
    python cbeta_cli.py download_sutras --args '{"id_list": "T0235", "formats": ["txt", "epub"]}'
    python cbeta_cli.py read_library_file --filename "T1585《成唯識論》.md" --max-chars 2000

Exit codes: 0 success, 1 the operation failed, 2 invalid arguments.
Envelope: ``{"ok": true, "tool": "...", "result": ...}`` or ``{"ok": false, "tool": "...", "error": "..."}``.
"""

import argparse
import inspect
import json
import os
import sys
import typing
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError, create_model
from pydantic.fields import FieldInfo

from agent import tools as agent_tools
from agent.tools import TOOLS, ToolInputError, ToolSpec

# Job-control tools only make sense in a long-lived process (the MCP server):
# every CLI invocation runs its job to completion before exiting.
CLI_EXCLUDED = {"get_status", "list_jobs", "get_job", "wait_for_job", "cancel_job"}


def cli_tools() -> Dict[str, ToolSpec]:
    return {n: s for n, s in TOOLS.items() if n not in CLI_EXCLUDED}


# ---------------------------------------------------------------------------
# Signature introspection
# ---------------------------------------------------------------------------

def _unwrap(annotation: Any) -> Tuple[Any, Optional[FieldInfo]]:
    """Return (base type, FieldInfo) for an ``Annotated[...]`` annotation."""
    field = None
    if typing.get_origin(annotation) is typing.Annotated:
        base, *extras = typing.get_args(annotation)
        field = next((e for e in extras if isinstance(e, FieldInfo)), None)
        annotation = base
    return annotation, field


def _strip_optional(tp: Any) -> Any:
    if typing.get_origin(tp) is typing.Union:
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return tp


def tool_params(spec: ToolSpec, for_cli: bool = False) -> List[Tuple[str, Any, Any, Optional[FieldInfo]]]:
    """List (name, annotation, default, field) for a tool's parameters."""
    hints = typing.get_type_hints(spec.fn, include_extras=True)
    out = []
    for name, param in inspect.signature(spec.fn).parameters.items():
        if for_cli and name == "background":
            continue
        out.append((name, hints.get(name, Any), param.default, _unwrap(hints.get(name, Any))[1]))
    return out


def input_model(spec: ToolSpec, for_cli: bool = False):
    fields = {}
    for name, annotation, default, _ in tool_params(spec, for_cli=for_cli):
        fields[name] = (annotation, ... if default is inspect.Parameter.empty else default)
    return create_model(f"{spec.name}_input", **fields)


def describe_tools() -> List[Dict[str, Any]]:
    return [
        {
            "name": spec.name,
            "description": (spec.fn.__doc__ or "").strip(),
            "input_schema": input_model(spec, for_cli=True).model_json_schema(),
            "read_only": spec.read_only,
            "destructive": spec.destructive,
            "long_running": spec.long_running,
            "network": spec.open_world,
            "rest_endpoints": list(spec.rest_endpoints),
        }
        for spec in cli_tools().values()
    ]


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def _add_flag(sub: argparse.ArgumentParser, name: str, annotation: Any, default: Any, field: Optional[FieldInfo]) -> None:
    base = _strip_optional(_unwrap(annotation)[0])
    flag = "--" + name.replace("_", "-")
    help_text = (field.description if field else None) or ""
    required = default is inspect.Parameter.empty
    if not required:
        help_text += f" (default: {default!r})"
    kwargs: Dict[str, Any] = {"dest": name, "default": argparse.SUPPRESS, "help": help_text}
    origin = typing.get_origin(base)

    if base is bool:
        sub.add_argument(flag, action=argparse.BooleanOptionalAction, **kwargs)
    elif origin is list and typing.get_origin(typing.get_args(base)[0]) is not dict:
        item = typing.get_args(base)[0]
        if typing.get_origin(item) is typing.Literal:
            kwargs["choices"] = list(typing.get_args(item))
        sub.add_argument(flag, nargs="+", **kwargs)
    elif origin in (dict, list):
        sub.add_argument(flag, type=json.loads, metavar="JSON", **kwargs)
    elif origin is typing.Literal:
        sub.add_argument(flag, choices=list(typing.get_args(base)), **kwargs)
    elif base in (int, float):
        sub.add_argument(flag, type=base, **kwargs)
    else:
        sub.add_argument(flag, **kwargs)


class CLIUsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """Report usage errors as JSON instead of argparse's plain-text exit."""

    def error(self, message: str) -> typing.NoReturn:
        raise CLIUsageError(f"{message}. Usage: {self.format_usage().strip()}")


def _global_options(parser: argparse.ArgumentParser, suppress: bool) -> None:
    d = {"default": argparse.SUPPRESS} if suppress else {}
    parser.add_argument("--home", help="CBETAfetch home directory (overrides $CBETAFETCH_HOME)", **d)
    parser.add_argument("--quiet", action="store_true", help="Do not stream job logs to stderr", **d)
    parser.add_argument("--compact", action="store_true", help="Print JSON on one line", **d)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="cbeta_cli.py",
        description="CBETAfetch JSON CLI for AI agents. Run 'list-tools' to see every tool with its JSON schema.",
    )
    _global_options(parser, suppress=False)
    subs = parser.add_subparsers(dest="tool", metavar="TOOL", required=True, parser_class=_Parser)

    lt = subs.add_parser("list-tools", help="Print all tools with descriptions and JSON input schemas")
    _global_options(lt, suppress=True)

    for spec in cli_tools().values():
        doc = (spec.fn.__doc__ or "").strip()
        sub = subs.add_parser(spec.name, help=doc.splitlines()[0] if doc else None, description=doc)
        _global_options(sub, suppress=True)
        sub.add_argument("--args", dest="__json_args", metavar="JSON", default=None,
                         help="All arguments as one JSON object (flags override it); '-' reads stdin")
        for name, annotation, default, field in tool_params(spec, for_cli=True):
            _add_flag(sub, name, annotation, default, field)
    return parser


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _emit(payload: Dict[str, Any], compact: bool) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=None if compact else 2, default=str)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def run_tool(name: str, arguments: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Validate and run one tool synchronously. Returns (exit_code, envelope)."""
    spec = cli_tools().get(name)
    if spec is None:
        return 2, {"ok": False, "tool": name, "error": f"Unknown tool: {name}"}
    try:
        validated = input_model(spec, for_cli=True).model_validate(arguments)
    except ValidationError as e:
        return 2, {"ok": False, "tool": name, "error": f"Invalid arguments: {e}"}

    kwargs = {k: getattr(validated, k) for k in type(validated).model_fields}
    if spec.long_running:
        kwargs["background"] = False
    try:
        result = spec.fn(**kwargs)
    except ToolInputError as e:
        return 2, {"ok": False, "tool": name, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return 1, {"ok": False, "tool": name, "error": f"{type(e).__name__}: {e}"}

    if spec.long_running and isinstance(result, dict) and result.get("status") in ("failed", "cancelled"):
        return 1, {"ok": False, "tool": name, "error": result.get("error") or result["status"], "result": result}
    return 0, {"ok": True, "tool": name, "result": result}


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    try:
        ns = vars(parser.parse_args(argv))
    except CLIUsageError as e:
        _emit({"ok": False, "tool": None, "error": str(e)}, False)
        return 2
    if ns.get("home"):
        os.environ["CBETAFETCH_HOME"] = os.path.abspath(os.path.expanduser(ns["home"]))
    compact = ns.pop("compact", False)
    quiet = ns.pop("quiet", False)
    ns.pop("home", None)
    name = ns.pop("tool")

    if name == "list-tools":
        _emit({"ok": True, "tool": "list-tools", "result": describe_tools()}, compact)
        return 0

    arguments: Dict[str, Any] = {}
    raw = ns.pop("__json_args", None)
    if raw:
        try:
            arguments = json.loads(sys.stdin.read() if raw == "-" else raw)
        except json.JSONDecodeError as e:
            _emit({"ok": False, "tool": name, "error": f"--args is not valid JSON: {e}"}, compact)
            return 2
        if not isinstance(arguments, dict):
            _emit({"ok": False, "tool": name, "error": "--args must be a JSON object"}, compact)
            return 2
    arguments.update(ns)

    def to_stderr(line: str) -> None:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()

    if not quiet:
        agent_tools.JOBS.subscribe_logs(to_stderr)
    try:
        code, envelope = run_tool(name, arguments)
    except KeyboardInterrupt:
        for job in list(agent_tools.JOBS.jobs.values()):
            agent_tools.JOBS.cancel_job(job.job_id)
        code, envelope = 1, {"ok": False, "tool": name, "error": "Interrupted; job cancelled"}
    finally:
        agent_tools.JOBS.unsubscribe_logs(to_stderr)

    _emit(envelope, compact)
    return code


if __name__ == "__main__":
    sys.exit(main())
