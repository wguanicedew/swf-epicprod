#!/usr/bin/env python3
"""Point GREX's, or with --site osg the OSG production queue's, live native
template at another staged runtime (docs/NATIVE_PILOT_CANARY.md, GREX;
docs/OSG_SUBMISSION.md).

Runs as root on pandaharvester01 for GREX, on osgsub01 for OSG. Every asset path of the template names one
runtime directory under harvester_common; this replaces that directory and
the ``+EpicprodNative`` tag and changes nothing else (resources, lifetime,
CE, Harvester identities stay). The template is read only when its SHA-256
is the one given; every file the new template names must exist. Without
--apply it prints the change. With --apply the old template is kept beside
it as ``<template>.before-<label>-<UTC stamp>`` and the new one replaces it
atomically. Harvester reads the template at each submission; workers already
submitted keep their transferred runtime.

    retarget-native-grex.py --runtime /data/atlpan/harvester_common/native-grex-X \\
        --tag grex-X --label X --expected-sha256 <current> [--apply]
    retarget-native-grex.py --site osg --runtime /var/data/atlpan/harvester_common/native-X \\
        --tag X --label X --expected-sha256 <current> [--apply]
"""
import argparse
import difflib
import hashlib
import os
from pathlib import Path
import re
import shutil
import time

# Per site: the live template, the directory holding the runtimes, and the
# runtime directories' name prefix.
SITES = {
    'grex': ('/data/atlpan/harvester_common/submit_pilot3_pull_umgrex.sdf',
             '/data/atlpan/harvester_common/', 'native-grex-'),
    'osg': ('/var/data/atlpan/harvester_common/submit_pilot2_pull_bnl_osg.sdf',
            '/var/data/atlpan/harvester_common/', 'native-'),
}
TAG = re.compile(r'(?m)^\+EpicprodNative\s*=\s*"[^"\n]*"\s*$')


def retarget(text, runtime, tag, site='grex'):
    _, root, prefix = SITES[site]
    runtime_path = re.compile(re.escape(root) + '(' + re.escape(prefix) + r'[A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)')
    names = {m.group(1) for m in runtime_path.finditer(text)}
    if len(names) != 1:
        raise ValueError(f'expected one runtime directory in the template, found {sorted(names)}')
    new_name = Path(runtime).name
    if str(Path(runtime).parent) + '/' != root or not new_name.startswith(prefix):
        raise ValueError(f'the runtime must be a {prefix}* directory under {root}')
    if len(TAG.findall(text)) != 1 or not re.fullmatch(r'[A-Za-z0-9._-]+', tag):
        raise ValueError('expected one +EpicprodNative line and a plain tag')
    out = text.replace(root + names.pop() + '/', root + new_name + '/')
    out = TAG.sub(f'+EpicprodNative = "{tag}"', out)
    missing = [m.group(0) for m in runtime_path.finditer(out) if not os.path.isfile(m.group(0))]
    if missing:
        raise ValueError('files the new template names are missing: ' + ', '.join(missing))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--site', choices=sorted(SITES), default='grex')
    ap.add_argument('--template', help="default: the site's live template")
    ap.add_argument('--runtime', required=True)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--label', required=True, help='names the backup')
    ap.add_argument('--expected-sha256', required=True)
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    path = Path(a.template or SITES[a.site][0])
    before = path.read_bytes()
    digest = hashlib.sha256(before).hexdigest()
    if digest != a.expected_sha256:
        raise SystemExit(f'template is {digest}, not the expected {a.expected_sha256}; nothing changed')
    after = retarget(before.decode(), a.runtime, a.tag, a.site)
    print(''.join(difflib.unified_diff(before.decode().splitlines(True), after.splitlines(True),
                                       str(path), str(path) + ' (new)')), end='')
    print('before', digest)
    print('after ', hashlib.sha256(after.encode()).hexdigest())
    if not a.apply:
        print('plan only; --apply installs it')
        return
    backup = path.with_name(path.name + f'.before-{a.label}-{time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())}')
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + '.new')
    tmp.write_text(after)
    shutil.copystat(path, tmp)
    st = path.stat()
    os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, path)
    print('installed; backup', backup)


if __name__ == '__main__':
    main()
