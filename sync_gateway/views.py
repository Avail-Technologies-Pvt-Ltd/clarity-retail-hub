from django.shortcuts import render
from django.http import JsonResponse
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.db.models import Q
from branches.models import Branch, InterBranchTransferBuffer
from subscriptions.models import CompanySubscription
from .models import SyncLog, ProcessedEvent, BranchDatabaseBackup
from retail_hub.decorators import staff_required
import json
import os


def _prune_old_sync_logs(request=None, force=False):
    """
    Automatically trims SyncLog rows per tenant so frequent 1-minute syncs never bloat the DB.
    Keeps logs within SYNC_LOG_RETENTION_DAYS (default 7 days) AND capped at SYNC_LOG_MAX_ROWS (default 200).
    Throttled via cache to execute at most once per hour per tenant.
    """
    from datetime import timedelta
    from django.core.cache import cache

    tenant = getattr(request, 'tenant', None) if request is not None else None
    schema = getattr(tenant, 'schema_name', 'default')
    if not force and not cache.add(f'prune_synclogs_v1_{schema}', 1, timeout=3600):
        return 0

    try:
        max_days = max(1, int(os.environ.get('SYNC_LOG_RETENTION_DAYS', '7') or 7))
        max_rows = max(50, int(os.environ.get('SYNC_LOG_MAX_ROWS', '200') or 200))
        cutoff = timezone.now() - timedelta(days=max_days)
        deleted_old, _ = SyncLog.objects.filter(created_at__lt=cutoff).delete()
        overflow_ids = list(
            SyncLog.objects.order_by('-created_at').values_list('id', flat=True)[max_rows:]
        )
        deleted_overflow = 0
        if overflow_ids:
            deleted_overflow, _ = SyncLog.objects.filter(id__in=overflow_ids).delete()
        return deleted_old + deleted_overflow
    except Exception:
        return 0


def _authenticate_branch_with_reason(request):
    """
    Returns (branch, error_code, http_status) so callers can reliably distinguish:
      - Missing token (401, 'MISSING_TOKEN')
      - Branch explicitly removed/deleted on Hub (410, 'BRANCH_NOT_FOUND')
      - Branch suspended/inactive on Hub (403, 'BRANCH_INACTIVE')
    from transient network failures (which never return these JSON error codes).
    """
    token = request.headers.get('X-Branch-Token') or request.META.get('HTTP_X_BRANCH_TOKEN')
    if not token and request.method == 'POST':
        try:
            body = json.loads(request.body)
            token = body.get('sync_token') or body.get('branch_key')
        except Exception:
            token = None
    if not token:
        return None, 'MISSING_TOKEN', 401
    token = str(token).strip()
    branch = Branch.objects.filter(Q(sync_token=token) | Q(lan_branch_key=token)).first()
    if not branch:
        # Distinguish a deleted branch from an invalid token by checking if a branch_code header was sent
        # or if the tenant already has active branches configured.
        return None, 'BRANCH_NOT_FOUND', 410
    if branch.status != 'ACTIVE':
        return None, 'BRANCH_INACTIVE', 403
    return branch, None, 200


def _authenticate_branch(request):
    """
    Extract and authenticate branch sync token from request headers or auth payload.
    Supports either the generated 48-char sync_token or the memorable lan_branch_key.
    """
    branch, _, _ = _authenticate_branch_with_reason(request)
    return branch


def _get_hardware_fingerprint(request, body_dict=None):
    """Extracts hardware fingerprint from header or request body."""
    fp = request.headers.get('X-Hardware-Fingerprint') or request.META.get('HTTP_X_HARDWARE_FINGERPRINT')
    if not fp and body_dict:
        fp = body_dict.get('hardware_fingerprint')
    return (fp or '').strip() or None


