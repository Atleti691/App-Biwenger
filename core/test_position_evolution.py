from unittest.mock import patch
import shutil
import subprocess
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.template.loader import render_to_string

from .models import JornadaRegistro, UserAccess
from .position_evolution import evolution_data


class PositionEvolutionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('manager', password='testpass')
        self.access = UserAccess.objects.create(user=self.user, role='viewer')
        self.division = 'Segunda División'

    def record(self, number, rows, closed=True):
        JornadaRegistro.objects.create(user_access=self.access, season=2026, division=self.division,
            jornada=number, cerrada=closed, datos=rows)

    @patch('core.views.vip_adjustments_for_journey', return_value={})
    @patch('core.cup.cup_awards', return_value={})
    def test_accumulated_positions_special_round_and_open_round(self, awards, vip):
        self.record(1, {'Ana': {'app': 30}, 'Luis': {'app': 20}})
        self.record(2, {'Ana': {'app': 10}, 'Luis': {'app': 30}})
        self.record(101, {'Ana': {'app': 10}, 'Luis': {'app': 0}})
        self.record(3, {'Ana': {'app': 100}, 'Luis': {'app': 0}}, closed=False)
        result = evolution_data(2026, self.division)
        self.assertEqual([row['label'] for row in result['journeys']], ['Jornada 1', 'Jornada 2', 'Jornada 1AP'])
        self.assertEqual(result['journeys'][0]['positions'], {'Ana': 1, 'Luis': 2})
        self.assertEqual(result['journeys'][1]['positions'], {'Luis': 1, 'Ana': 2})
        self.assertEqual(result['journeys'][2]['positions'], {'Ana': 1, 'Luis': 1})

    def test_authentication_division_validation_and_page(self):
        self.assertEqual(self.client.get('/api/estadisticas/evolucion/?division=Segunda%20Divisi%C3%B3n').status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/api/estadisticas/evolucion/?division=Inventada').status_code, 400)
        response = self.client.get('/estadisticas/evolucion/?division=Segunda%20Divisi%C3%B3n')
        self.assertContains(response, 'Evolución en la clasificación')
        self.assertContains(response, 'Segunda División')

    @skipUnless(shutil.which('node'), 'Node.js no está disponible')
    def test_browser_script_is_valid_javascript(self):
        html = render_to_string('position_evolution.html', {'divisions': [self.division], 'selected_division': self.division})
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        result = subprocess.run(['node', '--check'], input=script, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
