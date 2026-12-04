"""Check the progress decoder against the Nix CLI installed in the test VM."""

import os
import subprocess
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

from selfprivacy_api.jobs.nix_progress import NixProgress


def nix(*args):
    return subprocess.run(
        ["nix", *args], capture_output=True, text=True, check=True, timeout=60
    )


def snapshots(stderr):
    progress = NixProgress()
    for message in stderr.splitlines():
        progress.feed(message)
        yield progress.snapshot()[1]
    assert not progress.incomplete


def test_local_build_progress():
    shell = Path("/bin/sh").resolve()
    expr = f"""
      derivation {{
        name = "progress-test-{uuid4().hex}";
        system = builtins.currentSystem;
        builder = "${{builtins.storePath "{shell.parent.parent}"}}/bin/{shell.name}";
        args = [ "-c" "echo ok > $out" ];
      }}
    """
    result = nix(
        "build",
        "--no-link",
        "--impure",
        "--option",
        "substituters",
        "",
        "--log-format",
        "internal-json",
        "--expr",
        expr,
    )
    counts = list(snapshots(result.stderr))
    assert any(c.get("builds_total") == 1 and c["builds"] == 0 for c in counts)
    assert counts[-1]["builds"] == 1


def test_binary_cache_download_progress(tmp_path):
    payload = tmp_path / "payload"
    payload.write_bytes(os.urandom(256 * 1024))
    cache = tmp_path / "cache"
    path = nix(
        "store", "add-file", "--store", cache.as_uri(), str(payload)
    ).stdout.strip()

    handler = partial(SimpleHTTPRequestHandler, directory=cache)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = nix(
                "copy",
                "--from",
                f"http://127.0.0.1:{server.server_port}",
                "--to",
                f"local?root={tmp_path / 'store'}",
                "--no-check-sigs",
                "--log-format",
                "internal-json",
                path,
            )
        finally:
            server.shutdown()
            thread.join()

    counts = list(snapshots(result.stderr))
    assert any(c.get("bytes_total", 0) > 0 for c in counts)
    (archive,) = (cache / "nar").iterdir()
    assert (
        counts[-1]["bytes"] == counts[-1]["bytes_total"] >= archive.stat().st_size > 0
    )
