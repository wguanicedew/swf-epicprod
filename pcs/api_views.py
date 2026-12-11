"""
PCS REST API ViewSets.

Endpoints under /pcs/api/. All endpoints require authentication.
Tag immutability enforced: PATCH returns 400 on locked tags. Lock is one-way via POST /lock/.
Issued identities are permanent; POST /lifecycle/ records retirement or supersession.
Tag numbers auto-assigned on POST: physics from category range, e/s/r from PersistentState.
Dataset creation requires all four tags to be locked. created_by set from authenticated user.
"""
from urllib.parse import quote as urlquote

from django.urls import reverse
from django.core.exceptions import ValidationError
from .permanence import identity_change, set_lifecycle
from rest_framework import viewsets, status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from monitor_app.middleware import TunnelAuthentication
from rest_framework.decorators import (action, api_view,
    authentication_classes, permission_classes)
from rest_framework.permissions import (IsAuthenticated, IsAdminUser, AllowAny,
    IsAuthenticatedOrReadOnly, SAFE_METHODS, BasePermission)


class IsOwnerOrReadOnly(BasePermission):
    """Read open to anyone; write requires authenticated owner (by created_by username)."""
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        if request.method in SAFE_METHODS:
            return True
        return getattr(obj, 'created_by', None) == request.user.username
from rest_framework.response import Response
from django.db.models import Count
from monitor_app.models import UserPreference

from .models import (
    PhysicsCategory, PhysicsTag, EvgenTag, SimuTag, RecoTag, BackgroundTag,
    Dataset, EvgenMark, ProdConfig, ProdTask, PandaTasks, Questionnaire,
)
from .serializers import (
    PhysicsCategorySerializer, PhysicsTagSerializer,
    EvgenTagSerializer, SimuTagSerializer, RecoTagSerializer, BackgroundTagSerializer,
    DatasetSerializer, ProdConfigSerializer, ProdTaskSerializer,
    QuestionnaireSerializer,
)
from .schemas import validate_parameters, get_tag_model
from . import services
from monitor_app.epicprod_logging import log_epicprod_action
from .services import ServiceError


class PhysicsCategoryViewSet(viewsets.ModelViewSet):
    """CRUD for physics categories. Categories are mutable (no lock lifecycle)."""
    queryset = PhysicsCategory.objects.annotate(tag_count=Count('tags'))
    serializer_class = PhysicsCategorySerializer
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticatedOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user.username)