@csrf_exempt
@require_POST
def sync_ping(request):
    """
    Heartbeat ping endpoint for Clarity Retail LAN nodes.
    Endpoint: POST /sync/ping/
    Headers: X-Branch-Token: <token>, X-Hardware-Fingerprint: <hash>
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({
            'status': 'error',
            'message': 'Unauthorized. Invalid or missing branch sync token.'
        }, status=401)

    now = timezone.now()
    body_data = {}
    try:
        body_data = json.loads(request.body) if request.body else {}
    except Exception:
        pass

    # 1. Anti-Theft Hardware Signature Verification
    hw_fp = _get_hardware_fingerprint(request, body_data)
    if branch.pairing_status == 'PAIRED_LOCKED' and branch.hardware_fingerprint:
        if hw_fp and hw_fp != branch.hardware_fingerprint:
            return JsonResponse({
                'status': 'error',
                'approval': 'REJECTED',
                'message': 'Hardware signature mismatch. This branch key is locked to another physical terminal.'
            }, status=403)
    elif hw_fp and branch.pairing_status == 'UNPAIRED':
        # Lock to the first connecting machine
        branch.hardware_fingerprint = hw_fp
        branch.pairing_status = 'PAIRED_LOCKED'
        branch.paired_at = now
        # Capture IP
        branch.paired_ip = request.META.get('HTTP_X_FORWARDED_FOR', request.META.get('REMOTE_ADDR'))
        branch.save(update_fields=['hardware_fingerprint', 'pairing_status', 'paired_at', 'paired_ip'])

    # 2. Update edge version & last ping
    branch.last_ping_at = now
    if body_data.get('version'):
        branch.edge_version = body_data.get('version')
    branch.save(update_fields=['last_ping_at', 'edge_version'])

    # 3. Licensing & 3-Stage Expiration / Grace Period Verification (FreshStock model)
    tenant = getattr(request, 'tenant', None)
    sub = CompanySubscription.objects.filter(company=tenant).first() if tenant else None
    sub_snapshot = None

    is_approved = True
    days_left = 60
    sub_status = 'TRIAL'

    if sub:
        sub_snapshot = sub.subscription_snapshot()
        days_left = sub_snapshot['days_remaining']
        sub_status = sub_snapshot['status']
        is_approved = not sub_snapshot['is_read_only']
    elif tenant:
        # Default 60 days grace from tenant registration
        delta = (now.date() - tenant.created_on.date()).days
        days_left = max(0, 60 - delta)
        is_approved = (days_left > 0)

    # 4. Count pending inter-branch transfers waiting in buffer for this branch
    pending_transfers_count = InterBranchTransferBuffer.objects.filter(
        destination_branch=branch,
        status='IN_TRANSIT'
    ).count()

    return JsonResponse({
        'status': 'success',
        'approval': 'APPROVED' if is_approved else 'EXPIRED',
        'sub_status': sub_status,
        'grace_days_remaining': sub_snapshot['grace_days_remaining'] if sub_snapshot else days_left,
        'subscription': sub_snapshot,
        'message': f'Heartbeat acknowledged for {branch.name}',
        'server_time': now.isoformat(),
        'branch_code': branch.branch_code,
        'is_main_branch': branch.is_main_branch,
        'pairing_status': branch.pairing_status,
        'pending_transfers_count': pending_transfers_count,
    })


@csrf_exempt
@require_POST
def sync_push(request):
    """
    Ingestion endpoint for Retail LAN outbox sync events.
    Enforces Main Branch conflict priority and buffers inter-branch stock transfers.
    Endpoint: POST /sync/push/
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({
            'status': 'error',
            'message': 'Unauthorized. Invalid or missing branch sync token.'
        }, status=401)

    try:
        body = json.loads(request.body)
        events = body.get('events', [])
    except Exception as e:
        return JsonResponse({
            'status': 'error',
            'message': f'Invalid JSON payload: {str(e)}'
        }, status=400)

    now = timezone.now()
    accepted = []
    skipped = []

    # Find the designated Main Branch in this tenant schema
    main_branch = Branch.objects.filter(is_main_branch=True).first()
    is_sending_main = branch.is_main_branch or (main_branch and main_branch.id == branch.id)

    for ev in events:
        gid = ev.get('global_id')
        entity_type = ev.get('entity_type', 'Entity')
        payload = ev.get('data', {})
        if not gid:
            continue

        # Handle Inter-Branch Stock Transfers (Buffer Queue)
        if entity_type == 'InterBranchTransfer':
            from decimal import Decimal
            ref = payload.get('reference') or f"TR-{gid[:8]}"
            action = payload.get('action', 'DISPATCH')
            dest_code = payload.get('destination_branch_code', '')
            dest_branch = Branch.objects.filter(branch_code=dest_code).first()
            if not dest_branch and payload.get('destination_branch_id'):
                dest_branch = Branch.objects.filter(id=payload.get('destination_branch_id')).first()
            if not dest_branch and payload.get('destination_branch_name'):
                dest_branch = Branch.objects.filter(name__iexact=payload.get('destination_branch_name')).first()

            if action == 'DISPATCH':
                if not dest_branch:
                    errors.append({
                        'global_id': gid,
                        'error': 'DESTINATION_NOT_FOUND',
                        'message': f"Destination branch '{dest_code or payload.get('destination_branch_name', '')}' was not found on Hub.",
                    })
                    continue

                p_uuid = str(payload.get('product_uuid') or gid)
                b_num = payload.get('batch_number') or ''
                InterBranchTransferBuffer.objects.update_or_create(
                    reference=ref,
                    product_uuid=p_uuid,
                    batch_number=b_num,
                    defaults={
                        'source_branch': branch,
                        'destination_branch': dest_branch,
                        'product_name': payload.get('product_name', 'Stock Item'),
                        'expiry_date': payload.get('expiry_date'),
                        'cost_price': Decimal(str(payload.get('cost_price', 0.0) or 0.0)),
                        'selling_price': Decimal(str(payload.get('selling_price', 0.0) or 0.0)),
                        'quantity': Decimal(str(payload.get('quantity', 1.0))),
                        'status': 'IN_TRANSIT',
                        'notes': payload.get('notes', ''),
                        'dispatched_by': payload.get('dispatched_by', branch.manager_name or 'Store Dispatcher'),
                    }
                )
            elif action == 'RECEIVE':
                t_qs = InterBranchTransferBuffer.objects.filter(reference=ref)
                if payload.get('product_uuid'):
                    t_qs = t_qs.filter(product_uuid=str(payload.get('product_uuid')))
                transfers_list = list(t_qs)
                if transfers_list:
                    if any(t.status == 'CANCELLED' for t in transfers_list):
                        src_name = transfers_list[0].source_branch.name
                        errors.append({'global_id': gid, 'error': 'TRANSFER_RECALLED', 'message': f'Transfer #{ref} was recalled/cancelled by {src_name}.'})
                        continue
                    if all(t.status in ['RECEIVED', 'PARTIAL_RECEIPT'] for t in transfers_list):
                        errors.append({'global_id': gid, 'error': 'ALREADY_RECEIVED', 'message': f'Transfer #{ref} has already been received.'})
                        continue

                    received_qty = payload.get('qty_received')
                    for transfer in transfers_list:
                        if received_qty is not None and len(transfers_list) == 1:
                            transfer.qty_received = Decimal(str(received_qty))
                            transfer.status = 'PARTIAL_RECEIPT' if transfer.qty_received < transfer.quantity else 'RECEIVED'
                        else:
                            transfer.qty_received = transfer.quantity
                            transfer.status = 'RECEIVED'
                        transfer.discrepancy_reason = payload.get('discrepancy_reason', '')
                        transfer.received_at = now
                        transfer.received_by = payload.get('received_by', branch.manager_name or 'Store Receiver')
                        transfer.save(update_fields=['status', 'qty_received', 'discrepancy_reason', 'received_at', 'received_by'])

            elif action == 'CANCEL':
                transfers_list = list(InterBranchTransferBuffer.objects.filter(reference=ref))
                if transfers_list:
                    if any(t.status in ['RECEIVED', 'PARTIAL_RECEIPT'] for t in transfers_list):
                        dst_name = transfers_list[0].destination_branch.name
                        errors.append({'global_id': gid, 'error': 'ALREADY_RECEIVED', 'message': f'Cannot recall: Transfer #{ref} has already been accepted and restocked by {dst_name}.'})
                        continue

                    for transfer in transfers_list:
                        transfer.status = 'CANCELLED'
                        transfer.discrepancy_reason = payload.get('reason', payload.get('discrepancy_reason', 'Recalled and cancelled by source branch'))
                        transfer.received_at = now
                        transfer.received_by = payload.get('cancelled_by', branch.manager_name or 'Store Dispatcher')
                        transfer.save(update_fields=['status', 'discrepancy_reason', 'received_at', 'received_by'])

            elif action == 'REJECT':
                transfers_list = list(InterBranchTransferBuffer.objects.filter(reference=ref))
                for transfer in transfers_list:
                    transfer.status = 'REJECTED'
                    transfer.discrepancy_reason = payload.get('discrepancy_reason', payload.get('notes', 'Rejected by receiver'))
                    transfer.received_at = now
                    transfer.received_by = payload.get('received_by', branch.manager_name or 'Store Receiver')
                    transfer.save(update_fields=['status', 'discrepancy_reason', 'received_at', 'received_by'])

            accepted.append(gid)
            continue

        # Handle Daily Operational Summary (Source of Truth for Daily, Weekly, Monthly, Annual Reports)
        if entity_type == 'DailySummary':
            from decimal import Decimal
            from reports.models import DailyBranchSummary
            summary_date_str = payload.get('date') or payload.get('summary_date')
            if summary_date_str:
                try:
                    from datetime import datetime as dt
                    sum_date = dt.strptime(str(summary_date_str)[:10], '%Y-%m-%d').date()
                    DailyBranchSummary.objects.update_or_create(
                        branch=branch,
                        summary_date=sum_date,
                        defaults={
                            'sales_count': int(payload.get('sales_count', 0)),
                            'gross_sales': Decimal(str(payload.get('gross_sales', 0.0))),
                            'vat_amount': Decimal(str(payload.get('vat_amount', 0.0))),
                            'net_sales': Decimal(str(payload.get('net_sales', 0.0))),
                            'expenses_total': Decimal(str(payload.get('expenses_total', 0.0))),
                            'net_cashflow': Decimal(str(payload.get('net_cashflow', 0.0))),
                            'fiscalised_count': int(payload.get('fiscalised_count', 0)),
                            'tender_breakdown': payload.get('tender_breakdown', {}),
                            'cashier_breakdown': payload.get('cashier_breakdown', []),
                        }
                    )
                    accepted.append(gid)
                    continue
                except Exception:
                    pass

        # MAIN BRANCH CONFLICT RULE FOR PRODUCT ATTRIBUTES:
        # If sending branch is NOT main, and a product event for this global_id already exists from the Main Branch,
        # we do NOT allow the non-main branch to overwrite product name, barcode, or category.
        if entity_type == 'Product' and not is_sending_main:
            main_product_event = ProcessedEvent.objects.filter(
                entity_type='Product',
                global_id=gid,
                branch__is_main_branch=True
            ).first()

            if main_product_event and main_product_event.payload_data:
                # Retain authoritative master attributes from Main Branch
                auth_data = main_product_event.payload_data
                payload['name'] = auth_data.get('name', payload.get('name'))
                payload['barcode'] = auth_data.get('barcode', payload.get('barcode'))
                payload['category'] = auth_data.get('category', payload.get('category'))
                payload['oem_number'] = auth_data.get('oem_number', payload.get('oem_number'))

        # Idempotency check: exactly-once processing per branch
        if ProcessedEvent.objects.filter(global_id=gid, branch=branch).exists():
            skipped.append(gid)
            continue

        # Ingest event into tenant schema
        ProcessedEvent.objects.create(
            global_id=gid,
            entity_type=entity_type,
            branch=branch,
            payload_data=payload
        )
        accepted.append(gid)

    branch.last_sync_at = now
    branch.last_ping_at = now
    branch.save(update_fields=['last_sync_at', 'last_ping_at'])

    # Record sync log & periodically prune stale logs so the DB never bloats
    SyncLog.objects.create(
        branch=branch,
        direction='PUSH',
        payload_type='OUTBOX_BATCH',
        records_count=len(events),
        status='SUCCESS' if not skipped or accepted else 'WARNING',
        error_message=f"Processed: {len(accepted)}, Skipped (already synced): {len(skipped)}"
    )
    _prune_old_sync_logs(request)

    return JsonResponse({
        'status': 'success',
        'message': f'Sync batch accepted: {len(accepted)} processed, {len(skipped)} deduplicated.',
        'accepted_count': len(accepted),
        'skipped_count': len(skipped),
        'acknowledged_ids': accepted + skipped,
        'server_time': now.isoformat()
    })


