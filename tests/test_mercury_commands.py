import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mercury.commands import mercury_command_specs
from mercury.gateway import handle_mercury_inbound, _parse_command

_REQUIRED = object()
_EXPECTED_NAMES = ("core", "cores", "skills", "skill", "status",
                   "steer", "cancel", "answer", "grant", "ripcord", "yolo", "approve", "deny",
                   "settings", "options")
# One sample value per spec arg so every template renders into a real command string.
_SAMPLE_ARGS = {"args": "conversation Mercury DeepSeek", "filter": "probe",
                "name": "probe-skill", "request": "apply it", "message": "be brief",
                "decision": "d-1", "text": "yes", "workspace": "off", "mode": "read",
                "action": "status"}


class CommandSpecTests(unittest.TestCase):
    def setUp(self):
        self.specs = mercury_command_specs(_REQUIRED)

    def test_specs_are_the_commands_mercury_inbound_handles_in_order(self):
        self.assertEqual(tuple(spec[0] for spec in self.specs), _EXPECTED_NAMES)

    def test_every_spec_fits_discord_app_command_limits(self):
        for name, description, args, template, followup in self.specs:
            self.assertEqual(name, name.lower(), name)
            self.assertLessEqual(len(name), 32, name)
            self.assertTrue(description.strip(), name)
            self.assertLessEqual(len(description), 100, name)
            self.assertEqual(template.split(" ")[0], f"/{name}", name)
            self.assertIsNone(followup, name)
            for arg_name, arg_type, _default, arg_desc, choices in args:
                self.assertIs(arg_type, str, arg_name)
                self.assertTrue(arg_desc.strip(), arg_name)
                self.assertIsNone(choices, arg_name)

    def test_only_steer_and_skill_mark_an_argument_required(self):
        required = {name for name, _d, args, _t, _f in self.specs
                    for _an, _at, default, _ad, _c in args if default is _REQUIRED}
        self.assertEqual(required, {"skill", "steer", "answer"})

    def test_templates_reparse_to_their_own_command(self):
        for name, _d, _args, template, _f in self.specs:
            self.assertEqual(_parse_command(template.format(**_SAMPLE_ARGS))[0], name)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.specs = mercury_command_specs(_REQUIRED)

    def _runner(self):
        class Runner:
            _mercury_task_service = SimpleNamespace(
                recover=AsyncMock(),
                store=SimpleNamespace(active_task=lambda key: None),
            )
            # A stub: the real ReviewService would open the deployment's state
            # database just to answer /status.
            _mercury_review_service = SimpleNamespace(recover=lambda: None, status_text=lambda: "")
        return Runner()

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    async def test_every_registered_command_is_handled_by_the_inbound_pipeline(self):
        # Driving the real inbound dispatcher for each rendered template proves every
        # registered picker choice reaches a Mercury handler rather than the
        # "That command isn't available" branches.
        runner = self._runner()
        with patch.dict(os.environ, {"MERCURY_SKILLS_DIR": self.tmp.name}), \
             patch("mercury.gateway.MercuryChat"), \
             patch("mercury.gateway._core_command", return_value="CORES"), \
             patch("mercury.gateway._skills_command", return_value="SKILLS"):
            for name, _d, _args, template, _f in self.specs:
                text = template.format(**_SAMPLE_ARGS)
                self.assertEqual(_parse_command(text)[0], name)
                event = SimpleNamespace(text=text, media_urls=[], media_types=[],
                                        media_filenames=[], message_id="m")
                reply = await handle_mercury_inbound(runner, event, self._source(), False)
                self.assertTrue(reply and reply.strip(), name)
                self.assertNotIn("isn't available", reply, name)


if __name__ == "__main__":
    unittest.main()
