"""The example backend's own behaviour the other tests stand on: its live link handed over from one connection to the
next (a sign-in again starts the next listen without waiting for the one before to end)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import unittest

from harness import FixtureBackend, FixtureWorld, wait_until


class ListenHandOverTest(unittest.TestCase):
    CHAT = "chat_example_dm_a"

    def listen(self, backend, name, heard):
        stop = threading.Event()

        def on_message(m):
            heard.append((name, m.id))

        t = threading.Thread(target=backend.listen, args=(on_message, lambda state, why="": None, stop), daemon=True)
        t.start()
        wait_until(lambda: backend.world.listener is on_message, what=name + " listening")
        return t, stop

    def test_a_connection_that_ends_after_the_next_one_is_up_leaves_the_next_ones_listener(self):
        world = FixtureWorld()
        backend = FixtureBackend(world)
        heard = []
        first, first_stop = self.listen(backend, "first", heard)
        second, second_stop = self.listen(backend, "second", heard)  # up before the first one has ended
        first_stop.set()
        first.join(5)
        self.assertFalse(first.is_alive())
        self.assertIsNotNone(world.listener, "the second connection's listener stays")
        self.assertTrue(world.up_event.is_set(), "the second connection is still up")
        m = world.push(self.CHAT, "user_example_a", "第二条连接上听到的")
        self.assertEqual(heard, [("second", m.id)])
        second_stop.set()
        second.join(5)
        self.assertFalse(second.is_alive())
        self.assertIsNone(world.listener, "its own, cleared when it ends")
        self.assertFalse(world.up_event.is_set())

    def test_a_connection_that_ends_before_the_next_one_clears_its_own(self):
        world = FixtureWorld()
        backend = FixtureBackend(world)
        heard = []
        first, first_stop = self.listen(backend, "first", heard)
        first_stop.set()
        first.join(5)
        self.assertIsNone(world.listener)
        self.assertFalse(world.up_event.is_set())
        world.push(self.CHAT, "user_example_a", "没人听")
        self.assertEqual(heard, [])
        second, second_stop = self.listen(backend, "second", heard)
        m = world.push(self.CHAT, "user_example_a", "第二条连接上听到的")
        self.assertEqual(heard, [("second", m.id)])
        second_stop.set()
        second.join(5)


if __name__ == "__main__":
    unittest.main()
