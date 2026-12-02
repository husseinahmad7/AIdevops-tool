import os
import subprocess
import signal
import threading
from pathlib import Path

from .errors import OpsError


class Commands:
    """Always argument vectors. Child output is never an exception message."""

    def run(
        self,
        args,
        *,
        input=None,
        stdin=None,
        cwd=None,
        env=None,
        timeout=300,
        stdout=None,
        combine_output=False,
    ):
        buffers = {"out": bytearray(), "err": bytearray()}
        truncated = {"out": False, "err": False}

        def drain(stream, key):
            while chunk := stream.read(65536):
                remaining = 8 * 1024**2 - len(buffers[key])
                buffers[key].extend(chunk[: max(remaining, 0)])
                truncated[key] |= len(chunk) > remaining
            stream.close()

        try:
            process = subprocess.Popen(
                [str(a) for a in args],
                stdin=(
                    stdin
                    if stdin is not None
                    else subprocess.PIPE if input is not None else subprocess.DEVNULL
                ),
                cwd=cwd,
                env=env,
                stdout=stdout if stdout is not None else subprocess.PIPE,
                stderr=subprocess.STDOUT if combine_output else subprocess.PIPE,
                start_new_session=True,
            )
            readers = []
            if not combine_output:
                readers.append(
                    threading.Thread(
                        target=drain, args=(process.stderr, "err"), daemon=True
                    )
                )
            if stdout is None:
                readers.append(
                    threading.Thread(
                        target=drain, args=(process.stdout, "out"), daemon=True
                    )
                )
            for reader in readers:
                reader.start()
            writer = None
            if input is not None:

                def write():
                    try:
                        process.stdin.write(input)
                        process.stdin.close()
                    except OSError:
                        pass

                writer = threading.Thread(target=write, daemon=True)
                writer.start()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise
            finally:
                for reader in readers:
                    reader.join(timeout=5)
                if writer:
                    writer.join(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OpsError(
                "command_unavailable", f"{Path(args[0]).name}: unavailable or timed out"
            ) from exc
        if process.returncode:
            raise OpsError(
                "command_failed",
                f"{Path(args[0]).name}: failed (exit {process.returncode}); child output withheld",
            )
        if truncated["out"]:
            raise OpsError(
                "output_limit", "Child output exceeded the 8 MiB capture limit"
            )
        return bytes(buffers["out"])

    def json(self, args, **kwargs):
        import json

        try:
            return json.loads(self.run(args, **kwargs))
        except ValueError as exc:
            raise OpsError("invalid_response", "Child returned invalid JSON") from exc


def private_environment(extra=None):
    result = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK"}
    }
    result.update(extra or {})
    return result