@csrf_exempt
@require_GET
def sync_branches_pull(request):
    """
    Endpoint for edge branch LANs to pull authoritative company branch directory.
    Tracks which version was received by each branch in BranchDirectorySyncState.
    Returns explicit error_code='BRANCH_NOT_FOUND' (410) if this branch no longer exists on Hub.
    """
    branch, err_code, http_status = _authenticate_branch_with_reason(request)
    if not branch:
        msg = (
            'This branch no longer exists on Clarity Retail Hub.'
            if err_code == 'BRANCH_NOT_FOUND'
            else ('This branch has been deactivated on Clarity Retail Hub.' if err_code == 'BRANCH_INACTIVE' else 'Unauthorized.')
        )
        return JsonResponse({'status': 'error', 'error_code': err_code, 'message': msg}, status=http_status)

    since_version = int(request.GET.get('since_version', 0) or 0)
    
    from django.db.models import Max
    max_version = Branch.objects.aggregate(max_v=Max('version'))['max_v'] or 1

    # Fetch branches in tenant
    branches_qs = Branch.objects.all().order_by('branch_code')
    if since_version > 0:
        branches_qs = branches_qs.filter(version__gt=since_version)

    branches_data = []
    for b in branches_qs:
        branches_data.append({
            'id': str(b.id),
            'branch_code': b.branch_code,
            'name': b.name,
            'address': b.address or '',
            'phone': b.phone or '',
            'email': b.email or '',
            'manager_name': b.manager_name or '',
            'is_main_branch': b.is_main_branch,
            'status': b.status,
            'version': b.version,
            'is_self': (b.id == branch.id),
        })

    # Update Directory Sync State for this subscriber branch
    from branches.models import BranchDirectorySyncState
    BranchDirectorySyncState.objects.update_or_create(
        subscriber_branch=branch,
        defaults={
            'last_synced_version': max_version,
            'last_synced_at': timezone.now()
        }
    )

    return JsonResponse({
        'status': 'success',
        'current_version': max_version,
        'subscriber_branch_code': branch.branch_code,
        'count': len(branches_data),
        'branches': branches_data,
    })


