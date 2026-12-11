#!/usr/bin/env python3
"""rebind-evgen-tag.py — replace an evgen tag the sources do not name.

The binding rule (docs/PCS.md, Datasets) gives an edition the evgen tag its
source names. A tag minted from a misread source carries neither the
generator nor the version of what it is bound to: e55 (``pythia6 6-eic``)
holds the 26.07.1 editions of two pythia6-eic releases, 1.0.0 and 1.3.0.
This runs ``pcs.services.rebind_anchor_editions`` scoped to that tag: each
of the family's editions on it takes the evgen tag its source supports,
found or created by ``find_or_create_evgen_tag``. The rebind renames each
edition (the former name stays resolvable from ``metadata['rebind']``) and
leaves its physics configuration, source, DIDs, targets and task links in
place. With ``--retire``, the tag is retired once no edition carries it
(``pcs.permanence.set_lifecycle``; the tag itself stays, as every issued
identity does).

``--edition`` (repeatable, an edition's id) bounds the run to the named
editions, for a correction that concerns a few records on a tag many
others carry (the SYNRAD output records on e1 and on the unrecorded
sentinel). The family is then read from each edition, every named
edition must carry the tag, and the run is refused, nothing written,
unless each of them takes a tag its source names.

The run is one transaction under the actor and reason in the identity
history, with one ``edition_rebind`` action record per campaign family.
An edition still wearing an s1 or r1 anchor takes its release pair in the
same run (the report's ``simu`` and ``reco`` counts). Dry run by default;
``--apply`` writes.

    cd /data/wenauseic/github/swf-monitor/src
    ../../swf-testbed/.venv/bin/python ../../swf-epicprod/scripts/rebind-evgen-tag.py \\
        --family 26.07 --evgen-tag e55 --by NAME [--retire] [--apply]
    ... rebind-evgen-tag.py --evgen-tag e1 --edition 3153 --edition 3484 \\
        --by NAME [--apply]
"""
import argparse
import json
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get('SWF_MONITOR_SRC',
                                  os.path.join(THIS_DIR, '..', '..', 'swf-monitor', 'src')))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from django.db import transaction  # noqa: E402

from pcs.models import Dataset, EvgenTag  # noqa: E402
from pcs.name_tokens import campaign_family  # noqa: E402
from pcs.permanence import identity_change, set_lifecycle  # noqa: E402
from pcs.services import rebind_anchor_editions  # noqa: E402


def bounded_problems(reports, named):
    """Why a run bounded to named editions may not stand, as text lines:
    every named edition must be examined and take a tag its source names."""
    problems = []
    examined = sum(r['examined'] for r in reports)
    rebound = sum(r['rebound'] for r in reports)
    if examined != len(named):
        problems.append(f'{examined} of the {len(named)} named editions carry the tag')
    if rebound != examined:
        problems.append(f'{rebound} of {examined} editions would be rebound')
    for r in reports:
        if r['evgen_unrecorded']:
            problems.append(f"{r['family']}: {r['evgen_unrecorded']} editions whose "
                            'source names no generator')
        for skipped in r['skipped_collision']:
            problems.append(f"{skipped['edition']}: {skipped['would_be']} is "
                            'already another edition')
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--family', help='Campaign family, e.g. 26.07; read from the '
                                     'editions when --edition is given')
    ap.add_argument('--evgen-tag', required=True, help='The tag to replace, e.g. e55')
    ap.add_argument('--edition', action='append', type=int, dest='editions',
                    help='Bound the run to this edition id (repeat for each)')
    ap.add_argument('--by', required=True, help='The acting person')
    ap.add_argument('--retire', action='store_true',
                    help='Retire the tag when no edition carries it after the rebind')
    ap.add_argument('--apply', action='store_true', help='Write. Without it nothing is written.')
    args = ap.parse_args()

    tag = EvgenTag.objects.get(tag_number=int(args.evgen_tag.lower().removeprefix('e')))
    reason = f'evgen tag {tag.tag_label} replaced by the binding rule'
    named = sorted(set(args.editions or []))
    if named:
        versions = dict(Dataset.objects.filter(pk__in=named)
                        .values_list('pk', 'detector_version'))
        missing = [pk for pk in named if pk not in versions]
        if missing:
            raise SystemExit(f'no edition with id {missing}')
        families = sorted({campaign_family(v) for v in versions.values()})
        if args.family and families != [args.family]:
            raise SystemExit(f'the named editions are of {families}, not {args.family}')
    elif args.family:
        families = [args.family]
    else:
        raise SystemExit('--family or --edition is required')

    def run(dry_run):
        return [rebind_anchor_editions(family, changed_by=args.by, dry_run=dry_run,
                                       evgen_tag=tag.tag_label,
                                       editions=named or None)
                for family in families]

    def show(reports):
        print(json.dumps(reports if named else reports[0], indent=1))

    if not args.apply:
        reports = run(True)
        show(reports)
        for line in (bounded_problems(reports, named) if named else []):
            print(f'refused: {line}')
        print('Dry run: nothing written.')
        return 0
    with transaction.atomic(), identity_change(args.by, reason):
        reports = run(False)
        problems = bounded_problems(reports, named) if named else []
        if problems:
            raise SystemExit('Not applied, nothing written: ' + '; '.join(problems))
        left = Dataset.objects.filter(evgen_tag=tag).count()
        reports[-1]['left_on_tag'] = left
        if args.retire:
            if left:
                raise SystemExit(f'{tag.tag_label}: {left} editions still carry it; '
                                 'not retired, nothing written')
            renamed = sum(len(r['renamed']) for r in reports)
            set_lifecycle(tag, 'retired', changed_by=args.by,
                          reason=f'{reason}; its editions renamed: {renamed}')
            reports[-1]['retired'] = tag.tag_label
    show(reports)
    return 0


if __name__ == '__main__':
    sys.exit(main())
