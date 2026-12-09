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
        self.access = UserAccess.objects.create(user=self.user, role='viewer', must_change_password=False)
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

    def test_consultation_menu_has_separate_links(self):
        self.client.force_login(self.user)
        response = self.client.get('/?menu=consulta')
        self.assertContains(response, 'Clasificaciones')
        self.assertContains(response, 'Evolución por jornada')
        self.assertContains(response, 'href="/estadisticas/evolucion/"')
        self.assertContains(response, 'href="/estadisticas/"')
        response = self.client.get('/estadisticas/')
        self.assertContains(response, 'Clasificaciones Liga Amigos XI')
        self.assertNotContains(response, 'id="evolution-link"')

    @skipUnless(shutil.which('node'), 'Node.js no está disponible')
    def test_browser_script_is_valid_javascript(self):
        html = render_to_string('position_evolution.html', {'divisions': [self.division], 'selected_division': self.division})
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        result = subprocess.run(['node', '--check'], input=script, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @skipUnless(shutil.which('node'), 'Node.js no está disponible')
    def test_selectors_avoid_duplicates_and_reset_on_division_change(self):
        html = render_to_string('position_evolution.html', {'divisions': [self.division], 'selected_division': self.division})
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        setup = '''
const assert = require('assert');
class Element {
 constructor() { this.children=[]; this.value=''; this.style={}; this.disabled=false; }
 replaceChildren() { this.children=[]; }
 append(...items) { this.children.push(...items); }
 setAttribute() {}
}
const elements = Object.fromEntries(['division','manager-1','manager-2','manager-3','status','chart','table','legend','back'].map(id=>[id,new Element()]));
elements.division.value='Segunda División';
global.document={getElementById:id=>elements[id],createElement:()=>new Element(),createElementNS:()=>new Element(),createTextNode:text=>({textContent:text})};
global.fetch=async()=>({ok:true,json:async()=>({managers:['Ana','Luis','Marta'],journeys:[{label:'Jornada 1',positions:{Ana:1,Luis:2,Marta:3}}]})});
'''
        checks = '''
setTimeout(()=>{
 const first=elements['manager-1'],second=elements['manager-2'],third=elements['manager-3'];
 assert.strictEqual(second.disabled,true);
 first.value='Ana'; first.onchange();
 assert.strictEqual(second.disabled,false);
 assert(!second.children.some(option=>option.value==='Ana'));
 second.value='Luis'; second.onchange();
 assert(!third.children.some(option=>option.value==='Ana'||option.value==='Luis'));
 first.value=''; first.onchange();
 assert.strictEqual(second.disabled,true);
 assert.strictEqual(second.value,'');
 elements.division.value='Primera División'; elements.division.onchange();
 assert.strictEqual(first.value,'');
},0);
'''
        result = subprocess.run(['node'], input=setup + script + checks, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
