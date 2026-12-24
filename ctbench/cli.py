"""ctbench command line: run the reference checker, or score someone else's tool."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .baseline import Baseline, BaselineError
from .cone import (
    UNKNOWN,
    AnalysisRefused,
    Verdict,
    check,
    check_netlist,
    parse,
    verdict_for,
)
from .diff import diff as diff_findings
from .diff import load_findings
from .explain import explain as build_explanation
from .export import export as export_dataset
from .findings import Findings
from .leaderboard import (
    InvalidSubmission,
    build_leaderboard,
    format_leaderboard,
    load_registry,
    make_submission,
    parse_submission,
)
from .score import format_report, load_manifest, score

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run_reference(manifest: dict, fixtures: Path = FIXTURES) -> dict[str, str]:
    """The bundled baseline: a syntactic cone-of-influence checker."""
    out: dict[str, str] = {}
    for entry in manifest["scored"]:
        src = (fixtures / entry["file"]).read_text()
        v = check(src, entry["observation"], entry["secrets"], entry["module"])
        out[entry["file"]] = v.status
    return out


def _cmd_run(args) -> int:
    man = load_manifest(args.manifest)
    sub = run_reference(man)
    if args.json:
        print(json.dumps(sub, indent=2))
        return 0
    for entry in man["scored"]:
        f = entry["file"]
        mark = "ok " if sub[f] == entry["expected"] else "BAD"
        print(f"  [{mark}] {f:<26} {sub[f]:<14} expected {entry['expected']}")
    return 0


def _cmd_score(args) -> int:
    man = load_manifest(args.manifest)
    sub = json.loads(Path(args.submission).read_text()) if args.submission else run_reference(man)
    s = score(sub, man)
    if args.json:
        print(json.dumps(s.to_dict(), indent=2))
    else:
        print(format_report(s))
    # A tool that is unsound fails the run; imprecision alone does not.
    return 0 if s.sound else 1


def resolve(target: str, manifest: dict) -> tuple[Path, dict | None]:
    """Resolve `target` to a file, falling back to a bundled fixture by name.

    A pip-installed user has no `ctbench/fixtures/` directory relative to their
    working directory, so a bare fixture name has to resolve against the installed
    package or the documented examples do not work.
    """
    p = Path(target)
    if p.is_file():
        entry = next(
            (e for e in manifest["scored"] + manifest["unscored"] if e["file"] == p.name), None
        )
        return p, entry
    # Only a bare name can mean a fixture. `rtl/ct_mul.v` is a path, and if that file is
    # missing the answer is "no such file", not the verdict on our file of the same name.
    bundled = FIXTURES / p.name
    if p.name == target and bundled.is_file():
        entry = next(
            (e for e in manifest["scored"] + manifest["unscored"]
             if e["file"] == bundled.name), None
        )
        return bundled, entry
    raise SystemExit(
        f"ctbench: no such file {target!r}, and no bundled fixture of that name.\n"
        f"         bundled fixtures live in {FIXTURES}"
    )


_NO_SECRETS = (
    "ctbench: no secrets given for {what}. Secrets are a specification\n"
    "         choice and are never inferred — guessing which inputs are\n"
    "         sensitive would produce confident verdicts about the wrong\n"
    "         property.\n"
    "         Pass --secret NAME (repeatable), or name a bundled fixture\n"
    "         whose secrets the manifest already records (ctbench fixtures)."
)


def _display_path(path: Path) -> str:
    """Relative to cwd when possible.

    SARIF consumers resolve artifact URIs against the repository root, so an
    absolute path from the build machine points at nothing on GitHub — and it leaks
    the builder's directory layout into a file that gets uploaded.
    """
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        return path.name if path.is_absolute() else str(path)


def _check_one(target: str, man: dict, args):
    """Resolve one target and check it, returning (display path, Verdict)."""
    path, entry = resolve(target, man)
    observation = args.observation
    secrets = list(args.secret)
    module = args.module
    # For a bundled fixture, the manifest already records the observation signal
    # and the declared secrets, so they need not be retyped.
    if entry:
        observation = observation or entry.get("observation")
        secrets = secrets or list(entry.get("secrets", []))
        module = module or entry.get("module")
    observation = observation or "done"
    if not secrets:
        raise SystemExit(_NO_SECRETS.format(what=path.name))
    try:
        source = path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        # Left uncaught this exits 1, which is the code for LEAKY.
        return _display_path(path), Verdict(
            module=module or "?", observation=observation, secrets=sorted(secrets),
            reaching=[], cone_size=0, status=UNKNOWN,
            reason=f"cannot read {path.name!r}: {exc}. No verdict is returned.",
        )
    return _display_path(path), check(source, observation, secrets, module)


def _cmd_check(args) -> int:
    man = load_manifest(args.manifest)
    if not args.file and not args.netlist:
        print("ctbench: no files given, so nothing was checked.", file=sys.stderr)
        return 2

    findings = Findings()
    if args.netlist:
        # One netlist describes one elaborated design, so `--netlist` takes a single
        # path and the positional file list is not used.
        observation = args.observation or "done"
        secrets = list(args.secret)
        if not secrets:
            raise SystemExit(_NO_SECRETS.format(what=Path(args.netlist).name))
        v = check_netlist(args.netlist, observation, secrets, args.top or args.module)
        findings.add(v, _display_path(Path(args.netlist)))
    else:
        for target in args.file:
            path, verdict = _check_one(target, man, args)
            findings.add(verdict, path)

    baseline = None
    if args.baseline and not args.update_baseline:
        try:
            baseline = Baseline.load(args.baseline)
        except BaselineError as exc:
            print(f"ctbench: {exc}", file=sys.stderr)
            return 2
        baseline.apply(findings)

    if args.update_baseline:
        target = args.baseline or "ctbench-baseline.json"
        Baseline.from_findings(findings).save(target)
        print(f"wrote {target}: {len(Baseline.from_findings(findings))} accepted finding(s)")
        return 0

    if args.sarif:
        print(json.dumps(findings.to_sarif(), indent=2))
    elif args.json or len(findings) == 1:
        print(findings.to_json())
    else:
        print(findings.to_table())

    if not (args.json or args.sarif):
        for f in findings:
            if f.status == UNKNOWN and not f.baselined:
                print(f"\nUNKNOWN — no verdict for {f.file}.\n{f.verdict.reason}",
                      file=sys.stderr)
        if baseline is not None:
            stale = baseline.stale(findings)
            n_base = sum(1 for f in findings if f.baselined)
            if n_base:
                print(f"\n{n_base} finding(s) suppressed by {args.baseline}.",
                      file=sys.stderr)
            if stale:
                print(f"{len(stale)} baseline entry/entries no longer match anything "
                      f"— rerun with --update-baseline to prune.", file=sys.stderr)

    return findings.exit_code()



def _cmd_explain(args) -> int:
    """Show how each secret reaches the observation, not just that it does."""
    man = load_manifest(args.manifest)
    if args.netlist:
        from .netlist import load_netlist
        try:
            mod = load_netlist(args.netlist, args.top or args.module)
        except AnalysisRefused as exc:
            print(f"UNKNOWN — no verdict for {args.netlist}.\n\n{exc}", file=sys.stderr)
            return 2
        observation = args.observation or "done"
        secrets = list(args.secret)
        if not secrets:
            raise SystemExit(_NO_SECRETS.format(what=Path(args.netlist).name))
        display = _display_path(Path(args.netlist))
    else:
        path, entry = resolve(args.file, man)
        observation = args.observation
        secrets = list(args.secret)
        module = args.module
        if entry:
            observation = observation or entry.get("observation")
            secrets = secrets or list(entry.get("secrets", []))
            module = module or entry.get("module")
        observation = observation or "done"
        if not secrets:
            raise SystemExit(_NO_SECRETS.format(what=path.name))
        display = _display_path(path)
        try:
            mod = parse(path.read_text(), module)
        except (AnalysisRefused, OSError, UnicodeDecodeError) as exc:
            # Same discipline as `check`: a design we cannot read gets no explanation
            # and no verdict, rather than an explanation of a graph we never built.
            print(f"UNKNOWN — no verdict for {display}.\n\n{exc}", file=sys.stderr)
            return 2

    try:
        v = verdict_for(mod, observation, secrets)
    except AnalysisRefused as exc:
        print(f"UNKNOWN — no verdict for {display}.\n\n{exc}", file=sys.stderr)
        return 2

    e = build_explanation(mod, v, limit_per_secret=args.paths)
    if args.json:
        print(json.dumps(e.to_dict(), indent=2))
    elif args.dot:
        print(e.to_dot())
    elif args.mermaid:
        print(e.to_mermaid())
    else:
        print(e.render())
    return 0 if v.constant_time else 1


def _cmd_diff(args) -> int:
    """Compare two result files and report only what changed."""
    try:
        before = load_findings(args.before)
        after = load_findings(args.after)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ctbench: cannot read results: {exc}", file=sys.stderr)
        return 2
    d = diff_findings(before, after)
    if args.json:
        print(json.dumps(d.to_dict(), indent=2))
    elif args.markdown:
        print(d.to_markdown())
    else:
        print(d.render())
    return d.exit_code()


def _cmd_fixtures(args) -> int:
    man = load_manifest(args.manifest)
    print(f"bundled fixtures ({FIXTURES}):\n")
    for e in man["scored"]:
        print(f"  {e['file']:<26} scored    expected {e['expected']}")
    for e in man["unscored"]:
        print(f"  {e['file']:<26} unscored")
    return 0


def _cmd_submit(args) -> int:
    """Turn a set of verdicts into a submission payload."""
    man = load_manifest(args.manifest)
    verdicts = (
        json.loads(Path(args.verdicts).read_text()) if args.verdicts else run_reference(man)
    )
    payload = make_submission(
        verdicts, tool=args.tool, version=args.tool_version,
        url=args.url or "", method=args.method or "", notes=args.notes or "",
    )
    try:
        parse_submission(payload, man)
    except InvalidSubmission as exc:
        print(f"ctbench: submission is not valid: {exc}", file=sys.stderr)
        return 1
    text = json.dumps(payload, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text)
        print(f"wrote {args.output}")
    else:
        print(text, end="")
    return 0


def _cmd_validate(args) -> int:
    man = load_manifest(args.manifest)
    try:
        sub = parse_submission(json.loads(Path(args.submission).read_text()), man)
    except InvalidSubmission as exc:
        print(f"REJECTED  {exc}")
        return 1
    s = score(sub.verdicts, man)
    print(f"VALID     {sub.tool} {sub.version}: covers all {s.total} scored fixtures")
    print(format_report(s))
    return 0


def _cmd_leaderboard(args) -> int:
    man = load_manifest(args.manifest)
    try:
        entries = build_leaderboard(load_registry(args.path), man)
    except InvalidSubmission as exc:
        print(f"ctbench: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([e.to_dict() for e in entries], indent=2))
    else:
        print(format_leaderboard(entries))
    return 0


def _cmd_export(args) -> int:
    """Emit a Hugging Face-loadable dataset: JSONL plus a dataset card."""
    info = export_dataset(args.out, load_manifest(args.manifest))
    print(f"wrote {info['records']} records ({info['scored']} scored) to {info['directory']}")
    for f in info["files"]:
        print(f"  {f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ctbench", description=__doc__)
    p.add_argument("--manifest", help="path to a manifest.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the bundled reference checker over every fixture")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_run)

    s = sub.add_parser("score", help="score a submission (default: the reference checker)")
    s.add_argument("submission", nargs="?", help="JSON file: fixture -> verdict")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=_cmd_score)

    c = sub.add_parser(
        "check", help="check Verilog files, or bundled fixtures by name")
    c.add_argument("file", nargs="*",
                   help="one or more .v paths, or names of bundled fixtures")
    c.add_argument("--observation", help="completion signal (default: from manifest, else 'done')")
    c.add_argument("--secret", action="append", default=[],
                   help="a secret input; repeatable. Defaults to the manifest for a bundled fixture")
    c.add_argument("--module")
    c.add_argument("--json", action="store_true",
                   help="emit the verdict(s) as JSON")
    c.add_argument("--sarif", action="store_true",
                   help="emit SARIF 2.1.0 for GitHub code scanning")
    c.add_argument("--netlist", metavar="JSON",
                   help="analyse a Yosys JSON netlist instead of Verilog source; "
                        "handles hierarchical designs the source parser must refuse")
    c.add_argument("--top", help="top module in the netlist (default: the one Yosys marked)")
    c.add_argument("--baseline", metavar="FILE",
                   help="accept the findings recorded in FILE; fail only on new ones")
    c.add_argument("--update-baseline", action="store_true",
                   help="write the current findings to the baseline file and exit 0")
    c.set_defaults(func=_cmd_check)

    xp = sub.add_parser(
        "explain", help="show HOW each secret reaches the observation")
    xp.add_argument("file", nargs="?", help="a .v file, or a bundled fixture name")
    xp.add_argument("--observation")
    xp.add_argument("--secret", action="append", default=[])
    xp.add_argument("--module")
    xp.add_argument("--netlist", metavar="JSON", help="explain a Yosys netlist instead")
    xp.add_argument("--top")
    xp.add_argument("--paths", type=int, default=1, metavar="N",
                    help="paths to show per secret (default 1, the shortest)")
    xp.add_argument("--json", action="store_true")
    xp.add_argument("--dot", action="store_true", help="emit Graphviz DOT")
    xp.add_argument("--mermaid", action="store_true", help="emit a Mermaid flowchart")
    xp.set_defaults(func=_cmd_explain)

    df = sub.add_parser(
        "diff", help="compare two `check --json` results and report what changed")
    df.add_argument("before")
    df.add_argument("after")
    df.add_argument("--json", action="store_true")
    df.add_argument("--markdown", action="store_true",
                    help="emit a pull-request comment")
    df.set_defaults(func=_cmd_diff)

    f = sub.add_parser("fixtures", help="list the bundled fixtures and where they live")
    f.set_defaults(func=_cmd_fixtures)

    sb = sub.add_parser("submit", help="build a leaderboard submission from verdicts")
    sb.add_argument("--tool", required=True, help="your tool's name")
    sb.add_argument("--tool-version", required=True, help="your tool's version")
    sb.add_argument("--verdicts", help="JSON file of fixture -> verdict (default: the reference checker)")
    sb.add_argument("--url", help="project URL, shown on the board")
    sb.add_argument("--method", help="one line on how your tool decides")
    sb.add_argument("--notes")
    sb.add_argument("-o", "--output")
    sb.set_defaults(func=_cmd_submit)

    va = sub.add_parser("validate", help="check a submission is complete and well formed")
    va.add_argument("submission")
    va.set_defaults(func=_cmd_validate)

    ex = sub.add_parser("export", help="export the corpus as a Hugging Face dataset")
    ex.add_argument("out", nargs="?", default="hf-dataset")
    ex.set_defaults(func=_cmd_export)

    lb = sub.add_parser("leaderboard", help="rank a directory of submissions")
    lb.add_argument("path", nargs="?", default="submissions")
    lb.add_argument("--json", action="store_true")
    lb.set_defaults(func=_cmd_leaderboard)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
