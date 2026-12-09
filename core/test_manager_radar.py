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
    def test_metrics_use_total_penalty_not_clause_count(self, active, stats):
        active.return_value = {'Segunda División': ['Ana', 'Luis', 'Eva']}
        stats.return_value = {'journeys': 1, 'closed': True, 'rows': [
            {'manager':'Ana', 'app':100, 'bonus':30, 'vip':90, 'cup':15, 'penalty':100},
            {'manager':'Luis', 'app':50, 'bonus':20, 'vip':-10, 'cup':0, 'penalty':80}]}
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
        self.assertEqual(result['Luis']['clausulas'], 80)
        self.assertGreater(result['Luis']['scores']['clausulas'], result['Ana']['scores']['clausulas'])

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

    @skipUnless(shutil.which('node'), 'Node.js no está disponible')
    def test_comparison_selectors_and_penalty_display(self):
        html = render_to_string('manager_radar.html', {'divisions': ['Segunda División']})
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        setup = '''
const assert = require('assert');
class Element {
 constructor() { this.children=[]; this.value=''; this.style={}; this.disabled=false; this.hidden=false; this.attrs={}; }
 replaceChildren() { this.children=[]; }
 append(...items) { this.children.push(...items); }
 setAttribute(k,v) { this.attrs[k]=v; }
}
const elements=Object.fromEntries(['division','manager','manager-2','status','chart','metrics','warning','title'].map(id=>[id,new Element()]));
elements.division.value='Segunda División';
global.document={getElementById:id=>elements[id],createElement:()=>new Element(),createElementNS:()=>new Element()};
global.fetch=async()=>({ok:true,json:async()=>({journeys:1,closed:true,managers:[
 {manager:'Ana',app:30,quinielas:5,vip:0,clausulas:0,torneos:0,scores:{app:100,quinielas:50,vip:0,clausulas:100,torneos:0}},
 {manager:'Luis',app:20,quinielas:0,vip:-10,clausulas:80,torneos:0,scores:{app:0,quinielas:0,vip:0,clausulas:50,torneos:0}}
]})});
'''
        checks = '''
setTimeout(()=>{
 const first=elements.manager,second=elements['manager-2'];
 assert.strictEqual(second.disabled,true);
 first.value='Ana'; first.onchange();
 assert.strictEqual(second.disabled,false);
 assert(!second.children.some(option=>option.value==='Ana'));
 second.value='Luis'; second.onchange();
 assert(!first.children.some(option=>option.value==='Luis'));
 assert.strictEqual(elements.title.textContent,'Comparación de managers');
 assert.strictEqual(elements.warning.hidden,true);
 assert(elements.metrics.children[5].children[2].textContent.includes('-80 puntos de penalización'));
 assert.strictEqual(elements.metrics.children.length,7);
 first.value=''; first.onchange();
 assert.strictEqual(second.value,'');
 assert.strictEqual(second.disabled,true);
},0);
'''
        result = subprocess.run(['node'], input=setup + script + checks, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
