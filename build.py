from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT_DIR = Path(__file__).parent.resolve()
PLUGIN_PROJECT_DIR = ROOT_DIR / "cjc-plugin"
OUTPUT_DIR = ROOT_DIR / "output"
PLUGIN_BUILD_DIR = OUTPUT_DIR / "cjc-plugin"
SDK_VERSIONS_FILE = ROOT_DIR / "VERSION"


def load_sdk_versions(path: Path) -> tuple[tuple[str, ...], str]:
    versions = tuple(line.strip() for line in path.read_text().splitlines() if line.strip())
    if (not versions or len(set(versions)) != len(versions)
            or any(not version.isascii() or not version.isdecimal() for version in versions)):
        raise ValueError(f"{path} must contain unique numeric hotfix API versions, one per line")
    return versions, versions[-1]


SDK_VERSIONS, DEFAULT_SDK_VERSION = load_sdk_versions(SDK_VERSIONS_FILE)


def run_command(command: list[object], cwd: Path | None = None, env=None) -> None:
    command = [str(part) for part in command]
    print(command)
    try:
        subprocess.run(command, check=True, cwd=cwd, env=env)
    except subprocess.CalledProcessError as error:
        print(f"Error: command failed with exit code {error.returncode}")
        sys.exit(error.returncode)


def run_command_result(
    command: list[object],
    cwd: Path | None = None,
    env=None,
    *,
    combine_output: bool = False,
    stream_output: bool = False,
) -> subprocess.CompletedProcess:
    command = [str(part) for part in command]
    print(command, flush=True)
    stderr = subprocess.STDOUT if combine_output else (None if stream_output else subprocess.PIPE)
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdout=None if stream_output else subprocess.PIPE,
        stderr=stderr,
        text=True,
    )


def require_tool(tool: str, env) -> None:
    if shutil.which(tool, path=env.get("PATH")) is None:
        print(f"{tool} is not found in PATH.")
        sys.exit(1)


def cjc_is_darwin(env) -> bool:
    result = subprocess.run(
        ["cjc", "-v"], check=True, capture_output=True, text=True, env=env
    )
    return "darwin" in (result.stdout + result.stderr).lower()


def plugin_path(env) -> Path:
    suffix = ".dylib" if cjc_is_darwin(env) else ".so"
    return PLUGIN_BUILD_DIR / f"libhotfix-plugin{suffix}"


def cjpm_target_dir() -> Path:
    return PLUGIN_BUILD_DIR / "cjpm-target"


def cjpm_profile_dir(args) -> Path:
    profile = "debug" if args.build_type == "debug" else "release"
    return cjpm_target_dir() / profile


def cjpm_artifact_path(args, env) -> Path:
    suffix = ".dylib" if cjc_is_darwin(env) else ".so"
    return cjpm_profile_dir(args) / "hotfixplugin" / f"libhotfixplugin{suffix}"


def clean() -> None:
    if OUTPUT_DIR.exists():
        print(f"Cleaning {OUTPUT_DIR}...")
        shutil.rmtree(OUTPUT_DIR)
    else:
        print("Nothing to clean.")


def build_plugin_artifact(args, env) -> None:
    PLUGIN_BUILD_DIR.mkdir(parents=True, exist_ok=True)
    command: list[object] = [
        "cjpm",
        "build",
        "--sdk",
        "-j",
        "4",
        "--target-dir",
        cjpm_target_dir(),
    ]
    if args.build_type == "debug":
        command.append("-g")
    run_command(command, cwd=PLUGIN_PROJECT_DIR, env=env)

    artifact = cjpm_artifact_path(args, env)
    if not artifact.exists():
        print(f"cjpm build finished but artifact was not found: {artifact}")
        sys.exit(1)
    destination = plugin_path(env)
    shutil.copy2(artifact, destination)
    print(f"Built: {destination}")


