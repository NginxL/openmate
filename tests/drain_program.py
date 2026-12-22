"""The program as the hub runs it (main.run over stdin and stdout; the WeChat platform with the fixture backend), for
test_drain.py: its chat service is told what to do on a socket of its own, one JSON line each way.

    python3 -I -B drain_program.py <the socket's path> <the first message id's number>

{"push": [chat, sender, text]}, {"delay": seconds a send takes}, {}: each answered with the texts sent so far.
"""

import json
import os
import socket
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "core"), os.path.join(ROOT, "extensions", "openmate-wechat")]

import openmate_wechat  # noqa: E402
from openmate_core.fixture import FixtureBackend, FixtureWorld  # noqa: E402
from openmate_core.main import run  # noqa: E402
from openmate_core.platform import Timing  # noqa: E402

world = FixtureWorld()
world._ids = int(sys.argv[2])


def backend(config, data_dir):
    b = FixtureBackend(world)
    b.can_mention = b.topic_groups = False
    return b


def commands(listener):
    while True:
        conn, _ = listener.accept()
        with conn, conn.makefile("rw", encoding="utf-8") as line:
            for asked in line:
                cmd = json.loads(asked)
                world.send_delay = cmd.get("delay", world.send_delay)
                if "push" in cmd:
                    world.push(*cmd["push"])
                with world.lock:
                    line.write(json.dumps([s["text"] for s in world.sent], ensure_ascii=False) + "\n")
                line.flush()


control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
control.bind(sys.argv[1])
control.listen(1)
threading.Thread(target=commands, args=(control,), daemon=True).start()
platform = openmate_wechat.platform()
platform.make_backend = backend
sys.exit(run(platform, timing=Timing(agent_poll=0.05, agent_settle=0.2, agent_model_wait=0.2, warm_pages=False,
                                     debounce=0.1)))