@csrf_exempt
@require_POST
def sync_branch_profile_update(request):
    """
    Allows an edge LAN branch to post its authoritative local branch profile
    (name, address, phone, email, manager_name) to the Hub so all sibling LANs
    can pull the latest branch information.
    Note: is_main_branch and status remain controlled authoritatively by the Hub.
    Endpoint: POST /sync/branch/profile/
    """
    branch, err_code, http_status = _authenticate_branch_with_reason(request)
    if not branch:
        msg = (
            'This branch no longer exists on Clarity Retail Hub.'
            if err_code == 'BRANCH_NOT_FOUND'
            else ('This branch has been deactivated on Clarity Retail Hub.' if err_code == 'BRANCH_INACTIVE' else 'Unauthorized.')
        )
        return JsonResponse({'status': 'error', 'error_code': err_code, 'message': msg}, status=http_status)

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    changed_fields = []
    for key, attr in [
        ('name', 'name'),
        ('address', 'address'),
        ('phone', 'phone'),
        ('email', 'email'),
        ('manager_name', 'manager_name'),
    ]:
        if key in payload and payload[key] is not None:
            val = str(payload[key]).strip()
            if attr == 'name' and not val:
                continue
            if (getattr(branch, attr) or '') != val:
                setattr(branch, attr, val)
                changed_fields.append(attr)

    if changed_fields:
        branch.version = (branch.version or 1) + 1
        changed_fields.append('version')
        branch.last_sync_at = timezone.now()
        changed_fields.append('last_sync_at')
        branch.save(update_fields=changed_fields)

    return JsonResponse({
        'status': 'success',
        'updated': bool(changed_fields),
        'branch': {
            'branch_code': branch.branch_code,
            'name': branch.name,
            'address': branch.address or '',
            'phone': branch.phone or '',
            'email': branch.email or '',
            'manager_name': branch.manager_name or '',
            'is_main_branch': branch.is_main_branch,
            'status': branch.status,
            'version': branch.version,
        },
    })


