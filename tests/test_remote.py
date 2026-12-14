import unittest
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pilights.player import play_song
from pilights.remote import IRRemote, command_for_key


class EvdevRemoteTest(unittest.TestCase):
    def test_maps_linux_remote_key_codes(self):
        expected = {
            148: "reboot",
            164: "pause",
            163: "next",
            165: "previous",
            11: "lights_off",
            2: "lights_on",
        }
        for code, command in expected.items():
            with self.subTest(command=command):
                self.assertEqual(command_for_key(code), command)
        self.assertEqual(command_for_key(115), "volume_up")
        self.assertEqual(command_for_key(114), "volume_down")
        self.assertIsNone(command_for_key(30))

    def test_numeric_buttons_are_in_the_keymap(self):
        keymap = (Path(__file__).resolve().parents[1] / "config/elegoo-21-keymap").read_text()
        self.assertIn("0x16 KEY_0", keymap)
        self.assertIn("0x0c KEY_1", keymap)

    def test_light_commands_last_until_the_next_sequence_event(self):
        class Player:
            def __init__(self):
                self.started = Event()
                self.finished = Event()
                self.error = None
                self.positions = iter((0, 1, 2, 3))

            def load(self, path):
                self.started.set()

            def position(self):
                pos = next(self.positions)
                if pos == 3:
                    self.finished.set()
                return pos

        class Output:
            channels = 3

            def __init__(self):
                self.masks = []

            def set_mask(self, mask):
                self.masks.append(mask)

            def set_status(self, text):
                pass

        output = Output()
        commands = Queue()
        commands.put("lights_on")
        commands.put("lights_off")
        with patch("pilights.player.time.sleep"):
            result = play_song(Player(), "song.mp3",
                               SimpleNamespace(events=[(2000, 2)], duration_ms=3000),
                               output, commands=commands)
        self.assertEqual(result, "finished")
        self.assertEqual(output.masks, [0, 7, 0, 2, 0])

    def test_manual_lights_persist_across_pause_and_song_change(self):
        output = Mock(channels=3, manual_override=False)
        player = Mock(error=None, started=Event(), finished=Event())
        player.started.set()
        player.position.return_value = 0
        commands = Queue()
        for command in ("pause", "lights_on", "pause", "next"):
            commands.put(command)
        with patch("pilights.player.time.sleep"):
            result = play_song(player, "song.mp3", SimpleNamespace(events=[], duration_ms=0),
                               output, commands=commands)
        self.assertEqual(result, "next")
        self.assertEqual([call.args[0] for call in output.set_mask.call_args_list], [0, 0, 7])
        player.pause.assert_called_once()
        player.resume.assert_called_once()

        player.finished.clear()
        player.position.side_effect = lambda: (player.finished.set(), 0)[1]
        with patch("pilights.player.time.sleep"):
            play_song(player, "next.mp3", SimpleNamespace(events=[(0, 2)], duration_ms=1), output)
        self.assertEqual([call.args[0] for call in output.set_mask.call_args_list], [0, 0, 7, 2, 0])

    def test_light_commands_work_before_playback_and_without_songs(self):
        from pilights.cli import cmd_play

        for start_paused in (True, False):
            with self.subTest(start_paused=start_paused):
                output = Mock(channels=3)
                player = Mock()
                args = SimpleNamespace(audio=[], watch="/nonexistent-pilights-test-path", sequence=None,
                                       pins=(1, 2, 3), player="portaudio", device=None, remote=True,
                                       remote_device=None, start_paused=start_paused, watch_interval=5)

                def make_remote(callback, device_path):
                    for command in ("lights_on", "lights_off", "reboot"):
                        callback(command)
                    return Mock()

                def run_work(out, work):
                    stop = Event()
                    try:
                        work(stop)
                    finally:
                        stop.set()

                with patch("pilights.cli._make_output", return_value=output), \
                     patch("pilights.player.PortAudioPlayer", return_value=player), \
                     patch("pilights.remote.IRRemote", side_effect=make_remote), \
                     patch("pilights.cli._run", side_effect=run_work), \
                     patch("pilights.cli._reboot_system") as reboot:
                    self.assertEqual(cmd_play(args), 0)
                self.assertEqual([call.args[0] for call in output.set_mask.call_args_list], [7, 0])
                reboot.assert_called_once()

    def test_pause_toggles_then_next_stops_playback(self):
        class Player:
            def __init__(self):
                self.started = Event()
                self.finished = Event()
                self.error = None
                self.pauses = 0
                self.resumes = 0
                self.stops = 0

            def load(self, path):
                self.started.set()

            def position(self):
                return 0.0

            def pause(self):
                self.pauses += 1

            def resume(self):
                self.resumes += 1

            def stop(self):
                self.stops += 1
                self.finished.set()

        class Output:
            def __init__(self):
                self.masks = []

            def set_mask(self, mask):
                self.masks.append(mask)

            def set_status(self, text):
                pass

        player = Player()
        output = Output()
        commands = Queue()
        commands.put("pause")
        commands.put("pause")
        commands.put("next")

        result = play_song(player, "song.mp3", SimpleNamespace(events=[], duration_ms=0),
                           output, commands=commands)

        self.assertEqual(result, "next")
        self.assertEqual((player.pauses, player.resumes, player.stops), (1, 1, 1))
        self.assertTrue(all(mask == 0 for mask in output.masks))

    def test_ir_remote_maps_only_key_down_events(self):
        events = [
            SimpleNamespace(type=1, code=148, value=0),
            SimpleNamespace(type=1, code=148, value=1),
            SimpleNamespace(type=1, code=148, value=2),
            SimpleNamespace(type=1, code=163, value=1),
            SimpleNamespace(type=1, code=30, value=1),
        ]
        device = SimpleNamespace(
            path="/dev/input/event2",
            name="gpio_ir_recv",
            read_loop=lambda: iter(events),
            close=Mock(),
        )
        evdev = SimpleNamespace(
            ecodes=SimpleNamespace(EV_KEY=1, EV_MSC=4, MSC_SCAN=4),
            InputDevice=Mock(return_value=device),
        )
        on_command = Mock()
        on_key = Mock()
        with patch.dict("sys.modules", {"evdev": evdev}):
            remote = IRRemote(on_command, "/dev/input/event2", on_key)
            remote._thread.join(timeout=1)
            remote.close()

        self.assertEqual([call.args[0] for call in on_command.call_args_list], ["reboot", "next"])
        self.assertEqual(on_key.call_args_list[0].args, (148, "reboot"))
        self.assertEqual(on_key.call_args_list[1].args, (163, "next"))
        self.assertEqual(on_key.call_args_list[2].args, (30, None))


if __name__ == "__main__":
    unittest.main()
