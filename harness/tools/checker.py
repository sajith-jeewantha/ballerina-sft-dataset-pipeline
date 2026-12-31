"""Checks an answer's code: compiles it, and runs the tests it contains.

Running a test executes model-written code, so tests run in the same sandbox as the agents' shell: no internet, no
keys, and writes only to a temporary folder. An answer about a GitHub project is checked on a copy of that project.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
from collections import defaultdict
from pathlib import Path
from typing import IO, Any

import tomllib

import requests
from sftgen import markdown as md
from sftgen.validate.answer_check import FILE_HEADER_RE, CodeCheck
from sftgen.validate.bal_compiler import ERROR_RE, UNRESOLVED_RE, BalCompiler, parse_errors, test_failures

from store import Refused

PATH = r"[\w.-]+(?:/[\w.-]+)*\.(?:bal|toml)"
LABEL_RE = re.compile(rf"^\W*`({PATH})`")                     # **`tests/main_test.bal`**, the published style
TEST_RE = re.compile(r"@test:Config\b[^;]*?\bfunction\s+(\w+)", re.S)
IMPORT_RE = re.compile(r"^\s*import\s+([\w']+)/([\w.']+)", re.M)
PASSING_RE = re.compile(r"^\s*(\d+) passing", re.M)
# a package or Java library that isn't on this computer, or a package not compiled here yet
MISSING_RE = re.compile(rf"{UNRESOLVED_RE.pattern}|cannot resolve|failed to compile|from its BIR|cache-[^\n]*Operation not permitted", re.I)
SKIP = {"target", "node_modules", ".git"}                      # build output, not the project's own files
MAX_ARCHIVE, MAX_PROJECT = 600_000_000, 30_000_000


def files_in(answer: str) -> tuple[dict[str, str], list[str]]:
    """The answer's files by path, and its Ballerina blocks that have no path."""
    files, loose, lines = {}, [], answer.splitlines()
    for fence in md.iter_fences(answer):
        code = fence.code.strip("\n")
        if fence.lang not in ("ballerina", "toml") or not code.strip():
            continue
        first = FILE_HEADER_RE.match(code.lstrip().splitlines()[0])
        above = next((x for x in reversed(lines[:fence.start_line]) if x.strip()), "")
        label = first or LABEL_RE.match(above)
        if label:
            files[label.group(1)] = code + "\n"
        elif fence.lang == "ballerina":
            loose.append(code)
    return files, loose


def is_test(path: str) -> bool:
    return "tests" in path.split("/")[:-1] and path.endswith(".bal")