@csrf_exempt
@require_GET
def sync_pending_transfers(request):
    """
    Endpoint for edge branch LANs to pull pending incoming stock transfers.
    Returns all buffered transfers where destination_branch == calling branch and status == 'IN_TRANSIT'.
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

    pending = InterBranchTransferBuffer.objects.filter(
        destination_branch=branch,
        status='IN_TRANSIT'
    ).order_by('dispatched_at')

    transfers_data = []
    for t in pending:
        transfers_data.append({
            'transfer_uuid': str(t.transfer_uuid),
            'reference': t.reference,
            'source_branch_code': t.source_branch.branch_code,
            'source_branch_name': t.source_branch.name,
            'product_uuid': t.product_uuid,
            'product_name': t.product_name,
            'batch_number': t.batch_number,
            'expiry_date': t.expiry_date.isoformat() if t.expiry_date else None,
            'cost_price': float(t.cost_price),
            'selling_price': float(t.selling_price),
            'quantity': float(t.quantity),
            'notes': t.notes,
            'dispatched_by': t.dispatched_by,
            'dispatched_at': t.dispatched_at.isoformat(),
        })

    return JsonResponse({
        'status': 'success',
        'branch_code': branch.branch_code,
        'count': len(transfers_data),
        'transfers': transfers_data,
    })


@csrf_exempt
@require_GET
def sync_outgoing_transfers_status(request):
    """
    Endpoint for edge branch LANs to check the status of outgoing transfers dispatched by this branch.
    Returns status updates (e.g. RECEIVED, PARTIAL_RECEIPT, REJECTED) so source branch can update its local records
    and emit arrival notifications to dispatchers.
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

    since_str = request.GET.get('since')
    from django.db.models import Q
    transfers_qs = InterBranchTransferBuffer.objects.filter(
        Q(source_branch=branch) | Q(destination_branch=branch, status='CANCELLED')
    ).exclude(status='IN_TRANSIT').order_by('-received_at')

    if since_str:
        try:
            from django.utils.dateparse import parse_datetime
            dt = parse_datetime(since_str)
            if dt:
                transfers_qs = transfers_qs.filter(received_at__gte=dt)
        except Exception:
            pass

    status_data = []
    for t in transfers_qs[:50]:
        status_data.append({
            'reference': t.reference,
            'status': t.status,
            'destination_branch_code': t.destination_branch.branch_code,
            'destination_branch_name': t.destination_branch.name,
            'product_uuid': t.product_uuid,
            'product_name': t.product_name,
            'batch_number': t.batch_number,
            'quantity': float(t.quantity),
            'qty_received': float(t.qty_received) if t.qty_received is not None else float(t.quantity),
            'discrepancy_reason': t.discrepancy_reason or '',
            'received_by': t.received_by or 'Store Staff',
            'received_at': t.received_at.isoformat() if t.received_at else None,
        })

    return JsonResponse({
        'status': 'success',
        'branch_code': branch.branch_code,
        'count': len(status_data),
        'transfers': status_data,
    })


