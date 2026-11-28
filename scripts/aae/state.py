#!/usr/bin/env python3
"""The session file and its records for scripts/aae-loop.sh. Stdlib only.

The session directory holds everything an AAE session produces: session.json
(the checkpoint), ledger.jsonl (one line per event), results.tsv, patches/,
and report/experiments/NNN/meta.json (one record per experiment). This
module reads and writes those files, resolves the benchmark endpoint from
gg's own config or its built-in presets, and pulls the editor's closing
lines out of its session file. See scripts/test-aae-loop.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path

LEDGER = "ledger.jsonl"
SESSION = "session.json"
CLOSING = re.compile(r"^\W*(summary|reflection)\W*:(.*)$", re.IGNORECASE)


def session_path(session_dir: Path, name: str) -> Path:
    return session_dir / name


def load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def dump_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def upsert(path: Path, data: dict) -> None:
    """Merge ``data`` into the JSON object at ``path``."""
    merged = load_json(path)
    merged.update(data)
    dump_json(path, merged)


def parse_pairs(pairs: list[str]) -> dict:
    """``key=json`` pairs; a bare word is the JSON string. An empty value is
    the empty string: a session on a detached HEAD saves ``branch=``."""
    out: dict = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not key or not sep:
            raise SystemExit(f"FAIL: expected key=json (got: {pair})")
        try:
            out[key] = json.loads(raw)
        except ValueError:
            out[key] = raw
    return out


def parse_strings(pairs: list[str]) -> dict:
    """``key=value`` pairs stored as plain strings, whatever they look like."""
    out: dict = {}
    for pair in pairs or []:
        key, _, raw = pair.partition("=")
        if key and raw:
            out[key] = raw
    return out


def records_under(session_dir: Path) -> list[dict]:
    """Every ledger entry, oldest first."""
    entries: list[dict] = []
    try:
        lines = session_path(session_dir, LEDGER).read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            entries.append(value)
    return entries


def eval_records(session_dir: Path, prefix: str = "") -> list[dict]:
    """Every eval record whose file name starts with ``prefix``."""
    found: list[dict] = []
    for path in sorted((session_dir / "eval").glob(f"{prefix}*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                found.append(value)
    return found


def token_total(records: list[dict]) -> int:
    return sum(
        int(record.get("total_sum_prompt") or 0) + int(record.get("total_gen_tok") or 0)
        for record in records
    )


def meta_path(session_dir: Path, exp: int) -> Path:
    return session_dir / "report" / "experiments" / f"{int(exp):03d}" / "meta.json"


def cmd_save(args: argparse.Namespace) -> int:
    path = session_path(args.session_dir, SESSION)
    data = load_json(path)
    data.update(parse_pairs(args.pairs))
    dump_json(path, data)
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    value = load_json(session_path(args.session_dir, SESSION)).get(args.key)
    if isinstance(value, (dict, list)) or value is None:
        print(json.dumps(value))
    else:
        print(value)
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    try:
        entry = json.loads(args.entry)
    except ValueError as exc:
        raise SystemExit(f"FAIL: --entry must be a JSON object: {exc}") from exc
    if not isinstance(entry, dict):
        raise SystemExit("FAIL: --entry must be a JSON object")
    entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry.update(parse_strings(args.set_string))
    session_path(args.session_dir, LEDGER).parent.mkdir(parents=True, exist_ok=True)
    with session_path(args.session_dir, LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return 0


def cmd_meta(args: argparse.Namespace) -> int:
    data = parse_pairs(args.set)
    data.update(parse_strings(args.set_string))
    data["exp"] = int(args.exp)
    upsert(meta_path(args.session_dir, args.exp), data)
    return 0


def cmd_test_count(args: argparse.Namespace) -> int:
    """Passed tests summed over every ``test result: ok. N passed`` line of a log."""
    total = 0
    try:
        with args.log.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = re.search(r"test result: ok\. (\d+) passed", re.sub(r"\x1b\[[0-9;]*m", "", line))
                if match:
                    total += int(match.group(1))
    except OSError as exc:
        raise SystemExit(f"FAIL: cannot read {args.log}: {exc}") from exc
    print(total)
    return 0


def cmd_tokens(args: argparse.Namespace) -> int:
    print(token_total(eval_records(args.session_dir, args.prefix)))
    return 0


def cmd_tsv(args: argparse.Namespace) -> int:
    """Rebuild results.tsv from the experiment records: AAE's five columns."""
    rows = ["exp\tcommit\tmetric_value\tresource_usage\tstatus\thypothesis"]
    for path in sorted((args.session_dir / "report" / "experiments").glob("*/meta.json")):
        meta = load_json(path)
        if not meta.get("commit"):
            continue
        ratio = meta.get("ratio")
        metric = f"{float(ratio):.4f}" if isinstance(ratio, (int, float)) else ""
        used = token_total(eval_records(args.session_dir, f"{int(meta['exp']):03d}-"))
        rows.append(
            "\t".join(
                str(field)
                for field in (
                    meta.get("exp"), str(meta.get("commit"))[:7], metric, used,
                    meta.get("status"), " ".join(str(meta.get("hypothesis") or "").split()),
                )
            )
        )
    session_path(args.session_dir, "results.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return 0


def cmd_backlog_done(args: argparse.Namespace) -> int:
    """Tick the backlog items an experiment closed, in the session's copy."""
    path = args.backlog
    text = path.read_text(encoding="utf-8")
    for item in [item.strip() for item in args.ids.split(",") if item.strip()]:
        # The item id opens the bold span: `- [ ] **B2 Richer tool results ...**`.
        text = re.sub(rf"- \[ \] (\*\*{re.escape(item)}\b)", rf"- [x] \1", text)
    path.write_text(text, encoding="utf-8")
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    """The editor's SUMMARY and REFLECTION lines, from its session file."""
    text = ""
    try:
        for line in Path(args.session_file).read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") or {}
            if entry.get("type") == "message" and message.get("role") == "assistant" and (message.get("content") or "").strip():
                text = message["content"]
    except OSError:
        text = ""
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = CLOSING.match(line.strip())
        if match:
            current = match.group(1).lower()
            found.setdefault(current, []).append(match.group(2))
        elif current and line.strip() and not line.lstrip().startswith(("#", "- ", "* ")):
            found[current].append(line)
        elif current and not line.strip():
            current = None
    out = {}
    for key in ("summary", "reflection"):
        out[key] = " ".join(" ".join(found.get(key, [])).replace("**", "").split())[:args.limit]
    print(json.dumps({key: out[key] for key in ("summary", "reflection")}, sort_keys=True))
    return 0


def cmd_field(args: argparse.Namespace) -> int:
    """One field of a JSON document (``-`` for stdin); nested keys use dots."""
    raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise SystemExit(f"FAIL: {args.file} is not JSON: {exc}") from exc
    for part in args.key.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        else:
            value = None
    if isinstance(value, (dict, list)) or value is None or isinstance(value, bool):
        print(json.dumps(value))
    elif isinstance(value, float):
        print(f"{value:.6g}")
    else:
        print(value)
    return 0


def provider_from_presets(path: Path, name: str) -> dict:
    if path is None:
        return {}
    try:
        with path.open("rb") as handle:
            providers = tomllib.load(handle).get("providers", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    provider = providers.get(name) or {}
    model = provider.get("model") or provider.get("default_model") or ""
    context = provider.get("context_window") or 0
    for entry in provider.get("models") or []:
        if isinstance(entry, dict) and entry.get("id") == model:
            context = entry.get("context_window") or context
    return {"base_url": provider.get("base_url", ""), "model": model, "context_window": context,
            "max_tokens": provider.get("max_tokens") or 0, "api_key": provider.get("api_key") or "",
            "api_key_env": provider.get("api_key_env") or ""}


def resolve_provider(name: str, config: Path, presets: Path) -> dict:
    """The provider section from the user's config, else from gg's presets."""
    provider: dict = {}
    try:
        with config.open("rb") as handle:
            provider = tomllib.load(handle).get("providers", {}).get(name) or {}
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        provider = {}
    if not provider:
        provider = provider_from_presets(presets, name)
    if not provider.get("base_url"):
        raise SystemExit(f"FAIL: provider '{name}' is in neither {config} nor {presets}")
    return provider


def cmd_endpoint(args: argparse.Namespace) -> int:
    provider = resolve_provider(args.name, args.config, args.presets)
    model = args.model or provider.get("model") or ""
    print("\t".join(str(field) for field in (
        provider.get("base_url"), model, provider.get("context_window") or 0, provider.get("max_tokens") or 0)))
    return 0


def cmd_endpoint_key(args: argparse.Namespace) -> int:
    if sys.stdout.isatty():
        raise SystemExit(
            "FAIL: stdout is a terminal; capture the output instead, "
            "e.g. KEY=$(python3 scripts/aae/state.py endpoint-key --name <provider>)"
        )
    provider = resolve_provider(args.name, args.config, args.presets)
    key = provider.get("api_key") or os.environ.get(provider.get("api_key_env") or "", "") or ""
    sys.stdout.write(key)
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def with_dir(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--session-dir", required=True, type=Path)
        return sub

    save = with_dir("save", "Merge key=json pairs into session.json")
    save.add_argument("pairs", nargs="+")

    get = with_dir("get", "Print one value of session.json")
    get.add_argument("key")

    ledger = with_dir("ledger", "Append one event to ledger.jsonl")
    ledger.add_argument("--entry", required=True, help="A JSON object")
    ledger.add_argument("--set-string", nargs="*", default=[], metavar="KEY=VALUE")

    meta = with_dir("meta", "Merge key=json pairs into an experiment's record")
    meta.add_argument("--exp", required=True)
    meta.add_argument("--set", nargs="*", default=[])
    meta.add_argument("--set-string", nargs="*", default=[], metavar="KEY=VALUE")

    test_count = commands.add_parser("test-count", help="Passed tests a gate log reports")
    test_count.add_argument("--log", required=True, type=Path)

    with_dir("tsv", "Rebuild results.tsv")
    with_dir("tokens", "Prompt plus generated tokens the eval used")
    commands.choices["tokens"].add_argument("--prefix", default="")

    backlog = commands.add_parser("backlog-done", help="Tick backlog items an experiment closed")
    backlog.add_argument("--backlog", required=True, type=Path)
    backlog.add_argument("--ids", required=True, help="Comma-separated item ids")

    extract = commands.add_parser("extract", help="The editor's SUMMARY and REFLECTION lines")
    extract.add_argument("--session-file", required=True)
    extract.add_argument("--limit", type=int, default=1200)

    field = commands.add_parser("field", help="One field of a JSON document")
    field.add_argument("--file", required=True)
    field.add_argument("key")

    for name, help_text in (("endpoint", "url, model, context and max_tokens of a provider"),
                            ("endpoint-key", "The provider's API key, for the environment only")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--name", required=True)
        sub.add_argument("--config", type=Path, default=Path.home() / ".gg" / "config.toml")
        sub.add_argument("--presets", type=Path)
        sub.add_argument("--model", default="")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    handlers = {
        "save": cmd_save, "get": cmd_get, "ledger": cmd_ledger, "meta": cmd_meta, "tsv": cmd_tsv,
        "tokens": cmd_tokens, "backlog-done": cmd_backlog_done, "extract": cmd_extract,
        "field": cmd_field, "endpoint": cmd_endpoint, "endpoint-key": cmd_endpoint_key,
        "test-count": cmd_test_count,
    }
    if args.command in ("endpoint", "endpoint-key") and not args.presets:
        args.presets = Path(__file__).resolve().parents[2] / "src" / "config" / "presets.toml"
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