def run_plugin_unit_tests(args, env) -> None:
    result = run_command_result(
        ["cjpm", "test", "--sdk", "-j", "4", "--no-color", "--target-dir", cjpm_target_dir()],
        cwd=PLUGIN_PROJECT_DIR,
        env=env,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        sys.exit(result.returncode)


def normalize_text(text: str) -> list[str]:
    return [line.rstrip() for line in text.rstrip("\n").splitlines()]


def parse_filter_tests(filter_tests: str | None) -> set[str] | None:
    if not filter_tests:
        return None
    return {test.strip() for test in filter_tests.split(",") if test.strip()}


def test_matches_filter(test_file: Path, filter_tests: set[str] | None) -> bool:
    return filter_tests is None or test_file.name in filter_tests or test_file.stem in filter_tests


def cleanup_plugin_test_outputs(test_data_dir: Path) -> None:
    for path in test_data_dir.glob("*_CHIR"):
        if path.is_dir():
            shutil.rmtree(path)
    for pattern in ("*.cjo", "*.cjo.flag", "*.chir", "main"):
        for path in test_data_dir.glob(pattern):
            path.unlink()


def cleanup_hotfix_lib(test_data_dir: Path) -> None:
    for name in ("hotfix.a", "hotfix.cjo"):
        path = test_data_dir / "lib" / name
        if path.is_file():
            path.unlink()


def read_exclusions(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    return {name for line in path.read_text().splitlines()
            if (name := line.split("#", 1)[0].strip())}


def version_excluded_tests(test_root: Path, version: str, mode: str | None = None) -> set[str]:
    directory = test_root / version
    files = [directory / "exclude_list"]
    if mode:
        files.append(directory / f"exclude_list.{mode}")
    excluded = set().union(*(read_exclusions(path) for path in files))
    return excluded


def plugin_excluded_tests(test_root: Path, mode: str, version: str) -> set[str]:
    # Preserve the existing global lists' mode-specific meaning.
    excluded = set()
    if mode != "throw-stub":
        excluded = read_exclusions(test_root / ("exclude_list.stub" if mode == "stub" else "exclude_list"))
    return excluded | version_excluded_tests(test_root, version, mode)


def run_plugin_functional_tests_at_level(args, compile_level: str, env) -> list[str]:
    failed_tests: list[str] = []
    test_data_dir = PLUGIN_PROJECT_DIR / "test" / "functional" / "tests_data"
    test_env = env.copy()
    throw_stub = args.run_tests == "throw-stub"
    expected_extension = "expected.stub" if args.run_tests == "stub" else "expected"

    print("Building patchable hotfix lib")
    run_command(
        ["cjc", "-p", "hotfix", "--output-type=staticlib", "-o", "hotfix.a"],
        cwd=test_data_dir / "lib",
        env=test_env,
    )

    filter_tests = parse_filter_tests(args.filter_tests)
    all_test_files = sorted(test_data_dir.glob("*.cj"))
    if filter_tests:
        available = {path.name for path in all_test_files} | {path.stem for path in all_test_files}
        missing = filter_tests - available
        if missing:
            print(f"Fail. Unknown tests in --filter-tests: {','.join(sorted(missing))}")
            cleanup_hotfix_lib(test_data_dir)
            return sorted(missing)

    excluded = plugin_excluded_tests(test_data_dir.parent, args.run_tests, args.version)
    test_files = [
        path
        for path in all_test_files
        if test_matches_filter(path, filter_tests)
           and path.name not in excluded
           and path.stem not in excluded
    ]

    for path in all_test_files:
        if test_matches_filter(path, filter_tests) and (path.name in excluded or path.stem in excluded):
            print(f"Skipped {path.name} (SDK {args.version} exclusion)")

    for test_file in test_files:
        print(f"Test file: {test_file.name}")
        expected_files = []
        if not throw_stub:
            expected_files = sorted(test_data_dir.rglob(f"{test_file.name}.{expected_extension}"))
            if not expected_files:
                print(f"Fail. File {test_file.name}.{expected_extension} was not found")
                failed_tests.append(test_file.name)
                continue

        cleanup_plugin_test_outputs(test_data_dir)
        test_env["HOTFIX_STUB_MAP_FILE"] = f"{test_file.name}.stub.map"
        compile_result = run_command_result(
            [
                "cjc",
                f"-{compile_level}",
                test_file.name,
                "lib/hotfix.a",
                "--import-path",
                "lib",
                "--plugin",
                plugin_path(test_env),
                "--dump-chir",
            ],
            cwd=test_data_dir,
            env=test_env,
            stream_output=True,
        )
        if compile_result.returncode != 0:
            if compile_result.stdout:
                print(compile_result.stdout, end="")
            if compile_result.stderr:
                print(compile_result.stderr, end="", file=sys.stderr)
            failed_tests.append(test_file.name)
            continue

        run_result = run_command_result([test_data_dir / "main"], cwd=test_data_dir, env=test_env)
        if throw_stub:
            output = run_result.stdout + run_result.stderr
            cleanup_plugin_test_outputs(test_data_dir)
            if run_result.returncode == 1 and "Exception: should not reach here" in output.splitlines():
                print("Passed (expected exception)")
            else:
                print(f"Fail. Expected Exception: should not reach here with exit status 1; "
                      f"got exit status {run_result.returncode}\n{output}")
                failed_tests.append(test_file.name)
            continue
        if run_result.stderr:
            print(run_result.stderr, end="", file=sys.stderr)
        if run_result.returncode != 0:
            if run_result.stdout:
                print(run_result.stdout, end="")
            failed_tests.append(test_file.name)
            continue

        actual = run_result.stdout
        expected = expected_files[0].read_text()
        cleanup_plugin_test_outputs(test_data_dir)
        if normalize_text(actual) == normalize_text(expected):
            print("Passed")
        else:
            print(f"Differs\nActual\n{actual}\nExpected\n{expected}")
            failed_tests.append(test_file.name)

    cleanup_hotfix_lib(test_data_dir)
    return failed_tests


def build_plugin(args) -> None:
    env = os.environ.copy()
    env["HOTFIX_VERSION"] = args.version
    require_tool("cjc", env)
    require_tool("cjpm", env)
    env["HOTFIX_STUB_TEST"] = "true" if args.run_tests == "stub" else "false"
    if args.run_tests:
        env.setdefault("HOTFIX_PATCH_ALL", "true" if args.run_tests == "throw-stub" else "false")
    if args.run_tests == "throw-stub":
        env["HOTFIX_GEN_THROW_STUBS"] = "true"
    else:
        env.setdefault("HOTFIX_GEN_THROW_STUBS", "false")
    stdx_path = Path(env["CANGJIE_STDX_PATH"])
    lib_path_var = "DYLD_LIBRARY_PATH" if cjc_is_darwin(env) else "LD_LIBRARY_PATH"
    env[lib_path_var] = os.pathsep.join(filter(None,
        (
            str(PLUGIN_BUILD_DIR),
            str(cjpm_artifact_path(args, env).parent),
            str(stdx_path),
            env.get(lib_path_var, ""),
        )
    ))

    build_plugin_artifact(args, env)
    if not args.run_tests:
        return

    print("------------------------------------------------\nRunning unit tests...\n------------------------------------------------")
    run_plugin_unit_tests(args, env)
    if args.run_tests == "stub" and cjc_is_darwin(env):
        print("Skipping stub functional tests on macOS: custom-annotation metadata is unavailable.")
        return
    failed_tests: list[str] = []
    for compile_level in args.test_compile_level:
        print(
            "------------------------------------------------\n"
            f"Running plugin functional tests in {args.run_tests} mode with -{compile_level}\n"
            "------------------------------------------------"
        )
        failed_tests.extend(
            f"{compile_level}: {test}"
            for test in run_plugin_functional_tests_at_level(args, compile_level, env)
        )
    report_test_results(failed_tests)


def report_test_results(failed_tests: list[str]) -> None:
    if failed_tests:
        print("Failed tests:")
        for test in failed_tests:
            print(f"  {test}")
        sys.exit(1)
    print("All tests passed")


def add_plugin_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--version", choices=SDK_VERSIONS, default=DEFAULT_SDK_VERSION,
                        help=f"Hotfix SDK API version, independent of compiler/CHIR versions (default: {DEFAULT_SDK_VERSION})")
    parser.add_argument(
        "-t",
        "--build-type",
        choices=["debug", "release"],
        default="debug",
        help="Build configuration (default: debug)",
    )
    parser.add_argument(
        "--filter-tests",
        help="Comma-separated functional test names; requires --run-tests",
    )
    parser.add_argument(
        "--test-compile-level",
        nargs="+",
        choices=["O0", "O1", "O2"],
        default=["O0", "O1", "O2"],
        help="Compiler optimization levels for functional tests (default: O0 O1 O2)",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and test the Cangjie hotfix tools")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plugin_parser = subparsers.add_parser("build-plugin", help="Build the Cangjie plugin")
    add_plugin_build_options(plugin_parser)
    plugin_parser.add_argument(
        "--run-tests",
        choices=["normal", "stub", "throw-stub"],
        help="Run unit tests and functional tests in normal, stub, or throw-stub mode",
    )

    subparsers.add_parser("clean", help="Remove all build artifacts")
    args = parser.parse_args()
    if args.command != "clean" and args.filter_tests and not args.run_tests:
        parser.error("--filter-tests requires --run-tests")

    if args.command != "clean":
        global PLUGIN_BUILD_DIR
        PLUGIN_BUILD_DIR = OUTPUT_DIR / args.version / "cjc-plugin"

    if args.command == "clean":
        clean()
    elif args.command == "build-plugin":
        build_plugin(args)


if __name__ == "__main__":
    main()