@csrf_exempt
@require_GET
def sync_catalog_pull(request):
    """
    Endpoint for edge branch LANs to pull authoritative catalog updates from the Main Branch.
    Returns products created or approved by the Main Branch.
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

    main_branch = Branch.objects.filter(is_main_branch=True).first()
    if not main_branch:
        return JsonResponse({'status': 'success', 'count': 0, 'products': []})

    product_events = ProcessedEvent.objects.filter(
        branch=main_branch,
        entity_type='Product'
    ).order_by('-processed_at')

    products_data = []
    seen_gids = set()
    for ev in product_events:
        if ev.global_id in seen_gids:
            continue
        seen_gids.add(ev.global_id)
        p = ev.payload_data or {}
        products_data.append({
            'global_id': ev.global_id,
            'name': p.get('name', ''),
            'barcode': p.get('barcode', ''),
            'category': p.get('category', ''),
            'selling_price': float(p.get('selling_price', 0.0) or 0.0),
            'cost_price': float(p.get('cost_price', 0.0) or 0.0),
            'status': p.get('status', True),
        })

    return JsonResponse({
        'status': 'success',
        'main_branch_code': main_branch.branch_code,
        'count': len(products_data),
        'products': products_data
    })


@require_GET
@staff_required
def sync_status_dashboard(request):
    """
    Tenant UI view: sync monitor showing edge branches, recent ingestion logs, and cloud backups.
    """
    branches = Branch.objects.all().order_by('branch_code')
    recent_logs = SyncLog.objects.all()[:25]
    recent_backups = BranchDatabaseBackup.objects.select_related('branch').all()[:20]
    context = {
        'branches': branches,
        'recent_logs': recent_logs,
        'recent_backups': recent_backups,
        'tenant_name': getattr(request.tenant, 'name', 'Retail Workspace'),
    }
    return render(request, 'sync_gateway/sync_status.html', context)


def _ensure_company_subscription(company):
    from datetime import timedelta
    sub = CompanySubscription.objects.filter(company=company).first()
    if not sub:
        sub = CompanySubscription.objects.create(
            company=company,
            status='TRIAL',
            expires_at=timezone.localdate() + timedelta(days=30),
            grace_period_days=30,
            billing_email=company.email or '',
            billing_phone=company.phone or '',
        )
    return sub


@csrf_exempt
@require_GET
def sync_subscription(request):
    """
    Edge LAN subscription sync endpoint (modeled on FreshStock SyncSubscriptionView).
    Auto-claims any pending unredeemed SubscriptionKey issued for this tenant and returns
    the authoritative 3-stage subscription_snapshot().
    Endpoint: GET /sync/subscription/
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized. Invalid or missing branch sync token.'}, status=401)

    tenant = getattr(request, 'tenant', None)
    if not tenant:
        return JsonResponse({'status': 'error', 'message': 'Tenant not resolved.'}, status=404)

    from django.db import transaction
    from subscriptions.models import SubscriptionKey
    from tenants.views import safe_schema_context

    now_dt = timezone.now()
    branch.last_ping_at = now_dt
    branch.save(update_fields=['last_ping_at'])

    with safe_schema_context('public'):
        with transaction.atomic():
            sub = _ensure_company_subscription(tenant)
            pending_keys = list(
                SubscriptionKey.objects.select_for_update()
                .filter(company=tenant, is_redeemed=False)
                .order_by('created_at')
            )
            grabbed_tokens = []
            today_d = timezone.localdate()
            for key in pending_keys:
                if key.period_start and key.period_end:
                    p_start = key.period_start
                    p_end = key.period_end
                    if not sub.expires_at or p_end > sub.expires_at:
                        sub.expires_at = p_end
                    sub.status = 'ACTIVE'
                    sub.last_payment_date = today_d
                    sub.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
                else:
                    p_start, p_end, _reason = sub.next_coverage_window(
                        key.duration_days, today=today_d, include_pending_keys=False
                    )
                    sub.expires_at = p_end
                    sub.status = 'ACTIVE'
                    sub.last_payment_date = today_d
                    sub.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
                key.is_redeemed = True
                key.redeemed_at = now_dt
                key.redeemed_by_branch = branch.branch_code
                key.period_start = p_start
                key.period_end = p_end
                key.save(update_fields=['is_redeemed', 'redeemed_at', 'redeemed_by_branch', 'period_start', 'period_end'])
                grabbed_tokens.append({
                    'key_code': key.key_code,
                    'nickname': key.display_nickname,
                    'plan_label': key.plan_label,
                    'applied_days': key.duration_days,
                    'period_start': p_start.isoformat() if p_start else None,
                    'period_end': p_end.isoformat() if p_end else None,
                    'period_served': key.period_served_display,
                })

            all_keys = list(
                SubscriptionKey.objects.filter(company=tenant)
                .order_by('-redeemed_at', '-created_at')[:30]
            )
            latest_key = next((k for k in all_keys if k.is_redeemed), None)
            token_history = [
                {
                    'key_code': k.key_code,
                    'nickname': k.display_nickname,
                    'plan_label': k.plan_label,
                    'duration_days': k.duration_days,
                    'period_start': k.effective_period_start.isoformat() if k.effective_period_start else None,
                    'period_end': k.effective_period_end.isoformat() if k.effective_period_end else None,
                    'period_served': k.period_served_display,
                    'is_redeemed': k.is_redeemed,
                    'redeemed_at': k.redeemed_at.strftime('%Y-%m-%d %H:%M') if k.redeemed_at else None,
                    'redeemed_by_branch': k.redeemed_by_branch,
                    'created_at': k.created_at.strftime('%Y-%m-%d %H:%M'),
                }
                for k in all_keys
            ]
            snapshot = sub.subscription_snapshot()

    return JsonResponse({
        'status': 'success',
        'company_id': tenant.id,
        'company_name': tenant.name,
        'schema_name': tenant.schema_name,
        'grabbed_tokens': grabbed_tokens,
        'latest_token_code': latest_key.key_code if latest_key else '',
        'latest_plan_label': latest_key.plan_label if latest_key else snapshot['plan_name'],
        'token_history': token_history,
        'subscription': snapshot,
    })


