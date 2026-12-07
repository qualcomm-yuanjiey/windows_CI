#!/usr/bin/env python3
"""
uart_console.py
===============
Talk to a board's UART shell through the Windows bridge server – no ADB
needed.  Input is typed via the command port (``uart_write``) and the board's
echo/output is read from the serial log port, so it works whenever the board
has a console on its UART (U-Boot, UEFI shell, initramfs, Linux login …).

Several boards can be opened at once; choose which one receives what you type.

Usage
-----
    # interactive shell on one board
    python client/uart_console.py --host 10.64.68.116 --device talos

    # several boards in one session – output is prefixed with the board name
    python client/uart_console.py --host 10.64.68.116 --device hamoa_evk --device talos

    # one-shot: run a command, print its output, exit 0 if --expect matched
    python client/uart_console.py --host 10.64.68.116 --device talos -c "uname -a"

    # one-shot returning the command's exit status on the board
    python client/uart_console.py --host 10.64.68.116 --device talos -c "test -e /dev/nvme0n1" --rc
    python client/uart_console.py --host 10.64.68.116 --device talos -c "cat /proc/version" \\
        --expect "Linux version" --timeout 5

Interactive commands (everything else is typed into the active board)
---------------------------------------------------------------------
    :use <board>|all   choose the board(s) that receive input
    @<board> <text>    send one line to <board> only
    :list              boards in this session (* = receiving input)
    :ctrl-c            send Ctrl+C (pressing Ctrl+C does the same)
    :ctrl-d            send Ctrl+D
    :raw <text>        send <text> without a line ending
    :quit              leave (Ctrl+D also leaves)
"""

import argparse
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import yaml

sys.path.insert(0, str(Path(__file__).parent))

from linux_client import BridgeClient, BridgeClientError, resolve_endpoint  # noqa: E402
from serial_log_receiver import SerialLogReceiver  # noqa: E402

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
DEFAULT_PROMPT = r"[#$>] ?$"      # matches typical shell / U-Boot / UEFI prompts
_RC_MARK = "__UART_RC="           # exec_rc() appends "; echo __UART_RC=$?"
_RC_RE = re.compile(_RC_MARK + r"(\d+)")


def _clean(line: str) -> str:
    """Strip ANSI escapes and carriage returns from a console line."""
    return _ANSI.sub("", line).replace("\r", "")


# ---------------------------------------------------------------------------
# One board's UART console
# ---------------------------------------------------------------------------

