#!/usr/bin/env python
"""Rename a PCS campaign that holds no work yet.

A future campaign is named before its software exists, and the name can
change before any task or dataset is placed in it (26.09 became 26.12 on
2026-12-08). This script renames such a Campaign row and carries its open
campaign-plan proposals (CONTINUOUS_PRODUCTION.md, Campaign assembly),
which are keyed on the campaign name, to the new name. It refuses a
campaign that holds tasks or datasets, whose names embed its version, and
a new name already in use. One campaign_renamed action is recorded.
Decided proposals stay under the name they were decided for.

Dry-run by default. By hand, on swf-testbed:

    cd /data/wenauseic/github/swf-monitor/src
    ../../swf-testbed/.venv/bin/python \\
        ../../swf-epicprod/scripts/campaign-rename.py \\
        --from 26.09 --to 26.12 --by wenaus [--apply]
"""
import argparse
import json
import os
import sys

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402

from ai.models import Proposal  # noqa: E402
from ai.services import decision_hash  # noqa: E402
from monitor_app.epicprod_logging import log_epicprod_action  # noqa: E402
from pcs.models import Campaign, Dataset, ProdTask  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--from', dest='old', required=True)
    parser.add_argument('--to', dest='new', required=True)
    parser.add_argument('--by', required=True, help='username the change is recorded for')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    old, new = args.old.strip(), args.new.strip()

    campaign = Campaign.objects.filter(name=old).first()
    refusal = None
    if campaign is None:
        refusal = f'no campaign named {old!r}'
    elif Campaign.objects.filter(name=new).exists():
        refusal = f'a campaign named {new!r} already exists'
    else:
        tasks = ProdTask.objects.filter(campaign=campaign).count()
        datasets = Dataset.objects.filter(campaign=campaign).count()
        if tasks or datasets:
            refusal = (f'{old} holds {tasks} task(s) and {datasets} dataset(s); '
                       'their names embed its version')
    if refusal:
        print(json.dumps({'ok': False, 'error': refusal}))
        return 1

    open_rows = Proposal.objects.filter(action='campaign_plan', status='proposed',
                                        counterpart_key=old)
    summary = {'ok': True, 'applied': args.apply, 'from': old, 'to': new,
               'lifecycle': campaign.lifecycle, 'proposals': open_rows.count()}
    if args.apply:
        with transaction.atomic():
            campaign.name = new
            campaign.save(update_fields=['name', 'updated_at'])
            for row in open_rows:
                row.counterpart_key = new
                row.payload = {**(row.payload or {}), 'campaign': new}
                row.input_hash = decision_hash('campaign_plan', row.payload)
                row.save(update_fields=['counterpart_key', 'payload', 'input_hash'])
        log_epicprod_action(
            'script', 'campaign_renamed', subject_type='campaign', subject_key=new,
            username=args.by, sublevel='high', live_default=False, previous=old,
            proposals=summary['proposals'],
            message=(f'Campaign {old} renamed {new} ({campaign.lifecycle}); '
                     f"{summary['proposals']} open plan proposal(s) carried over."))
    print(json.dumps(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
