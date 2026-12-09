"""A fake SMRT Link for end-to-end testing of the PacBio chain:

    samplesheet -> register_pacbio_experiment -> smrtlink_sensor
      -> pacbio_experiment_run_complete -> transfer_bams_to_cluster

Serves the endpoints that sensors/smrtlink_sensor.py and lib/smrt_client.py
actually call:

    POST /token
    GET  /SMRTLink/1.0.0/status
    GET  /SMRTLink/1.0.0/smrt-link/runs
    GET  /SMRTLink/1.0.0/smrt-link/runs/<run_uuid>
    GET  /SMRTLink/1.0.0/smrt-link/runs/<run_uuid>/collections
    GET  /SMRTLink/1.0.0/smrt-link/runs/<run_uuid>/collections/<uuid>/barcodes
    GET  /SMRTLink/1.0.0/smrt-link/datasets/ccsreads/<ccs_id>

It serves one run. Its collections report Running for --complete-after
seconds, then Complete -- or Failed for the wells in --failed-wells. Every
start serves a fresh run uniqueId, so restarting gives the sensor a run it has
not seen; the run NAME is --run-name, which is what a samplesheet's
Experiment has to match.

Unless --no-seed is given, it writes dummy BAMs where each collection's
collectionPathUri points, laid out as a Revio does:

    <data-root>/<run_name>/<n>_<well>/hifi_reads/<movie>.hifi_reads.bam
        (--barcodes 0: one undemultiplexed BAM)
    <data-root>/<run_name>/<n>_<well>/hifi_reads/<movie>.hifi_reads.bc20NN.bam
    <data-root>/<run_name>/<n>_<well>/hifi_reads/<movie>.hifi_reads.unassigned.bam
        (--barcodes N: demultiplexed on the instrument)

Failed wells get no BAMs. The directory must be readable from the st2 host:
transfer_bams resolves collection paths on its own filesystem.

With --samplesheet-dir it also writes <run_name>.csv there -- a valid
samplesheet whose Experiment is the run name -- which is what starts the
chain when that directory is in pacbio_samplesheet_folders.

Usage (needs Flask: pip install flask):

    python3 tests/mock_smrtlink_server.py --run-name PBHG-16_260828 \\
        --wells A01,B01,C01 --barcodes 5 --failed-wells C01 \\
        --data-root /tmp/smrtlink-mock/data \\
        --samplesheet-dir /tmp/smrtlink-mock/samplesheets \\
        --complete-after 300

Then point the pack's base_url at http://<this host>:9999 and set
smrtlink.username / smrtlink.password in the datastore to anything.
"""

import argparse
import csv
import os
import time
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, request

FAKE_TOKEN = "fake-token-abc123"
FIRST_BARCODE = 2035
SAMPLESHEET_HEADER = [
    "Workpackage", "Analysis", "Experiment", "Sample_ID",
    "Description", "PED", "Sex", "Kommentar",
]

app = Flask(__name__)
STATE = {}


def _build_run(run_name, data_root, wells, barcodes, failed_wells, complete_after):
    now = datetime.now(timezone.utc)
    run_uuid = str(uuid.uuid4())
    stamp = now.strftime("%y%m%d_%H%M%S")
    collections = []
    for i, well in enumerate(wells, start=1):
        collections.append({
            "name": run_name,
            "uniqueId": str(uuid.uuid4()),
            "runId": run_uuid,
            "well": well,
            "context": "m84300_%s_s%d" % (stamp, i),
            "instrumentName": "Revio",
            "instrumentId": "84300",
            "collectionPathUri": os.path.join(data_root, run_name, "%d_%s" % (i, well)),
            "ccsId": str(uuid.uuid4()),
            "numBarcodes": barcodes,
            "movieMinutes": 1440,
            "startedAt": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "_final_status": "Failed" if well in failed_wells else "Complete",
        })
    return {
        "run": {
            "name": run_name,
            "uniqueId": run_uuid,
            "context": "r84300_%s" % now.strftime("%Y%m%d_%H%M%S"),
            "createdAt": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "summary": "Mock run served by tests/mock_smrtlink_server.py",
            "multiJobId": None,
        },
        "collections": collections,
        "barcodes": barcodes,
        "complete_at": time.monotonic() + complete_after,
    }


def _seed_bams(collections, barcodes, size_mb):
    chunk = b"\0" * (1024 * 1024)
    for c in collections:
        if c["_final_status"] != "Complete":
            continue
        out_dir = os.path.join(c["collectionPathUri"], "hifi_reads")
        os.makedirs(out_dir, exist_ok=True)
        if barcodes:
            names = ["%s.hifi_reads.bc%d.bam" % (c["context"], FIRST_BARCODE + b)
                     for b in range(barcodes)]
            names.append("%s.hifi_reads.unassigned.bam" % c["context"])
        else:
            names = ["%s.hifi_reads.bam" % c["context"]]
        for name in names:
            with open(os.path.join(out_dir, name), "wb") as fh:
                for _ in range(size_mb):
                    fh.write(chunk)
        print("seeded %d BAM(s) in %s" % (len(names), out_dir))


