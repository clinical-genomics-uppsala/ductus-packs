"""The bioinformatic samplesheet for a PacBio experiment, and the datastore
record that links it to a SMRT Link run.

Shared by actions/register_pacbio_samplesheet.py (writes the record) and
sensors/smrtlink_sensor.py (matches it against SMRT Link runs and updates it),
so the key layout and the record's fields live in one place.

The sheet is written by lab staff, in the same format the Illumina side and
ductus_processing_api use:

    Workpackage,Analysis,Experiment,Sample_ID,Description,PED,Sex,Kommentar

For PacBio, Experiment is the SMRT Link run name (e.g. PBHG-16_260828): the
sensor matches it against run["name"], exactly and case-sensitively. A
repeated experiment is a new run with a new name (PBHG16_attempt1,
PBHG16_attempt2), and therefore a separate registration.
"""

import csv
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lib.transfer import DEST_SUBDIR_RE  # noqa: E402

EXPECTED_HEADER = [
    "Workpackage", "Analysis", "Experiment", "Sample_ID",
    "Description", "PED", "Sex", "Kommentar",
]

# Global (local=False) datastore keys, one per experiment. Global because the
# action that writes them and the sensor that reads them would otherwise each
# see only their own namespace. One key per experiment rather than one JSON
# blob, so the action and the sensor never read-modify-write the same value.
EXPERIMENT_KEY_PREFIX = "ductus.pacbio.experiment."

STATUS_PENDING = "pending"        # registered, run not found or not finished
STATUS_DISPATCHED = "dispatched"  # transfer trigger fired
STATUS_FAILED = "failed"          # run finished with no Complete collection


class SamplesheetError(ValueError):
    pass


def experiment_key(experiment):
    return EXPERIMENT_KEY_PREFIX + experiment


def new_record(experiment, samplesheet_path, n_samples):
    return {
        "experiment": experiment,
        "samplesheet_path": samplesheet_path,
        "n_samples": n_samples,
        "registered_at": datetime.now(timezone.utc).isoformat(),
        "status": STATUS_PENDING,
    }


def dump_record(record):
    return json.dumps(record, sort_keys=True)


def parse_samplesheet(path):
    """Return (experiment, n_samples) for a samplesheet, or raise
    SamplesheetError saying exactly what is wrong with it.

    Comma-delimited only. utf-8-sig so a byte-order mark from an Excel export
    does not end up glued to "Workpackage". Rows that are entirely empty
    (Excel's trailing ",,,,,,,") are skipped; any other row counts.
    """
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.reader(fh))
    except (OSError, UnicodeDecodeError) as e:
        raise SamplesheetError("could not read samplesheet %s: %s" % (path, e))

    if not rows:
        raise SamplesheetError("samplesheet %s is empty" % path)

    header = [cell.strip() for cell in rows[0]]
    if header != EXPECTED_HEADER:
        hint = ""
        if len(rows[0]) == 1 and ";" in rows[0][0]:
            hint = " -- it looks semicolon-delimited; only commas are accepted"
        missing = [c for c in EXPECTED_HEADER if c not in header]
        extra = [c for c in header if c not in EXPECTED_HEADER]
        raise SamplesheetError(
            "samplesheet %s has header %s, expected %s (missing: %s; unexpected: %s)%s"
            % (path, ",".join(header), ",".join(EXPECTED_HEADER),
               ", ".join(missing) or "none", ", ".join(extra) or "none", hint)
        )

    exp_col = EXPECTED_HEADER.index("Experiment")
    experiments = set()
    n_samples = 0
    for line_no, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(EXPECTED_HEADER):
            raise SamplesheetError(
                "samplesheet %s line %d has %d fields, expected %d"
                % (path, line_no, len(row), len(EXPECTED_HEADER))
            )
        value = row[exp_col].strip()
        if not value:
            raise SamplesheetError(
                "samplesheet %s line %d has an empty Experiment" % (path, line_no)
            )
        experiments.add(value)
        n_samples += 1

    if n_samples == 0:
        raise SamplesheetError("samplesheet %s has a header but no samples" % path)
    if len(experiments) > 1:
        raise SamplesheetError(
            "samplesheet %s names %d different Experiments (%s); one sheet must "
            "describe exactly one SMRT Link run"
            % (path, len(experiments), ", ".join(sorted(experiments)))
        )

    experiment = experiments.pop()
    # It becomes the destination directory on the cluster (dest_subdir) and
    # part of a datastore key, so it has to be a safe single path segment.
    if not DEST_SUBDIR_RE.match(experiment):
        raise SamplesheetError(
            "Experiment %r in %s is not usable as a directory name (allowed: "
            "letters, digits, '.', '_', '-', not starting with '.' or '-')"
            % (experiment, path)
        )
    return experiment, n_samples
