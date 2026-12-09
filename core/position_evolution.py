"""Historical division standings based on the saved, closed league rounds."""
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render

from .journeys import journey_label, ordered_journeys
from .models import JornadaRegistro

DIVISIONS = ['Primera División', 'Segunda División', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve']


def evolution_data(season, division):
    from .cup import cup_awards
    from .views import vip_adjustments_for_journey

    latest = {}
    for record in JornadaRegistro.objects.filter(season=season, division=division).order_by('-updated_at', '-id'):
        latest.setdefault(record.jornada, record)
    awards = cup_awards(season)
    totals, history = {}, []
    for number in ordered_journeys():
        record = latest.get(number)
        if not record or not record.cerrada:
            continue
        vip = vip_adjustments_for_journey(number)
        for manager, values in (record.datos or {}).items():
            app = values.get('app')
            if app is None or str(app).strip() == '':
                continue
            points = (int(app) + int(values.get('q') or 0) * 5 + int(values.get('p') or 0) * 10
                      - int(values.get('penalty') or 0) + vip.get((division, manager), 0)
                      + awards.get((number, division, manager), 0))
            totals[manager] = totals.get(manager, 0) + points
        # Equally scored managers share their position instead of breaking a tie arbitrarily.
        ordered = sorted(totals, key=lambda manager: (-totals[manager], manager.casefold()))
        positions = {manager: 1 + sum(totals[other] > totals[manager] for other in ordered) for manager in ordered}
        history.append({'number': number, 'label': journey_label(number), 'positions': positions})
    return {'journeys': history, 'managers': sorted(totals, key=str.casefold)}


@login_required
def position_evolution(request):
    division = request.GET.get('division', DIVISIONS[0])
    if division not in DIVISIONS:
        division = DIVISIONS[0]
    return render(request, 'position_evolution.html', {'divisions': DIVISIONS, 'selected_division': division})


@login_required
def position_evolution_api(request):
    division = request.GET.get('division', '')
    if division not in DIVISIONS:
        return JsonResponse({'error': 'División no válida'}, status=400)
    return JsonResponse(evolution_data(2026, division))
