"""Measure offline LarkAgentX startup with its own Python: python -I -B measure_feishu_memory.py CHECKOUT."""

import argparse
import ctypes
import gc
import importlib
import os
from pathlib import Path
import resource
import runpy
import sys
import tempfile


class RUsageInfoV2(ctypes.Structure):
    # macOS <sys/resource.h>: the UUID and seven uint64 fields precede ri_phys_footprint.
    _fields_ = [
        ("uuid", ctypes.c_uint8 * 16),
        ("before_footprint", ctypes.c_uint64 * 7),
        ("phys_footprint", ctypes.c_uint64),
        ("after_footprint", ctypes.c_uint64 * 10),
    ]


def footprint_reader():
    if sys.platform != "darwin":
        return lambda: None
    proc_pid_rusage = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pid_rusage
    proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.POINTER(RUsageInfoV2))
    proc_pid_rusage.restype = ctypes.c_int

    def read():
        info = RUsageInfoV2()
        if proc_pid_rusage(os.getpid(), 2, ctypes.byref(info)) != 0:
            raise OSError(ctypes.get_errno(), "proc_pid_rusage failed")
        return info.phys_footprint / 1e6

    return read


def measure(checkout):
    sys.path[:0] = [str(checkout / "extensions" / "openmate-feishu"), str(checkout / "core")]
    read_footprint = footprint_reader()
    rss_scale = 1e6 if sys.platform == "darwin" else 1e3
    marks = []

    def mark(stage):
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / rss_scale
        loaded = sys.modules.get("larkx.proto.lark_all_pb2")
        marks.append((stage, rss, read_footprint(), "sqlalchemy" in sys.modules,
                      loaded is not None and "DESCRIPTOR" in vars(loaded)))

    mark("Interpreter")
    from openmate_feishu import larkagentx

    mark("Import OpenMate backend")
    with tempfile.TemporaryDirectory(prefix="openmate-measure-") as data:
        larkagentx.load_larkx(data, "feishu")
        mark("load_larkx (empty cache)")

        # Use the same workload for every target, including checkouts before larkproto existed.
        extension = Path(__file__).resolve().parents[1] / "extensions" / "openmate-feishu"
        workload = runpy.run_path(str(extension / "openmate_feishu" / "larkproto.py"))
        from larkx.proto import gateway

        for name in workload["API_REQUESTS"]:
            _, req_cls, resp_cls = gateway.resolve_cmd(name)
            gateway.request_from_dict(req_cls, {})
            gateway.response_to_dict(resp_cls, b"")
        mark("Resolve %d gateway requests" % len(workload["API_REQUESTS"]))

        from larkx.proto import lark_all_pb2
        from protobuf_to_dict import protobuf_to_dict

        for name in workload["DIRECT_TYPES"]:
            namespace, message = name.split(".")
            protobuf_to_dict(getattr(getattr(lark_all_pb2, namespace), message)())
        mark("Touch %d direct types" % len(workload["DIRECT_TYPES"]))

        importlib.import_module("PIL.Image")
        importlib.import_module("PIL.ImageOps")
        mark("Import PIL")
        gc.collect()
        mark("After garbage collection")
    return marks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="OpenMate checkout to measure")
    checkout = parser.parse_args().checkout.resolve()
    marks = measure(checkout)
    print("%s (Python %s)" % (checkout, sys.version.split()[0]))
    print("%-30s %12s %15s %12s %13s" % ("Stage", "maxrss MB", "phys MB", "sqlalchemy", "full protobuf"))
    for stage, rss, physical, sqlalchemy, full in marks:
        physical = "n/a" if physical is None else "%.1f" % physical
        print("%-30s %12.1f %15s %12s %13s" % (stage, rss, physical, sqlalchemy, full))


if __name__ == "__main__":
    main()