class _TagViewSetMixin:
    """Shared behavior for all tag ViewSets: draft/locked lifecycle, PATCH guard, permanent disposition actions."""
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticatedOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    lookup_field = 'tag_number'

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.lifecycle != 'active':
            return Response({'detail': 'Reactivate this tag before editing or locking it.'}, status=400)
        if instance.status == 'locked':
            return Response(
                {'detail': f'Tag {instance.tag_label} is locked and cannot be modified.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if 'status' in request.data:
            return Response(
                {'detail': 'Use the /lock/ endpoint to change status.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if 'category' in request.data and str(request.data['category']) != str(getattr(instance, 'category_id', '')):
            return Response({'detail': 'Category is part of the permanent identity. Create a new tag.'}, status=400)
        with identity_change(request.user.username, 'Draft tag correction'):
            return super().partial_update(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def lock(self, request, **kwargs):
        instance = self.get_object()
        if instance.lifecycle != 'active':
            return Response({'detail': 'Reactivate this tag before editing or locking it.'}, status=400)
        if instance.status == 'locked':
            return Response(
                {'detail': f'Tag {instance.tag_label} is already locked.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with identity_change(request.user.username, 'Tag locked'):
            instance.status = 'locked'
            instance.save(update_fields=['status', 'updated_at'])
        return Response(self.get_serializer(instance).data)

    def get_queryset(self):
        qs = super().get_queryset()
        # Detail retrieval always resolves retired identities and old links.
        if self.action == 'list' and self.request.query_params.get('include_retired') != '1':
            qs = qs.filter(lifecycle='active')
        return qs

    @action(detail=True, methods=['post'], url_path='delete')
    def soft_delete(self, request, **kwargs):
        return Response({'detail': 'Issued tags are permanent. Use /lifecycle/ with a reason.'},
                        status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        return Response({'detail': 'Issued tags are permanent.'},
                        status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @action(detail=True, methods=['post'])
    def lifecycle(self, request, **kwargs):
        instance = self.get_object()
        if instance.created_by != request.user.username and not request.user.is_staff:
            return Response({'detail': 'Only the creator or staff can change this disposition.'},
                            status=status.HTTP_403_FORBIDDEN)
        replacement = None
        label = request.data.get('replacement', '')
        if label:
            replacement = type(instance).objects.filter(tag_label=label).first()
            if replacement is None:
                return Response({'detail': 'Replacement tag not found.'}, status=400)
        try:
            instance = set_lifecycle(instance, request.data.get('lifecycle'),
                                     reason=request.data.get('reason'),
                                     changed_by=request.user.username, replacement=replacement)
        except ValidationError as exc:
            return Response({'detail': ' '.join(exc.messages)}, status=400)
        return Response(self.get_serializer(instance).data)


class PhysicsTagViewSet(_TagViewSetMixin, viewsets.ModelViewSet):
    queryset = PhysicsTag.objects.select_related('category')
    serializer_class = PhysicsTagSerializer

    def create(self, request, *args, **kwargs):
        category_digit = request.data.get('category')
        if not category_digit:
            return Response(
                {'category': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            category = PhysicsCategory.objects.get(digit=category_digit)
        except PhysicsCategory.DoesNotExist:
            return Response(
                {'category': [f'Category {category_digit} does not exist.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        tag_number = PhysicsTag.allocate_next(category)
        data = request.data.copy()
        data['tag_number'] = tag_number
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save(tag_number=tag_number, tag_label=f"p{tag_number}",
                        created_by=request.user.username)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class _SimpleTagViewSet(_TagViewSetMixin, viewsets.ModelViewSet):
    tag_type = None

    def create(self, request, *args, **kwargs):
        model = get_tag_model(self.tag_type)
        tag_number = model.allocate_next()
        prefix = self.tag_type
        data = request.data.copy()
        data['tag_number'] = tag_number
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save(tag_number=tag_number, tag_label=f"{prefix}{tag_number}",
                        created_by=request.user.username)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class EvgenTagViewSet(_SimpleTagViewSet):
    queryset = EvgenTag.objects.all()
    serializer_class = EvgenTagSerializer
    tag_type = 'e'


class SimuTagViewSet(_SimpleTagViewSet):
    queryset = SimuTag.objects.all()
    serializer_class = SimuTagSerializer
    tag_type = 's'


class RecoTagViewSet(_SimpleTagViewSet):
    queryset = RecoTag.objects.all()
    serializer_class = RecoTagSerializer
    tag_type = 'r'


class BackgroundTagViewSet(_SimpleTagViewSet):
    queryset = BackgroundTag.objects.all()
    serializer_class = BackgroundTagSerializer
    tag_type = 'k'


class DatasetViewSet(viewsets.ModelViewSet):
    """Dataset CRUD. POST composes tags and creates block 1. No DELETE.

    Tags may be draft during alpha — reproducibility locking is enforced at
    submission prep, not composition. See docs/COMMISSIONING_RELAXATIONS.md."""
    queryset = Dataset.objects.select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag'
    )
    serializer_class = DatasetSerializer
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticatedOrReadOnly]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # An edition belongs to the campaign its detector version names,
        # so the campaign plan lists it; composed by hand it carried none.
        from .models import Campaign
        from .name_tokens import campaign_family
        campaign = Campaign.objects.filter(
            name=campaign_family(serializer.validated_data.get('detector_version') or '')
        ).first()
        # The composed name is the identity; one another edition already
        # holds is refused, as an edit to it is (partial_update).
        # Built from everything that will be saved, so it names what
        # build_dataset_name will name, the trial suffix from metadata included.
        probe = Dataset(**serializer.validated_data)
        new_name = probe.build_dataset_name()
        holder = Dataset.objects.filter(composed_name=new_name).first()
        if holder is not None:
            return Response(
                {'detail': f'{new_name} is already edition {holder.pk}; '
                           f'edit or use that one.'},
                status=status.HTTP_409_CONFLICT)
        instance = serializer.save(created_by=request.user.username,
                                   **({'campaign': campaign} if campaign else {}))
        return Response(self.get_serializer(instance).data, status=status.HTTP_201_CREATED)

    _TAG_FIELDS = ('physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag',
                   'background_tag', 'sample_name', 'detector_version',
                   'detector_config')

    def partial_update(self, request, *args, **kwargs):
        """Edit an edition from the datasets compose page.

        The tags compose the name, so a tag change renames the edition and
        rebinds its physics configuration. That is allowed while nothing
        has run under the name: an edition with a PanDA attempt keeps the
        tags its data was produced under. The former name is recorded in
        ``metadata['rebind']`` and still resolves, and a request anchored
        on it follows. A name another edition already holds is refused.
        """
        from django.utils import timezone as _tz
        from monitor_app.epicprod_logging import log_epicprod_action
        from .models import PandaTasks, ProdRequest

        instance = self.get_object()
        # The input's source location of an evgen edition: the EVGEN path
        # the assimilation matches against the registered inventory
        # (EPICPROD_EVGEN_INPUTS.md § Matching). Editable here, since a
        # location set from a line or a request can be wrong and no other
        # surface corrects it; the stale match is cleared for the next sweep.
        new_location = None
        if 'source_location' in request.data:
            new_location = str(request.data.get('source_location') or '').strip().strip('/')
            if instance.stage != 'evgen':
                return Response(
                    {'detail': 'source_location is the input path of an evgen '
                               'edition; this edition is not one.'},
                    status=status.HTTP_400_BAD_REQUEST)
            if not new_location.startswith('EVGEN/') or '..' in new_location or '//' in new_location:
                return Response(
                    {'detail': f'source_location must be an EVGEN/... path; got {new_location!r}'},
                    status=status.HTTP_400_BAD_REQUEST)
            if new_location == instance.source_location:
                new_location = None
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changing = [f for f in self._TAG_FIELDS
                    if f in serializer.validated_data
                    and serializer.validated_data[f] != getattr(instance, f)]
        old_name = instance.composed_name
        if changing and PandaTasks.objects.filter(
                prod_task__dataset=instance, jedi_task_id__isnull=False).exists():
            return Response(
                {'detail': f'{old_name} has run under this name; its tags cannot '
                           f'change. Compose a new edition for the corrected tags.'},
                status=status.HTTP_409_CONFLICT)
        if changing:
            probe = Dataset(
                scope=instance.scope,
                detector_version=serializer.validated_data.get(
                    'detector_version', instance.detector_version),
                detector_config=serializer.validated_data.get(
                    'detector_config', instance.detector_config),
                physics_tag=serializer.validated_data.get('physics_tag', instance.physics_tag),
                evgen_tag=serializer.validated_data.get('evgen_tag', instance.evgen_tag),
                simu_tag=serializer.validated_data.get('simu_tag', instance.simu_tag),
                reco_tag=serializer.validated_data.get('reco_tag', instance.reco_tag),
                background_tag=serializer.validated_data.get(
                    'background_tag', instance.background_tag),
                sample_name=serializer.validated_data.get('sample_name', instance.sample_name),
                metadata=instance.metadata)
            new_name = probe.build_dataset_name()
            holder = Dataset.objects.filter(composed_name=new_name).exclude(pk=instance.pk).first()
            if holder is not None:
                return Response(
                    {'detail': f'{new_name} is already edition {holder.pk}; '
                               f'edit or use that one.'},
                    status=status.HTTP_409_CONFLICT)
            if new_name != old_name:
                history = list((instance.metadata or {}).get('rebind') or [])
                history.append({
                    'from': {f: str(getattr(instance, f)) for f in changing},
                    'to': {f: str(serializer.validated_data[f]) for f in changing},
                    'name_before': old_name, 'by': request.user.username,
                    'at': _tz.now().isoformat(timespec='seconds'),
                    'reason': 'edited on the datasets compose page'})
                serializer.validated_data['metadata'] = dict(
                    serializer.validated_data.get('metadata', instance.metadata) or {},
                    rebind=history)
        instance = serializer.save()
        if new_location is not None:
            md = dict(instance.metadata or {})
            source = dict(md.get('source') or {})
            was = source.get('location', '')
            source.update(location=new_location,
                          kind=source.get('kind') or 'csv_manifest',
                          edited={'from': was, 'by': request.user.username,
                                  'at': _tz.now().isoformat(timespec='seconds')})
            md['source'] = source
            md.pop('rucio', None)   # the match is against the old path; the next sweep rewrites it
            instance.metadata = md
            instance.save(update_fields=['metadata'])
            log_epicprod_action(
                'web', 'dataset_edit', subject_type='dataset',
                subject_key=instance.composed_name, username=request.user.username,
                sublevel='normal', live_default=False,
                message=f'dataset_edit: source location {was!r} -> {new_location!r}',
                fields=['source_location'])
        if changing and instance.composed_name != old_name:
            for req in ProdRequest.objects.filter(data__physics_config_anchor=old_name):
                data = dict(req.data or {})
                data['physics_config_anchor'] = instance.composed_name
                req.data = data
                req.save(update_fields=['data'])
            log_epicprod_action(
                'web', 'dataset_edit', subject_type='dataset',
                subject_key=instance.composed_name, username=request.user.username,
                sublevel='normal', live_default=False,
                message=f'dataset_edit: {old_name} -> {instance.composed_name}',
                name_before=old_name, fields=changing)
        return Response(self.get_serializer(instance).data)

    @action(detail=False, methods=['post'], url_path='intake')
    def intake(self, request):
        """
        Idempotent intake of an external (e.g. EVGEN CSV manifest) Dataset.

        Thin wrapper over ``services.dataset_intake``; see that for the
        full contract.
        """
        try:
            ds, created = services.dataset_intake(
                source_location=request.data.get('source_location'),
                source_kind=request.data.get('source_kind', 'csv_manifest'),
                scope=request.data.get('scope', 'group.EIC.evgen'),
                stage=request.data.get('stage', 'evgen'),
                detector_version=request.data.get('detector_version'),
                detector_config=request.data.get('detector_config'),
                physics_tag_label=request.data.get('physics_tag'),
                evgen_tag_label=request.data.get('evgen_tag'),
                simu_tag_label=request.data.get('simu_tag'),
                reco_tag_label=request.data.get('reco_tag'),
                background_tag_label=request.data.get('background_tag'),
                description=request.data.get('description', ''),
                created_by=request.user.username,
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        http_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(self.get_serializer(ds).data, status=http_status)

    @action(detail=True, methods=['post'], url_path='add-block')
    def add_block(self, request, pk=None):
        dataset = self.get_object()
        new_block_num = dataset.blocks + 1
        # Update blocks count on all rows with this dataset_name
        Dataset.objects.filter(dataset_name=dataset.dataset_name).update(blocks=new_block_num)
        # Create the new block
        new_block = Dataset.objects.create(
            dataset_name=dataset.dataset_name,
            scope=dataset.scope,
            detector_version=dataset.detector_version,
            detector_config=dataset.detector_config,
            physics_tag=dataset.physics_tag,
            evgen_tag=dataset.evgen_tag,
            simu_tag=dataset.simu_tag,
            reco_tag=dataset.reco_tag,
            background_tag=dataset.background_tag,
            block_num=new_block_num,
            blocks=new_block_num,
            did=f"{dataset.scope}:{dataset.dataset_name}.b{new_block_num}",
            description=dataset.description,
            metadata=dataset.metadata,
            created_by=request.user.username,
        )
        return Response(self.get_serializer(new_block).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='propagation')
    def propagation(self, request):
        """Single or bulk propagation flip with required comment.

        Body: ``names`` (list of composed names), ``state``
        (continue|hold|final), ``comment`` (required), ``replaced_by``
        (optional), ``filter`` (optional — the selecting filter querystring,
        recorded for audit). Thin wrapper over
        ``services.dataset_propagation_set``; one action-stream event per
        call.
        """
        try:
            result = services.dataset_propagation_set(
                request.data.get('names') or [],
                request.data.get('state'),
                request.data.get('comment'),
                replaced_by=request.data.get('replaced_by', ''),
                changed_by=request.user.username,
                filter_state=request.data.get('filter', ''),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='expected-events')
    def expected_events(self, request):
        """Single or bulk expected-events target set, comment optional.

        Body: ``entries`` (list of ``{name, expected_events, source}``;
        ``expected_events: null`` clears), ``comment`` (optional). Thin
        wrapper over ``services.dataset_expected_events_set``; one
        action-stream event per call. CAMPAIGN_DELIVERY.md extension 1.
        A person sets targets only with the PAC or operations role, as
        priority (swf-monitor docs/AUTHORITY.md); machinery on a token
        (the derived-target script) is left to the view's authentication.
        """
        refused = _priority_refusal(request, TARGET_REFUSAL)
        if refused is not None:
            return refused
        try:
            result = services.dataset_expected_events_set(
                request.data.get('entries') or [],
                request.data.get('comment'),
                changed_by=request.user.username,
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_200_OK)


class ProdConfigViewSet(viewsets.ModelViewSet):
    """Production configuration templates. Owner-only edit; anyone can create."""
    queryset = ProdConfig.objects.all()
    serializer_class = ProdConfigSerializer
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsOwnerOrReadOnly]

    def perform_create(self, serializer):
        obj = serializer.save(created_by=self.request.user.username)
        _record_prod_config_scout_pref(self.request.user.username, obj)

    def perform_update(self, serializer):
        old_vo = (serializer.instance.data or {}).get('vo')
        obj = serializer.save()
        _record_prod_config_scout_pref(self.request.user.username, obj)
        new_vo = (obj.data or {}).get('vo')
        if new_vo != old_vo:
            from monitor_app.epicprod_logging import log_epicprod_action
            log_epicprod_action(
                'web', 'prodconfig_vo', username=self.request.user.username,
                subject_type='prod_config', subject_key=obj.name,
                old_vo=old_vo, new_vo=new_vo,
                reason=str(self.request.data.get('reason') or 'VO configuration updated'),
                sublevel='normal', live_default=False)

    @action(detail=False, methods=['post'], url_path='migrate-vo',
            permission_classes=[IsAdminUser])
    def migrate_vo(self, request):
        """Audited administrator cutover of legacy templates for new submissions."""
        if not request.user.is_staff:
            return Response({'detail': 'Administrator access is required.'}, status=403)
        reason = str(request.data.get('reason') or '').strip()
        if not reason:
            return Response({'detail': 'A migration reason is required.'}, status=400)
        from django.db import transaction
        from monitor_app.epicprod_logging import log_epicprod_action
        changed = []
        with transaction.atomic():
            for config in ProdConfig.objects.select_for_update().filter(data__vo='wlcg'):
                config.data = {**config.data, 'vo': 'epic'}
                config.save(update_fields=['data', 'updated_at'])
                log_epicprod_action(
                    'web', 'prodconfig_vo', username=request.user.username,
                    subject_type='prod_config', subject_key=config.name,
                    old_vo='wlcg', new_vo='epic', reason=reason,
                    sublevel='normal', live_default=False)
                changed.append(config.name)
        return Response({'vo': 'epic', 'changed': changed})


def _record_prod_config_scout_pref(username, config):
    data = config.data or {}
    if isinstance(data, dict) and 'skip_scout' in data:
        UserPreference.set_pref(
            username,
            'prod_config_scout_mode',
            not bool(data.get('skip_scout')),
        )


class QuestionnaireViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only Google Form response mirror plus authenticated intake."""
    queryset = Questionnaire.objects.all()
    serializer_class = QuestionnaireSerializer
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticatedOrReadOnly]

    @action(detail=False, methods=['post'], url_path='intake')
    def intake(self, request):
        try:
            if 'csv_text' in request.data:
                summary = services.questionnaire_intake_csv(
                    request.data.get('csv_text'),
                    source_url=request.data.get('source_url', ''),
                    created_by=request.user.username,
                )
            else:
                rows = request.data.get('rows')
                if rows is None:
                    return Response(
                        {'detail': 'Provide either csv_text or rows.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                summary = services.questionnaire_intake(
                    rows,
                    source_url=request.data.get('source_url', ''),
                    created_by=request.user.username,
                )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(summary)


class ProdTaskViewSet(viewsets.ModelViewSet):
    """Production tasks: Dataset + ProdConfig compositions with command generation."""
    queryset = ProdTask.objects.select_related(
        'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
        'dataset__simu_tag', 'dataset__reco_tag', 'prod_config',
    ).prefetch_related('panda_tasks')
    serializer_class = ProdTaskSerializer
    authentication_classes = [TunnelAuthentication, SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticatedOrReadOnly]

    def list(self, request, *args, **kwargs):
        # The PWG priority of every task from two queries (the marks and
        # the evgen datasets' paths by tags), not a rescan per task: the
        # unpaginated list is thousands of tasks.
        from .models import annotate_pwg_priority
        tasks = annotate_pwg_priority(
            self.filter_queryset(self.get_queryset()))
        return Response(self.get_serializer(tasks, many=True).data)

    # Detail routes are keyed by the composed tag name. Composed names contain
    # dots, so the default lookup regex ([^/.]+) is widened to allow them.
    # get_object() resolves the composed name (and, inbound-only, the legacy
    # stored name or a bare pk) via the shared resolver, so /pcs/api/prod-tasks/
    # never emits a pk. The detail=False actions (command, record-submission, …)
    # are registered before this detail route, so they are matched first.
    lookup_field = 'name'
    lookup_value_regex = '[^/]+'

    def get_object(self):
        try:
            task = services.resolve_prodtask(
                self.kwargs[self.lookup_field], self.get_queryset())
        except ProdTask.DoesNotExist:
            from django.http import Http404
            raise Http404(f"No task {self.kwargs.get(self.lookup_field)!r}")
        self.check_object_permissions(self.request, task)
        return task

    # The task's campaign is the model's business (ProdTask.save derives
    # it from the dataset and refuses a task that resolves to none); the API
    # turns that refusal into a 400 with the reason, never a 500.
    @staticmethod
    def _save_or_refuse(serializer, **extra):
        from django.core.exceptions import ValidationError as ModelRefusal
        from rest_framework.exceptions import ValidationError
        try:
            serializer.save(**extra)
        except ModelRefusal as e:
            raise ValidationError({'campaign': e.messages})

    def perform_create(self, serializer):
        self._save_or_refuse(serializer,
                             created_by=self.request.user.username)

    def perform_update(self, serializer):
        self._save_or_refuse(serializer)

    def destroy(self, request, *args, **kwargs):
        """Delete a draft task, as the compose page's Delete does: only a
        draft, a trial's own dataset with it, and one task_delete record.
        The default destroy deleted any task and left no record (tasks
        8460 and 8461, 2026-10-24 03:27Z)."""
        from monitor_app.epicprod_logging import log_epicprod_action
        task = self.get_object()
        if task.status != 'draft':
            return Response({'detail': 'Only draft tasks can be deleted.'},
                            status=status.HTTP_409_CONFLICT)
        deleted_name = task.composed_name
        dataset = task.dataset
        trial_dataset = (dataset is not None
                         and 'trial' in (dataset.metadata or {})
                         and dataset.prod_tasks.exclude(pk=task.pk).count() == 0)
        task.delete()
        if trial_dataset:
            dataset.delete()
        log_epicprod_action(
            'api', 'task_delete', subject_type='campaign_task',
            subject_key=deleted_name,
            username=getattr(request.user, 'username', ''),
            sublevel='normal', live_default=True,
            trial_dataset_removed=bool(trial_dataset))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='generate-commands')
    def generate_commands(self, request, name=None):
        task = self.get_object()
        task.generate_commands()
        task.save(update_fields=['condor_command', 'panda_command', 'updated_at'])
        return Response({
            'condor_command': task.condor_command,
            'panda_command': task.panda_command,
        })

    @action(detail=False, methods=['get'], url_path='command')
    def command(self, request):
        """
        Regenerate and return a task's submission artifact in one of three
        formats. Lookup by task name. No DB writes.

        Query params:
            name — ProdTask.name (required)
            fmt  — condor | panda | jedi | evgen | dump | admission. Named 'fmt'
                   (not 'format') because DRF reserves 'format' for
                   content negotiation.
            site, container — final destination and image for admission.

        Returns:
            text/plain for condor/panda, application/json for jedi/dump.
        """
        from django.http import HttpResponse, JsonResponse
        from .commands import (
            build_condor_command, build_panda_command,
            build_task_params, build_task_dump, build_evgen_task_params,
        )

        name = request.query_params.get('name')
        fmt = request.query_params.get('fmt', '').lower()
        if not name:
            return Response({'detail': 'Missing ?name='}, status=status.HTTP_400_BAD_REQUEST)
        if fmt not in ('condor', 'panda', 'jedi', 'evgen', 'dump', 'admission'):
            return Response(
                {'detail': "fmt must be one of: condor, panda, jedi, evgen, dump, admission"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            task = services.resolve_prodtask(name, self.get_queryset())
        except ProdTask.DoesNotExist:
            return Response({'detail': f"No task named '{name}'"}, status=status.HTTP_404_NOT_FOUND)

        if fmt == 'admission':
            from swf_epicprod.queues import require_image
            site = (request.query_params.get('site') or '').strip()
            image = (request.query_params.get('container') or '').strip()
            if not site or not image:
                return Response({'detail': 'site and container are required for admission'}, status=400)
            try:
                services.refuse_closed_queue(site)
                # The submission's own reading of the destination's pilots:
                # a reading the monitor takes itself is taken afresh here.
                require_image(site, image, refresh=True)
            except (ValueError, ServiceError) as exc:
                return Response({'detail': str(exc)}, status=409)
            return Response({'allowed': True, 'site': site, 'container_image': image})

        if fmt == 'condor':
            return HttpResponse(build_condor_command(task), content_type='text/plain')
        if fmt == 'panda':
            return HttpResponse(build_panda_command(task), content_type='text/plain')
        if fmt == 'jedi':
            return JsonResponse(build_task_params(task), json_dumps_params={'indent': 2})
        if fmt == 'evgen':
            # Client-API EVGEN production spec for the submit-evgen-task doer.
            # Builds the manifest by resolving the matched DID(s) against JLab
            # Rucio. A misconfigured task raises ValueError (400); a Rucio
            # failure raises ServiceError (its status) — never a silent empty
            # spec.
            try:
                panda_tasks = None
                panda_tasks_id = request.query_params.get('panda_tasks_id')
                if panda_tasks_id:
                    panda_tasks = PandaTasks.objects.filter(
                        pk=panda_tasks_id, prod_task=task).first()
                    if panda_tasks is None:
                        return Response(
                            {'detail': f'No PandaTasks association {panda_tasks_id} for this task.'},
                            status=status.HTTP_404_NOT_FOUND,
                        )
                residual = request.query_params.get('residual') in ('1', 'true')
                # A reproduction's own rows (SEGFAULT_DIAGNOSIS.md): the
                # manifest is given, so no input resolution is needed.
                rows = [r for r in request.query_params.getlist('row') if r.strip()]
                container = (request.query_params.get('container') or '').strip()
                # An Event Service canary of a gun sample: the queue whose
                # production shape it runs and its events
                # (swf_epicprod.production_es.canary_settings).
                es_canary = None
                es_canary_queue = (request.query_params.get('es_canary_queue') or '').strip()
                if es_canary_queue:
                    raw_events = request.query_params.get('es_canary_events') or ''
                    if not raw_events.isdigit():
                        raise ValueError('es_canary_events must be a positive integer')
                    es_canary = (es_canary_queue, int(raw_events))
                return JsonResponse(
                    build_evgen_task_params(task, panda_tasks=panda_tasks,
                                            residual=residual, rows=rows or None,
                                            container=container or None,
                                            es_canary=es_canary),
                    json_dumps_params={'indent': 2})
            except ValueError as e:
                return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            except ServiceError as e:
                return Response({'detail': e.detail}, status=e.status)
        return JsonResponse(build_task_dump(task), json_dumps_params={'indent': 2})

    @action(detail=True, methods=['post'], url_path='set-status')
    def set_status(self, request, name=None):
        task = self.get_object()
        try:
            services.prodtask_set_status(
                task=task, new_status=request.data.get('status'),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)

    @action(detail=True, methods=['post'])
    def lock(self, request, name=None):
        """Lock a draft task → 'ready'. PCS-consistent with the tag lock: a
        dedicated, one-way lifecycle action — the UI offers no unlock, so a
        locked task is frozen for reproducibility. 'ready' is the task's locked
        state. Authenticated users may operate production tasks; the transition
        map (draft → ready only) is enforced by the service."""
        task = self.get_object()
        try:
            services.prodtask_set_status(task=task, new_status='ready')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)

    @action(detail=True, methods=['post'])
    def submit(self, request, name=None):
        """Request automated PanDA submission of a locked (ready) task — the
        submit trigger used by the compose panel (and the task-detail "Submit in
        Compose" link), so the user can submit without leaving the view.
        Authenticated users may operate production tasks; the web tier holds no
        PanDA credential, so this only publishes a request to the prod-ops
        agent."""
        task = self.get_object()
        user = getattr(request.user, 'username', '') or ''
        try:
            # A person's submission waits in line for the pressure front
            # (CONTINUOUS_PRODUCTION.md, Placement); ``now`` sends it at once.
            if request.data.get('now'):
                services.prodtask_submit_request(
                    task=task, changed_by=user,
                    site=request.data.get('site') or '',
                    placement=request.data.get('placement'))
            else:
                services.prodtask_queue_submission(
                    task=task, kind='submit', changed_by=user,
                    site=request.data.get('site') or '',
                    placement=request.data.get('placement'))
                task.refresh_from_db()
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        task.refresh_from_db()
        data = dict(self.get_serializer(task).data)
        data['queued'] = (task.overrides or {}).get('queued')
        # A trial with no timing yet runs a measuring trial first and is
        # submitted when its timing is recorded (PCS.md § Trials).
        measuring = ((task.dataset.metadata or {}) if task.dataset_id else {}).get('trial_awaits')
        if measuring:
            data['measuring'] = measuring
        # Commissioning: submit is allowed from draft; readiness problems are
        # surfaced as a non-blocking warning rather than gating the submission.
        warnings = services.prodtask_readiness_problems(task)
        if warnings:
            data['warnings'] = warnings
        return Response(data)

    @action(detail=True, methods=['post'])
    def trial(self, request, name=None):
        """Mint a trial of this task's configuration — a small, real run
        through the production path (PCS.md § Trials). Binds the edition's
        Standard Production configuration and the task's matched input where
        the source carries neither, and refuses when the result could not
        submit. An adopted row carries no matched input of its own; give the
        EVGEN DID as ``input_did`` and the trial takes it. Returns the new
        trial task; nothing is submitted here."""
        task = self.get_object()
        try:
            result = services.prodtask_compose_trial(
                task=task,
                events=request.data.get('events'),
                site=request.data.get('site') or '',
                created_by=getattr(request.user, 'username', '') or 'operator',
                input_did=request.data.get('input_did') or '',
                events_per_job=request.data.get('events_per_job'),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(
            {'composed_name': result['composed_name'],
             'prod_config': result['config'],
             'source_task': task.composed_name,
             'url': (f"{reverse('pcs:prod_task_compose')}?tab=tasks"
                     f"&selected={urlquote(result['composed_name'])}")},
            status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='panda-add-retry')
    def panda_add_retry(self, request, name=None):
        """Ask PanDA to increase allowed attempts for an existing JEDI task."""
        task = self.get_object()
        try:
            result = services.prodtask_panda_operation_request(
                task=task,
                operation='increase_attempts',
                jedi_task_id=request.data.get('jedi_task_id'),
                increase=request.data.get('increase', 1),
                created_by=getattr(request.user, 'username', '') or 'operator',
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='panda-retry-failures')
    def panda_retry_failures(self, request, name=None):
        """Ask PanDA to retry failed work in an existing JEDI task."""
        task = self.get_object()
        try:
            result = services.prodtask_panda_operation_request(
                task=task,
                operation='retry_failures',
                jedi_task_id=request.data.get('jedi_task_id'),
                new_parameters=request.data.get('new_parameters') or {},
                created_by=getattr(request.user, 'username', '') or 'operator',
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'], url_path='residual-preview')
    def residual_preview(self, request, name=None):
        """The residual coverage a Rerun Residual would submit: rows_total,
        rows_residual, checked_dids — or the refusal reason. Read-only;
        performs the JLab listing on demand (button-gated, never in a
        page render)."""
        task = self.get_object()
        from .commands import build_evgen_task_params
        try:
            spec = build_evgen_task_params(task, residual=True, bad_input_preview=True)
        except ValueError as e:
            return Response({'refusal': str(e)})
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(spec['residual'])

    @action(detail=True, methods=['post'], url_path='rerun-residual')
    def rerun_residual(self, request, name=None):
        """Queue a residual .tryN submission over the undelivered
        remainder (docs/JEDI_INTEGRATION.md § Residual rerun)."""
        task = self.get_object()
        user = getattr(request.user, 'username', '') or ''
        exclusion = None
        if request.data.get('exclude_bad_input') or request.data.get('exclude_rows'):
            from .residual_exclusions import snapshot
            try:
                exclusion = snapshot(
                    task, request.data.get('exclusion_preview'),
                    bad_input=request.data.get('exclude_bad_input') is True,
                    listed=request.data.get('exclude_rows'), changed_by=user)
            except ServiceError as exc:
                return Response({'detail': exc.detail}, status=exc.status)
        try:
            if request.data.get('now'):
                services.prodtask_rerun_residual_request(
                    task=task, site=request.data.get('site') or '',
                    placement=request.data.get('placement'), changed_by=user,
                    residual_exclusion=exclusion)
            else:
                services.prodtask_queue_submission(
                    task=task, kind='rerun_residual', changed_by=user,
                    site=request.data.get('site') or '',
                    placement=request.data.get('placement'), residual_exclusion=exclusion)
                task.refresh_from_db()
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        data = dict(self.get_serializer(task).data)
        data['queued'] = (task.overrides or {}).get('queued')
        return Response(data)

    @action(detail=True, methods=['post'], url_path='rerun-entire-task')
    def rerun_entire_task(self, request, name=None):
        """Queue a new full PanDA task attempt for this campaign task. A
        dataset PanDA already shows produced is refused, with the attempts
        that produced it, unless ``confirm_produced`` is set."""
        task = self.get_object()
        user = getattr(request.user, 'username', '') or ''
        confirm_produced = bool(request.data.get('confirm_produced'))
        try:
            if request.data.get('now'):
                if not confirm_produced:
                    services.refuse_produced_rerun(task)
                services.prodtask_rerun_entire_task_request(
                    task=task, site=request.data.get('site') or '',
                    placement=request.data.get('placement'), changed_by=user)
            else:
                services.prodtask_queue_submission(
                    task=task, kind='rerun_entire', changed_by=user,
                    site=request.data.get('site') or '',
                    placement=request.data.get('placement'),
                    confirm_produced=confirm_produced)
                task.refresh_from_db()
        except services.AlreadyProduced as e:
            return Response({'detail': e.detail, 'produced': e.produced}, status=e.status)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        data = dict(self.get_serializer(task).data)
        data['queued'] = (task.overrides or {}).get('queued')
        return Response(data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='unqueue')
    def unqueue(self, request, name=None):
        """Cancel the task's submission queued for the pressure front."""
        task = self.get_object()
        try:
            services.prodtask_unqueue(
                task=task, changed_by=getattr(request.user, 'username', '') or '')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)

    @action(detail=True, methods=['get'], url_path='site-options')
    def site_options(self, request, name=None):
        """The Site control's data: the queue the task goes to and why,
        and the production queues ranked by the pressure front's
        recommender with the census, fit and gates behind the ranking
        (docs/CONTINUOUS_PRODUCTION.md, Placement). Database reads only."""
        return Response(services.prodtask_site_options(self.get_object()))

    @action(detail=True, methods=['post'], url_path='place')
    def place(self, request, name=None):
        """Place the task on a production queue ({site, placement}):
        its later submissions go there. Nothing is submitted."""
        task = self.get_object()
        try:
            record = services.prodtask_place(
                task, request.data.get('site') or '',
                changed_by=getattr(request.user, 'username', '') or 'operator',
                placement=request.data.get('placement'))
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(record)

    @action(detail=True, methods=['post'], url_path='unplace')
    def unplace(self, request, name=None):
        """Return the task to the pressure front's ready pool ({reason}),
        to be placed again by present conditions: a placed task whose work
        has not started (docs/CONTINUOUS_PRODUCTION.md, Unplace)."""
        task = self.get_object()
        try:
            result = services.prodtask_unplace(
                task=task, reason=request.data.get('reason') or '',
                changed_by=getattr(request.user, 'username', '') or 'operator')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result)

    @action(detail=True, methods=['post'], url_path='move')
    def move(self, request, name=None):
        """Move the remaining work of the task's PanDA task to a
        production queue ({site, placement}): PanDA's soft reassign,
        queued for the prod-ops agent; running jobs finish in place."""
        task = self.get_object()
        try:
            result = services.prodtask_move_request(
                task=task, site=request.data.get('site') or '',
                changed_by=getattr(request.user, 'username', '') or 'operator',
                placement=request.data.get('placement'))
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'], url_path='evgen-candidates')
    def evgen_candidates(self, request, name=None):
        """The registered EVGEN datasets that can be this task's input:
        unmatched in the record and deriving to the task's physics, evgen
        and sample tags (docs/EPICPROD_EVGEN_INPUTS.md, Setting a task's
        input). Reads the recorded inventory and the record only."""
        from .registered_samples import task_evgen_candidates
        return Response({'candidates': task_evgen_candidates(self.get_object())})

    @action(detail=True, methods=['post'], url_path='evgen-input')
    def evgen_input(self, request, name=None):
        """Set the task's EVGEN input to a registered dataset ({did}): the
        EVGEN-stage record beside its edition with the Rucio match, so the
        task resolves its input. Refuses with the reason. Signed-in users
        only; the tunnel fallback identity reads, never sets."""
        from .registered_samples import set_task_evgen_input
        username = getattr(request.user, 'username', '') or ''
        if not username or username == 'swf-remote-proxy':
            return Response({'detail': 'sign in to set a task\'s EVGEN input'},
                            status=status.HTTP_403_FORBIDDEN)
        task = self.get_object()
        try:
            result = set_task_evgen_input(task, str(request.data.get('did') or ''),
                                          changed_by=username)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result)

    @action(detail=True, methods=['get'], url_path='adopt-readiness')
    def adopt_readiness(self, request, name=None):
        """What "Move this task to PCS" would do for a name-matched legacy
        task, or the reason it is blocked (JEDI_INTEGRATION.md § Residual
        rerun). Database reads only."""
        task = self.get_object()
        return Response(services.prodtask_adopt_readiness(task))

    @action(detail=True, methods=['post'], url_path='adopt')
    def adopt(self, request, name=None):
        """Move a name-matched legacy task into PCS: record its latest PanDA
        try as the task's submission and bind the edition's Standard
        Production configuration, so the retry family applies. Refuses with
        the readiness reason; nothing is submitted."""
        task = self.get_object()
        try:
            result = services.prodtask_adopt_legacy(
                task=task,
                changed_by=getattr(request.user, 'username', '') or 'operator')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        data = dict(self.get_serializer(task).data)
        data['prod_config_id'] = task.prod_config_id
        data['prod_config_name'] = result['config']
        return Response(data)

    @action(detail=True, methods=['get'], url_path='content')
    def content(self, request, name=None):
        """The stored content finding per dataset with its acceptance plan,
        and the acceptance on record (EPICPROD_VALIDATION.md, Content
        validation). Reads the store, never the catalog."""
        from . import content_validation
        task = self.get_object()
        return Response(content_validation.content_state(task))

    @action(detail=True, methods=['post'], url_path='check-content')
    def check_content(self, request, name=None):
        """Ask the ops agent to reconcile this task's datasets against the
        production record now; the finding is pushed to the page when stored."""
        task = self.get_object()
        try:
            result = services.prodtask_check_content_request(
                task=task,
                changed_by=getattr(request.user, 'username', '') or 'operator')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='accept-content')
    def accept_content(self, request, name=None):
        """The operator's one action on a dataset's content: detach what
        does not belong, affirm the record, count the recorded events.
        Body: dataset. Refuses with the reason when acceptance would be."""
        task = self.get_object()
        try:
            result = services.prodtask_accept_content_request(
                task=task, dataset=request.data.get('dataset'),
                changed_by=getattr(request.user, 'username', '') or 'operator')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'], url_path='record-content-acceptance')
    def record_content_acceptance(self, request):
        """Record a verified acceptance on the sample (the doer's post-back;
        the single writer of the acceptance record). Query: name. Body:
        dataset, delivered_events, units, affirmed, detached, checked_at,
        accepted_by."""
        name = request.query_params.get('name') or request.data.get('name')
        if not name:
            return Response({'detail': 'Missing ?name='},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            task = services.resolve_prodtask(name, self.get_queryset())
        except ProdTask.DoesNotExist:
            return Response({'detail': f"No task named '{name}'"},
                            status=status.HTTP_404_NOT_FOUND)
        self.check_object_permissions(request, task)
        try:
            result = services.prodtask_record_content_acceptance(
                task=task,
                dataset=request.data.get('dataset'),
                delivered_events=request.data.get('delivered_events'),
                units=request.data.get('units') or 0,
                affirmed=request.data.get('affirmed') or 0,
                detached=request.data.get('detached') or [],
                checked_at=request.data.get('checked_at') or '',
                accepted_by=request.data.get('accepted_by') or '',
                changed_by=getattr(request.user, 'username', '') or '')
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(result)

    @action(detail=False, methods=['post'], url_path='rucio-snapshot-update')
    def rucio_snapshot_update(self, request):
        """Request a JLab Rucio snapshot refresh for the current campaign — the
        external-safe trigger for the catalog 'Update from Rucio' button (a
        /pcs/api/ POST returning JSON, so it survives the swf-remote proxy; see
        docs/EPICPROD_OPS_AGENT.md). The web tier holds no credential; this only
        publishes a rucio_snapshot_update to the prod-ops agent, which refreshes
        the snapshot and rematches produced datasets onto each task's outputs in
        the background, then pushes rucio_snapshot_ready over the SSE relay."""
        user = getattr(request.user, 'username', '') or 'rucio_snapshot'
        try:
            services.rucio_snapshot_update_request(created_by=user)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response({'status': 'queued'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'], url_path='evgen-rucio-update')
    def evgen_rucio_update(self, request):
        """Request a JLab Rucio EVGEN-input assimilation — the external-safe
        trigger for the catalog 'Update EVGEN from Rucio' button (a /pcs/api/
        POST returning JSON, so it survives the swf-remote proxy). The web tier
        holds no credential; this only publishes an evgen_rucio_update to the
        prod-ops agent, which fetches epic:/EVGEN/*, resolves each PCS evgen
        Dataset onto metadata['rucio'] in the background, then pushes
        evgen_rucio_ready over the SSE relay. See docs/EPICPROD_EVGEN_INPUTS.md."""
        user = getattr(request.user, 'username', '') or 'evgen_rucio'
        try:
            services.evgen_rucio_update_request(created_by=user)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response({'status': 'queued'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'], url_path='questionnaire-match-update')
    def questionnaire_match_update(self, request):
        """Request a background rebuild of the task-local questionnaire-match
        cache. The web tier only queues questionnaire_match_update; the prod-ops
        agent writes ProdTask.overrides['questionnaire_matches'] and pushes
        questionnaire_match_ready over the SSE relay."""
        user = getattr(request.user, 'username', '') or 'questionnaire_match'
        try:
            services.questionnaire_match_update_request(created_by=user)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response({'status': 'queued'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'], url_path='campaign-progress-refresh')
    def campaign_progress_refresh(self, request):
        """Request a background rebuild of the current campaign progress cache.

        The web tier only queues campaign_progress_refresh; the prod-ops agent
        rebuilds both the PanDA progress snapshot and rendered progress table
        cache, then pushes campaign_progress_ready over the SSE relay.
        """
        user = getattr(request.user, 'username', '') or 'progress_refresh'
        try:
            services.campaign_progress_refresh_request(created_by=user)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response({'status': 'queued'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'], url_path='catalog-import')
    def catalog_import(self, request):
        """Request a background catalog import — the external-safe trigger for the
        'Update from CSV' and 'Update from epic-prod' buttons. The web tier only
        publishes a catalog_import to the prod-ops agent, which runs the import
        off the WSGI request (the epic-prod walk times the gateway out) and pushes
        catalog_import_ready over the SSE relay. ``source``: 'csv' | 'epic-prod'.
        See docs/EPICPROD_OPS_AGENT.md, docs/SSE_PUSH.md."""
        user = getattr(request.user, 'username', '') or 'catalog_import'
        try:
            services.catalog_import_request(request.data.get('source'), created_by=user)
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response({'status': 'queued'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='link-input')
    def link_input(self, request, name=None):
        """Thin wrapper over ``services.prodtask_link_input``."""
        task = self.get_object()
        try:
            services.prodtask_link_input(
                task=task,
                did=request.data.get('did'),
                dids=request.data.get('dids'),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)

    @action(detail=False, methods=['post'], url_path='intake')
    def intake(self, request):
        """Thin wrapper over ``services.prodtask_intake``."""
        # Permission: if the existing match is owned by another user,
        # the service updates it. We mirror the previous behavior by
        # checking object perms only when an existing row is found.
        try:
            task, created = services.prodtask_intake(
                payload=dict(request.data),
                created_by=request.user.username,
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        if not created:
            self.check_object_permissions(request, task)
        log_epicprod_action(
            'web', 'task_intake',
            subject_type='campaign_task', subject_key=task.composed_name,
            username=request.user.username,
            sublevel='normal', live_default=True, created=created)
        http_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(self.get_serializer(task).data, status=http_status)

    @action(detail=False, methods=['post'], url_path='record-submission')
    def record_submission(self, request):
        """
        Record outcome of a JEDI submission. Sets panda_task_id and status.
        Called by `pcs-task-cmd --submit` after Client.insertTaskParams()
        returns the JEDI task ID.

        Gates:
            - Task must be in status='ready'. No submit from draft;
              no re-submit from submitted/completed/failed.
            - Task must not already record a panda_task_id; refuses to
              overwrite (returns 409). Treats panda_task_id as one-shot.

        Query params:
            name — ProdTask.name (required)

        Body (JSON):
            jedi_task_id — int, required
            status       — str, optional (default 'submitted'); must be a
                           valid PRODTASK_STATUS_CHOICES value
        """
        name = request.query_params.get('name') or request.data.get('name')
        if not name:
            return Response({'detail': 'Missing ?name='},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            task = services.resolve_prodtask(name, self.get_queryset())
        except ProdTask.DoesNotExist:
            return Response({'detail': f"No task named '{name}'"},
                            status=status.HTTP_404_NOT_FOUND)
        self.check_object_permissions(request, task)

        try:
            services.prodtask_record_submission(
                task=task,
                jedi_task_id=request.data.get('jedi_task_id'),
                new_status=request.data.get('status', 'submitted'),
                panda_tasks_id=request.data.get('panda_tasks_id'),
                task_name=request.data.get('panda_task_name') or request.data.get('task_name'),
                payload_version=request.data.get('payload_version'),
                residual=request.data.get('residual'),
                manifest_rows=request.data.get('manifest_rows'),
                output_datasets=request.data.get('output_datasets'),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)

    @action(detail=False, methods=['post'], url_path='record-submission-failure')
    def record_submission_failure(self, request):
        """Record a failed pre-JEDI submission attempt on its PandaTasks row."""
        name = request.query_params.get('name') or request.data.get('name')
        if not name:
            return Response({'detail': 'Missing ?name='},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            task = services.resolve_prodtask(name, self.get_queryset())
        except ProdTask.DoesNotExist:
            return Response({'detail': f"No task named '{name}'"},
                            status=status.HTTP_404_NOT_FOUND)
        self.check_object_permissions(request, task)
        try:
            services.prodtask_record_submission_failure(
                task=task,
                panda_tasks_id=request.data.get('panda_tasks_id'),
                reason=request.data.get('reason', ''),
            )
        except ServiceError as e:
            return Response({'detail': e.detail}, status=e.status)
        return Response(self.get_serializer(task).data)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_compose(request):
    """Create a production request from the request composer page.

    External-safe trigger: a /pcs/api/ POST returning JSON, so it works
    identically through the swf-remote proxy (EXTERNAL_ACCESS.md). The
    requester's working group is remembered in their per-user
    preferences for next time.
    """
    username = getattr(request.user, 'username', '') or ''
    fields = {key: request.data.get(key) or ''
              for key in services.REQUEST_FORM_FIELDS}
    pwgs = request.data.get('pwgs') or []
    if not isinstance(pwgs, list):
        return Response({'detail': 'pwgs must be a list of working groups.'},
                        status=status.HTTP_400_BAD_REQUEST)
    # A priority on a new request is a PAC's to set (AUTHORITY.md, The
    # PAC role); the form shows the field only to one, so a value from
    # anyone else is refused rather than dropped.
    if request.data.get('priority') not in (None, '', 0, '0'):
        refusal = _priority_refusal(request)
        if refusal is not None:
            return refusal
    try:
        result = services.prodrequest_compose(
            created_by=username,
            nevents=request.data.get('nevents'),
            priority=request.data.get('priority'),
            pwgs=pwgs,
            **fields,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    from monitor_app.models import UserPreference
    if result.get('pwgs'):
        UserPreference.set_pref(username, 'composer_pwgs', result['pwgs'])
        UserPreference.set_pref(username, 'composer_pwg', result['pwgs'][0])
    if fields['dsc']:
        UserPreference.set_pref(username, 'composer_dsc', fields['dsc'])
    UserPreference.set_pref(username, 'composer_contact_name',
                            fields['contact_name'])
    UserPreference.set_pref(username, 'composer_contact_email',
                            fields['contact_email'])
    return Response(result, status=status.HTTP_201_CREATED)


REVISE_REFUSAL = ('A request is revised or deleted by its submitter, the physics '
                  'analysis coordinators (PAC) and operations. Your account is '
                  'none of these; an administrator can grant the PAC role on the '
                  'User admin page.')


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_delete(request, pk):
    """Delete a request made on the request form, confirmed on the form
    opened on it. Thin wrapper over ``services.prodrequest_delete``; one
    action-stream event per call, carrying the deleted record."""
    from .models import ProdRequest
    username = getattr(request.user, 'username', '') or ''
    row = ProdRequest.objects.filter(pk=pk).first()
    if row is None:
        return Response({'detail': f'No request {pk}.'},
                        status=status.HTTP_404_NOT_FOUND)
    if not services.may_revise_request(row, username):
        return Response({'error': REVISE_REFUSAL, 'authority': 'refused'},
                        status=status.HTTP_403_FORBIDDEN)
    try:
        result = services.prodrequest_delete(pk, deleted_by=username)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_revise(request, pk):
    """Revise a request made on the request form, from the form opened on
    it. Body: the form's fields, as for a new request. Thin wrapper over
    ``services.prodrequest_revise``; one action-stream event per call."""
    from .models import ProdRequest
    username = getattr(request.user, 'username', '') or ''
    row = ProdRequest.objects.filter(pk=pk).first()
    if row is None:
        return Response({'detail': f'No request {pk}.'},
                        status=status.HTTP_404_NOT_FOUND)
    if not services.may_revise_request(row, username):
        return Response({'error': REVISE_REFUSAL, 'authority': 'refused'},
                        status=status.HTTP_403_FORBIDDEN)
    pwgs = request.data.get('pwgs') or []
    if not isinstance(pwgs, list):
        return Response({'detail': 'pwgs must be a list of working groups.'},
                        status=status.HTTP_400_BAD_REQUEST)
    fields = {key: request.data.get(key) or ''
              for key in services.REQUEST_FORM_FIELDS}
    try:
        result = services.prodrequest_revise(
            pk, revised_by=username, nevents=request.data.get('nevents'),
            pwgs=pwgs, **fields)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def physics_configs_requestors(request):
    """Single or bulk requestors set on physics configurations with a
    required comment. Body: ``entries`` (list of ``{config,
    requestors}``), ``comment``. Thin wrapper over
    ``services.physics_config_requestors_set``; one action-stream event
    per call."""
    try:
        result = services.physics_config_requestors_set(
            request.data.get('entries') or [],
            request.data.get('comment'),
            changed_by=request.user.username,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


def _priority_refusal(request, refusal=None):
    """The refusal for a person who may not set priorities, or None.

    Priorities are set by the physics analysis coordinators and by
    operations accounts (swf-monitor docs/AUTHORITY.md, The PAC role); a
    request's issue is set by the same people, with ``refusal`` as the
    text of the refusal. A person is a request carrying a session or the
    tunnel identity; a bearer-token caller carries no person and is left
    to the view's authentication, as on every other write.
    """
    from monitor_app.authority import PRIORITY_REFUSAL, may_set_priority
    from monitor_app.middleware import is_tunnel_request

    user = request.user
    is_person = bool(getattr(request, 'session', None)
                     and request.session.session_key) \
        or is_tunnel_request(request)
    if not is_person and getattr(request, 'auth', None) is not None:
        return None
    if may_set_priority(user.username):
        return None
    return Response({'error': refusal or PRIORITY_REFUSAL, 'authority': 'refused'},
                    status=status.HTTP_403_FORBIDDEN)


TARGET_REFUSAL = ('Target events are set by the physics analysis coordinators '
                  '(PAC) and operations. Your account holds neither role; an '
                  'administrator can grant it on the User admin page.')
PLAN_APPROVAL_REFUSAL = ("Approving a campaign-plan proposal sets its target events "
                         'and priority, which the physics analysis coordinators '
                         '(PAC) and operations set. Your account holds neither '
                         'role; an administrator can grant it on the User admin page.')


ISSUE_REFUSAL = ("A request's issue is set by the physics analysis coordinators "
                 '(PAC) and operations. Your account holds neither role; an '
                 'administrator can grant it on the User admin page.')


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def questionnaire_priority(request, pk):
    """Set one questionnaire response's priority. Body: ``priority`` (1,
    2, 3, or null/0 to clear), ``comment`` (optional). Thin wrapper over
    ``services.questionnaire_priority_set``; one action-stream event per
    call. The request list's priority control calls this."""
    refused = _priority_refusal(request)
    if refused is not None:
        return refused
    try:
        result = services.questionnaire_priority_set(
            pk, request.data.get('priority'),
            request.data.get('comment'),
            changed_by=request.user.username,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_priority(request, pk):
    """Set one production request's priority. Body: ``priority`` (1, 2,
    3, or null/0 to clear), ``comment`` (optional). Thin wrapper over
    ``services.prod_request_priority_set``; one action-stream event per
    call. The campaign plan's per-row priority control and the request
    list's priority control both call this, once per request."""
    refused = _priority_refusal(request)
    if refused is not None:
        return refused
    try:
        result = services.prod_request_priority_set(
            pk, request.data.get('priority'),
            request.data.get('comment'),
            changed_by=request.user.username,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_convener_review(request, pk):
    """Record a PWG convener's review of one production request. Body:
    ``verdict`` (approved or returned), ``comment`` (required to return).
    Any convener may review any request that names a working group (swf-monitor
    docs/AUTHORITY.md, The roles); the review is informational and gates
    nothing. Thin wrapper over ``services.prod_request_convener_review``."""
    from monitor_app.authority import is_convener

    from .models import ProdRequest

    username = getattr(request.user, 'username', '') or ''
    req = ProdRequest.objects.filter(pk=pk).first()
    if req is None:
        return Response({'detail': f'request {pk} not found'},
                        status=status.HTTP_404_NOT_FOUND)
    if not (username and is_convener(username)):
        return Response(
            {'detail': ('Only a PWG convener can review a request. '
                        'Conveners are set on the User admin page.'),
             'authority': 'refused'},
            status=status.HTTP_403_FORBIDDEN)
    if not services.request_pwgs(req):
        return Response(
            {'detail': 'This request names no working group, so no review is asked.'},
            status=status.HTTP_400_BAD_REQUEST)
    try:
        result = services.prod_request_convener_review(
            pk, request.data.get('verdict'), request.data.get('comment'),
            reviewer=username)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_issue(request, pk):
    """Set or clear one production request's issue. Body: ``issue`` (the
    text; empty clears it). Set by the physics analysis coordinators and
    operations, as priority is; it gates nothing. Thin wrapper over
    ``services.prod_request_issue_set``."""
    refused = _priority_refusal(request, ISSUE_REFUSAL)
    if refused is not None:
        return refused
    try:
        result = services.prod_request_issue_set(
            pk, request.data.get('issue'),
            changed_by=request.user.username)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prod_request_anchor(request, pk):
    """Bind one production request to a physics configuration. Body:
    ``pc`` (the configuration label, e.g. pc435), ``comment`` (optional).
    Thin wrapper over ``services.prod_request_anchor_set``."""
    try:
        result = services.prod_request_anchor_set(
            pk, request.data.get('pc'), request.data.get('comment'),
            changed_by=request.user.username,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def prodtask_priority(request, pk):
    """Set one production task's own priority. Body: ``priority`` (1, 2,
    3, or null/0 to clear), ``comment`` (optional). Thin wrapper over
    ``services.prodtask_priority_set``; the campaign plan's priority
    controls call it for a configuration no request is anchored to."""
    refused = _priority_refusal(request)
    if refused is not None:
        return refused
    try:
        result = services.prodtask_priority_set(
            pk, request.data.get('priority'),
            request.data.get('comment'),
            changed_by=request.user.username,
        )
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def campaigns_status(request):
    """Campaign status rollup — the assessment evidence document
    (docs/EPICPROD_ASSESSMENTS_V1.md). Read-only, no DB writes beyond
    SysConfig autoseeding of unset threshold keys.

    Query params:
        campaign     — campaign name; default: first producing campaign,
                       else current.
        window_days  — activity window for deltas/flips/actions (default 1).
        history_at   — return the recorded production snapshot closest to
                       this ISO-8601 timestamp instead of computing live state.
        targets_only — '1' returns only {targets, assessment_enabled}, the
                       cheap form the scheduled trigger polls.
    """
    from swf_epicprod.analytics.rollup import (
        campaign_status as _campaign_status,
        campaign_status_snapshot,
        resolve_target_campaigns,
    )

    if request.query_params.get('targets_only') in ('1', 'true'):
        from monitor_app.models import SysConfig
        return Response({
            'targets': resolve_target_campaigns(),
            'assessment_enabled': bool(
                SysConfig.get_setting('assessment_enabled', True)),
        })
    try:
        if request.query_params.get('history_at'):
            return Response(campaign_status_snapshot(
                request.query_params.get('campaign') or '',
                request.query_params['history_at']))
        result = _campaign_status(
            request.query_params.get('campaign') or None,
            window_days=request.query_params.get('window_days') or 1)
    except ServiceError as e:
        return Response({'detail': str(e)}, status=getattr(e, 'status', 400))
    return Response(result)


@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def storage_listing(request, listing):
    """One exception listing from the storage record's store
    (docs/STORAGE.md, Retrieval): ghosts, stuck_rules or
    stalled_datasets, the REST face of the epicprod_storage MCP tool.
    Read-only.

    Query params:
        rse       — restrict to one holding RSE; 'none' for ghosts with
                    no replica row at all.
        campaign  — restrict to one campaign family.
        state     — restrict ghosts to one replica state, stuck rules
                    to one rule state.
        limit     — rows per page, 1 to 1000 (default 100).
        offset    — page start.
    """
    from swf_epicprod.analytics.storage_listings import listing as _listing

    q = request.query_params
    result = _listing(listing, rse=q.get('rse') or '',
                      campaign=q.get('campaign') or '',
                      state=q.get('state') or '',
                      limit=q.get('limit'), offset=q.get('offset'))
    status = 400 if result.get('error') and 'unknown listing' in result['error'] else 200
    return Response(result, status=status)


# ---------------------------------------------------------------------------
# Validation interface v1 (EPICPROD_VALIDATION.md § REST interface)
# ---------------------------------------------------------------------------

from drf_spectacular.utils import (OpenApiExample, extend_schema,
                                   inline_serializer)
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers as drf_serializers

_COMPLETION_EXAMPLE = OpenApiExample(
    'sample completion',
    value={
        'sample': 'group.EIC.26.07.1.epic_craterlake.p2339.e1.s1.r1',
        'campaign': '26.07',
        'revision': 1,
        'events_delivered': 5000000,
        'event_target': 5000000,
        'event_target_source': 'included',
        'complete': 'yes',
        'completion_basis': 'events',
        'rucio': ['epic:/RECO/26.07.1/epic_craterlake/DIS/'
                  'pythia8.316-1.0/NC/noRad/ep/9x275/q2_1to10'],
        'catalog_url': '/swf-monitor/pcs/api/v1/campaigns/26.07/catalog/',
    },
    response_only=True,
)

_VALIDATION_RESULT_REQUEST = inline_serializer(
    name='ValidationResultRequest',
    fields={
        'sample': drf_serializers.CharField(
            help_text='PCS composed name of the validated sample'),
        'revision': drf_serializers.IntegerField(
            required=False, default=1, min_value=1,
            help_text='Sample delivery revision the result judges'),
        'status': drf_serializers.ChoiceField(
            choices=['pending', 'running', 'validated', 'failed']),
        'benchmarks': drf_serializers.ListField(
            child=drf_serializers.DictField(), required=False,
            help_text='Per-benchmark outcomes '
                      '(name, status, events_used, report_url)'),
        'invalidated': drf_serializers.ListField(
            child=drf_serializers.CharField(), required=False,
            help_text='Rucio references no longer counting toward the '
                      'sample; empty on failure means the whole sample'),
        'completed_at': drf_serializers.DateTimeField(required=False),
        'details_url': drf_serializers.URLField(required=False),
    },
)


@extend_schema(tags=['validation'], responses={200: OpenApiTypes.OBJECT})
@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def validation_v1_index(request):
    """Index of the validation interface v1: its endpoints and where the
    interactive documentation lives. Open read-only."""
    from django.urls import reverse
    base = reverse('pcs:validation_v1_index')
    return Response({
        'interface': 'epicprod validation v1',
        'documentation': {
            'swagger': reverse('swagger-ui'),
            'redoc': reverse('redoc'),
            'schema': reverse('schema'),
            'design': 'https://github.com/BNLNPPS/swf-epicprod/blob/main/'
                      'docs/EPICPROD_VALIDATION.md',
        },
        'endpoints': {
            'sample_completion': base + 'samples/{sample}/completion/',
            'campaign_completion': base + 'campaigns/{campaign}/completion/',
            'campaign_catalog': base + 'campaigns/{campaign}/catalog/',
            'validation_results': base + 'validation-results/',
        },
    })


@extend_schema(tags=['validation'],
               responses={200: OpenApiTypes.OBJECT},
               examples=[_COMPLETION_EXAMPLE])
@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def validation_sample_completion(request, sample):
    """Completion state for one sample — the availability-signal body
    served for pulling (EPICPROD_VALIDATION.md § Completion pull). Open
    read-only. ``sample`` is the PCS composed name."""
    try:
        task = services.resolve_prodtask(sample)
    except services.AmbiguousIdentity as exc:
        return Response(
            {'detail': f"Ambiguous sample '{sample}': "
                       f"{len(exc.matches)} tasks match",
             'candidates': [t.name for t in exc.matches]},
            status=status.HTTP_300_MULTIPLE_CHOICES)
    except ProdTask.DoesNotExist:
        return Response({'detail': f"No sample '{sample}'"},
                        status=status.HTTP_404_NOT_FOUND)
    return Response(services.sample_completion_payload(task))


@extend_schema(tags=['validation'], responses={200: OpenApiTypes.OBJECT})
@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def validation_campaign_completion(request, campaign):
    """Per-sample completion across a campaign. Open read-only.
    ``campaign`` is the two-part family; a detector version is accepted
    and truncated to its family."""
    try:
        payload = services.campaign_completion_payload(campaign)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(payload)


@extend_schema(tags=['validation'], responses={200: OpenApiTypes.OBJECT})
@api_view(['GET'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticatedOrReadOnly])
def validation_campaign_catalog(request, campaign):
    """The campaign catalog document — the complete machine-readable
    description of a campaign and its samples. Open read-only."""
    try:
        payload = services.campaign_catalog_payload(campaign)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(payload)


@extend_schema(tags=['validation'],
               request=_VALIDATION_RESULT_REQUEST,
               responses={201: OpenApiTypes.OBJECT})
@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def validation_results_receive(request):
    """The validation system transmits each finished result JSON here
    (EPICPROD_VALIDATION.md § Result notification). Token-authenticated
    write; receipt is stored append-only, mirrored onto the sample's
    Dataset rows, and logged to the action stream."""
    try:
        result = services.validation_result_receive(
            dict(request.data),
            received_from=getattr(request.user, 'username', '') or '')
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def evgen_register(request):
    """Queue the registration of EVGEN input directories in JLab Rucio —
    the EVGEN inputs page's "Register in Rucio" action on the coverage
    worklist and its free path box. Body: {"paths": ["/EVGEN/...", ...]}
    (a path may also be given as its /cache door path, the former /volatile
    one, or the root:// URL). Each path is validated and queued independently
    (services.evgen_register_request): the reply lists the queued
    normalized paths and the refused ones with the reason. The web tier
    holds no credential; the prod-ops agent registers and then
    re-assimilates the inventory, pushing evgen_register_ready and
    evgen_rucio_ready over the SSE relay. Signed-in users only; works
    identically on the internal face and through the swf-remote proxy
    (JSON in, JSON out, no redirect). See docs/EPICPROD_EVGEN_INPUTS.md
    § Registration."""
    data = request.data if isinstance(request.data, dict) else {}
    paths = data.get('paths')
    if (not isinstance(paths, list) or not paths
            or not all(isinstance(p, str) and p.strip() for p in paths)):
        return Response({'detail': 'body must be {"paths": ["/EVGEN/...", ...]}'},
                        status=status.HTTP_400_BAD_REQUEST)
    username = getattr(request.user, 'username', '') or ''
    # A Rucio write under the production account: the tunnel fallback
    # identity (an anonymous external or bare-localhost request) may
    # read, never register.
    if not username or username == 'swf-remote-proxy':
        return Response({'detail': 'sign in to register EVGEN data'},
                        status=status.HTTP_403_FORBIDDEN)
    convention = services.evgen_convention_paths_cached()
    if convention is None:
        # The known-path map is mid-build on another worker; validating
        # against nothing would refuse every path, so say so instead.
        return Response({'detail': 'the EVGEN path map is still being '
                                   'built; try again in a minute'},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)
    queued, refused = [], []
    for raw in paths:
        try:
            queued.append(services.evgen_register_request(
                path=raw, created_by=username, convention=convention))
        except ServiceError as e:
            refused.append({'path': raw.strip(), 'reason': e.detail})
    log_epicprod_action(
        'web', 'evgen_register_request',
        subject_type='evgen_path',
        subject_key=queued[0] if len(queued) == 1 else f'{len(queued)} paths',
        username=username, sublevel='high', live_default=True,
        outcome='ok' if queued else 'error',
        reason=('' if queued else '; '.join(
            f"{r['path']}: {r['reason']}" for r in refused)[:300]),
        queued=len(queued), refused=len(refused), paths=queued[:20])
    return Response({'ok': bool(queued), 'queued': queued, 'refused': refused},
                    status=(status.HTTP_202_ACCEPTED if queued
                            else status.HTTP_400_BAD_REQUEST))


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([AllowAny])
def pc_ingest_analyze(request):
    """Analyze pasted legacy submission lines into physics-configuration
    rows — the PC ingest page's read step. Body: {"text": "<lines>"}.
    Reply: {"rows": [...], "counts": {state: n}, "definitions_stamp"}.
    Each row carries its state (identified / new / near_miss /
    unresolved / unparsed), the derived physics, generator, sample,
    the campaign settings the line names, the dataset definition's
    event count, the family it belongs to, and the reason for any
    state other than identified or new. Read-only; no sign-in needed.
    See docs/PCS_INGEST.md."""
    from .ingest import analyze
    data = request.data if isinstance(request.data, dict) else {}
    text = data.get('text')
    if not isinstance(text, str) or not text.strip():
        return Response({'detail': 'body must be {"text": "<lines>"}'},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        return Response(analyze(text))
    except Exception as e:                                      # noqa: BLE001
        log_epicprod_action('web', 'pc_ingest_analyze', outcome='error',
                            username=getattr(request.user, 'username', '') or '',
                            reason=str(e)[:300])
        return Response({'detail': f'analysis failed: {e}'},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def pc_ingest_accept(request):
    """Accept ingested lines: compose each line's edition for the campaign
    it names, minting the physics configuration. Body: {"lines": ["<raw
    line>", ...], "allow_near_miss": false}. Each line is re-derived
    server-side; identified lines and, unless allowed, near misses are
    refused with the reason, so a stale page cannot create a duplicate.
    Reply: {"results": [row + accepted/refusal/composed_name/pc]}.
    Signed-in production users only; one action-stream event per call
    with the accepted count and names. See docs/PCS_INGEST.md."""
    from .ingest import accept_line
    data = request.data if isinstance(request.data, dict) else {}
    lines = data.get('lines')
    if (not isinstance(lines, list) or not lines
            or not all(isinstance(l, str) and l.strip() for l in lines)):
        return Response({'detail': 'body must be {"lines": ["<line>", ...]}'},
                        status=status.HTTP_400_BAD_REQUEST)
    username = getattr(request.user, 'username', '') or ''
    if not username or username == 'swf-remote-proxy':
        return Response({'detail': 'sign in to accept physics configurations'},
                        status=status.HTTP_403_FORBIDDEN)
    allow_near = bool(data.get('allow_near_miss'))
    results = []
    for raw in lines:
        try:
            results.append(accept_line(raw, created_by=username,
                                       allow_near_miss=allow_near))
        except ServiceError as e:
            results.append({'raw': raw, 'accepted': False,
                            'refusal': e.detail, 'state': 'unparsed'})
        except Exception as e:                                  # noqa: BLE001
            results.append({'raw': raw, 'accepted': False,
                            'refusal': f'accept failed: {e}', 'state': 'unparsed'})
    accepted = [r for r in results if r.get('accepted')]
    log_epicprod_action(
        'web', 'pc_ingest_accept', subject_type='dataset',
        subject_key=(accepted[0]['composed_name'] if len(accepted) == 1
                     else f'{len(accepted)} editions'),
        username=username, sublevel='high', live_default=True,
        outcome='ok' if accepted else 'error',
        reason=('' if accepted else '; '.join(
            f"{r.get('csv_path') or r.get('raw', '')[:60]}: {r.get('refusal')}"
            for r in results)[:300]),
        accepted=len(accepted), refused=len(results) - len(accepted),
        names=[r['composed_name'] for r in accepted][:20])
    return Response({'results': results, 'accepted': len(accepted),
                     'refused': len(results) - len(accepted)})


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def pc_ingest_request(request):
    """Create the dataset request for ingested lines: the request record
    anchored on each line's edition and the draft task in the campaign
    the line names, as the CSV import records a catalog row. Body:
    {"lines": ["<raw line>", ...]}. Each line is re-derived server-side;
    a line without an edition, a configuration already requested, or a
    task name in use is refused with the reason. Reply: {"results":
    [row + requested/refusal/request_id/task_name]}. Signed-in
    production users only; one action-stream event per call. See
    docs/PCS_INGEST.md."""
    from .ingest import create_request_line
    data = request.data if isinstance(request.data, dict) else {}
    lines = data.get('lines')
    if (not isinstance(lines, list) or not lines
            or not all(isinstance(l, str) and l.strip() for l in lines)):
        return Response({'detail': 'body must be {"lines": ["<line>", ...]}'},
                        status=status.HTTP_400_BAD_REQUEST)
    username = getattr(request.user, 'username', '') or ''
    if not username or username == 'swf-remote-proxy':
        return Response({'detail': 'sign in to create requests'},
                        status=status.HTTP_403_FORBIDDEN)
    results = []
    for raw in lines:
        try:
            results.append(create_request_line(raw, created_by=username))
        except ServiceError as e:
            results.append({'raw': raw, 'requested': False,
                            'refusal': e.detail, 'state': 'unparsed'})
        except Exception as e:                                  # noqa: BLE001
            results.append({'raw': raw, 'requested': False,
                            'refusal': f'request failed: {e}',
                            'state': 'unparsed'})
    created = [r for r in results if r.get('requested')]
    log_epicprod_action(
        'web', 'pc_ingest_request', subject_type='prod_request',
        subject_key=(str(created[0]['request_id']) if len(created) == 1
                     else f'{len(created)} requests'),
        username=username, sublevel='high', live_default=True,
        outcome='ok' if created else 'error',
        reason=('' if created else '; '.join(
            f"{r.get('csv_path') or r.get('raw', '')[:60]}: {r.get('refusal')}"
            for r in results)[:300]),
        created=len(created), refused=len(results) - len(created),
        tasks=[r['task_name'] for r in created][:20])
    return Response({'results': results, 'created': len(created),
                     'refused': len(results) - len(created)})


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def evgen_mark(request):
    """Set a PWG mark on EVGEN paths — the EVGEN inputs page's tick-box
    actions and the per-row priority buttons, for PWG triage of the
    inventory and the registration worklist. Body: {"paths":
    ["/EVGEN/..."]} plus one of "obsolete": true|false (with "comment",
    required when marking obsolete) or "priority": 0|1|2|3 (0 clears).
    The two marks keep separate attribution. One call per save, one
    action-stream event; works identically on the internal face and
    through the swf-remote proxy (EXTERNAL_ACCESS.md write contract:
    JSON in, JSON out, no redirect)."""
    from django.utils import timezone as dj_timezone

    data = request.data if isinstance(request.data, dict) else {}
    paths = data.get('paths')
    obsolete = data.get('obsolete')
    priority = data.get('priority')
    comment = str(data.get('comment') or '').strip()
    usage = ('body must be {"paths": ["/EVGEN/..."]} with either '
             '"obsolete": true|false (and "comment") or "priority": 0|1|2|3')
    if (not isinstance(paths, list) or not paths
            or not all(isinstance(p, str) and p.startswith('/EVGEN/')
                       for p in paths)):
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    if (obsolete is None) == (priority is None):
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    if obsolete is not None and not isinstance(obsolete, bool):
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    if priority is not None and (
            isinstance(priority, bool) or not isinstance(priority, int)
            or priority not in (0,) + EvgenMark.PRIORITY_LEVELS):
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    if obsolete and not comment:
        return Response(
            {'detail': 'a comment is required to mark data obsolete'},
            status=status.HTTP_400_BAD_REQUEST)
    username = getattr(request.user, 'username', '') or ''
    # The mark's whole point is attribution: the tunnel fallback
    # identity (an anonymous external or bare-localhost request) may
    # read, never mark.
    if not username or username == 'swf-remote-proxy':
        return Response({'detail': 'sign in to mark EVGEN data'},
                        status=status.HTTP_403_FORBIDDEN)
    now = dj_timezone.now()
    if obsolete is not None:
        for p in paths:
            EvgenMark.objects.update_or_create(
                path=p, defaults={'obsolete': obsolete, 'set_by': username,
                                  'set_at': now, 'comment': comment})
        log_epicprod_action(
            'web', 'evgen_mark_obsolete',
            subject_type='evgen_path',
            subject_key=paths[0] if len(paths) == 1 else f'{len(paths)} paths',
            username=username,
            sublevel='high', live_default=True,
            obsolete=obsolete, count=len(paths), comment=comment,
            paths=paths[:20])
        return Response({'ok': True, 'updated': len(paths),
                         'obsolete': obsolete})
    for p in paths:
        EvgenMark.objects.update_or_create(
            path=p, defaults={'priority': priority,
                              'priority_set_by': username,
                              'priority_set_at': now})
    log_epicprod_action(
        'web', 'evgen_mark_priority',
        subject_type='evgen_path',
        subject_key=paths[0] if len(paths) == 1 else f'{len(paths)} paths',
        username=username,
        sublevel='low', live_default=False,
        priority=priority, count=len(paths), paths=paths[:20])
    return Response({'ok': True, 'updated': len(paths),
                     'priority': priority})


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def declared_window_enter(request):
    """Register a downtime window for an ePIC queue, from its page's
    Declared state card. Body: {"queue", "start", "end", "reason"}, times
    ISO 8601, Eastern when they carry no offset. The record names who
    entered it (swf-monitor monitor_app.declared.declare_window; swf-epicprod
    CONTINUOUS_PRODUCTION.md, Declared downtime). JSON in, JSON out, no
    redirect (EXTERNAL_ACCESS.md write contract)."""
    from monitor_app.declared import DeclareError, declare_window

    data = request.data if isinstance(request.data, dict) else {}
    try:
        record = declare_window(
            data.get('queue'), data.get('start'), data.get('end'), data.get('reason'),
            getattr(request.user, 'username', '') or '', via='web')
    except DeclareError as e:
        return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'ok': True, 'name': record['name'], 'line': record['line'],
                     'standing': record['standing']})


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def declared_window_withdraw(request):
    """Withdraw a downtime window a person entered. Body: {"name",
    "reason"}. The record stays, cleared, with who withdrew it."""
    from monitor_app.declared import DeclareError, withdraw_window

    data = request.data if isinstance(request.data, dict) else {}
    try:
        record = withdraw_window(
            str(data.get('name') or ''), getattr(request.user, 'username', '') or '',
            data.get('reason') or '', via='web')
    except DeclareError as e:
        return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'ok': True, 'name': record['name'], 'line': record['line']})


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def delivered_outputs_receive(request):
    """Record what a task's jobs delivered, from the payload's own
    reports (RUCIO_RESILIENCE.md, Measure 3).

    Body: {"jedi_task_id": N, "outputs": [{"pandaid": N, "did":
    "/RECO/...", "kind": "RECO", "segment": "...", "events": N,
    "bytes": N, "status": "delivered"|"pending"|"diverted"|"lost",
    "reason": "...", "registered_did": "...", "reported_at": iso}]}.

    A row is one produced file, keyed by task and DID, so re-sending a
    report updates rather than duplicates and the ingest is safe to
    re-run. The task is resolved from the JEDI task id through its PCS
    attempt record; outputs of a task PCS does not own are refused
    rather than stored against a guess.
    """
    from .models import DeliveredOutput, PandaTasks

    data = request.data if isinstance(request.data, dict) else {}
    outputs = data.get('outputs')
    usage = ('body must be {"jedi_task_id": N, "outputs": [{"pandaid", '
             '"did", "kind", ...}]}')
    try:
        jedi_task_id = int(data.get('jedi_task_id'))
    except (TypeError, ValueError):
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(outputs, list) or not outputs:
        return Response({'detail': usage}, status=status.HTTP_400_BAD_REQUEST)
    attempt = (PandaTasks.objects
               .filter(jedi_task_id=jedi_task_id)
               .select_related('prod_task').first())
    if attempt is None:
        return Response(
            {'detail': f'no PCS task carries JEDI task {jedi_task_id}'},
            status=status.HTTP_404_NOT_FOUND)
    kinds = {choice for choice, _ in DeliveredOutput.KIND_CHOICES}
    states = {choice for choice, _ in DeliveredOutput.STATUS_CHOICES}
    written, refused = 0, []
    for row in outputs:
        if not isinstance(row, dict):
            refused.append('not an object')
            continue
        did = str(row.get('did') or '').strip()
        kind = str(row.get('kind') or '').strip().upper()
        state = str(row.get('status') or 'delivered').strip()
        if not did or kind not in kinds or state not in states:
            refused.append(did or 'missing did')
            continue
        try:
            pandaid = int(row.get('pandaid'))
        except (TypeError, ValueError):
            refused.append(did)
            continue
        DeliveredOutput.objects.update_or_create(
            prod_task=attempt.prod_task, did=did,
            defaults={
                'panda_task': attempt,
                'pandaid': pandaid,
                'scope': str(row.get('scope') or 'epic'),
                'kind': kind,
                'segment': str(row.get('segment') or '')[:200],
                'events': row.get('events'),
                'bytes': row.get('bytes'),
                'status': state,
                'reason': str(row.get('reason') or ''),
                'registered_did': str(row.get('registered_did') or '')[:500],
                'reported_at': row.get('reported_at') or None,
            })
        written += 1
    body = {'task': attempt.prod_task.composed_name, 'written': written}
    if refused:
        # Never silent: a row we could not store is named in the reply.
        body['refused'] = refused
    return Response(body, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def pc_ingest_sweep_definitions(request):
    """Run the dataset definitions sweep now — the PC ingest page's Update
    definitions button. The web tier only queues dataset_definitions_sweep
    to the prod-ops agent, which pulls the simulation_campaign_datasets
    clone, runs the sweep, and pushes definitions_sweep_ready over the SSE
    relay; the page reloads on it. Signed-in users only. See
    docs/PCS_INGEST.md."""
    user = getattr(request.user, 'username', '') or 'definitions_sweep'
    try:
        result = services.definitions_sweep_request(created_by=user)
    except ServiceError as e:
        return Response({'detail': e.detail}, status=e.status)
    return Response(result, status=status.HTTP_202_ACCEPTED)


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def stageout_log_grant(request):
    """The upload grant for a live job's log: ?pandaid=<id>&lfn=<log lfn>.

    Called by the ePIC pilot when its log transfer fails, from worker nodes
    that hold no account, so it is open; what it grants is one object for one
    live job's own log, for 12 hours. 200 carries the presigned POST, 202
    asks the caller to retry after `retry_after` seconds while the
    production operations agent signs it. See docs/LOG_STAGEOUT_FALLBACK.md.
    """
    code, body = services.log_grant_request(request.GET.get('pandaid'),
                                            request.GET.get('lfn'))
    return Response(body, status=code)


TOKEN_REFUSAL = ('An API token is issued only to an account that may act on '
                 'the production system: a token passes writes without the '
                 'authority check, so issuing it is the check. Your Account '
                 'page states your standing and how to change it.')


@api_view(['GET', 'POST'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([IsAuthenticated])
def my_api_token(request):
    """The signed-in person's own API token, managed by that person.

    The token authenticates the REST API as its owner from a command line
    (``Authorization: Token <key>``), on the internal face and through the
    external proxy. A bare token carries no person past the authority gate
    (swf-monitor docs/AUTHORITY.md, Tokens), so issuing one is the control:
    create and regenerate need an account that may act; showing and
    revoking one's own token need only the sign-in. External-safe: JSON, no
    redirect (swf-monitor docs/EXTERNAL_ACCESS.md).

    GET: whether a token exists, when it was made, whether this account may
    be issued one; with ``?show=1`` the key itself.
    POST ``{"action": "create" | "regenerate" | "revoke"}``.
    """
    from rest_framework.authtoken.models import Token

    from monitor_app.authority import may_act
    from monitor_app.epicprod_logging import log_epicprod_action

    user = request.user
    token = Token.objects.filter(user=user).first()

    def state(tok, with_key=False):
        body = {'username': user.username, 'has_token': tok is not None,
                'created': tok.created.isoformat() if tok else None,
                'may_issue': may_act(user.username)}
        if tok is not None and with_key:
            body['token'] = tok.key
        return body

    if request.method == 'GET':
        return Response(state(token, request.query_params.get('show') == '1'))

    action_name = str(request.data.get('action') or '').strip()
    if action_name not in ('create', 'regenerate', 'revoke'):
        return Response({'detail': 'action must be create, regenerate or revoke'},
                        status=status.HTTP_400_BAD_REQUEST)
    if action_name == 'revoke':
        if token is not None:
            token.delete()
        log_epicprod_action('web', 'api_token', subject_type='user',
                            subject_key=user.username, username=user.username,
                            message=f'{user.username} revoked their API token')
        return Response(state(None))
    if not may_act(user.username):
        return Response({'error': TOKEN_REFUSAL, 'authority': 'refused'},
                        status=status.HTTP_403_FORBIDDEN)
    if action_name == 'create' and token is not None:
        return Response({'detail': 'You already have a token; regenerate replaces it.'},
                        status=status.HTTP_409_CONFLICT)
    if token is not None:
        token.delete()
    token = Token.objects.create(user=user)
    log_epicprod_action('web', 'api_token', subject_type='user',
                        subject_key=user.username, username=user.username,
                        message=f'{user.username} {action_name}d their API token')
    return Response(state(token, with_key=True), status=status.HTTP_201_CREATED)
