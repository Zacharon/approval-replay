"""One running adapter process, spoken to in JSON lines."""
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import tempfile
from threading import Thread

from conformance.process import Tree

CRASH_WAIT = 10  # seconds for the output of a killed adapter to end
KIT_ROOT = str(Path(__file__).resolve().parent.parent)


class AdapterError(Exception):
    """The adapter crashed, hung or broke the protocol, so the gate was not judged."""


def child_environment():
    env = dict(os.environ, PYTHONUTF8="1")
    # Lets a Python adapter import conformance.adapter wherever the file lives.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (env.get("PYTHONPATH"), KIT_ROOT) if p)
    return env


class Session:
    def __init__(self, command, timeout):
        self.timeout = timeout
        self.stderr = tempfile.TemporaryFile()
        program = shutil.which(command[0]) or command[0]
        if os.path.dirname(program):
            program = os.path.abspath(program)  # Windows does not start a relative path with "/".
        try:
            self.tree = Tree([program, *command[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=self.stderr, env=child_environment())
        except OSError as exc:
            self.stderr.close()
            raise AdapterError(f"could not start {command[0]}: {exc.strerror or exc}") from exc
        self.process = self.tree.process
        self.lines = Queue()
        self.complaint = None
        self.crashed = False
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def ask(self, op, **fields):
        self.send(op, **fields)
        return self.receive(op)

    def send(self, op, **fields):
        if not self.lines.empty():
            line = self.lines.get()
            if line is not None:
                raise AdapterError(f"before {op}, the adapter sent a line nobody asked for: {line[:80]!r}")
            self.lines.put(None)  # It has exited. Leave that for receive to find.
        try:
            self.process.stdin.write(json.dumps({"op": op, **fields}).encode() + b"\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise AdapterError(f"the adapter had exited before {op}{self._last_words()}") from exc

    def receive(self, op):
        try:
            line = self.lines.get(timeout=self.timeout)
        except Empty:
            raise AdapterError(f"no reply to {op} within {self.timeout} seconds") from None
        if line is None:
            raise AdapterError(f"the adapter exited during {op}{self._last_words()}")
        if not line.endswith(b"\n"):
            raise AdapterError(f"the adapter exited in the middle of its reply to {op}{self._last_words()}")
        try:
            reply = json.loads(line)
        except ValueError:
            reply = None
        if type(reply) is not dict:
            raise AdapterError(f"the reply to {op} was not a JSON object: {line[:80]!r}")
        if "error" in reply:
            raise AdapterError(f"the adapter reported an error in {op}: {reply['error']}")
        if type(reply.get("ok")) is not bool:
            raise AdapterError(f'the reply to {op} has no true or false "ok"')
        return reply

    def _last_words(self):
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return ""
        self.stderr.seek(0)
        lines = self.stderr.read().decode("utf-8", "replace").strip().splitlines()
        return f": {lines[-1]}" if lines else ""

    def crash(self):
        """Stop the adapter without warning. Returns whether it is certain that it had no chance to save anything.

        Its stdin is still open here. Its output ends only when every process that could write to
        it is gone, so then none of them can have seen stdin close.
        """
        self.tree.kill()
        self.reader.join(timeout=CRASH_WAIT)
        self.crashed = not self.reader.is_alive()
        return self.crashed

    def close(self):
        """End this process.

        Returns a complaint if the adapter sent more than it was asked for, or ended by itself with
        an exit code other than 0. Its replies may then have come from something already broken.
        """
        if self.stderr.closed:
            return self.complaint
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            code = self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.tree.kill()
            self.process.wait()
            code = 0  # The kit stopped it, so the code says nothing about the adapter.
        self.tree.release()
        if code and not self.crashed:
            self.complaint = f"the adapter ended with exit code {code}{self._last_words()}"
        self.reader.join(timeout=5)
        if not self.lines.empty() and (line := self.lines.get()) is not None:
            self.complaint = f"the adapter sent a line nobody asked for: {line[:80]!r}"
        if not self.reader.is_alive():
            self.process.stdout.close()
        self.stderr.close()
        return self.complaint