def _write_samplesheet(directory, run_name, barcodes):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "%s.csv" % run_name)
    with open(path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(SAMPLESHEET_HEADER)
        for n in range(max(barcodes, 1)):
            writer.writerow(["wp1", "pacbio", run_name, "D26-%05d" % (n + 1),
                             "", "", "", ""])
    print("wrote samplesheet %s" % path)


@app.before_request
def _check_auth():
    if request.path.startswith("/SMRTLink/") and \
            request.headers.get("Authorization") != "Bearer %s" % FAKE_TOKEN:
        return jsonify({"message": "unauthorized"}), 401
    return None


def _is_run(run_uuid):
    return STATE["run"]["uniqueId"] == run_uuid


def _public(collection):
    done = time.monotonic() >= STATE["complete_at"]
    out = {k: v for k, v in collection.items() if not k.startswith("_")}
    out["status"] = collection["_final_status"] if done else "Running"
    return out


@app.post("/token")
def token():
    return jsonify({"access_token": FAKE_TOKEN, "expires_in": 7200})


@app.get("/SMRTLink/1.0.0/status")
def status():
    return jsonify({"version": "25.1-mock", "user": "testuser"})


@app.get("/SMRTLink/1.0.0/smrt-link/runs")
def runs():
    return jsonify([STATE["run"]])


@app.get("/SMRTLink/1.0.0/smrt-link/runs/<run_uuid>")
def run_details(run_uuid):
    if not _is_run(run_uuid):
        return jsonify({"message": "no such run"}), 404
    return jsonify(STATE["run"])


@app.get("/SMRTLink/1.0.0/smrt-link/runs/<run_uuid>/collections")
def collections(run_uuid):
    if not _is_run(run_uuid):
        return jsonify({"message": "no such run"}), 404
    return jsonify([_public(c) for c in STATE["collections"]])


@app.get("/SMRTLink/1.0.0/smrt-link/runs/<run_uuid>/collections/<collection_uuid>/barcodes")
def barcodes(run_uuid, collection_uuid):
    if not _is_run(run_uuid):
        return jsonify({"message": "no such run"}), 404
    return jsonify([
        {"barcodeName": "bc%d--bc%d" % (FIRST_BARCODE + b, FIRST_BARCODE + b),
         "bioSampleName": "D26-%05d" % (b + 1)}
        for b in range(STATE["barcodes"])
    ])


@app.get("/SMRTLink/1.0.0/smrt-link/datasets/ccsreads/<ccs_id>")
def ccsreads(ccs_id):
    # Demultiplexed on the instrument: one child dataset per barcode.
    return jsonify({"uuid": ccs_id, "numChildren": STATE["barcodes"]})


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address; 0.0.0.0 if st2 runs elsewhere (default %(default)s)")
    parser.add_argument("--port", type=int, default=9999)
    parser.add_argument("--run-name", default=None,
                        help="the SMRT Link run name = samplesheet Experiment "
                             "(default: mock_run_<YYYYmmdd_HHMMSS>)")
    parser.add_argument("--wells", default="A01",
                        help="comma-separated wells, one collection each, max 8 (default %(default)s)")
    parser.add_argument("--barcodes", type=int, default=0,
                        help="barcodes per well, demultiplexed on instrument; 0 = none (default %(default)s)")
    parser.add_argument("--failed-wells", default="",
                        help="comma-separated wells that end Failed instead of Complete")
    parser.add_argument("--complete-after", type=int, default=0,
                        help="seconds the collections report Running first (default %(default)s)")
    parser.add_argument("--data-root", default="/tmp/smrtlink-mock/data",
                        help="where collectionPathUri points and BAMs are seeded (default %(default)s)")
    parser.add_argument("--samplesheet-dir", default=None,
                        help="also write <run-name>.csv here (a pacbio_samplesheet_folders entry)")
    parser.add_argument("--bam-size-mb", type=int, default=1)
    parser.add_argument("--no-seed", action="store_true", help="do not write dummy BAMs")
    args = parser.parse_args()

    run_name = args.run_name or datetime.now().strftime("mock_run_%Y%m%d_%H%M%S")
    wells = [w.strip() for w in args.wells.split(",") if w.strip()]
    failed = {w.strip() for w in args.failed_wells.split(",") if w.strip()}
    if not 1 <= len(wells) <= 8:
        parser.error("--wells takes 1 to 8 wells")
    if failed - set(wells):
        parser.error("--failed-wells names wells not in --wells: %s"
                     % ", ".join(sorted(failed - set(wells))))

    STATE.update(_build_run(run_name, os.path.abspath(args.data_root), wells,
                            args.barcodes, failed, args.complete_after))
    if not args.no_seed:
        _seed_bams(STATE["collections"], args.barcodes, args.bam_size_mb)
    if args.samplesheet_dir:
        _write_samplesheet(args.samplesheet_dir, run_name, args.barcodes)

    print("serving run %s (%s): wells %s, failed %s, finished in %ds"
          % (run_name, STATE["run"]["uniqueId"], ",".join(wells),
             ",".join(sorted(failed)) or "none", args.complete_after))
    app.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
