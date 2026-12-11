import json
from django.shortcuts import render
from django.http import JsonResponse
from django.utils import timezone
from datetime import timedelta
from branches.models import Branch, InterBranchTransferBuffer, PendingApproval
from reports.models import DailyBranchSummary
from sync_gateway.models import ProcessedEvent, SyncLog
from retail_hub.decorators import staff_required
from decimal import Decimal


def _build_dashboard_context(request):
    """Computes live financial, branch, and critical operational metrics for the active tenant."""
    tenant = getattr(request, 'tenant', None)
    profile = getattr(request.user, 'hub_profile', None) if request.user.is_authenticated else None
    if profile:
        branches = profile.get_accessible_branches()
    else:
        branches = Branch.objects.all().order_by('branch_code')
    accessible_branch_ids = list(branches.values_list('id', flat=True))
    active_branches = branches.filter(status='ACTIVE')
    main_branch = branches.filter(is_main_branch=True).first()

    active_branch_id = request.session.get('active_branch_id')
    if active_branch_id and str(active_branch_id) not in {str(bid) for bid in accessible_branch_ids}:
        active_branch_id = None
    if len(accessible_branch_ids) == 1:
        active_branch_id = accessible_branch_ids[0]

    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)

    # 1. Financial KPIs from DailyBranchSummary — single query for YTD, sliced in memory for Today/WTD/MTD
    summaries_qs = DailyBranchSummary.objects.filter(branch_id__in=accessible_branch_ids).select_related('branch')
    if active_branch_id:
        summaries_qs = summaries_qs.filter(branch_id=active_branch_id)

    year_summaries = list(summaries_qs.filter(summary_date__gte=year_start, summary_date__lte=today).order_by('-summary_date'))
    month_summaries = [s for s in year_summaries if s.summary_date >= month_start]
    week_summaries = [s for s in year_summaries if s.summary_date >= week_start]
    today_summaries = [s for s in year_summaries if s.summary_date == today]

    today_gross = float(sum((s.gross_sales for s in today_summaries), Decimal('0.00')))
    today_sales_count = sum(s.sales_count for s in today_summaries)
    today_net_cashflow = float(sum((s.net_cashflow for s in today_summaries), Decimal('0.00')))
    today_expenses = float(sum((s.expenses_total for s in today_summaries), Decimal('0.00')))

    week_gross = float(sum((s.gross_sales for s in week_summaries), Decimal('0.00')))
    week_sales_count = sum(s.sales_count for s in week_summaries)
    week_net_cashflow = float(sum((s.net_cashflow for s in week_summaries), Decimal('0.00')))
    week_expenses = float(sum((s.expenses_total for s in week_summaries), Decimal('0.00')))

    month_gross = float(sum((s.gross_sales for s in month_summaries), Decimal('0.00')))
    month_sales_count = sum(s.sales_count for s in month_summaries)
    month_net_cashflow = float(sum((s.net_cashflow for s in month_summaries), Decimal('0.00')))
    month_expenses = float(sum((s.expenses_total for s in month_summaries), Decimal('0.00')))

    year_gross = float(sum((s.gross_sales for s in year_summaries), Decimal('0.00')))
    year_sales_count = sum(s.sales_count for s in year_summaries)
    year_net_cashflow = float(sum((s.net_cashflow for s in year_summaries), Decimal('0.00')))
    year_expenses = float(sum((s.expenses_total for s in year_summaries), Decimal('0.00')))

    # Fallback to legacy ProcessedEvent if no DailyBranchSummary records exist yet
    if not year_summaries and not summaries_qs.exists():
        sales_events = ProcessedEvent.objects.filter(entity_type='Sale')
        if active_branch_id:
            sales_events = sales_events.filter(branch_id=active_branch_id)
        legacy_count = sales_events.count()
        legacy_gross = 0.0
        for ev in sales_events:
            d = ev.payload_data or {}
            legacy_gross += float(d.get('total') or d.get('total_amount') or 0.0)
        today_gross = legacy_gross
        today_sales_count = legacy_count
        today_net_cashflow = legacy_gross
        week_gross = legacy_gross
        week_sales_count = legacy_count
        week_net_cashflow = legacy_gross
        month_gross = legacy_gross
        month_sales_count = legacy_count
        month_net_cashflow = legacy_gross
        year_gross = legacy_gross
        year_sales_count = legacy_count
        year_net_cashflow = legacy_gross

    # 2. Correlated Branch Breakdown (Essential for Mobile & Executive Pulse)
    branch_performance = []
    for b in branches:
        b_today = [s for s in today_summaries if s.branch_id == b.id]
        b_today_gross = float(sum((s.gross_sales for s in b_today), Decimal('0.00')))
        b_today_count = sum(s.sales_count for s in b_today)

        b_week = [s for s in week_summaries if s.branch_id == b.id]
        b_week_gross = float(sum((s.gross_sales for s in b_week), Decimal('0.00')))
        b_week_count = sum(s.sales_count for s in b_week)

        b_month = [s for s in month_summaries if s.branch_id == b.id]
        b_month_gross = float(sum((s.gross_sales for s in b_month), Decimal('0.00')))
        b_month_count = sum(s.sales_count for s in b_month)

        b_year = [s for s in year_summaries if s.branch_id == b.id]
        b_year_gross = float(sum((s.gross_sales for s in b_year), Decimal('0.00')))
        b_year_count = sum(s.sales_count for s in b_year)

        pct_today = round((b_today_gross / today_gross * 100), 1) if today_gross > 0 else 0
        pct_week = round((b_week_gross / week_gross * 100), 1) if week_gross > 0 else 0
        pct_month = round((b_month_gross / month_gross * 100), 1) if month_gross > 0 else 0
        pct_year = round((b_year_gross / year_gross * 100), 1) if year_gross > 0 else 0

        branch_performance.append({
            'branch': b,
            'today_gross': b_today_gross,
            'today_count': b_today_count,
            'pct_today': pct_today,
            'week_gross': b_week_gross,
            'week_count': b_week_count,
            'pct_week': pct_week,
            'month_gross': b_month_gross,
            'month_count': b_month_count,
            'pct_month': pct_month,
            'year_gross': b_year_gross,
            'year_count': b_year_count,
            'pct_year': pct_year,
        })

    # 3. Inter-Branch Stock Buffer & Critical Approvals
    buffer_qs = InterBranchTransferBuffer.objects.select_related('source_branch', 'destination_branch')
    if active_branch_id:
        buffer_qs = buffer_qs.filter(destination_branch_id=active_branch_id)

    in_transit_count = buffer_qs.filter(status='IN_TRANSIT').count()
    completed_transfers_count = buffer_qs.filter(status='RECEIVED').count()
    recent_transfers = buffer_qs.order_by('-dispatched_at')[:6]

    approvals_qs = PendingApproval.objects.filter(status='PENDING', branch_id__in=accessible_branch_ids)
    if active_branch_id:
        approvals_qs = approvals_qs.filter(branch_id=active_branch_id)
    pending_approvals_count = approvals_qs.count()

    # Compute Profits (Net Cashflow / Operating Profit) & Margins per Period
    def _calc_profit_and_ratios(gross, net_cf, exp):
        profit = net_cf if (net_cf != 0 or gross == 0) else (gross - exp)
        margin = round((profit / gross) * 100, 1) if gross > 0 else 0.0
        exp_pct = round((exp / gross) * 100, 1) if gross > 0 else 0.0
        return profit, margin, exp_pct

    today_profit, today_margin, today_exp_pct = _calc_profit_and_ratios(today_gross, today_net_cashflow, today_expenses)
    week_profit, week_margin, week_exp_pct = _calc_profit_and_ratios(week_gross, week_net_cashflow, week_expenses)
    month_profit, month_margin, month_exp_pct = _calc_profit_and_ratios(month_gross, month_net_cashflow, month_expenses)
    year_profit, year_margin, year_exp_pct = _calc_profit_and_ratios(year_gross, year_net_cashflow, year_expenses)

    # 4. Dynamic Sales vs Expenses Chart Series per Timeframe (Today, Week, Month, Year)
    # Today chart: 6 four-hour blocks across the 24-hour day (Africa/Harare local time)
    today_labels = ['00-04', '04-08', '08-12', '12-16', '16-20', '20-24']
    t_sales = [0.0] * 6
    t_exp = [0.0] * 6

    from datetime import datetime as _dt
    day_start_dt = timezone.make_aware(_dt.combine(today, _dt.min.time()), timezone.get_current_timezone())
    day_end_dt = day_start_dt + timedelta(days=1)
    today_ev_qs = ProcessedEvent.objects.filter(
        entity_type__in=['Sale', 'Expense'],
        processed_at__gte=day_start_dt,
        processed_at__lt=day_end_dt,
        branch_id__in=accessible_branch_ids,
    )
    if active_branch_id:
        today_ev_qs = today_ev_qs.filter(branch_id=active_branch_id)

    has_intraday_sales = False
    has_intraday_exp = False
    for ev in today_ev_qs:
        d = ev.payload_data or {}
        ev_dt = ev.processed_at
        raw_ts = d.get('date_added')
        if raw_ts:
            try:
                parsed = _dt.fromisoformat(str(raw_ts).replace('Z', '+00:00'))
                if timezone.is_aware(parsed):
                    ev_dt = parsed
            except Exception:
                pass
        local_dt = timezone.localtime(ev_dt) if timezone.is_aware(ev_dt) else ev_dt
        if local_dt.date() != today:
            continue
        slot = min(5, max(0, local_dt.hour // 4))
        if ev.entity_type == 'Sale':
            val = float(d.get('total') or d.get('total_amount') or 0.0)
            t_sales[slot] = round(t_sales[slot] + val, 2)
            has_intraday_sales = True
        elif ev.entity_type == 'Expense':
            val = float(d.get('amount') or 0.0)
            t_exp[slot] = round(t_exp[slot] + val, 2)
            has_intraday_exp = True

    # Fallback when only DailyBranchSummary was synced (no individual intraday events)
    cur_slot = min(5, max(0, timezone.localtime().hour // 4))
    if not has_intraday_sales and today_gross > 0:
        for s in today_summaries:
            s_slot = min(5, max(0, timezone.localtime(s.last_synced_at).hour // 4)) if s.last_synced_at else cur_slot
            t_sales[s_slot] = round(t_sales[s_slot] + float(s.gross_sales or 0), 2)
        if sum(t_sales) == 0:
            t_sales[cur_slot] = round(today_gross, 2)
    if not has_intraday_exp and today_expenses > 0:
        for s in today_summaries:
            s_slot = min(5, max(0, timezone.localtime(s.last_synced_at).hour // 4)) if s.last_synced_at else cur_slot
            t_exp[s_slot] = round(t_exp[s_slot] + float(s.expenses_total or 0), 2)
        if sum(t_exp) == 0:
            t_exp[cur_slot] = round(today_expenses, 2)

    today_chart = {
        'labels': today_labels,
        'sales': t_sales,
        'expenses': t_exp,
    }

    # This Week chart: Mon..Sun
    day_labels = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    w_sales = [0.0] * 7
    w_exp = [0.0] * 7
    for s in week_summaries:
        d_idx = s.summary_date.weekday()
        if 0 <= d_idx < 7:
            w_sales[d_idx] = round(w_sales[d_idx] + float(s.gross_sales or 0), 2)
            w_exp[d_idx] = round(w_exp[d_idx] + float(s.expenses_total or 0), 2)
    week_chart = {
        'labels': day_labels,
        'sales': w_sales,
        'expenses': w_exp,
    }

    # This Month chart: Wk 1..Wk 5
    wk_labels = ['Wk 1', 'Wk 2', 'Wk 3', 'Wk 4', 'Wk 5']
    mw_sales = [0.0] * 5
    mw_exp = [0.0] * 5
    for s in month_summaries:
        w_idx = min(4, (s.summary_date.day - 1) // 7)
        mw_sales[w_idx] = round(mw_sales[w_idx] + float(s.gross_sales or 0), 2)
        mw_exp[w_idx] = round(mw_exp[w_idx] + float(s.expenses_total or 0), 2)
    month_chart = {
        'labels': wk_labels,
        'sales': mw_sales,
        'expenses': mw_exp,
    }

    # This Year chart: Jan..Dec
    month_labels = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    m_sales = [0.0] * 12
    m_expenses = [0.0] * 12
    for s in year_summaries:
        idx = s.summary_date.month - 1
        if 0 <= idx < 12:
            m_sales[idx] = round(m_sales[idx] + float(s.gross_sales or 0), 2)
            m_expenses[idx] = round(m_expenses[idx] + float(s.expenses_total or 0), 2)
    monthly_chart = {
        'labels': month_labels,
        'sales': m_sales,
        'expenses': m_expenses,
    }

    period_charts = {
        'today': today_chart,
        'week': week_chart,
        'month': month_chart,
        'year': monthly_chart,
    }

    # 5. Recent Daily Summaries Feed (Authoritative daily records)
    recent_summaries = summaries_qs.order_by('-summary_date')[:6]

    # 6. Catalog & Live Matrix Items
    total_products_synced = ProcessedEvent.objects.filter(entity_type='Product').count()

    context = {
        'company': tenant,
        'branches': branches,
        'main_branch': main_branch,
        'total_branches_count': branches.count(),
        'active_branches_count': active_branches.count(),
        'pending_approvals_count': pending_approvals_count,

        # Real-time Prioritized Financial Metrics across All Periods
        'today_gross': today_gross,
        'today_sales_count': today_sales_count,
        'today_net_cashflow': today_net_cashflow,
        'today_profit': today_profit,
        'today_margin': today_margin,
        'today_expenses': today_expenses,
        'today_exp_pct': today_exp_pct,

        'week_gross': week_gross,
        'week_sales_count': week_sales_count,
        'week_net_cashflow': week_net_cashflow,
        'week_profit': week_profit,
        'week_margin': week_margin,
        'week_expenses': week_expenses,
        'week_exp_pct': week_exp_pct,

        'month_gross': month_gross,
        'month_sales_count': month_sales_count,
        'month_net_cashflow': month_net_cashflow,
        'month_profit': month_profit,
        'month_margin': month_margin,
        'month_expenses': month_expenses,
        'month_exp_pct': month_exp_pct,

        'year_gross': year_gross,
        'year_sales_count': year_sales_count,
        'year_net_cashflow': year_net_cashflow,
        'year_profit': year_profit,
        'year_margin': year_margin,
        'year_expenses': year_expenses,
        'year_exp_pct': year_exp_pct,

        # Correlated Branch Breakdown
        'branch_performance': branch_performance,

        # Aliases for compatibility
        'mtd_gross': month_gross,
        'mtd_sales_count': month_sales_count,
        'total_gross_revenue': round(year_gross, 2),
        'total_sales_count': year_sales_count,

        # Inter-Branch Stock Buffer
        'in_transit_count': in_transit_count,
        'completed_transfers_count': completed_transfers_count,
        'recent_transfers': recent_transfers,

        # Feeds & Catalog
        'recent_summaries': recent_summaries,
        'total_products_synced': total_products_synced,
        'monthly_chart': monthly_chart,
        'monthly_chart_json': json.dumps(monthly_chart),
        'period_charts': period_charts,
        'period_charts_json': json.dumps(period_charts),
        'currency_symbol': getattr(tenant, 'currency_symbol', '$'),
    }
    return context


@staff_required
def dashboard_home(request):
    """Tenant executive dashboard."""
    return render(request, 'dashboard/dashboard.html', _build_dashboard_context(request))


@staff_required
def ajax_dashboard_live_pulse(request):
    """
    Lightweight JSON endpoint polled via AJAX so the Hub dashboard updates
    Sales, Profit, Expenses, Branch breakdowns, and Critical Alerts automatically
    without requiring a manual browser refresh.
    """
    ctx = _build_dashboard_context(request)
    sym = ctx['currency_symbol']

    def _fmt(val):
        return f"{sym}{float(val or 0.0):,.2f}"

    pending_join = 0
    tenant = ctx.get('company')
    if tenant and getattr(tenant, 'schema_name', None) != 'public':
        try:
            from tenants.models import BranchJoinRequest
            from tenants.views import safe_schema_context
            with safe_schema_context('public'):
                pending_join = BranchJoinRequest.objects.filter(
                    company=tenant,
                    request_type='SIBLING_JOIN',
                    status='PENDING',
                ).count()
        except Exception:
            pending_join = 0

    return JsonResponse({
        'status': 'success',
        'updated_at': timezone.localtime().strftime('%H:%M:%S'),
        'currency_symbol': sym,
        'periods': {
            'today': {
                'label': "Today's Total Sales",
                'gross': _fmt(ctx['today_gross']),
                'profit': _fmt(ctx['today_profit']),
                'margin': f"{ctx['today_margin']}%",
                'count': str(ctx['today_sales_count']),
                'exp': _fmt(ctx['today_expenses']),
                'expPct': f"{ctx['today_exp_pct']}%",
            },
            'week': {
                'label': "This Week's Total Sales",
                'gross': _fmt(ctx['week_gross']),
                'profit': _fmt(ctx['week_profit']),
                'margin': f"{ctx['week_margin']}%",
                'count': str(ctx['week_sales_count']),
                'exp': _fmt(ctx['week_expenses']),
                'expPct': f"{ctx['week_exp_pct']}%",
            },
            'month': {
                'label': "This Month's Total Sales",
                'gross': _fmt(ctx['month_gross']),
                'profit': _fmt(ctx['month_profit']),
                'margin': f"{ctx['month_margin']}%",
                'count': str(ctx['month_sales_count']),
                'exp': _fmt(ctx['month_expenses']),
                'expPct': f"{ctx['month_exp_pct']}%",
            },
            'year': {
                'label': "This Year's Total Sales",
                'gross': _fmt(ctx['year_gross']),
                'profit': _fmt(ctx['year_profit']),
                'margin': f"{ctx['year_margin']}%",
                'count': str(ctx['year_sales_count']),
                'exp': _fmt(ctx['year_expenses']),
                'expPct': f"{ctx['year_exp_pct']}%",
            },
        },
        'critical': {
            'active_branches_count': ctx['active_branches_count'],
            'total_branches_count': ctx['total_branches_count'],
            'in_transit_count': ctx['in_transit_count'],
            'pending_alerts_count': ctx['pending_approvals_count'] + pending_join,
        },
        'monthly_chart': ctx['monthly_chart'],
        'period_charts': ctx['period_charts'],
        'branches': [
            {
                'id': item['branch'].id,
                'today_gross': item['today_gross'],
                'today_count': item['today_count'],
                'pct_today': item['pct_today'],
                'week_gross': item['week_gross'],
                'week_count': item['week_count'],
                'pct_week': item['pct_week'],
                'month_gross': item['month_gross'],
                'month_count': item['month_count'],
                'pct_month': item['pct_month'],
                'year_gross': item['year_gross'],
                'year_count': item['year_count'],
                'pct_year': item['pct_year'],
            }
            for item in ctx['branch_performance']
        ],
    })
