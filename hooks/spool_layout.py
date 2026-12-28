#!/usr/bin/env python3
"""spool_layout — per-handler spool dirs (phase 2, partition b).

layout: ~/hooks/spool/<handler>/{in,processing,out,rejected}.
the registry (hooks/handlers.json) declares each handler's origins
and spool dir; writers route by origin at write time (specific
origin wins, "*" is the default handler, absent/malformed origin
goes to the default). origin peeked pre-verify is routing only —
the worker still harness-verifies before acting.

env overrides (tests): WAKE_HANDLERS_REGISTRY (registry path),
WAKE_SPOOL_ROOT (spool root; handler dir = root/<handler-id>).
"""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REGISTRY = os.path.join(HERE, "handlers.json")
DEFAULT_SPOOL_ROOT = "~/hooks/spool"
ORIGIN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
KINDS = ("in", "processing", "out", "rejected")

FALLBACK_HANDLERS = [
    {"id": "bidipoqo", "origins": ["*"]},
    {"id": "bownser-mention", "origins": ["bownser-mention"]},
    {"id": "pair-terminal", "origins": ["pair-terminal"]},
]


def spool_root():
    return os.path.expanduser(
        os.environ.get("WAKE_SPOOL_ROOT") or DEFAULT_SPOOL_ROOT)


def load_handlers(registry_path=None):
    path = (registry_path or os.environ.get("WAKE_HANDLERS_REGISTRY")
            or DEFAULT_REGISTRY)
    try:
        with open(path) as f:
            handlers = json.load(f).get("handlers")
        if isinstance(handlers, list) and handlers:
            return handlers
    except Exception:
        pass
    return [dict(h) for h in FALLBACK_HANDLERS]


def handler_spool_dir(handler):
    """the handler's spool base dir (contains in/processing/out/...)."""
    if os.environ.get("WAKE_SPOOL_ROOT"):
        return os.path.join(spool_root(), handler["id"])
    declared = handler.get("spool")
    if declared:
        return os.path.expanduser(declared)
    return os.path.join(spool_root(), handler["id"])


def kind_dir(handler, kind):
    return os.path.join(handler_spool_dir(handler), kind)


def handler_for_origin(origin, handlers=None):
    """specific origin wins; absent/malformed/unknown -> "*" default."""
    handlers = handlers if handlers is not None else load_handlers()
    default = None
    if isinstance(origin, str) and ORIGIN_RE.match(origin):
        for h in handlers:
            origins = h.get("origins") or []
            if origin in origins:
                return h
            if "*" in origins:
                default = h
    else:
        for h in handlers:
            if "*" in (h.get("origins") or []):
                default = h
                break
    return default or handlers[0]


def origin_of_event(event):
    manifest = (event or {}).get("manifest") or {}
    return manifest.get("origin")


def in_dir_for_event(event, handlers=None):
    return kind_dir(handler_for_origin(origin_of_event(event), handlers), "in")


def select_handlers(handlers, handler_ids):
    if not handler_ids:
        return list(handlers)
    wanted = [h.strip() for h in handler_ids if h and h.strip()]
    return [h for h in handlers if h.get("id") in wanted]


def kind_dirs(kind, handlers=None, handler_ids=None, include_legacy=False):
    handlers = select_handlers(
        handlers if handlers is not None else load_handlers(), handler_ids)
    dirs = [kind_dir(h, kind) for h in handlers]
    if include_legacy:
        # pre-phase-2 flat layout; readers keep finding old files
        # during/after migration. writers never write here.
        dirs.append(os.path.join(spool_root(), kind))
    return dirs


def find_job_file(kind, job_id, handlers=None, include_legacy=True):
    for directory in kind_dirs(kind, handlers, include_legacy=include_legacy):
        path = os.path.join(directory, job_id + ".json")
        if os.path.exists(path):
            return path
    return None