class UartConsole:
    """
    UART console of one board.

    Parameters
    ----------
    name : str
        Label used in output (normally the device name).
    host, command_port, serial_log_port, auth_token
        Bridge server endpoint of the board.
    on_line : callable(name, line) or None
        Called for every console line received (used by the interactive shell).
    """

    def __init__(self, name: str, host: str, command_port: int, serial_log_port: int,
                 auth_token: str = "", on_line: Optional[Callable[[str, str], None]] = None):
        self.name = name
        self.host = host
        self.command_port = command_port
        self.serial_log_port = serial_log_port
        self.auth_token = auth_token
        self.on_line = on_line

        self._client: Optional[BridgeClient] = None
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._rx_thread: Optional[threading.Thread] = None
        self._listeners: list = []
        self._listeners_lock = threading.Lock()

    # -- lifecycle -----------------------------------------------------------

    def open(self, wait: float = 5.0):
        """Connect the command channel and start streaming console output."""
        self._client = BridgeClient(host=self.host, command_port=self.command_port,
                                    auth_token=self.auth_token, recv_timeout=30)
        self._client.connect()
        self._stop.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True,
                                           name=f"uart-rx-{self.name}")
        self._rx_thread.start()
        if not self._connected.wait(wait):
            raise BridgeClientError(
                f"{self.name}: serial log port {self.host}:{self.serial_log_port} not reachable")

    def close(self):
        self._stop.set()
        if self._client:
            self._client.disconnect()
        if self._rx_thread:
            self._rx_thread.join(timeout=3)

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *_):
        self.close()

    # -- input ---------------------------------------------------------------

    def send(self, data: str, newline: bool = True):
        """Type ``data`` into the console (raises BridgeClientError on failure)."""
        result = self._client.uart_write(data, newline=newline)
        if result.get("status") != "ok":
            raise BridgeClientError(f"{self.name}: uart_write failed: {result.get('stderr')}")

    def exec(self, command: str, expect: Optional[str] = DEFAULT_PROMPT,
             timeout: float = 10.0, idle: float = 2.0) -> tuple:
        """
        Send ``command`` and collect the console output.

        Collection stops when a line matches the regex ``expect`` (normally
        the shell prompt), or – if ``expect`` is None – after ``idle`` seconds
        without new output.  ``timeout`` caps the total wait.

        Returns ``(ok, output)``: ok is False only when ``expect`` was given and
        never matched.  The echoed command line is left out of ``output``, and
        so is the final line when it matched the default shell prompt.
        """
        pattern = re.compile(expect) if expect else None
        q: queue.Queue = queue.Queue()
        with self._listeners_lock:
            self._listeners.append(q)
        try:
            self.send(command)
            lines, echo_seen, matched = [], not command, False
            echo_buf, echo_lines = "", []   # the shell wraps long echoes at 80 columns
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    line = q.get(timeout=min(remaining, idle) if pattern is None else remaining)
                except queue.Empty:
                    if pattern is None:
                        break          # idle – command finished
                    continue
                line = _clean(line)
                if not echo_seen:
                    # Skip the board's echo of what we typed, possibly over several lines
                    echo_buf += line
                    pos = echo_buf.find(command[:16])
                    if pos >= 0:
                        echoed = echo_buf[pos:]
                        if echoed.startswith(command):
                            echo_seen = True
                            continue
                        if command.startswith(echoed):
                            echo_lines.append(line)
                            continue
                    lines.extend(echo_lines)     # not an echo after all
                    echo_buf, echo_lines = "", []
                if pattern and pattern.search(line):
                    matched = True
                    if expect != DEFAULT_PROMPT:
                        lines.append(line)     # a custom expect is usually the output wanted
                    break
                lines.append(line)
            return (matched or pattern is None), "\n".join(lines)
        finally:
            with self._listeners_lock:
                self._listeners.remove(q)

    def exec_rc(self, command: str, timeout: float = 10.0) -> tuple:
        """
        Run a shell command and return ``(rc, output)`` where rc is its exit
        status on the board, or None if it did not finish within ``timeout``.
        Needs a POSIX shell on the console (not U-Boot / UEFI).
        """
        ok, out = self.exec(f"{command}; echo {_RC_MARK}$?", expect=_RC_RE.pattern,
                            timeout=timeout)
        m = _RC_RE.search(out)
        if not ok or not m:
            return None, out
        return int(m.group(1)), out[:m.start()].rstrip("\n")

    # -- output --------------------------------------------------------------

    def _rx_loop(self):
        """Stream console output, reconnecting if the serial log stream drops."""
        while not self._stop.is_set():
            rx = SerialLogReceiver(host=self.host, serial_log_port=self.serial_log_port,
                                   auth_token=self.auth_token, recv_timeout=None)
            try:
                rx.connect()
                self._connected.set()
                for entry in rx:
                    if self._stop.is_set():
                        break
                    etype = entry.get("type")
                    if etype == "serial_data":
                        self._deliver(entry.get("data", ""))
                    elif etype in ("serial_error", "serial_status") and self.on_line:
                        self.on_line(self.name, f"*** {entry.get('message', '')} ***")
            except OSError:
                pass
            finally:
                rx.disconnect()
            if not self._stop.is_set():
                time.sleep(2)

    def _deliver(self, line: str):
        if self.on_line:
            self.on_line(self.name, line)
        with self._listeners_lock:
            for q in self._listeners:
                q.put(line)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _open_consoles(cfg: dict, devices: list, host: str, on_line=None) -> dict:
    auth = (cfg.get("bridge") or {}).get("auth_token", "")
    consoles = {}
    for dev in devices:
        h, cmd_port, log_port = resolve_endpoint(cfg, dev, host)
        con = UartConsole(dev or "default", h, cmd_port, log_port, auth, on_line=on_line)
        con.open()
        consoles[con.name] = con
    return consoles


