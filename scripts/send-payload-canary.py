#!/usr/bin/env python3
"""Send a payload canary by hand, as the canary agent sends one
(site-canary IMPLEMENTATION.md, Payload canaries): the deployed site-canary
CLI, `canary payload-canary`, in the deployed environment, so the run is a
ProbeRun of kind payload whose checklist verdict the canary agent collects.

The canary page's Run control does not carry an Event Service event count;
this does (--es-events), for an Event Service canary in a queue's
production shape (NERSC_PERLMUTTER.md, Payload canaries and probes).
production.env is read as key/value data, never sourced. Arguments after
``--`` go to `canary payload-canary` unchanged.

    send-payload-canary.py -- --task <PCS task> --queue NERSC_Perlmutter_epic_es \\
        --es-events 80000 --switch EPICPROD_SWITCH_ES_FATAL_RANGES=1 \\
        --sender 'swf-1 for Torre' --json
"""
import os
from pathlib import Path
import subprocess
import sys

DEPLOYED = Path('/opt/swf-monitor/current')
PRODUCTION_ENV = Path('/opt/swf-monitor/config/env/production.env')


def key_values(path):
    values = {}
    for raw in Path(path).read_text().splitlines():
        raw = raw.strip().removeprefix('export ')
        if raw and not raw.startswith('#') and '=' in raw:
            key, value = raw.split('=', 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def main():
    passed = sys.argv[1:]
    if passed[:1] == ['--']:
        passed = passed[1:]
    if not passed or passed[0] in ('-h', '--help'):
        print(__doc__)
        return 0 if passed else 2
    env = dict(os.environ, **key_values(PRODUCTION_ENV))
    cmd = [str(DEPLOYED / '.venv/bin/python'), '-m', 'canary', 'payload-canary'] + passed
    return subprocess.run(cmd, env=env, cwd='/', timeout=900).returncode


if __name__ == '__main__':
    sys.exit(main())