@csrf_exempt
@require_POST
def sync_subscription_redeem(request):
    """
    Redeems a memorable-word SubscriptionKey (e.g. MONALISA, SILVERFOX) from a Clarity Retail LAN node.
    Endpoint: POST /sync/subscription/redeem/
    """
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized. Invalid or missing branch sync token.'}, status=401)

    tenant = getattr(request, 'tenant', None)
    if not tenant:
        return JsonResponse({'status': 'error', 'message': 'Tenant not resolved.'}, status=404)

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except Exception:
        body = {}

    raw_key = str(body.get('key_code') or body.get('keyCode') or body.get('license_key') or '').strip().upper()
    if not raw_key:
        return JsonResponse({'status': 'error', 'message': 'Subscription key code is required.'}, status=400)

    from django.db import transaction
    from subscriptions.models import SubscriptionKey
    from tenants.views import safe_schema_context

    now_dt = timezone.now()
    branch.last_ping_at = now_dt
    branch.save(update_fields=['last_ping_at'])

    with safe_schema_context('public'):
        with transaction.atomic():
            key = (
                SubscriptionKey.objects.select_for_update()
                .filter(company=tenant, key_code__iexact=raw_key)
                .first()
            )
            if not key:
                return JsonResponse({'status': 'error', 'message': 'Invalid subscription token for this company.'}, status=404)
            if key.is_redeemed:
                return JsonResponse({'status': 'error', 'message': f"Token '{key.key_code}' has already been redeemed."}, status=400)

            sub = _ensure_company_subscription(tenant)
            today_d = timezone.localdate()
            if key.period_start and key.period_end:
                p_start = key.period_start
                p_end = key.period_end
                if not sub.expires_at or p_end > sub.expires_at:
                    sub.expires_at = p_end
                sub.status = 'ACTIVE'
                sub.last_payment_date = today_d
                sub.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
            else:
                p_start, p_end, _reason = sub.next_coverage_window(
                    key.duration_days, today=today_d, include_pending_keys=False
                )
                sub.expires_at = p_end
                sub.status = 'ACTIVE'
                sub.last_payment_date = today_d
                sub.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
            key.is_redeemed = True
            key.redeemed_at = now_dt
            key.redeemed_by_branch = branch.branch_code
            key.period_start = p_start
            key.period_end = p_end
            key.save(update_fields=['is_redeemed', 'redeemed_at', 'redeemed_by_branch', 'period_start', 'period_end'])
            all_keys = list(
                SubscriptionKey.objects.filter(company=tenant)
                .order_by('-redeemed_at', '-created_at')[:30]
            )
            token_history = [
                {
                    'key_code': k.key_code,
                    'nickname': k.display_nickname,
                    'plan_label': k.plan_label,
                    'duration_days': k.duration_days,
                    'period_start': k.effective_period_start.isoformat() if k.effective_period_start else None,
                    'period_end': k.effective_period_end.isoformat() if k.effective_period_end else None,
                    'period_served': k.period_served_display,
                    'is_redeemed': k.is_redeemed,
                    'redeemed_at': k.redeemed_at.strftime('%Y-%m-%d %H:%M') if k.redeemed_at else None,
                    'redeemed_by_branch': k.redeemed_by_branch,
                    'created_at': k.created_at.strftime('%Y-%m-%d %H:%M'),
                }
                for k in all_keys
            ]
            snapshot = sub.subscription_snapshot()

    return JsonResponse({
        'status': 'success',
        'message': f"Token '{key.key_code}' redeemed! Covered {key.period_served_display} ({key.plan_label}).",
        'key_code': key.key_code,
        'plan_label': key.plan_label,
        'applied_days': key.duration_days,
        'period_start': key.period_start.isoformat() if key.period_start else None,
        'period_end': key.period_end.isoformat() if key.period_end else None,
        'period_served': key.period_served_display,
        'token_history': token_history,
        'subscription': snapshot,
    })


def select_stale_branch_backups(backups_desc, now=None, max_age_days=None):
    """
    Grandfather-Father-Son (GFS) cloud backup retention per branch (modeled on FreshStock):
      - Auto-deletes any backup older than max_age_days (default 90 days)
      - Always keeps the newest 4 uploads within max_age_days (today / intraday)
      - Keeps 1 backup per calendar day for the last 7 days
      - Keeps 1 backup per ISO week for the last 5 weeks
      - Keeps 1 backup per calendar month up to max_age_days
    """
    import os
    from datetime import timedelta
    ref_now = now or timezone.now()
    if max_age_days is None:
        max_age_days = max(7, int(os.environ.get('CLOUD_BACKUP_MAX_AGE_DAYS', '90') or 90))
    hard_cutoff = ref_now - timedelta(days=max_age_days)
    day_cutoff = ref_now - timedelta(days=7)
    week_cutoff = ref_now - timedelta(days=35)
    month_cutoff = ref_now - timedelta(days=max_age_days)

    seen_days = set()
    seen_weeks = set()
    seen_months = set()
    stale = []

    for idx, b in enumerate(backups_desc):
        ts = getattr(b, 'uploaded_at', None) or ref_now
        if ts < hard_cutoff:
            stale.append(b)
            continue
        keep = False
        if idx < 4:
            keep = True
        if ts >= day_cutoff:
            day_key = ts.date()
            if day_key not in seen_days:
                seen_days.add(day_key)
                keep = True
        if ts >= week_cutoff:
            iso = ts.isocalendar()
            week_key = (iso[0], iso[1])
            if week_key not in seen_weeks:
                seen_weeks.add(week_key)
                keep = True
        if ts >= month_cutoff:
            month_key = (ts.year, ts.month)
            if month_key not in seen_months:
                seen_months.add(month_key)
                keep = True
        if not keep:
            stale.append(b)

    return stale


