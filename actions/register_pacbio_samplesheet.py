import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lib.pacbio_samplesheet import (  # noqa: E402
    SamplesheetError,
    dump_record,
    experiment_key,
    new_record,
    parse_samplesheet,
)

from st2common.runners.base_action import Action  # noqa: E402


class RegisterPacbioSamplesheet(Action):
    """Parse a PacBio samplesheet and register its Experiment as pending, so
    smrtlink_sensor transfers the matching SMRT Link run once it finishes.

    Raises (fails the execution) on any problem with the sheet, and when the
    experiment is already registered: a second sheet for the same run is far
    more likely a mistake than an intended re-run, and a re-run of a finished
    experiment would otherwise silently do nothing. To re-register, delete the
    key named in the error and drop the sheet in again.
    """

    def run(self, samplesheet_path):
        experiment, n_samples = parse_samplesheet(samplesheet_path)
        key = experiment_key(experiment)

        existing = self.action_service.get_value(key, local=False)
        if existing:
            raise SamplesheetError(
                "experiment %s is already registered (%s = %s); delete that "
                "datastore key to register %s again"
                % (experiment, key, existing, samplesheet_path)
            )

        record = new_record(experiment, samplesheet_path, n_samples)
        self.action_service.set_value(key, dump_record(record), local=False)
        return {"experiment": experiment, "key": key, "n_samples": n_samples}
