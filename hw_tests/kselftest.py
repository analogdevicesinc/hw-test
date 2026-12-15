"""Run the kernel selftests installed on a board and report the results.

The collections to run, in order, come from a catalog, e.g. the
``[kselftest]`` table of the ``config.toml`` of a test::

    [kselftest.rtc]
    timeout = 210             # per test, run_kselftest.sh -o
    exclude.rtctest = "..."   # tests not to run, with the reason
    skip = "..."              # not run unless selected, with the reason

A collection without the hardware it tests skips by itself.
"""

import logging
import os
import re
import time
from dataclasses import dataclass, field

from pexpect import EOF, TIMEOUT

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 45


def plan(catalog, available, only=None):
    """Return ``[(collection, entry, reason)]``, an empty reason if it runs.

    :param available: Collections in the kselftest package.
    :param only: Run only these collections, also the ones with ``skip``.
    """
    planned = []
    for name, entry in catalog.items():
        if only is not None and name not in only:
            reason = "not selected"
        elif name not in available:
            reason = "not built"
        elif only is None and "skip" in entry:
            reason = entry["skip"]
        else:
            reason = ""
        planned.append((name, entry, reason))
    return planned


@dataclass
class Result:
    """Result of a test program of a collection."""

    collection: str
    name: str
    status: str
    reason: str = ""
    log: list = field(default_factory=list)

    @property
    def failed(self):
        return self.status in ("fail", "timeout")


_START = re.compile(r"^# selftests: \S+: \S+$")
_RESULT = re.compile(r"^(not ok|ok) \d+ selftests: (\S+): (\S+)(?:\s+#\s*(.*))?$")


def parse_ktap(lines):
    """Return a :class:`Result` per test program of ``run_kselftest.sh`` output.

    The lines between ``# selftests: <collection>: <test>`` and the result of
    the program are its log.
    """
    results = []
    log = []
    for line in lines:
        line = line.rstrip("\r\n")
        if _START.match(line):
            log = []
        elif match := _RESULT.match(line):
            result, collection, name, directive = match.groups()
            directive = directive or ""
            if directive.startswith("SKIP"):
                status = "skip"
            elif result == "ok":
                status = "pass"
            elif directive.startswith("TIMEOUT"):
                status = "timeout"
            else:
                status = "fail"
            reason = directive.removeprefix("SKIP").strip()
            results.append(Result(collection, name, status, reason, log))
            log = []
        else:
            log.append(line.removeprefix("# "))
    return results


def markdown(title, kernel, planned, results, errors, durations):
    """Return the report as Markdown, for the GitHub job summary.

    :param results: ``{collection: [Result]}``.
    :param errors: ``{collection: message}`` of collections that did not complete.
    :param durations: ``{collection: seconds}``.
    """
    every = [r for rs in results.values() for r in rs]
    failed = [r for r in every if r.failed]
    passed = sum(r.status == "pass" for r in every)
    skipped = sum(r.status == "skip" for r in every)
    out = [
        f"## kselftest on {title}: {'FAIL' if failed or errors else 'PASS'}",
        "",
        f"Kernel `{kernel}`: {passed} passed, {len(failed) + len(errors)} failed, {skipped} skipped.",
        "",
        "| Collection | Result | Passed | Time |",
        "|---|---|--:|--:|",
    ]
    for name, _, reason in planned:
        if reason:
            out.append(f"| `{name}` | not run: {reason} | | |")
            continue
        count = ""
        if name in errors:
            cell = f"ERROR: {errors[name]}"
        elif name in results:
            ran = [r for r in results[name] if r.status != "skip"]
            ok = sum(r.status == "pass" for r in ran)
            cell = "FAIL" if ok < len(ran) else "PASS" if ran else "SKIP"
            count = f"{ok}/{len(ran)}"
            if len(ran) < len(results[name]):
                count += f", {len(results[name]) - len(ran)} skipped"
        else:
            cell = "not reached"
        time_ = f"{int(durations[name])}s" if name in durations else ""
        out.append(f"| `{name}` | {cell} | {count} | {time_} |")

    for result in failed:
        summary = f"{result.status.upper()} <code>{result.collection}: {result.name}</code> {result.reason}"
        out += ["", f"<details><summary>{summary}</summary>", "", "```text", *result.log[-60:], "```", "</details>"]
    return "\n".join(out) + "\n"


def _run_collection(shell, path, name, entry, tests):
    excluded = entry.get("exclude", {})
    for test in excluded:
        shell.run_check(f"grep -vxF '{name}:{test}' {path}/kselftest-list.txt > {path}/list; mv {path}/list {path}/kselftest-list.txt")
    for compatible in entry.get("ignore_compatibles", []):
        shell.run_check(f"echo {compatible} >> {path}/{name}/compatible_ignore_list")
    skipped = [Result(name, test, "skip", reason) for test, reason in excluded.items()]
    if len(excluded) == len(tests):
        return skipped, []

    timeout = entry.get("timeout", DEFAULT_TIMEOUT)
    override = f" -o {timeout}" if "timeout" in entry else ""
    output = shell.run(
        f"cd {path} && ./run_kselftest.sh -c {name}{override} 2>&1",
        timeout=len(tests) * timeout + 120,
        decodeerrors="replace",
    )[0]
    return parse_ktap(output) + skipped, output


def run(shell, path, catalog, directory, title, kernel, only=None):
    """Run the collections of catalog of the kselftest package at path, report.

    The report goes to ``directory/summary.md`` and the GitHub job summary, the
    output of each collection and the dmesg to ``directory/logs``. Failed tests
    are reported, not raised.

    :param shell: Labgrid ShellDriver of the board.
    :param path: Directory of the unpacked kselftest package on the board.
    :param only: Run only these collections.
    """
    tests = {}
    for line in shell.run_check(f"cat {path}/kselftest-list.txt"):
        collection, _, test = line.strip().partition(":")
        tests.setdefault(collection, []).append(test)
    planned = plan(catalog, set(tests), only)
    (directory / "logs").mkdir(parents=True, exist_ok=True)
    results, errors, durations = {}, {}, {}

    def report():
        text = markdown(title, kernel, planned, results, errors, durations)
        (directory / "summary.md").write_text(text)
        return text

    shell.run("dmesg -n 4")
    alive = True
    try:
        for name, entry, reason in planned:
            if reason:
                continue
            logger.info("kselftest: running %s", name)
            start = time.monotonic()
            try:
                results[name], output = _run_collection(shell, path, name, entry, tests[name])
            except (TIMEOUT, EOF, OSError):
                errors[name] = "did not complete"
                shell.console.sendcontrol("c")
                try:
                    shell.run("true", timeout=30)
                except (TIMEOUT, EOF, OSError):
                    errors[name] = "did not complete, the board does not answer"
                    alive = False
                    break
                continue
            finally:
                durations[name] = time.monotonic() - start
            (directory / "logs" / f"{name.replace('/', '_')}.log").write_text("\n".join(output) + "\n")
            report()
    finally:
        if alive:
            dmesg = shell.run("dmesg", timeout=120, decodeerrors="replace")[0]
            (directory / "logs" / "dmesg.log").write_text("\n".join(dmesg) + "\n")
        text = report()
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as f:
                f.write(text)
        logger.info("kselftest report in %s", directory)
    return text