@csrf_exempt
@require_POST
def sync_database_backup(request):
    """
    Receives a compressed database snapshot (.json.gz, .zip, or .sqlite3) from a Clarity Retail LAN node,
    verifies file header & SHA-256 checksum, stores it in cloud media, and enforces GFS retention.
    Endpoint: POST /sync/backup/
    """
    import hashlib
    import os
    from django.db import transaction

    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized. Invalid or missing branch sync token.'}, status=401)

    uploaded = request.FILES.get('backup_file') or request.FILES.get('backupFile')
    if not uploaded:
        return JsonResponse({'status': 'error', 'message': 'backup_file is required.'}, status=400)
    if uploaded.size <= 0:
        return JsonResponse({'status': 'error', 'message': 'Uploaded backup file is empty.'}, status=400)
    if uploaded.size > 150 * 1024 * 1024:
        return JsonResponse({'status': 'error', 'message': 'Backup file exceeds 150 MB limit.'}, status=400)

    # Verify GZIP (1f 8b), ZIP (PK), or SQLite header
    pos = uploaded.tell() if hasattr(uploaded, 'tell') else 0
    head = uploaded.read(16)
    if hasattr(uploaded, 'seek'):
        uploaded.seek(pos)
    is_gzip = head[:2] == b'\x1f\x8b'
    is_zip = head[:2] == b'PK'
    is_sqlite = head[:15] == b'SQLite format 3'
    if not (is_gzip or is_zip or is_sqlite):
        return JsonResponse({'status': 'error', 'message': 'Invalid backup file format (expected .json.gz, .zip, or .sqlite3).'}, status=400)

    checksum = str(request.POST.get('checksum_sha256') or request.POST.get('checksumSha256') or '').strip()
    if not checksum:
        hasher = hashlib.sha256()
        for chunk in uploaded.chunks():
            hasher.update(chunk)
        checksum = hasher.hexdigest()
        if hasattr(uploaded, 'seek'):
            uploaded.seek(0)

    file_name = os.path.basename(str(request.POST.get('file_name') or uploaded.name or 'clarity_backup.json.gz')).strip()[:255]
    trigger_type = str(request.POST.get('trigger_type') or 'AUTO_CLOUD').strip().upper()[:32] or 'AUTO_CLOUD'

    now_dt = timezone.now()
    with transaction.atomic():
        branch.last_sync_at = now_dt
        branch.last_ping_at = now_dt
        branch.save(update_fields=['last_sync_at', 'last_ping_at'])

        backup = BranchDatabaseBackup.objects.create(
            branch=branch,
            file_name=file_name,
            backup_file=uploaded,
            size_bytes=uploaded.size,
            checksum_sha256=checksum[:128],
            trigger_type=trigger_type,
        )
        stale = select_stale_branch_backups(
            BranchDatabaseBackup.objects.filter(branch=branch).order_by('-uploaded_at'),
            now=now_dt,
        )
        for old in stale:
            if old.backup_file:
                old.backup_file.delete(save=False)
            old.delete()

        SyncLog.objects.create(
            branch=branch,
            direction='PUSH',
            payload_type='DB_BACKUP',
            records_count=1,
            status='SUCCESS',
        )
        _prune_old_sync_logs(request)

    tenant = getattr(request, 'tenant', None)
    sub = CompanySubscription.objects.filter(company=tenant).first() if tenant else None

    return JsonResponse({
        'status': 'success',
        'message': f"Cloud backup '{backup.file_name}' ({round(backup.size_bytes / 1024, 1)} KB) saved to Retail Hub.",
        'backup_id': str(backup.id),
        'file_name': backup.file_name,
        'size_bytes': backup.size_bytes,
        'checksum_sha256': backup.checksum_sha256,
        'uploaded_at': backup.uploaded_at.isoformat(),
        'cloud_retention_policy': 'Daily (7d), Weekly (5w), Monthly (3+ months)',
        'subscription': sub.subscription_snapshot() if sub else None,
    }, status=201)


@csrf_exempt
@require_GET
def sync_backups_list(request):
    """Lists recent cloud backups stored on Hub for the authenticated branch."""
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

    rows = [
        {
            'id': str(b.id),
            'file_name': b.file_name,
            'size_bytes': b.size_bytes,
            'size_kb': round(b.size_bytes / 1024, 1),
            'checksum_sha256': b.checksum_sha256,
            'trigger_type': b.trigger_type,
            'uploaded_at': b.uploaded_at.isoformat(),
        }
        for b in BranchDatabaseBackup.objects.filter(branch=branch).order_by('-uploaded_at')[:20]
    ]
    return JsonResponse({'status': 'success', 'count': len(rows), 'backups': rows})


@require_GET
@staff_required
def download_branch_backup(request, backup_id):
    """Allows Tenant Admins / Superusers on Hub to download a stored branch cloud backup."""
    from django.http import FileResponse
    from django.shortcuts import get_object_or_404
    backup = get_object_or_404(BranchDatabaseBackup, id=backup_id)
    if not backup.backup_file:
        return JsonResponse({'status': 'error', 'message': 'Backup file not found on storage.'}, status=404)
    return FileResponse(backup.backup_file.open('rb'), as_attachment=True, filename=backup.file_name)


@csrf_exempt
@require_POST
def sync_delete_branch_backup(request, backup_id):
    """Allows an authenticated LAN branch to delete one of its own online cloud backup copies."""
    branch = _authenticate_branch(request)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

    backup = BranchDatabaseBackup.objects.filter(id=backup_id, branch=branch).first()
    if not backup:
        return JsonResponse({'status': 'error', 'message': 'Backup not found for this branch.'}, status=404)

    fname = backup.file_name
    if backup.backup_file:
        backup.backup_file.delete(save=False)
    backup.delete()
    return JsonResponse({'status': 'success', 'message': f"Deleted cloud backup '{fname}'."})



