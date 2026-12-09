"""A comparable league profile based on saved scoring totals."""
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render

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
                       'clausulas': rows.get(name, {}).get('penalty', 0)}
                for name in roster}

    keys = ('app', 'quinielas', 'vip', 'clausulas', 'torneos')
    for key in keys:
        eligible = list(managers.values())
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