class Checker:
    def __init__(self, compiler: BalCompiler, code_tasks: list[str], root: Path, data: Path, secrets: list[Path]) -> None:
        self.compiler, self.code_tasks, self.projects = compiler, code_tasks, data / "projects"
        self.srt = root / "harness" / "node_modules" / "@anthropic-ai" / "sandbox-runtime" / "dist" / "cli.js"
        self.secrets = [str(p) for p in (*secrets, Path.home() / ".ssh", Path.home() / ".aws", Path.home() / ".config" / "gh")]
        self.locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.ports = threading.Lock()                           # programs that run may use the same local port, such as 9090
        self.downloads = threading.Lock()                       # two downloads at once can damage Ballerina's package cache

    # -- answers ----------------------------------------------------------- #
    def check(self, answer: str, task_type: str, project: dict[str, Any] | None = None) -> CodeCheck:
        files, loose = files_in(answer)
        total = len(files) + len(loose)
        bad = [p for p in files if ".." in p.split("/")]
        if bad:
            return self.fail("compile", total, f"The path {bad[0]} leaves the package.")
        if not any(p.endswith(".bal") for p in files) and not loose:
            return CodeCheck("fail", "missing_code") if task_type in self.code_tasks else CodeCheck("no_code")
        if task_type != "explain" and any("@test:Config" in code for code in loose):
            return self.fail("test", total, "Put the file's path in bold on the line above each code block, such as **`main.bal`** and "
                             "**`tests/main_test.bal`**, so the tests can be run.")
        if project:
            if project["task"] == "explain":
                return CodeCheck("no_code")                     # it quotes the project; there is nothing new to build
            return self.check_project(files, total, project)
        errors, tested = [], False
        if files:
            files = {p: t for p, t in files.items() if p != "Ballerina.toml" or "[package]" in t}
            if not any(p.endswith(".bal") and not is_test(p) for p in files):
                files["main.bal"] = "public function main() {\n}\n"
            built = self.compiler.build_package(files)          # never runs code; downloads missing packages
            if built.status == "timeout":
                return CodeCheck("fail", "timeout", "compile", total, sorted(files))
            errors += built.errors if built.status == "error" else []
            if not errors and any(TEST_RE.search(t) for p, t in files.items() if is_test(p)):
                with tempfile.TemporaryDirectory(prefix="baltest-") as tmp:
                    package = Path(tmp).resolve() / "package"
                    write(package, {"Ballerina.toml": '[package]\norg = "sftgen"\nname = "answer"\nversion = "0.1.0"\n', **files})
                    if result := self.run_tests(package, total, sorted(files)):
                        return result
                tested = True
        for n, code in enumerate(loose, 1):
            built = self.compiler.compile(code)
            if built.status == "timeout":
                return CodeCheck("fail", "timeout", "compile", total)
            errors += [{**e, "block": n} for e in built.errors] if built.status == "error" else []
        kind = "test" if tested else "compile"
        return CodeCheck("fail" if errors else "pass", "compile" if errors else "", kind, total, sorted(files), errors)

    @staticmethod
    def fail(reason: str, blocks: int, message: str) -> CodeCheck:
        return CodeCheck("fail", reason, blocks=blocks, message=message)

    def run_tests(self, package: Path, blocks: int, paths: list[str], only: list[str] | None = None) -> CodeCheck | None:
        """None when at least one test ran and all passed."""
        with self.ports:
            code, out = self.bal(package, ["test", "--offline", *(["--tests", ",".join(only)] if only else [])], 180)
        if code is None:
            return CodeCheck("fail", "timeout", "test", blocks, paths)
        if code != 0:
            errors = parse_errors(out, with_file=True) if ERROR_RE.search(out) else test_failures(out)
            if not errors:
                return self.fail("test", blocks, "`bal test` failed:\n" + tail(out))
            return CodeCheck("fail", "test", "test", blocks, paths, errors)
        if not sum(map(int, PASSING_RE.findall(out))):
            return self.fail("test", blocks, "No test ran. Mark each test function with `@test:Config {}` in a file under `tests/`.")
        return None

    # -- GitHub projects --------------------------------------------------- #
    def project(self, codebase: dict[str, Any]) -> dict[str, Any]:
        """Downloads the project once, checks that it builds unchanged, and says where it is."""
        key = re.sub(r"[^\w.-]+", "__", f"{codebase['repo']}@{codebase['ref']}:{codebase['path']}")
        home, note = self.projects / key, self.projects / f"{key}.json"
        with self.locks[key]:
            if not note.is_file():
                shutil.rmtree(home, ignore_errors=True)       # only an unfinished download has no note
                found, commit, error = True, "", ""
                try:
                    commit = download(codebase, home)
                except Refused as exc:
                    found, error = False, str(exc)
                if found and (broken := self.build(home / codebase["path"], home / ".needs")):
                    error = f"It doesn't build unchanged:\n{broken}"
                note.write_text(json.dumps({"found": found, "commit": commit, "error": error}), encoding="utf-8")
        return {"folder": str(home), "package": str(home / codebase["path"]), **json.loads(note.read_text(encoding="utf-8"))}

    def check_project(self, files: dict[str, str], blocks: int, project: dict[str, Any]) -> CodeCheck:
        if not files:
            return self.fail("missing_code", blocks, "Give each new or changed file in full, with its path in bold on the line above, "
                             "such as **`tests/service_test.bal`**.")
        original = Path(project["package"])
        with tempfile.TemporaryDirectory(prefix="balproject-") as tmp:
            package = Path(tmp).resolve() / "package"
            shutil.copytree(original, package)
            write(package, files)
            if project["task"] == "upgrade" and self.older(package):
                return self.fail("compile", blocks, "The upgrade must include the whole **`Ballerina.toml`** with "
                                 f'`distribution = "{self.compiler.version}"`.')
            needs = Path(tmp) / "needs"
            shutil.copytree(Path(project["folder"]) / ".needs", needs)
            if error := self.build(package, needs, in_place=True):
                return self.fail("compile", blocks, "The project does not compile with this answer:\n" + error)
            tests = [name for p, t in files.items() if is_test(p) for name in TEST_RE.findall(t)]
            if tests and (result := self.run_tests(package, blocks, sorted(files), tests)):
                return result
        return CodeCheck("pass", "", "test" if tests else "compile", blocks, sorted(files))

    def older(self, package: Path) -> bool:
        about = tomllib.loads((package / "Ballerina.toml").read_text(encoding="utf-8")).get("package", {})
        number = lambda v: [int(n) for n in re.findall(r"\d+", str(v))[:2]]  # noqa: E731
        return number(about.get("distribution", "")) < number(self.compiler.version)

    def run(self, code: str) -> dict[str, Any]:
        """Runs a small program in the sandbox and returns what it printed."""
        with tempfile.TemporaryDirectory(prefix="balrun-") as tmp:
            package = Path(tmp).resolve() / "package"
            write(package, {"Ballerina.toml": '[package]\norg = "sftgen"\nname = "program"\nversion = "0.1.0"\n', "main.bal": code + "\n"})
            if error := self.build(package, Path(tmp) / "needs", in_place=True):
                return {"compiled": False, "output": error}
            with self.ports:
                status, out = self.bal(package, ["run", "--offline"], 60)
        if status is None:
            return {"compiled": True, "output": "Stopped after 60 seconds."}
        shown = "\n".join(x for x in out.splitlines() if not x.startswith(("WARNING", "Picked up")))
        return {"compiled": True, "exit_code": status, "output": shown.split("Running executable\n")[-1].strip()[:6000]}

    def build(self, package: Path, needs: Path, in_place: bool = False) -> str:
        """Compiles the project and its tests in the sandbox without running them. Returns the errors, or an empty text.

        `needs` keeps the package versions and Java libraries between builds."""
        needs.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="balbuild-") as tmp:
            copy = package
            if not in_place:
                copy = Path(tmp).resolve() / "package"
                shutil.copytree(package, copy)
            toml = copy / "Ballerina.toml"
            # `cloud = "docker"` would build a container image as well.
            toml.write_text(re.sub(r"(?m)^\s*cloud\s*=.*$", "", toml.read_text(encoding="utf-8")), encoding="utf-8")
            if (needs / "Dependencies.toml").is_file():
                shutil.copy(needs / "Dependencies.toml", copy)
            if (needs / "platform-libs").is_dir():
                shutil.copytree(needs / "platform-libs", copy / "target" / "platform-libs", dirs_exist_ok=True)
            command = ["build", "--offline"]                    # compiles the tests too, and runs nothing
            code, out = self.bal(copy, command, 180)
            if code and MISSING_RE.search(out):
                self.pull(copy)
                code, out = self.bal(copy, command, 180)
            if (copy / "Dependencies.toml").is_file():
                shutil.copy(copy / "Dependencies.toml", needs)
            if (copy / "target" / "platform-libs").is_dir():
                shutil.copytree(copy / "target" / "platform-libs", needs / "platform-libs", dirs_exist_ok=True)
        if code is None:
            return "The build timed out."
        if code == 0:
            return ""
        return "\n".join(f"- {e.get('file') or 'project'}:{e['line'] or ''} {e['message']}" for e in parse_errors(out, with_file=True)[:8]) or tail(out)

    def pull(self, package: Path) -> None:
        """Downloads the packages a project imports and its Java libraries. This needs the internet, so it happens outside the sandbox, on a
        throwaway package that has the project's import lines and package versions and none of its code."""
        about = tomllib.loads((package / "Ballerina.toml").read_text(encoding="utf-8"))
        own = about.get("package", {})
        found = {f"{org}/{name}" for path in package.rglob("*.bal") for org, name in IMPORT_RE.findall(path.read_text(encoding="utf-8", errors="replace"))}
        wanted = sorted(m for m in found if not m.startswith("ballerina/lang.") and
                        (m.split("/")[0] != own.get("org") or m.split("/")[1].split(".")[0] != str(own.get("name", "")).split(".")[0]))
        lines = ["[package]", 'org = "balforge"', 'name = "pull"', 'version = "0.1.0"']
        for d in about.get("dependency", []):
            lines += ["", "[[dependency]]", *(f"{k} = {json.dumps(d[k])}" for k in ("org", "name", "version", "repository") if isinstance(d.get(k), str))]
        for java, platform in about.get("platform", {}).items():
            for d in platform.get("dependency", []) if isinstance(platform, dict) else []:
                if isinstance(d.get("groupId"), str):          # from Maven; a library in the project itself has only a path
                    lines += ["", f"[[platform.{java}.dependency]]", *(f"{k} = {json.dumps(d[k])}" for k in ("groupId", "artifactId", "version") if isinstance(d.get(k), str))]
        with tempfile.TemporaryDirectory(prefix="balpull-") as tmp:
            write(Path(tmp), {"Ballerina.toml": "\n".join(lines) + "\n",
                              "main.bal": "".join(f"import {m} as _;\n" for m in wanted) + "public function main() {\n}\n"})
            if (package / "Dependencies.toml").is_file():
                shutil.copy(package / "Dependencies.toml", tmp)
            try:
                with self.downloads:
                    subprocess.run([self.compiler.cfg.bal_path, "build"], cwd=tmp, capture_output=True, timeout=300, env=self.compiler._env())
            except subprocess.TimeoutExpired:
                return                                          # the sandboxed build then says what is missing
            if (libraries := Path(tmp) / "target" / "platform-libs").is_dir():
                shutil.copytree(libraries, package / "target" / "platform-libs", dirs_exist_ok=True)

    # -- the sandbox ------------------------------------------------------- #
    def bal(self, package: Path, args: list[str], timeout: int) -> tuple[int | None, str]:
        with tempfile.TemporaryDirectory(prefix="balsandbox-") as tmp:
            home = Path(tmp).resolve()
            temp = home / "tmp"
            temp.mkdir()
            rules = home / "rules.json"
            rules.write_text(json.dumps({
                "network": {"allowedDomains": [], "deniedDomains": [], "allowLocalBinding": True},
                "filesystem": {"denyRead": self.secrets, "allowWrite": [str(package), str(temp)], "denyWrite": []}}), encoding="utf-8")
            # Java ignores TMPDIR, and Ballerina's HTTPS client unpacks a library into Java's temporary folder.
            env = {**self.compiler._env(), "TMPDIR": str(temp), "JAVA_TOOL_OPTIONS": f"-Djava.io.tmpdir={temp}"}
            command = shlex.join([self.compiler.cfg.bal_path, *args])
            p = subprocess.Popen([os.environ.get("DATASET_NODE") or "node", str(self.srt), "--settings", str(rules), "-c", command],
                                 cwd=package, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
                return None, ""
            return p.returncode, out


def write(folder: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")


def tail(out: str) -> str:
    return "\n".join([x.rstrip() for x in out.splitlines() if x.strip() and not x.startswith(("WARNING", "Picked up"))][-12:])[-1500:]


def download(codebase: dict[str, Any], home: Path) -> str:
    """Unpacks the project's folder from GitHub's archive, and returns the commit it came from."""
    repo, ref, inside = codebase["repo"], codebase["ref"], codebase["path"].strip("/")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[\w./-]+", ref) or ".." in f"{repo}/{ref}/{inside}".split("/"):
        raise Refused(f"{repo} at {ref} is not a GitHub project address.")
    size = 0
    with tempfile.TemporaryFile() as data:
        fetch(f"https://codeload.github.com/{repo}/tar.gz/{ref}", repo, data)
        with tarfile.open(fileobj=data, mode="r:gz") as archive:
            for member in archive:
                path = member.name.split("/", 1)[1] if "/" in member.name else ""
                if not member.isfile() or inside and not path.startswith(f"{inside}/") or SKIP & set(path.split("/")[:-1]):
                    continue
                size += member.size
                if size > MAX_PROJECT:
                    raise Refused(f"The project in {repo} is too large.")
                member.name = path
                try:
                    archive.extract(member, home, filter="data")
                except tarfile.FilterError as exc:
                    raise Refused(f"{repo} has an unsafe file path in its archive.") from exc
            commit = archive.pax_headers.get("comment", "")
    if not (home / inside / "Ballerina.toml").is_file():
        raise Refused(f"{repo} has no Ballerina project at '{inside or '.'}' any more.")
    return commit


def fetch(url: str, repo: str, into: IO[bytes]) -> None:
    with requests.get(url, stream=True, timeout=60) as page:
        if page.status_code == 404:
            raise Refused(f"{repo} is no longer on GitHub at that version.")
        if page.status_code != 200:
            raise RuntimeError(f"GitHub answered with status {page.status_code} for {repo}. Try again later.")
        for part in page.iter_content(1 << 20):
            into.write(part)
            if into.tell() > MAX_ARCHIVE:
                raise Refused(f"{repo} is too large to download.")
    into.seek(0)
