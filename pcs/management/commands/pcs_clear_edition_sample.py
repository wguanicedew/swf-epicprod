"""Clear the sample of named editions by direct update, ahead of
pcs_rebind_editions (pcs.edition_repair). Dry run unless --apply."""
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from pcs.edition_repair import apply_clear_sample, plan_clear_sample


class Command(BaseCommand):
    help = ('Clear the sample of exactly the named editions without saving them, '
            'so each stays on its physics configuration until pcs_rebind_editions '
            'moves it. Dry run unless --apply.')

    def add_arguments(self, parser):
        parser.add_argument('--edition', action='append', required=True, type=int,
                            dest='editions', help='Edition id (repeat for each).')
        parser.add_argument('--apply', action='store_true',
                            help='Write. Without it nothing is written.')
        parser.add_argument('--actor', default='',
                            help='The acting person (login); required with --apply.')
        parser.add_argument('--reason', default='',
                            help='Recorded on every edition; required with --apply.')

    def handle(self, **options):
        pks = list(dict.fromkeys(options['editions']))
        plan = plan_clear_sample(pks)
        refused = False
        for entry in plan:
            if 'composed_name' in entry:
                self.stdout.write(
                    f"edition {entry['pk']} {entry['campaign'] or '-'} "
                    f"{entry['pc'] or '-'} sample {entry['sample'] or '(none)'}")
                self.stdout.write(f"  {entry['composed_name']}")
                self.stdout.write(f"  -> {entry['new_name']}")
            for line in entry['problems']:
                refused = True
                self.stdout.write(self.style.WARNING(
                    f"refused: edition {entry['pk']}: {line}"))
        self.stdout.write(f'{len(plan)} editions.')
        if not options['apply']:
            self.stdout.write('Dry run: nothing written.')
            return
        if not options['actor'] or not options['reason']:
            raise CommandError('--apply needs --actor and --reason.')
        if refused:
            raise CommandError('Not applied: the plan has problems (above).')
        try:
            apply_clear_sample(pks, actor=options['actor'], reason=options['reason'])
        except ValidationError as e:
            raise CommandError('Not applied: ' + '; '.join(e.messages))
        self.stdout.write(self.style.SUCCESS(
            f'{len(plan)} editions: sample cleared, configurations unchanged.'))
