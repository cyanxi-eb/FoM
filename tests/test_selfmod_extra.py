import json, os, shutil, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from fom import selfmod as s
from desktop import forge_runtime as rt

class NewlineHonesty(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.d=Path(td.name);self.base=self.d/'base';shutil.copytree('desktop',self.base/'desktop');shutil.copytree('fom',self.base/'fom');shutil.copytree('tests',self.base/'tests');(self.base/'scripts').mkdir()
        for n in ['fom_cli.py','README.md']:shutil.copyfile(n,self.base/n)
        self.p=patch('fom.selfmod.base',return_value=self.base);self.p.start();self.addCleanup(self.p.stop)
        self.r=patch.object(rt,'base_root',return_value=self.base);self.r.start();self.addCleanup(self.r.stop)
        self.e=patch.dict(os.environ,{'FOM_FORGE_STATE_DIR':str(self.d/'state')});self.e.start();self.addCleanup(self.e.stop)

    def test_line_ending_only_change_is_labeled(self):
        f=self.base/'desktop/ui/app.js';f.write_bytes(b'a\r\nb\r\n')
        c=s.start({'goal':'x'})['id'];d=s.candidate(c)
        s.write_file(c,'desktop/ui/app.js','a\nb\n')
        p=s.project(c);self.assertIn('只有换行符',p['diff']);self.assertEqual(p['changed'],['desktop/ui/app.js'])

    def test_crlf_roundtrip_keeps_exact_bytes(self):
        f=self.base/'desktop/ui/app.js';f.write_bytes(b'a\r\nb\r\n')
        orig=f.read_bytes();c=s.start({'goal':'x'})['id']
        s.write_file(c,'desktop/ui/app.js',orig)
        p=s.project(c);self.assertEqual(p['changed'],[]);self.assertEqual(p['diff'],'')

if __name__=='__main__':unittest.main()
