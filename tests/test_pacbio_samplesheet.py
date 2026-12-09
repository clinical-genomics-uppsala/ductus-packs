"""Tests for the PacBio samplesheet path: lib/pacbio_samplesheet.py (parsing),
actions/register_pacbio_samplesheet.py (registration in the datastore) and
sensors/pacbio_samplesheet_sensor.py (pick-up from a folder).

Runs with or without the st2 source tree:

    python3 -m unittest tests.test_pacbio_samplesheet -v
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

try:  # pragma: no cover - depends on the environment, not the code
    import st2common.runners.base_action  # noqa: F401
except ImportError:
    _base = types.ModuleType("st2common.runners.base_action")

    # Same shape as tests/test_transfer_bams.py's stub, logger included:
    # whichever test module is imported first registers the stub for all.
    class _Action(object):
        def __init__(self, config=None, action_service=None):
            self.config = config or {}
            self.action_service = action_service
            self.logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
            )

    _base.Action = _Action
    _runners = types.ModuleType("st2common.runners")
    _runners.base_action = _base
    _st2common = types.ModuleType("st2common")
    _st2common.runners = _runners
    sys.modules.setdefault("st2common", _st2common)
    sys.modules.setdefault("st2common.runners", _runners)
    sys.modules.setdefault("st2common.runners.base_action", _base)

from lib import pacbio_samplesheet as ss  # noqa: E402


def _load(name, relative_path):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(REPO_ROOT, relative_path)
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


action_mod = _load("register_pacbio_samplesheet_under_test",
                   "actions/register_pacbio_samplesheet.py")
sensor_mod = _load("pacbio_samplesheet_sensor_under_test",
                   "sensors/pacbio_samplesheet_sensor.py")

HEADER = "Workpackage,Analysis,Experiment,Sample_ID,Description,PED,Sex,Kommentar"
EXP = "PBHG-16_260828"


def row(experiment=EXP, sample="D22-07938"):
    return "wp1,pacbio,{},{},,,,".format(experiment, sample)


class _TmpDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def sheet(self, text, name="sheet.csv", encoding="utf-8"):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
        return path


class ParseTests(_TmpDir):

    def test_a_valid_sheet_gives_its_experiment_and_sample_count(self):
        path = self.sheet("\n".join([HEADER, row(sample="A"), row(sample="B")]) + "\n")

        self.assertEqual(ss.parse_samplesheet(path), (EXP, 2))

    def test_a_byte_order_mark_is_tolerated(self):
        path = self.sheet(HEADER + "\n" + row() + "\n", encoding="utf-8-sig")

        self.assertEqual(ss.parse_samplesheet(path)[0], EXP)

    def test_crlf_line_endings_are_tolerated(self):
        path = self.sheet(HEADER + "\r\n" + row() + "\r\n")

        self.assertEqual(ss.parse_samplesheet(path)[0], EXP)

    def test_whitespace_around_values_is_stripped(self):
        path = self.sheet(HEADER + "\n" + "wp1,pacbio, {} ,S1,,,,\n".format(EXP))

        self.assertEqual(ss.parse_samplesheet(path)[0], EXP)

    def test_excel_trailing_empty_rows_are_skipped(self):
        path = self.sheet(HEADER + "\n" + row() + "\n,,,,,,,\n,,,,,,,\n")

        self.assertEqual(ss.parse_samplesheet(path), (EXP, 1))

    def test_a_wrong_header_names_what_is_missing(self):
        path = self.sheet(HEADER.replace("Kommentar", "Comment") + "\n" + row() + "\n")

        with self.assertRaisesRegex(ss.SamplesheetError, "missing: Kommentar"):
            ss.parse_samplesheet(path)

    def test_a_semicolon_sheet_is_rejected_with_a_hint(self):
        path = self.sheet(HEADER.replace(",", ";") + "\n" + row().replace(",", ";") + "\n")

        with self.assertRaisesRegex(ss.SamplesheetError, "semicolon"):
            ss.parse_samplesheet(path)

    def test_mixed_experiments_are_rejected(self):
        path = self.sheet("\n".join([HEADER, row(), row(experiment="PBHG-17_260901")]) + "\n")

        with self.assertRaisesRegex(ss.SamplesheetError, "2 different Experiments"):
            ss.parse_samplesheet(path)

    def test_an_empty_experiment_is_rejected(self):
        path = self.sheet(HEADER + "\n" + row(experiment="") + "\n")

        with self.assertRaisesRegex(ss.SamplesheetError, "line 2 has an empty Experiment"):
            ss.parse_samplesheet(path)

    def test_a_short_row_is_rejected(self):
        path = self.sheet(HEADER + "\nwp1,pacbio,{}\n".format(EXP))

        with self.assertRaisesRegex(ss.SamplesheetError, "line 2 has 3 fields"):
            ss.parse_samplesheet(path)

    def test_a_header_without_samples_is_rejected(self):
        path = self.sheet(HEADER + "\n")

        with self.assertRaisesRegex(ss.SamplesheetError, "no samples"):
            ss.parse_samplesheet(path)

    def test_an_empty_file_is_rejected(self):
        with self.assertRaisesRegex(ss.SamplesheetError, "empty"):
            ss.parse_samplesheet(self.sheet(""))

    def test_a_missing_file_is_rejected(self):
        with self.assertRaisesRegex(ss.SamplesheetError, "could not read"):
            ss.parse_samplesheet(os.path.join(self.dir, "nope.csv"))

    def test_an_experiment_unusable_as_a_directory_is_rejected(self):
        for bad in ("PBHG 16", "../etc", "PBHG/16", "-PBHG16"):
            with self.subTest(bad=bad):
                path = self.sheet(HEADER + "\n" + row(experiment=bad) + "\n")
                with self.assertRaisesRegex(ss.SamplesheetError, "not usable as a directory"):
                    ss.parse_samplesheet(path)


class FakeActionService(object):
    def __init__(self):
        self.store = {}
        self.calls = []

    def get_value(self, name, local=True, decrypt=False):
        self.calls.append(("get", name, local))
        return self.store.get(name)

    def set_value(self, name, value, ttl=None, local=True, encrypt=False):
        self.calls.append(("set", name, local))
        self.store[name] = value


class RegisterActionTests(_TmpDir):

    def _run(self, path, service=None):
        service = service or FakeActionService()
        action = action_mod.RegisterPacbioSamplesheet(config={}, action_service=service)
        return action.run(samplesheet_path=path), service

    def test_registers_a_pending_record(self):
        path = self.sheet(HEADER + "\n" + row() + "\n")
        result, service = self._run(path)

        key = ss.EXPERIMENT_KEY_PREFIX + EXP
        self.assertEqual(result, {"experiment": EXP, "key": key, "n_samples": 1})
        record = json.loads(service.store[key])
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["samplesheet_path"], path)
        self.assertIn("registered_at", record)

    def test_uses_global_keys_the_sensor_can_see(self):
        _, service = self._run(self.sheet(HEADER + "\n" + row() + "\n"))

        self.assertTrue(all(local is False for _, _, local in service.calls))

    def test_an_already_registered_experiment_fails_and_is_left_alone(self):
        service = FakeActionService()
        key = ss.EXPERIMENT_KEY_PREFIX + EXP
        service.store[key] = '{"status": "dispatched"}'

        with self.assertRaisesRegex(ss.SamplesheetError, "already registered"):
            self._run(self.sheet(HEADER + "\n" + row() + "\n"), service)
        self.assertEqual(service.store[key], '{"status": "dispatched"}')

    def test_a_bad_sheet_fails_without_writing(self):
        service = FakeActionService()
        with self.assertRaises(ss.SamplesheetError):
            self._run(self.sheet("nonsense\n"), service)
        self.assertEqual(service.store, {})


class FakeSensorService(object):
    def __init__(self):
        self.dispatched = []

    def get_logger(self, name):
        return types.SimpleNamespace(info=lambda *a, **k: None,
                                     warning=lambda *a, **k: None,
                                     error=lambda *a, **k: None)

    def dispatch(self, trigger, payload):
        self.dispatched.append((trigger, payload))


class SamplesheetSensorTests(_TmpDir):

    def _sensor(self, folders):
        service = FakeSensorService()
        sensor = sensor_mod.PacbioSamplesheetSensor(
            sensor_service=service, config={"pacbio_samplesheet_folders": folders}
        )
        sensor.setup()
        return sensor, service

    def test_a_new_sheet_is_dispatched_once(self):
        path = self.sheet(HEADER + "\n" + row() + "\n")
        sensor, service = self._sensor([self.dir])
        sensor.poll()
        sensor.poll()

        self.assertEqual(len(service.dispatched), 1)
        trigger, payload = service.dispatched[0]
        self.assertEqual(trigger, "ductus.pacbio_samplesheet_received")
        self.assertEqual(payload["samplesheet_path"], path)

    def test_non_csv_files_are_ignored(self):
        self.sheet("x", name="notes.txt")
        sensor, service = self._sensor([self.dir])
        sensor.poll()

        self.assertEqual(service.dispatched, [])

    def test_a_missing_folder_does_not_kill_the_sensor(self):
        sensor, service = self._sensor([os.path.join(self.dir, "gone")])
        sensor.poll()

        self.assertEqual(service.dispatched, [])


if __name__ == "__main__":
    unittest.main()
