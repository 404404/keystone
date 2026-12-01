"""Command-line interface for Keystone."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
import signal
import sys
from pathlib import Path

import yaml

from .app import KeystoneRuntime
from .brand import APP_NAME, APP_SLUG, APP_VERSION
from .config import Config, load_config
from .tls import (
    cert_fingerprint_sha256,
    fetch_peer_certificate_der,
    load_or_pin_fingerprint,
    normalize_fingerprint,
)


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


async def _run_daemon(config: Config) -> None:
    runtime = KeystoneRuntime(config)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await runtime.start()
    try:
        await stop_event.wait()
    finally:
        await runtime.stop()


def _cmd_trust(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _setup_logging(cfg.log_level)
    for channel, port, explicit in (
        ("control", cfg.controller.control_port, args.control_fingerprint or cfg.controller.control_fingerprint),
        ("search", cfg.controller.search_port, args.search_fingerprint or cfg.controller.search_fingerprint),
    ):
        der = fetch_peer_certificate_der(cfg.controller.host, port)
        fp = cert_fingerprint_sha256(der)
        print(f"{channel} ({cfg.controller.host}:{port}) SHA-256: {fp}")
        if explicit:
            expected = normalize_fingerprint(explicit)
            if not hmac.compare_digest(fp, expected):
                print(
                    f"ERROR: {channel} fingerprint mismatch! Expected {expected}, got {fp}",
                    file=sys.stderr,
                )
                return 1
        if args.pin:
            load_or_pin_fingerprint(
                cfg.state_dir,
                channel,
                cfg.controller.host,
                port,
                configured_fingerprint=fp,
                auto_pin=True,
            )
            print(f"  -> pinned to {cfg.state_dir}/controller-{channel}.sha256")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    out_path = Path(args.output)
    if out_path.exists() and not args.force:
        print(f"Refusing to overwrite existing {out_path} (pass --force to overwrite)", file=sys.stderr)
        return 1
    template = {
        "state_dir": "./state",
        "log_level": "INFO",
        "controller": {
            "host": args.controller,
            "control_port": 7442,
            "search_port": 7443,
            "media_port": 7444,
            "control_profile": "device-service",
            "auto_pin_tls": True,
        },
        "device": {
            "hostname": APP_SLUG,
            "mgmt_port": 8080,
            "discovery_enabled": True,
            "username": "ubnt",
            "password": "ubnt",
        },
        "vision": {
            "provider": "ollama",
            "base_url": args.ollama,
            "model": args.model,
            "keep_alive": "30m",
            "max_frames": 3,
            "max_image_side": 960,
        },
        "embeddings": {
            "enabled": True,
            "backend": "clip",
            "auto_download": True,
            "threads": 4,
            "retroactive_processing": False,
        },
        "notifier": {
            "webhook_url": "",
        },
        "web": {
            "enabled": True,
            "port": 8088,
        },
    }
    out_path.write_text(yaml.safe_dump(template, sort_keys=False), encoding="utf-8")
    print(f"Wrote starter config to {out_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=APP_SLUG,
        description=f"{APP_NAME} v{APP_VERSION} — Open-source local AI Key for UniFi Protect",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="Start the local AI Key daemon")
    p_run.add_argument("-c", "--config", default=None, help="Path to YAML config file")

    p_trust = sub.add_parser("trust", help="Inspect and optionally pin UniFi Protect TLS certs")
    p_trust.add_argument("-c", "--config", default=None, help="Path to YAML config file")
    p_trust.add_argument("--pin", action="store_true", help="Save fetched fingerprints to state_dir")
    p_trust.add_argument("--control-fingerprint", default="", help="Expected control/media SHA-256")
    p_trust.add_argument("--search-fingerprint", default="", help="Expected search port SHA-256")

    p_init = sub.add_parser("init", help="Generate a starter YAML config file")
    p_init.add_argument("-o", "--output", default="config.yaml", help="Output path")
    p_init.add_argument("--controller", default="192.168.1.1", help="UniFi Protect IP/host")
    p_init.add_argument("--ollama", default="http://127.0.0.1:11434", help="Ollama base URL")
    p_init.add_argument("--model", default="qwen3.5:9b", help="Vision model name")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing file")

    args = parser.parse_args(argv)
    if args.subcommand == "init":
        return _cmd_init(args)
    if args.subcommand == "trust":
        return _cmd_trust(args)
    if args.subcommand == "run":
        cfg = load_config(args.config)
        _setup_logging(cfg.log_level)
        asyncio.run(_run_daemon(cfg))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
