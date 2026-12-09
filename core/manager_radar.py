"""A comparable league profile without inventing lost clause details."""
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render

from .clause_data import missing_clause_details, normalize_clauses
from .models import JornadaRegistro
from .position_evolution import DIVISIONS


def radar_data(season, division):
    from .views import active_league_managers, statistics_data

    stats = statistics_data(season, 1, division, 'general')
    roster = set(active_league_managers(season).get(division, []))
    rows = {row['manager']: row for row in stats['rows'] if row['manager'] in roster}
    managers = {name: {'manager': name, 'app': rows.get(name, {}).get('app', 0),
                       'quinielas': rows.get(name, {}).get('bonus', 0),
                       'vip': rows.get(name, {}).get('vip', 0),
                       'torneos': rows.get(name, {}).get('cup', 0),
                       'clausulas': 0, 'clausulas_incompletas': False}
                for name in roster}
    latest = {}
    for record in JornadaRegistro.objects.filter(season=season, division=division).exclude(jornada=123).order_by('-updated_at', '-id'):
        latest.setdefault(record.jornada, record)
    for record in latest.values():
        missing = {item['manager'] for item in missing_clause_details(record.datos)}
        for name, row in (record.datos or {}).items():
            if name not in managers or not isinstance(row, dict):
                continue
            try:
                managers[name]['clausulas'] += len(normalize_clauses(row.get('clauses', [])))
            except ValueError:
                missing.add(name)
            if name in missing:
                managers[name]['clausulas_incompletas'] = True

    keys = ('app', 'quinielas', 'vip', 'clausulas', 'torneos')
    for key in keys:
        eligible = [row for row in managers.values() if key != 'clausulas' or not row['clausulas_incompletas']]
        if not eligible:
            continue
        low, high = min(row[key] for row in eligible), max(row[key] for row in eligible)
        for row in eligible:
            if key in ('vip', 'torneos'):
                # Zero participation and negative net outcomes never become a positive score.
                score = round(100 * max(0, row[key]) / high) if high > 0 else 0
            elif high == low:
                score = 100 if key == 'clausulas' or high > 0 else 0
            else:
                score = round(100 * ((high - row[key]) if key == 'clausulas' else (row[key] - low)) / (high - low))
            row.setdefault('scores', {})[key] = score
    return {'managers': sorted(managers.values(), key=lambda row: row['manager'].casefold()),
            'journeys': stats['journeys'], 'closed': stats['closed']}


@login_required
def manager_radar(request):
    return render(request, 'manager_radar.html', {'divisions': DIVISIONS})


@login_required
def manager_radar_api(request):
    division = request.GET.get('division', '')
    if division not in DIVISIONS:
        return JsonResponse({'error': 'División no válida'}, status=400)
    return JsonResponse(radar_data(2026, division))
