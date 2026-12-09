import shutil
import subprocess
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase

from .manager_radar import radar_data
from .models import JornadaRegistro, UserAccess


class ManagerRadarTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('manager')
        self.access = UserAccess.objects.create(user=self.user, role='viewer', must_change_password=False)

    @patch('core.views.statistics_data')
    @patch('core.views.active_league_managers')
    def test_metrics_and_missing_clause_details(self, active, stats):
        active.return_value = {'Segunda División': ['Ana', 'Luis', 'Eva']}
        stats.return_value = {'journeys': 1, 'closed': True, 'rows': [
            {'manager':'Ana', 'app':100, 'bonus':30, 'vip':90, 'cup':15},
            {'manager':'Luis', 'app':50, 'bonus':20, 'vip':-10, 'cup':0}]}
        JornadaRegistro.objects.create(user_access=self.access, season=2026, division='Segunda División',
            jornada=1, cerrada=True, datos={
                'Ana': {'clauses': [{'to':'Luis','value':1000}]},
                'Luis': {'clauses': [], 'money':'5.000 €', 'penalty':'2'},
                'Eva': {'clauses': []}})
        result = {row['manager']:row for row in radar_data(2026, 'Segunda División')['managers']}
        self.assertEqual(result['Ana']['scores']['app'], 100)
        self.assertEqual(result['Ana']['scores']['vip'], 100)
        self.assertEqual(result['Ana']['scores']['clausulas'], 0)
        self.assertEqual(result['Eva']['scores']['clausulas'], 100)
        self.assertEqual(result['Eva']['scores']['torneos'], 0)
        self.assertEqual(result['Luis']['scores']['vip'], 0)
        self.assertTrue(result['Luis']['clausulas_incompletas'])
        self.assertNotIn('clausulas', result['Luis']['scores'])

    def test_page_and_menu_are_accessible_and_api_requires_login(self):
        self.assertEqual(self.client.get('/api/estadisticas/radar/?division=Segunda%20Divisi%C3%B3n').status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/api/estadisticas/radar/?division=otra').status_code, 400)
        self.assertContains(self.client.get('/?menu=consulta'), 'Radar del manager')
        self.assertContains(self.client.get('/estadisticas/radar/'), 'Solo manager')

    @skipUnless(shutil.which('node'), 'Node.js no está disponible')
    def test_radar_javascript_parses(self):
        html = render_to_string('manager_radar.html', {'divisions': ['Segunda División']})
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        result = subprocess.run(['node', '--check'], input=script, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
