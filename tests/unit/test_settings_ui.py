"""User-facing severity and the optional long-running radar view."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'Node.js is required for UI behavior checks')
class SettingsUiTests(unittest.TestCase):
    def test_status_rendering_and_long_running_toggle(self):
        path = Path(__file__).parents[2]/'src/animemachine/web/static/app.js'
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'), nodes={};
const $=(id)=>nodes[id] ||= {value:'',innerHTML:'',dataset:{},setAttribute(k,v){this[k]=v},querySelector(){return this.label ||= {dataset:{}}}};
const context=vm.createContext({$,Intl,Date,console,assert});
vm.runInContext(`const t=(key)=>key,esc=String,fmt=String,li=()=>0,localeForLanguage=()=> 'en';
 let radarLongEnabled=false,radarSeason=3;
 const radarSeasons=()=>[1,2,3],persistUi=async()=>{},loadRadar=()=>{};
 ${source.slice(source.indexOf('let logRecords ='),source.indexOf('async function loadLogs('))}
 ${source.slice(source.indexOf('function systemHealthLabels('),source.indexOf('const connectionPathKeys'))}
 const systemHealthExtra=()=>'',renderConnectionPaths=()=>{};
 ${source.slice(source.indexOf('function renderSystemHealth('),source.indexOf('async function loadSystemHealth('))}
 ${source.slice(source.indexOf('function radarViews('),source.indexOf('function radarSeasonLabel('))}
 globalThis.check=async()=>{
   assert.equal(radarViews().length,3);
   await $('radarLongToggle').onclick();assert.equal(radarViews().length,4);assert.equal($('radarLongToggle')['aria-pressed'],'true');
   await $('radarLongToggle').onclick();assert.equal(radarViews().length,3);assert.equal(radarSeason,1);
   const payload={status:'normal',items:[{id:'network',status:'info',detail:'unknown'},{id:'storage',status:'warning',detail:'unavailable'}]};
   renderSystemHealth(payload);renderSystemHealthDiagnostics(payload);
   for(const id of ['systemHealthItems','systemHealthDiagnostics']){
     assert.ok($(id).innerHTML.includes('system-health-item info'));
     assert.ok($(id).innerHTML.includes('healthInfo'));assert.ok($(id).innerHTML.includes('healthWarning'));
   }
   logRecords=[{at:'2026-11-07T00:00:00Z',level:'INFO',message:'ani_rss_resource_refresh_complete'},
     {at:'2026-11-07T00:00:00Z',level:'WARNING',message:'ani_rss_resource_refresh_partial'}];
   renderLogs();assert.ok($('logList').innerHTML.includes('record log-record info'));
   assert.ok($('logList').innerHTML.includes('record log-record warning'));
   assert.ok(!$('logList').innerHTML.includes('log-record error'));
   $('logFilter').value='problems';renderLogs();assert.ok(!$('logList').innerHTML.includes('log-record info'));
 }`,context);
context.check().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run([shutil.which('node'),'-e',script,str(path)],capture_output=True,text=True)
        self.assertEqual(0,result.returncode,result.stderr)
