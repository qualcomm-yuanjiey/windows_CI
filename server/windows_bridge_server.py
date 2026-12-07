#!/usr/bin/env python3
"""
windows_bridge_server.py
========================
Main entry-point for the Windows Bridge Server.

Run on the Windows machine that has the embedded Linux device connected via USB.

Two TCP ports are opened:
  command_port    (default 9000) – request/response for ADB, fastboot, shell
  serial_log_port (default 9001) – continuous stream of serial-port log lines

Wire protocol (command port)
----------------------------
Every message is a newline-terminated JSON object.

Request  → {"id": "<uuid>", "type": "<type>", "auth": "<token>", "payload": {...}}
Response ← {"id": "<uuid>", "status": "ok|error", ...result fields...}

Wire protocol (serial log port)
--------------------------------
After the optional auth handshake the server streams newline-terminated JSON:
  {"type": "serial_data",   "timestamp": "...", "data": "<line>"}
  {"type": "serial_error",  "timestamp": "...", "message": "<msg>"}
  {"type": "serial_status", "timestamp": "...", "message": "<msg>"}

Usage
-----
    python windows_bridge_server.py [--config config.yaml]
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import yaml

# Local modules (same directory)
sys.path.insert(0, str(Path(__file__).parent))
from command_handler import CommandHandler
from serial_handler import SerialLogManager

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("bridge_server.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("bridge_server")


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    defaults = {
        "server": {
            "host": "0.0.0.0",
            "command_port": 9000,
            "serial_log_port": 9001,
            "auth_token": "",
            "max_clients": 5,
        },
        "adb": {"path": "adb", "default_timeout": 30},
        "fastboot": {"path": "fastboot", "default_timeout": 120},
        "serial": {
            "port": "COM3",
            "baudrate": 115200,
            "bytesize": 8,
            "parity": "N",
            "stopbits": 1,
            "timeout": 1,
            "log_file": "serial_output.log",
        },
    }
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            user = yaml.safe_load(fh) or {}
        for section, values in user.items():
            if section in defaults and isinstance(values, dict):
                defaults[section].update(values)
            else:
                defaults[section] = values
        log.info("Loaded config from %s", path)
    else:
        log.warning("Config file '%s' not found – using defaults", path)
    return defaults


# Per-device sections: top-level values act as shared defaults, each entry
# under ``devices:`` may override any key inside them.
DEVICE_SECTIONS = ("adb", "fastboot", "serial", "tacdev")


def build_device_configs(cfg: dict) -> list[dict]:
    """
    Expand the ``devices:`` list into one full config dict per device.

    Each returned dict has the same shape as the legacy single-device config
    (server/adb/fastboot/serial/tacdev) plus a ``name`` key, so the existing
    handlers can consume it unchanged.  When ``devices:`` is absent, the
    top-level config is returned as a single device named "default".
    """
    devices = cfg.get("devices")
    if not devices:
        single = dict(cfg)
        single["name"] = "default"
        return [single]

    result = []
    for idx, dev in enumerate(devices):
        if not isinstance(dev, dict):
            raise ValueError(f"devices[{idx}] must be a mapping")
        if not dev.get("enabled", True):
            continue

        name = str(dev.get("name") or f"device{idx}")
        dev_cfg = {"name": name, "server": dict(cfg["server"])}

        for key in ("command_port", "serial_log_port"):
            if key not in dev:
                raise ValueError(f"Device '{name}': '{key}' is required")
            dev_cfg["server"][key] = int(dev[key])

        for section in DEVICE_SECTIONS:
            merged = dict(cfg.get(section) or {})
            merged.update(dev.get(section) or {})
            dev_cfg[section] = merged

        # Avoid several devices appending to the same serial log file
        if "log_file" not in (dev.get("serial") or {}):
            dev_cfg["serial"]["log_file"] = f"serial_output_{name}.log"

        result.append(dev_cfg)

    _validate_devices(result)
    return result


def _validate_devices(devices: list[dict]):
    """Reject duplicate names, TCP ports, COM ports and TAC VTP numbers."""
    seen: dict[str, str] = {}

    def claim(kind: str, value, owner: str):
        if value in ("", None):
            return
        key = f"{kind}:{str(value).lower()}"
        if key in seen:
            raise ValueError(f"Duplicate {kind} '{value}' used by '{seen[key]}' and '{owner}'")
        seen[key] = owner

    for dev in devices:
        name = dev["name"]
        claim("device name", name, name)
        claim("TCP port", dev["server"]["command_port"], name)
        claim("TCP port", dev["server"]["serial_log_port"], name)
        claim("serial port", dev["serial"].get("port"), name)
        claim("serial log file", dev["serial"].get("log_file"), name)
        claim("TAC vtp_number", dev["tacdev"].get("vtp_number"), name)


# ---------------------------------------------------------------------------
# Command server (port 9000)
# ---------------------------------------------------------------------------

class CommandServer:
    """Handles one TCP client on the command port."""

    def __init__(self, cfg: dict, handler: CommandHandler):
        self._cfg = cfg
        self._handler = handler
        self._log = logging.getLogger(f"bridge_server.{cfg.get('name', 'default')}")
        self._auth_token = cfg["server"].get("auth_token", "")
        self._active_clients = 0
        self._max_clients = int(cfg["server"].get("max_clients", 5))
        raw_idle = cfg["server"].get("command_idle_timeout", 300)
        self._idle_timeout = float(raw_idle) if raw_idle is not None else None

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ):
        peer = writer.get_extra_info("peername")
        self._log.info("Command client connected: %s", peer)

        if self._active_clients >= self._max_clients:
            self._log.warning("Max clients reached – rejecting %s", peer)
            writer.write(
                json.dumps({"status": "error", "stderr": "Server busy – max clients reached"}).encode()
                + b"\n"
            )
            await writer.drain()
            writer.close()
            return

        self._active_clients += 1
        authenticated = not bool(self._auth_token)  # skip auth if no token configured

        try:
            while True:
                try:
                    if self._idle_timeout is None:
                        raw = await reader.readline()
                    else:
                        raw = await asyncio.wait_for(reader.readline(), timeout=self._idle_timeout)
                except asyncio.TimeoutError:
                    self._log.info("Command client %s idle timeout", peer)
                    break

                if not raw:
                    self._log.info("Command client %s disconnected", peer)
                    break

                try:
                    request = json.loads(raw.decode("utf-8").strip())
                except json.JSONDecodeError as exc:
                    response = {"status": "error", "stderr": f"Invalid JSON: {exc}"}
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
                    continue

                req_id = request.get("id", "")

                # ---- Authentication ----------------------------------------
                if not authenticated:
                    token = request.get("auth", "")
                    if token == self._auth_token:
                        authenticated = True
                        response = {"id": req_id, "status": "ok", "message": "Authenticated"}
                    else:
                        response = {"id": req_id, "status": "error", "stderr": "Authentication failed"}
                        writer.write(json.dumps(response).encode() + b"\n")
                        await writer.drain()
                        break
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
                    continue

                # ---- Dispatch command ---------------------------------------
                self._log.info("Request from %s: type=%s id=%s", peer, request.get("type"), req_id)
                result = await asyncio.get_running_loop().run_in_executor(
                    None, self._handler.dispatch, request
                )
                result["id"] = req_id
                writer.write(json.dumps(result).encode() + b"\n")
                await writer.drain()

        except ConnectionResetError:
            self._log.info("Command client %s reset connection", peer)
        except Exception:  # noqa: BLE001
            self._log.exception("Error handling command client %s", peer)
        finally:
            self._active_clients -= 1
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._log.info("Command client %s disconnected (active=%d)", peer, self._active_clients)


# ---------------------------------------------------------------------------
# Serial log server (port 9001)
# ---------------------------------------------------------------------------

class SerialLogServer:
    """Streams serial log lines to connected TCP clients."""

    def __init__(self, cfg: dict, serial_mgr: SerialLogManager):
        self._cfg = cfg
        self._serial_mgr = serial_mgr
        self._log = logging.getLogger(f"bridge_server.{cfg.get('name', 'default')}")
        self._auth_token = cfg["server"].get("auth_token", "")

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ):
        peer = writer.get_extra_info("peername")
        self._log.info("Serial log client connected: %s", peer)

        # Optional auth handshake
        if self._auth_token:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=10)
                request = json.loads(raw.decode("utf-8").strip())
                if request.get("auth", "") != self._auth_token:
                    writer.write(
                        json.dumps({"status": "error", "message": "Authentication failed"}).encode() + b"\n"
                    )
                    await writer.drain()
                    writer.close()
                    return
                writer.write(json.dumps({"status": "ok", "message": "Authenticated"}).encode() + b"\n")
                await writer.drain()
            except Exception as exc:  # noqa: BLE001
                self._log.warning("Serial auth failed for %s: %s", peer, exc)
                writer.close()
                return

        # Subscribe to serial log stream
        queue = await self._serial_mgr.subscribe()
        self._log.info("Serial log client %s subscribed", peer)

        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=60)
                except asyncio.TimeoutError:
                    # Send a keepalive ping
                    writer.write(
                        json.dumps({"type": "keepalive", "message": "ping"}).encode() + b"\n"
                    )
                    await writer.drain()
                    continue

                # Drain all currently queued items in one TCP write to avoid
                # falling behind when the serial port bursts many lines at once.
                writer.write(json.dumps(item).encode() + b"\n")
                while True:
                    try:
                        extra = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    writer.write(json.dumps(extra).encode() + b"\n")
                await writer.drain()

        except (ConnectionResetError, BrokenPipeError):
            self._log.info("Serial log client %s disconnected", peer)
        except Exception:  # noqa: BLE001
            self._log.exception("Error streaming to serial log client %s", peer)
        finally:
            await self._serial_mgr.unsubscribe(queue)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._log.info("Serial log client %s cleaned up", peer)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main(config_path: str, only_devices: list[str] | None = None):
    cfg = load_config(config_path)
    host = cfg["server"]["host"]

    devices = build_device_configs(cfg)
    if only_devices:
        unknown = set(only_devices) - {d["name"] for d in devices}
        if unknown:
            raise SystemExit(f"Unknown/disabled device(s): {', '.join(sorted(unknown))}")
        devices = [d for d in devices if d["name"] in only_devices]
    if not devices:
        raise SystemExit("No enabled devices in config")

    # One CommandHandler + SerialLogManager + TCP port pair per device
    serial_mgrs: list[SerialLogManager] = []
    tcp_servers: list[asyncio.AbstractServer] = []
    try:
        for dev in devices:
            cmd_server = CommandServer(dev, CommandHandler(dev))
            serial_mgr = SerialLogManager(dev)
            serial_log_server = SerialLogServer(dev, serial_mgr)

            await serial_mgr.start()
            serial_mgrs.append(serial_mgr)

            tcp_servers.append(await asyncio.start_server(
                cmd_server.handle_client, host, int(dev["server"]["command_port"])
            ))
            tcp_servers.append(await asyncio.start_server(
                serial_log_server.handle_client, host, int(dev["server"]["serial_log_port"])
            ))

        log.info("=" * 60)
        log.info("Windows Bridge Server started – %d device(s)", len(devices))
        log.info("  Listen host       : %s", host)
        log.info("  Auth required     : %s", bool(cfg["server"].get("auth_token")))
        for dev in devices:
            tac_cfg = dev.get("tacdev", {})
            log.info("-" * 60)
            log.info("  Device            : %s", dev["name"])
            log.info("  Command port      : %d", int(dev["server"]["command_port"]))
            log.info("  Serial log port   : %d", int(dev["server"]["serial_log_port"]))
            log.info("  Serial UART port  : %s @ %s baud", dev["serial"]["port"], dev["serial"]["baudrate"])
            log.info("  Serial log file   : %s", dev["serial"].get("log_file"))
            log.info("  ADB device serial : %s", dev["adb"].get("device_serial", "") or "(any)")
            log.info("  Fastboot serial   : %s", dev["fastboot"].get("device_serial", "") or "(any)")
            log.info("  TACDev enabled    : %s", tac_cfg.get("enabled", True))
            log.info("  TACDev VTP number : %s", tac_cfg.get("vtp_number", "") or "(not set)")
            log.info("  TACDev sleep      : %s s", tac_cfg.get("post_action_sleep", 5))
        log.info("=" * 60)

        await asyncio.gather(*(srv.serve_forever() for srv in tcp_servers))
    except asyncio.CancelledError:
        pass
    finally:
        for srv in tcp_servers:
            srv.close()
        for serial_mgr in serial_mgrs:
            await serial_mgr.stop()
        log.info("Bridge server shut down")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Windows Bridge Server for embedded device control")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).parent / "config.yaml"),
        help="Path to config.yaml (default: config.yaml in same directory)",
    )
    parser.add_argument(
        "--device",
        action="append",
        default=None,
        help="Only serve the named device from 'devices:' (repeatable). Default: all enabled devices",
    )
    args = parser.parse_args()

    try:
        asyncio.run(main(args.config, args.device))
    except KeyboardInterrupt:
        log.info("Interrupted by user")