def _interactive(consoles: dict):
    try:
        import readline  # noqa: F401  – line editing / history for input()
    except ImportError:
        pass

    print_lock = threading.Lock()
    multi = len(consoles) > 1

    def on_line(name, line):
        with print_lock:
            sys.stdout.write(f"[{name}] {line}\n" if multi else f"{line}\n")
            sys.stdout.flush()

    for con in consoles.values():
        con.on_line = on_line

    active = [next(iter(consoles))]
    print(f"UART console – boards: {', '.join(consoles)}  (type :help for commands)")

    def targets_of(names):
        return [consoles[n] for n in names]

    def send(names, data, newline=True):
        for con in targets_of(names):
            try:
                con.send(data, newline=newline)
            except BridgeClientError as exc:
                on_line(con.name, f"*** {exc} ***")

    while True:
        try:
            line = input()
        except EOFError:
            break
        except KeyboardInterrupt:          # Ctrl+C → interrupt the board, not this tool
            send(active, "\x03", newline=False)
            continue

        cmd = line.strip()
        if cmd in (":quit", ":q", ":exit"):
            break
        if cmd == ":help":
            print(__doc__.split("Interactive commands", 1)[1].split("\n", 2)[2].rstrip())
        elif cmd == ":list":
            for n in consoles:
                print(f" {'*' if n in active else ' '} {n}")
        elif cmd.startswith(":use"):
            arg = cmd[4:].strip()
            if arg == "all":
                active = list(consoles)
            elif arg in consoles:
                active = [arg]
            else:
                print(f"unknown board '{arg}' – boards: {', '.join(consoles)}")
                continue
            print(f"input → {', '.join(active)}")
        elif cmd == ":ctrl-c":
            send(active, "\x03", newline=False)
        elif cmd == ":ctrl-d":
            send(active, "\x04", newline=False)
        elif cmd.startswith(":raw "):
            send(active, line.split(" ", 1)[1], newline=False)
        elif cmd.startswith("@") and " " in cmd:
            name, text = cmd[1:].split(" ", 1)
            if name in consoles:
                send([name], text)
            else:
                print(f"unknown board '{name}' – boards: {', '.join(consoles)}")
        else:
            send(active, line)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Interactive / one-shot UART shell for boards behind the bridge server",
        epilog="Interactive commands: :use <board>|all, @<board> <text>, :list, :ctrl-c, "
               ":ctrl-d, :raw <text>, :quit",
    )
    parser.add_argument("--host", default="", help="Bridge host IP (overrides config.yaml)")
    parser.add_argument("--device", action="append", default=[],
                        help="Board name from config.yaml 'devices:' (repeatable)")
    parser.add_argument("--config", default=str(Path(__file__).parent / "config.yaml"),
                        help="Path to client config.yaml")
    parser.add_argument("--list-devices", action="store_true",
                        help="Print the boards defined in config.yaml and exit")
    parser.add_argument("-c", "--command", help="Run one command, print its output and exit")
    parser.add_argument("--expect", default=DEFAULT_PROMPT,
                        help=f"Regex that ends -c output (default: shell prompt {DEFAULT_PROMPT!r}); "
                             "'' = stop after --idle seconds of silence")
    parser.add_argument("--timeout", type=float, default=10.0, help="Max seconds to wait for -c")
    parser.add_argument("--idle", type=float, default=2.0,
                        help="With --expect '', stop after this many silent seconds")
    parser.add_argument("--rc", action="store_true",
                        help="With -c: exit with the command's exit status on the board "
                             "(needs a POSIX shell; --expect is ignored)")
    args = parser.parse_args()

    cfg = {}
    if os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}

    if args.list_devices:
        for name, dev in (cfg.get("devices") or {}).items():
            dev = dev or {}
            print(f"{name:<12} command_port={dev.get('command_port')} "
                  f"serial_log_port={dev.get('serial_log_port')}")
        return 0

    try:
        consoles = _open_consoles(cfg, args.device or [""], args.host)
    except (KeyError, BridgeClientError, OSError) as exc:
        parser.error(str(exc.args[0] if exc.args else exc))

    try:
        if args.command is None:
            _interactive(consoles)
            return 0
        # Run on every board at once so a busy board does not delay the others
        results = {}

        def run(con):
            if args.rc:
                rc, out = con.exec_rc(args.command, timeout=args.timeout)
                results[con.name] = (rc, out)
            else:
                ok, out = con.exec(args.command, expect=args.expect or None,
                                   timeout=args.timeout, idle=args.idle)
                results[con.name] = (0 if ok else 1, out)

        threads = [threading.Thread(target=run, args=(con,)) for con in consoles.values()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        exit_rc = 0
        for con in consoles.values():
            rc, out = results[con.name]
            if len(consoles) > 1:
                status = ("rc=%s" % rc if rc is not None else "timeout") if args.rc else \
                         ("" if rc == 0 else "(expect not matched)")
                print(f"===== {con.name} {status}")
            print(out)
            exit_rc = exit_rc or (124 if rc is None else rc)
        return exit_rc
    finally:
        for con in consoles.values():
            con.close()


if __name__ == "__main__":
    sys.exit(main())
