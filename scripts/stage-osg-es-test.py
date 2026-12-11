#!/usr/bin/env python3
"""Stage an Event Service test runtime for task-bound OSG pilots on osgsub01.

Downloads a published native ES runtime tarball (the one Perlmutter runs),
checks its SHA-256, unpacks it into a new directory, and replaces its
queuedata-source.json with the OSG queue's own, adding the es_events and
es_failover activities as copies of pw (the GREX ES canary's rule,
scripts/render-native-grex.py). The production OSG assets are not touched.
The directory is then the --dir of scripts/submit-native-cohort.py.
docs/NATIVE_PILOT_CANARY.md, OSG Event Service test.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import urllib.request

RUNTIME_URL = ('https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/'
               'native-runtime-perlmutter-es-batch-b42c479.tar.gz')
RUNTIME_SHA256 = 'e0034eb0df0b860bc0acbc21486749d95eae4a87a1a9cd334b06c84f5b57a253'
OSG_QUEUEDATA = ('/var/data/atlpan/harvester_common/native-local-schedconfig-20261025T151524Z/'
                 'queuedata-source.json')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dir', required=True, help='new directory to create')
    ap.add_argument('--url', default=RUNTIME_URL)
    ap.add_argument('--sha256', default=RUNTIME_SHA256)
    ap.add_argument('--queuedata', default=OSG_QUEUEDATA, help="the OSG queue's queue-data source")
    a = ap.parse_args()
    dest = Path(a.dir)
    dest.mkdir()  # refuses an existing directory
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.tar.gz') as tmp:
        with urllib.request.urlopen(a.url, timeout=120) as response:
            tmp.write(response.read())
        tmp.flush()
        digest = hashlib.sha256(Path(tmp.name).read_bytes()).hexdigest()
        if digest != a.sha256:
            sys.exit(f'runtime SHA-256 {digest} is not the expected {a.sha256}')
        with tarfile.open(tmp.name) as archive:
            for member in archive.getmembers():
                if not member.isfile() or '/' in member.name or member.name.startswith('.'):
                    sys.exit(f'unexpected runtime member {member.name}')
            # members are checked above; the data filter where this Python has it
            archive.extractall(dest, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
    manifest = json.loads((dest / 'manifest.json').read_text())
    if not manifest.get('es_batch_channel'):
        sys.exit('the runtime declares no es_batch_channel')
    queue = json.loads(Path(a.queuedata).read_text())
    for key in ('acopytools', 'astorages'):
        for activity in ('es_events', 'es_failover'):
            queue[key][activity] = list(queue[key]['pw'])
    (dest / 'queuedata-source.json').write_text(json.dumps(queue, indent=2) + '\n')
    print(json.dumps({'dir': str(dest), 'runtime_sha256': digest,
                      'pilot_archive_sha256': manifest.get('pilot_archive_sha256'),
                      'queue': queue.get('nickname'), 'es_events': queue['astorages']['es_events']}))


if __name__ == '__main__':
    main()
