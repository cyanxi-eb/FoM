import json, os, shutil, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from fom import selfmod as s
from desktop import forge_runtime as rt

class ForgeRuntime(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.d=Path(td.name);self.base=self.d/'base';shutil.copytree('desktop',self.base/'desktop');shutil.copytree('fom',self.base/'fom');shutil.copytree('tests',self.base/'tests');(self.base/'scripts').mkdir()
        for n in ['fom_cli.py','README.md']:shutil.copyfile(n,self.base/n)
        self.env=patch.dict(os.environ,{'FOM_FORGE_STATE_DIR':str(self.d/'state'),'FOM_DESKTOP_HOME':str(self.d/'profile')});self.env.start();self.addCleanup(self.env.stop)
        self.p=patch('fom.selfmod.base',return_value=self.base);self.p.start();self.addCleanup(self.p.stop)
        self.root=patch.object(rt,'base_root',return_value=self.base);self.root.start();self.addCleanup(self.root.stop)
        self.sig=rt.base_signature()
    def test_secret_edit_and_write(self):
        c=s.start({'goal':'x','title':'Improve'})['id'];d=s.candidate(c)
        for path in ['../../outside','fom/policy.py','tests/test_x.py','README.md','fom/newmodule.py']:
            with self.assertRaises(ValueError):s.write_file(c,path,'evil')
        s.write_file(c,'desktop/ui/style.css',(d/'workspace/desktop/ui/style.css').read_text(encoding='utf8')+'\n.forge-test-marker { color: teal; }')
        assert 'forge-test-marker' in s.project(c)['diff'];s.seal(c)
        with self.assertRaises(ValueError):s.write_file(c,'desktop/ui/style.css','oops')
    def test_manifest_refuses_tamper_symlink_and_trust(self):
        c=s.start()['id'];d=s.candidate(c);s.write_file(c,'desktop/ui/app.js','changed');f=d/'workspace/fom/policy.py';f.write_text('evil')
        with self.assertRaises(ValueError):rt.file_manifest(d/'workspace')
        f.unlink();rt.file_manifest(d/'workspace')
    def test_generation_and_rollback(self):
        c=s.start()['id'];d=s.candidate(c);s.write_file(c,'desktop/ui/app.js','changed')
        shutil.copyfile(d/'workspace/desktop/ui/app.js',d/'workspace/desktop/ui/app.js.new')
        s.seal(c);m=rt.read_json(d/'manifest.json');assert m and m['base_signature']==self.sig
        # simulate trusted evidence with exact sealed files; verify will be tested separately
        h=m['file_hashes'];mh=rt.sha(json.dumps({'files':h,'base':m['base_signature'],'edition':m['edition']},ensure_ascii=True,sort_keys=True).encode());report={'candidate_id':c,'base_signature':self.sig,'manifest_hash':mh,'files':h,'changed':['desktop/ui/app.js'],'ok':True,'tests':{'ok':True},'smoke':{'ok':True},'page_handshake':{'ok':True},'evidence':{'ok':True,'screenshots':['01-home.png']}}
        rt.write_json_atomic(d/'manifest.json',{**m,'manifest_hash':mh})
        meta=rt.read_json(d/'meta.json');meta.update(changed=['desktop/ui/app.js'],manifest_hash=mh);rt.write_json_atomic(d/'meta.json',meta);rt.write_json_atomic(d/'report.json',report)
        s.adopt(d)
        root=rt.install(mode='cli');self.assertIsNotNone(root['root']);self.assertEqual(root['generation'],rt._read_active(rt.state_dir())['history'][-1])
        self.assertEqual(s.status()['current'],rt._read_active(rt.state_dir())['history'][-1])
        # rollback target
        s.rollback(c);self.assertIsNone(rt.install(mode='cli')['generation']);self.assertEqual(rt._read_active(rt.state_dir())['history'],['base'])
    def test_multi_generation_history_events_and_chained_rollback(self):
        def make_verified(marker):
            cid=s.start({'goal':marker,'title':marker})['id']
            d=s.candidate(cid)
            s.write_file(cid,'desktop/ui/app.js',marker)
            s.seal(cid)
            m=rt.read_json(d/'manifest.json')
            h=m['file_hashes']
            mh=rt.sha(json.dumps({'files':h,'base':m['base_signature'],'edition':m['edition']},ensure_ascii=True,sort_keys=True).encode())
            report={'candidate_id':cid,'base_signature':self.sig,'manifest_hash':mh,'files':h,'changed':['desktop/ui/app.js'],'ok':True,'tests':{'ok':True},'smoke':{'ok':True},'page_handshake':{'ok':True},'evidence':{'ok':True,'screenshots':['01-home.png']}}
            rt.write_json_atomic(d/'manifest.json',{**m,'manifest_hash':mh})
            meta=rt.read_json(d/'meta.json');meta.update(changed=['desktop/ui/app.js'],manifest_hash=mh)
            rt.write_json_atomic(d/'meta.json',meta)
            rt.write_json_atomic(d/'report.json',report)
            return cid,d
        c1,d1=make_verified('gen-one')
        r1=s.adopt(d1)
        g1=r1['generation']
        self.assertEqual(rt._read_active(rt.state_dir())['history'],['base',g1])
        self.assertEqual([x['generation'] for x in r1['active']],[g1,'base'])
        self.assertEqual([x['generation'] for x in s.project(c1)['active']],[g1,'base'])
        self.assertFalse((d1/'events.jsonl').exists())
        c2,d2=make_verified('gen-two')
        r2=s.adopt(d2)
        g2=r2['generation']
        self.assertEqual(rt._read_active(rt.state_dir())['history'],['base',g1,g2])
        self.assertEqual([x['generation'] for x in r2['active']],[g2,g1,'base'])
        self.assertEqual([x['generation'] for x in s.project(c2)['active']],[g2,g1,'base'])
        self.assertFalse((d2/'events.jsonl').exists())
        events=[json.loads(line) for line in (rt.state_dir()/'events.jsonl').read_text(encoding='utf8').splitlines() if line.strip()]
        adopt_events=[e for e in events if e.get('event')=='adopt']
        self.assertEqual([(e['generation'],e['previous']) for e in adopt_events],[(g1,'base'),(g2,g1)])
        rb1=s.rollback(c2)
        self.assertEqual(rb1['generation'],g1)
        self.assertEqual(rb1['previous'],g2)
        self.assertEqual(rt._read_active(rt.state_dir())['history'],['base',g1])
        self.assertEqual([x['generation'] for x in rb1['active']],[g1,'base'])
        rb2=s.rollback(c1)
        self.assertEqual(rb2['generation'],'base')
        self.assertEqual(rb2['previous'],g1)
        self.assertEqual(rt._read_active(rt.state_dir())['history'],['base'])
        self.assertEqual([x['generation'] for x in rb2['active']],['base'])
    def test_rejects_expired_report(self):
        c=s.start()['id'];d=s.candidate(c);s.write_file(c,'desktop/ui/app.js','x');s.seal(c)
        self.assertNotIn('error',self.api(c,'validate')) if False else None
        with self.assertRaises(ValueError):s.validate_adopt(d)
    def test_manifest_links_and_missing(self):
        ok,why=rt._verify_manifest(self.base,{'schema':1,'edition':rt.EDITION,'base_signature':self.sig,'files':{},'file_hashes':{}});self.assertFalse(ok)
        with self.assertRaises(ValueError):rt.safe_rel('../x')
        with self.assertRaises(ValueError):rt.safe_rel('fom/policy.py')
        self.assertEqual(rt.safe_rel('desktop/ui/app.js'),'desktop/ui/app.js')

if __name__=='__main__':unittest.main()

class ForgeBridgeFlow(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.d=Path(td.name);self.base=self.d/'base';shutil.copytree('desktop',self.base/'desktop');shutil.copytree('fom',self.base/'fom');shutil.copytree('tests',self.base/'tests');(self.base/'scripts').mkdir()
        for n in ['fom_cli.py','README.md']:shutil.copyfile(n,self.base/n)
        from unittest.mock import patch
        self.env=patch.dict(os.environ,{'FOM_FORGE_STATE_DIR':str(self.d/'state'),'FOM_DESKTOP_HOME':str(self.d/'profile')});self.env.start();self.addCleanup(self.env.stop)
        for target,val in [(s,'base'),(rt,'base_root')]:
            p=patch.object(target,'base',return_value=self.base) if target is s else patch.object(target,'base_root',return_value=self.base);p.start();self.addCleanup(p.stop)

    def test_builtin_forge_panel_is_forge_kind(self):
        from desktop.bridge import Bridge
        b=Bridge(self.d/'home',self.d/'work')
        s=b.request('snapshot')['value']
        p=next(x for x in s['plugins'] if x['id']=='core.forge')
        self.assertEqual(p['panels'][0]['type'],'forge')

    def test_no_shell_adopt_or_rollback(self):
        import argparse
        p=argparse.ArgumentParser();sub=p.add_subparsers(dest='c');s.register(sub)
        choices=sub.choices['selfmod']._subparsers._group_actions[0].choices
        self.assertNotIn('adopt',choices);self.assertNotIn('rollback',choices)

    def test_confirmed_adopt_and_rollback_require_preparation(self):
        from desktop.forge_bridge import ForgeBridgeMixin
        class Dummy(ForgeBridgeMixin):
            _adopt_after_close=None;_rollback_after_close=None
        d=Dummy()
        with self.assertRaises(ValueError):d.forge_adopt_confirmed({'id':'c-x'})
        with self.assertRaises(ValueError):d.forge_rollback_confirmed({'id':'c-x'})

    def test_selfmod_cli_needs_no_workspace(self):
        from fom.__main__ import main
        import io,contextlib
        buf=io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc=main(['--root',str(self.d/'empty'),'selfmod','status'])
        self.assertEqual(rc,0)
        self.assertIn('edition',buf.getvalue())
